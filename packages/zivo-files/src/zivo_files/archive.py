"""zip and unzip within the store, safe against zip-slip and decompression bombs.

Unzipping is all-or-nothing: every entry is checked before anything is saved,
and sizes are counted while extracting (a zip's declared sizes can lie).
"""

from __future__ import annotations

import posixpath
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from zivo_core.internal import FileMeta

from .store import Store, normalise, normalise_folder


@dataclass(frozen=True)
class ArchiveLimits:
    max_entries: int = 10_000
    max_total: int = 2 * 1024**3
    max_ratio: int = 200  # uncompressed / compressed, for entries over 1 MB


def make_zip(store: Store, refs: list[str], dest: str) -> FileMeta:
    """Zip files and folders (by path or id) into a new file at `dest`. Folder structure is kept relative to each folder's parent."""
    members: list[tuple[str, FileMeta]] = []
    for ref in refs:
        try:
            meta = store.get(ref)
            members.append((meta.name, meta))
            continue
        except LookupError:
            pass
        folder = normalise_folder(ref)
        _, files = store.list(folder, recursive=True)
        if not files:
            raise LookupError(f"nothing at {ref!r} to zip")
        parent = posixpath.dirname(folder)
        members += [(posixpath.relpath(f.path, parent), f) for f in files]
    with tempfile.TemporaryDirectory(dir=store.tmp) as tmp:
        out = Path(tmp) / "out.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for arcname, meta in members:
                zf.write(store.blob_path(meta.id), arcname)
        return store.save_path(normalise(dest), out, mime="application/zip")


def unzip_into(store: Store, ref: str, folder: str, *, limits: ArchiveLimits | None = None) -> list[FileMeta]:
    limits = limits or ArchiveLimits()
    meta = store.get(ref)
    base = normalise_folder(folder)
    try:
        zf = zipfile.ZipFile(store.blob_path(meta.id))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"{meta.path} is not a valid zip file") from exc
    with zf:
        entries = [i for i in zf.infolist() if not i.is_dir()]
        if len(entries) > limits.max_entries:
            raise ValueError(f"zip has {len(entries)} entries, more than the {limits.max_entries} allowed")
        targets: list[tuple[zipfile.ZipInfo, str]] = []
        declared = 0
        for info in entries:
            name = info.filename.replace("\\", "/")
            mode = info.external_attr >> 16
            if name.startswith("/") or ".." in name.split("/") or (mode & 0o170000) == 0o120000:
                raise ValueError(f"unsafe entry {info.filename!r} in zip (absolute path, '..' or symlink); nothing extracted")
            declared += info.file_size
            if declared > limits.max_total:
                raise ValueError(f"zip contents are too large (over {limits.max_total} bytes)")
            if info.file_size > 1 << 20 and info.compress_size and info.file_size / info.compress_size > limits.max_ratio:
                raise ValueError(f"entry {info.filename!r} has a compression ratio over {limits.max_ratio}: refusing a possible zip bomb")
            targets.append((info, normalise(posixpath.join(base, name))))

        with tempfile.TemporaryDirectory(dir=store.tmp) as tmp:
            staged: list[tuple[str, Path]] = []
            total = 0
            for i, (info, target) in enumerate(targets):
                out = Path(tmp) / str(i)
                with zf.open(info) as src, out.open("wb") as dst:
                    while chunk := src.read(1 << 20):
                        total += len(chunk)
                        if total > limits.max_total:
                            raise ValueError(f"zip contents are too large (over {limits.max_total} bytes)")
                        dst.write(chunk)
                staged.append((target, out))
            return [store.save_path(target, out) for target, out in staged]

"""zip and unzip inside the store, safe against zip-slip and decompression bombs."""

from __future__ import annotations

import io
import zipfile

import pytest
from zivo_files.archive import ArchiveLimits, make_zip, unzip_into
from zivo_files.store import Store


def zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_zip_folder_then_unzip_roundtrip(store: Store) -> None:
    store.save("/proj/a.txt", b"a")
    store.save("/proj/sub/b.txt", b"b")
    archive = make_zip(store, ["/proj"], "/out/proj.zip")
    assert archive.mime == "application/zip"
    created = unzip_into(store, archive.id, "/restored")
    assert sorted(m.path for m in created) == ["/restored/proj/a.txt", "/restored/proj/sub/b.txt"]


def test_unzip_slip(store: Store) -> None:
    meta = store.save("/evil.zip", zip_bytes({"../../escape.txt": b"x", "ok.txt": b"y"}))
    with pytest.raises(ValueError, match="unsafe"):
        unzip_into(store, meta.id, "/x")
    with pytest.raises(LookupError):
        store.get("/x/ok.txt")  # all-or-nothing


def test_unzip_bomb(store: Store) -> None:
    meta = store.save("/bomb.zip", zip_bytes({"zeros.bin": b"\x00" * 5_000_000}))
    with pytest.raises(ValueError, match=r"too large|ratio"):
        unzip_into(store, meta.id, "/x", limits=ArchiveLimits(max_total=1_000_000))


def test_unzip_too_many_entries(store: Store) -> None:
    meta = store.save("/many.zip", zip_bytes({f"{i}.txt": b"x" for i in range(20)}))
    with pytest.raises(ValueError, match="entries"):
        unzip_into(store, meta.id, "/x", limits=ArchiveLimits(max_entries=10))


def test_unzip_not_a_zip(store: Store) -> None:
    meta = store.save("/fake.zip", b"not a zip")
    with pytest.raises(ValueError, match="zip"):
        unzip_into(store, meta.id, "/x")

"""The file store: blobs on disk, metadata and share links in SQLite.

Files have a stable id (`f_` + 12 base32 characters) and a path like
`/notes/plan.md`. Saving to an existing path replaces the content but keeps
the id, so share links keep working. Blobs live at `blobs/<id[2:4]>/<id>`;
writes go to a temp file first and are renamed into place.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import mimetypes
import os
import posixpath
import secrets
import sqlite3
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import IO, Any, BinaryIO

from zivo_core.internal import FileMeta

MAX_FILE = 2 * 1024**3
MAX_PATH = 512
EXTRA_TYPES = {".md": "text/markdown", ".srt": "application/x-subrip", ".vtt": "text/vtt", ".webp": "image/webp", ".opus": "audio/ogg"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, size INTEGER NOT NULL, mime TEXT, sha256 TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '', created REAL NOT NULL, modified REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS shares (
    handle TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, file_id TEXT NOT NULL, created REAL NOT NULL,
    expires REAL, max_downloads INTEGER, downloads INTEGER NOT NULL DEFAULT 0, password_hash TEXT, revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS shares_file ON shares(file_id);
"""


def normalise(path: str) -> str:
    """`notes/x.md` → `/notes/x.md`; refuses traversal, empty segments, control characters and the root itself."""
    if not path or any(ord(c) < 32 for c in path) or "\\" in path:
        raise ValueError(f"invalid path {path!r}: use a path like /folder/name.ext")
    raw = path if path.startswith("/") else "/" + path
    if "//" in raw or any(part in ("..", ".") for part in raw.split("/")):
        raise ValueError(f"invalid path {path!r}: no '..', '.' or empty segments")
    clean = posixpath.normpath(raw)
    if clean == "/" or len(clean) > MAX_PATH:
        raise ValueError(f"invalid path {path!r}: needs a file name, at most {MAX_PATH} characters")
    return clean


def normalise_folder(folder: str) -> str:
    if folder in ("", "/"):
        return "/"
    return normalise(folder)


def guess_mime(name: str, head: bytes = b"") -> str:
    ext = posixpath.splitext(name)[1].lower()
    if ext in EXTRA_TYPES:
        return EXTRA_TYPES[ext]
    mime = mimetypes.guess_type(name)[0]
    if mime:
        return mime
    if head:
        try:
            head.decode("utf-8")
            return "text/plain"
        except UnicodeDecodeError:
            pass
    return "application/octet-stream"


def new_id() -> str:
    return "f_" + base64.b32encode(secrets.token_bytes(8)).decode().lower().rstrip("=")[:12]


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.blobs = root / "blobs"
        self.tmp = root / "tmp"
        for d in (self.blobs, self.tmp):
            d.mkdir(parents=True, exist_ok=True)
        self.db_path = root / "files.db"
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)

    # -- low level ---------------------------------------------------------------------

    @contextmanager
    def tx(self) -> Any:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def query(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, tuple(args)).fetchall()

    def blob_path(self, file_id: str) -> Path:
        return self.blobs / file_id[2:4] / file_id

    @staticmethod
    def _meta(row: sqlite3.Row) -> FileMeta:
        return FileMeta(
            id=row["id"],
            path=row["path"],
            name=posixpath.basename(row["path"]),
            size=row["size"],
            mime=row["mime"],
            sha256=row["sha256"],
            tags=[t for t in row["tags"].split(",") if t],
            created=row["created"],
            modified=row["modified"],
        )

    # -- writing -------------------------------------------------------------------------

    def _spool(self) -> tuple[IO[bytes], Path]:
        fd, name = tempfile.mkstemp(dir=self.tmp)
        return os.fdopen(fd, "wb"), Path(name)

    def save(
        self,
        path: str,
        data: bytes | BinaryIO | Iterable[bytes],
        *,
        mime: str | None = None,
        tags: Iterable[str] = (),
        overwrite: bool = True,
    ) -> FileMeta:
        """Store content at `path`. `data` is bytes, a binary file object, or an iterable of chunks."""
        clean = normalise(path)
        out, tmp = self._spool()
        digest, size, head = hashlib.sha256(), 0, b""
        try:
            with out:
                if isinstance(data, bytes | bytearray):
                    chunks: Iterable[bytes] = [bytes(data)]
                elif hasattr(data, "read"):
                    reader: BinaryIO = data  # type: ignore[assignment]
                    chunks = iter(lambda: reader.read(1 << 20), b"")
                else:
                    chunks = data  # type: ignore[assignment]
                for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise ValueError(f"file is larger than the {MAX_FILE // 1024**3} GB limit")
                    if len(head) < 2048:
                        head += chunk[: 2048 - len(head)]
                    digest.update(chunk)
                    out.write(chunk)
            return self._commit(clean, tmp, size, digest.hexdigest(), mime or guess_mime(clean, head), tags, overwrite)
        finally:
            tmp.unlink(missing_ok=True)

    async def save_stream(
        self,
        path: str,
        chunks: AsyncIterator[bytes],
        *,
        mime: str | None = None,
        tags: Iterable[str] = (),
        overwrite: bool = True,
        unique: bool = False,
    ) -> FileMeta:
        """Store a stream at path. unique=True never replaces: a taken path becomes name-2.ext, name-3.ext..."""
        clean = normalise(path)
        out, tmp = self._spool()
        digest, size, head = hashlib.sha256(), 0, b""
        try:
            with out:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise ValueError(f"file is larger than the {MAX_FILE // 1024**3} GB limit")
                    if len(head) < 2048:
                        head += chunk[: 2048 - len(head)]
                    digest.update(chunk)
                    out.write(chunk)
            return self._commit(clean, tmp, size, digest.hexdigest(), mime or guess_mime(clean, head), tags, overwrite, unique=unique)
        finally:
            tmp.unlink(missing_ok=True)

    def save_path(self, path: str, source: Path, **kw: Any) -> FileMeta:
        with source.open("rb") as fh:
            return self.save(path, fh, **kw)

    def _commit(
        self, path: str, tmp: Path, size: int, sha: str, mime: str, tags: Iterable[str], overwrite: bool, *, unique: bool = False
    ) -> FileMeta:
        now = time.time()
        tag_text = ",".join(sorted({t.strip().replace(",", " ") for t in tags if t.strip()}))
        with self.tx() as db:
            row = db.execute("SELECT id, created FROM files WHERE path = ?", (path,)).fetchone()
            if row and unique:
                path, row = self._free_path(db, path), None
            if row and not overwrite:
                raise FileExistsError(f"{path} already exists (pass overwrite=true to replace it)")
            if self._folder_exists_as_file(db, path):
                raise ValueError(f"cannot save {path}: a parent folder of it is a file")
            file_id = row["id"] if row else new_id()
            blob = self.blob_path(file_id)
            blob.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, blob)
            if row:
                db.execute(
                    "UPDATE files SET size=?, mime=?, sha256=?, tags=?, modified=? WHERE id=?", (size, mime, sha, tag_text, now, file_id)
                )
            else:
                db.execute(
                    "INSERT INTO files (id, path, size, mime, sha256, tags, created, modified) VALUES (?,?,?,?,?,?,?,?)",
                    (file_id, path, size, mime, sha, tag_text, now, now),
                )
        return self.get(file_id)

    @staticmethod
    def _free_path(db: sqlite3.Connection, path: str) -> str:
        stem, ext = posixpath.splitext(path)
        for n in range(2, 10_000):
            candidate = f"{stem}-{n}{ext}"
            if db.execute("SELECT 1 FROM files WHERE path = ?", (candidate,)).fetchone() is None:
                return candidate
        raise FileExistsError(f"no free name left for {path}")

    @staticmethod
    def _folder_exists_as_file(db: sqlite3.Connection, path: str) -> bool:
        parents = []
        parent = posixpath.dirname(path)
        while parent != "/":
            parents.append(parent)
            parent = posixpath.dirname(parent)
        if not parents:
            return False
        marks = ",".join("?" * len(parents))
        return db.execute(f"SELECT 1 FROM files WHERE path IN ({marks})", parents).fetchone() is not None

    # -- reading ---------------------------------------------------------------------------

    def get(self, ref: str) -> FileMeta:
        """A file by id (`f_...`) or path (`/...`)."""
        ref = ref.strip()
        if ref.startswith("f_"):
            rows = self.query("SELECT * FROM files WHERE id = ?", (ref,))
        else:
            try:
                rows = self.query("SELECT * FROM files WHERE path = ?", (normalise(ref),))
            except ValueError:
                rows = []
        if not rows:
            raise LookupError(f"no file {ref!r} (file_list or file_search shows what exists)")
        return self._meta(rows[0])

    def open(self, ref: str) -> BinaryIO:
        return self.blob_path(self.get(ref).id).open("rb")

    def list(self, folder: str = "/", recursive: bool = False) -> tuple[list[str], list[FileMeta]]:
        base = normalise_folder(folder)
        prefix = "/" if base == "/" else base + "/"
        rows = self.query("SELECT * FROM files WHERE substr(path, 1, ?) = ? ORDER BY path", (len(prefix), prefix))
        files, folders = [], set()
        for row in rows:
            rest = row["path"][len(prefix) :]
            if recursive or "/" not in rest:
                files.append(self._meta(row))
            if "/" in rest:
                folders.add(prefix + rest.split("/", 1)[0])
        return sorted(folders) if not recursive else [], files

    def search(self, query: str, type: str | None = None, limit: int = 50) -> list[FileMeta]:  # noqa: A002
        needle = f"%{query.strip().lower()}%"
        sql = "SELECT * FROM files WHERE (lower(path) LIKE ? OR lower(tags) LIKE ?)"
        args: list[Any] = [needle, needle]
        if type:
            sql += " AND lower(coalesce(mime, '')) LIKE ?"
            args.append(f"%{type.lower()}%")
        sql += " ORDER BY modified DESC LIMIT ?"
        args.append(limit)
        return [self._meta(r) for r in self.query(sql, args)]

    # -- changing -----------------------------------------------------------------------------

    def move(self, ref: str, new_path: str, overwrite: bool = False) -> FileMeta:
        meta = self.get(ref)
        target = normalise(new_path)
        with self.tx() as db:
            existing = db.execute("SELECT id FROM files WHERE path = ?", (target,)).fetchone()
            if existing and existing["id"] != meta.id:
                if not overwrite:
                    raise FileExistsError(f"{target} already exists")
                db.execute("DELETE FROM files WHERE id = ?", (existing["id"],))
                self.blob_path(existing["id"]).unlink(missing_ok=True)
            db.execute("UPDATE files SET path = ?, modified = ? WHERE id = ?", (target, time.time(), meta.id))
        return self.get(meta.id)

    def delete(self, ref: str) -> FileMeta:
        meta = self.get(ref)
        with self.tx() as db:
            db.execute("DELETE FROM files WHERE id = ?", (meta.id,))
            db.execute("UPDATE shares SET revoked = 1 WHERE file_id = ?", (meta.id,))
        self.blob_path(meta.id).unlink(missing_ok=True)
        return meta

    def usage(self) -> dict[str, Any]:
        rows = self.query("SELECT * FROM files")
        folders: dict[str, int] = {}
        for row in rows:
            top = "/" + row["path"].lstrip("/").split("/", 1)[0] if row["path"].count("/") > 1 else "/"
            folders[top] = folders.get(top, 0) + row["size"]
        largest = sorted(rows, key=lambda r: r["size"], reverse=True)[:10]
        return {
            "files": len(rows),
            "bytes": sum(r["size"] for r in rows),
            "folders": dict(sorted(folders.items(), key=lambda kv: -kv[1])),
            "largest": [self._meta(r) for r in largest],
        }


# -- share links ----------------------------------------------------------------------------


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${key.hex()}"


def _check_password(password: str, stored: str) -> bool:
    _, salt, key = stored.split("$")
    return hmac.compare_digest(_hash_password(password, bytes.fromhex(salt)).split("$")[2], key)


@dataclass(frozen=True)
class Share:
    handle: str
    file_id: str
    created: float
    expires: float | None
    max_downloads: int | None
    downloads: int
    has_password: bool
    url: str = ""  # only known when the link is created


class Shares:
    """Capability links: the token is shown once and stored only as a hash."""

    def __init__(self, store: Store, public_url: str) -> None:
        self.store = store
        self.public_url = public_url.rstrip("/")

    def create(
        self,
        file_id: str,
        *,
        expires_in: timedelta | None = timedelta(days=7),
        max_downloads: int | None = None,
        password: str | None = None,
    ) -> Share:
        meta = self.store.get(file_id)
        token = secrets.token_urlsafe(16)
        handle = "sh_" + secrets.token_hex(4)
        now = time.time()
        expires = now + expires_in.total_seconds() if expires_in else None
        with self.store.tx() as db:
            db.execute(
                "INSERT INTO shares (handle, token_hash, file_id, created, expires, max_downloads, password_hash) VALUES (?,?,?,?,?,?,?)",
                (handle, _hash_token(token), meta.id, now, expires, max_downloads, _hash_password(password) if password else None),
            )
        return Share(handle, meta.id, now, expires, max_downloads, 0, bool(password), f"{self.public_url}/s/{token}")

    def _live_row(self, token: str) -> sqlite3.Row | None:
        rows = self.store.query("SELECT * FROM shares WHERE token_hash = ?", (_hash_token(token),))
        if not rows:
            return None
        row = rows[0]
        if row["revoked"] or (row["expires"] is not None and row["expires"] < time.time()):
            return None
        if row["max_downloads"] is not None and row["downloads"] >= row["max_downloads"]:
            return None
        return row

    def resolve(self, token: str) -> tuple[Share, FileMeta] | None:
        row = self._live_row(token)
        if row is None:
            return None
        try:
            meta = self.store.get(row["file_id"])
        except LookupError:
            return None
        return self._share(row), meta

    def check_password(self, token: str, password: str) -> bool:
        row = self._live_row(token)
        return bool(row and row["password_hash"] and _check_password(password, row["password_hash"]))

    def record_download(self, token: str) -> None:
        with self.store.tx() as db:
            db.execute("UPDATE shares SET downloads = downloads + 1 WHERE token_hash = ?", (_hash_token(token),))

    def revoke(self, *, handle: str | None = None, file_id: str | None = None) -> int:
        if not handle and not file_id:
            raise ValueError("give a share handle (sh_...) or a file")
        with self.store.tx() as db:
            if handle:
                cur = db.execute("UPDATE shares SET revoked = 1 WHERE handle = ? AND revoked = 0", (handle,))
            else:
                cur = db.execute("UPDATE shares SET revoked = 1 WHERE file_id = ? AND revoked = 0", (file_id,))
            return cur.rowcount

    def list(self) -> list[Share]:
        rows = self.store.query("SELECT * FROM shares WHERE revoked = 0 ORDER BY created DESC")
        now = time.time()
        live = [
            r
            for r in rows
            if (r["expires"] is None or r["expires"] > now) and (r["max_downloads"] is None or r["downloads"] < r["max_downloads"])
        ]
        return [self._share(r) for r in live]

    @staticmethod
    def _share(row: sqlite3.Row) -> Share:
        return Share(
            row["handle"],
            row["file_id"],
            row["created"],
            row["expires"],
            row["max_downloads"],
            row["downloads"],
            bool(row["password_hash"]),
        )

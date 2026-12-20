"""The Zivo Files tools Claude calls.

Every file can be named by path (`/notes/plan.md`) or id (`f_...`); ids stay the
same when a file is overwritten or moved, so they are the safer handle to keep.
"""

from __future__ import annotations

import binascii
import io
import json
import re
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from zivo_core.internal import FileMeta
from zivo_core.tooling import LOCAL, LOCAL_RISKY, READ_ONLY, friendly_errors, human_size

from .archive import make_zip, unzip_into
from .netguard import fetch
from .store import MAX_FILE, Shares, Store

MAX_INLINE_BASE64 = 25 * 1024 * 1024
MAX_TEXT = 100_000
IMAGE_FORMATS = {"image/png": "png", "image/jpeg": "jpeg", "image/gif": "gif", "image/webp": "webp"}
MAX_IMAGE = 5 * 1024 * 1024
MAX_READ = 20 * 1024 * 1024  # larger files are summarised, not read into the reply

Ref = Annotated[str | None, Field(description="The file's path, e.g. '/notes/plan.md'.")]
FileId = Annotated[str | None, Field(description="The file's id, e.g. 'f_ab12cd34ef56' (use either path or id).")]


def pick(path: str | None, id: str | None) -> str:  # noqa: A002
    if bool(path) == bool(id):
        raise ToolError("Give exactly one of path or id.")
    return path or id or ""


def describe(meta: FileMeta) -> str:
    tags = f" tags={','.join(meta.tags)}" if meta.tags else ""
    when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(meta.modified))
    return f"{meta.path}  {meta.id}  {human_size(meta.size)}  {meta.mime}  {when}Z{tags}"


def parse_duration(text: str) -> timedelta | None:
    text = text.strip().lower()
    if text in ("never", "none", "0"):
        return None
    match = re.fullmatch(r"(\d+)\s*(m|min|h|d|w)", text)
    if not match:
        raise ToolError(f"expires_in {text!r} not understood: use e.g. '30m', '6h', '7d', '4w' or 'never'.")
    n, unit = int(match[1]), match[2]
    return {
        "m": timedelta(minutes=n),
        "min": timedelta(minutes=n),
        "h": timedelta(hours=n),
        "d": timedelta(days=n),
        "w": timedelta(weeks=n),
    }[unit]


def register(server: MCPServer[Any], store: Store, shares: Shares) -> None:
    @server.tool(annotations=LOCAL, title="Save a file")
    @friendly_errors
    async def file_save(
        path: Annotated[str, Field(description="Where to save it, e.g. '/reports/q3.md'. Folders are created as needed.")],
        text: Annotated[str | None, Field(description="The content as text (markdown, csv, json, code...).")] = None,
        base64: Annotated[
            str | None, Field(description="The content base64-encoded (images, pdf...). Up to 25 MB; use url for bigger.")
        ] = None,
        url: Annotated[
            str | None, Field(description="An http(s) URL the server downloads (up to 2 GB). Private addresses are refused.")
        ] = None,
        tags: Annotated[list[str] | None, Field(description="Labels to find it by later, e.g. ['invoice', '2026'].")] = None,
        overwrite: Annotated[bool, Field(description="Replace a file already at this path (keeps its id and share links).")] = True,
    ) -> str:
        """Store a file in Zivo Files so it lasts beyond this chat and can be shared with a public link (see `share`).

        Give exactly one of text, base64 or url. Saving to an existing path replaces it.
        """
        if sum(v is not None for v in (text, base64, url)) != 1:
            raise ToolError("Give exactly one of text, base64 or url.")
        if url is not None:
            with tempfile.TemporaryDirectory(dir=store.tmp) as tmp:
                dest = Path(tmp) / "download"
                served_mime, _ = await fetch(url, dest, max_bytes=MAX_FILE)
                # A name with an extension decides the type; otherwise trust what the server said (unless it was generic).
                has_extension = "." in path.rsplit("/", 1)[-1]
                generic = served_mime in ("application/octet-stream", "binary/octet-stream")
                mime = None if has_extension or generic else served_mime
                meta = store.save_path(path, dest, mime=mime, tags=tags or [], overwrite=overwrite)
        elif text is not None:
            meta = store.save(path, text.encode(), tags=tags or [], overwrite=overwrite)
        else:
            if len(base64 or "") > MAX_INLINE_BASE64 * 4 // 3 + 4:
                raise ToolError("base64 content is over 25 MB; put the file somewhere reachable and pass url instead.")
            try:
                data = binascii.a2b_base64((base64 or "").encode())
            except binascii.Error as exc:
                raise ToolError(f"base64 is not valid: {exc}") from exc
            meta = store.save(path, data, tags=tags or [], overwrite=overwrite)
        return f"Saved {describe(meta)}"

    @server.tool(annotations=READ_ONLY, title="List files")
    @friendly_errors
    async def file_list(
        folder: Annotated[str, Field(description="Folder to list, e.g. '/reports'. '/' is the top.")] = "/",
        recursive: Annotated[bool, Field(description="Include everything below the folder, not just its direct contents.")] = False,
        format: Annotated[Literal["text", "json"], Field(description="'json' for machine-readable output.")] = "text",  # noqa: A002
    ) -> str:
        """List what is stored in a folder of Zivo Files: subfolders first, then files with id, size, type and date."""
        folders, files = store.list(folder, recursive)
        if format == "json":
            return json.dumps({"folders": folders, "files": [f.model_dump() for f in files]})
        if not folders and not files:
            return f"{folder} is empty."
        lines = [f"{f}/" for f in folders] + [describe(f) for f in files]
        return "\n".join(lines)

    @server.tool(annotations=READ_ONLY, title="Find files")
    @friendly_errors
    async def file_search(
        query: Annotated[str, Field(description="Text to look for in file paths and tags.")],
        type: Annotated[str | None, Field(description="Only this kind, e.g. 'image', 'audio', 'pdf', 'text'.")] = None,  # noqa: A002
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> str:
        """Find files by name, folder or tag (newest first)."""
        found = store.search(query, type, limit)
        return "\n".join(describe(f) for f in found) if found else f"No files match {query!r}."

    @server.tool(annotations=READ_ONLY, structured_output=False, title="Read a file")
    @friendly_errors
    async def file_read(
        path: Ref = None,
        id: FileId = None,  # noqa: A002
        offset: Annotated[int, Field(ge=0, description="Character to start from, for long text files.")] = 0,
    ) -> Any:
        """Open a stored file: text comes back as text (paged), images as images, PDFs as their text, anything else as a summary."""
        meta = store.get(pick(path, id))
        mime = meta.mime or ""
        if meta.size > MAX_READ:
            return f"{describe(meta)}\nThis file is too large to read here. Hand it on with `share`, or process it with a Zivo Browser job tool."
        if mime in IMAGE_FORMATS and meta.size <= MAX_IMAGE:
            with store.open(meta.id) as fh:
                return [describe(meta), Image(data=fh.read(), format=IMAGE_FORMATS[mime])]
        if mime == "application/pdf":
            from pypdf import PdfReader

            with store.open(meta.id) as fh:
                reader = PdfReader(io.BytesIO(fh.read()))
                body = "\n\n".join(f"--- page {i + 1} ---\n{page.extract_text() or ''}" for i, page in enumerate(reader.pages))
        else:
            with store.open(meta.id) as fh:
                raw = fh.read()
            try:
                body = raw.decode("utf-8")
            except UnicodeDecodeError:
                return f"{describe(meta)}\nBinary file; not shown. Share it with `share`, or process it with a Zivo Browser job tool."
        chunk = body[offset : offset + MAX_TEXT]
        rest = len(body) - offset - len(chunk)
        tail = f"\n... {rest} more characters; call again with offset={offset + len(chunk)}" if rest > 0 else ""
        return f"{describe(meta)}\n{chunk}{tail}"

    @server.tool(annotations=LOCAL, title="Move or rename a file")
    @friendly_errors
    async def file_move(
        new_path: Annotated[str, Field(description="The new path, e.g. '/archive/old-plan.md'.")],
        path: Ref = None,
        id: FileId = None,  # noqa: A002
        overwrite: Annotated[bool, Field(description="Replace a file already at new_path.")] = False,
    ) -> str:
        """Rename or move a file. Its id and share links stay the same."""
        return f"Moved to {describe(store.move(pick(path, id), new_path, overwrite))}"

    @server.tool(annotations=LOCAL_RISKY, title="Delete a file")
    @friendly_errors
    async def file_delete(path: Ref = None, id: FileId = None) -> str:  # noqa: A002
        """Delete a file permanently. Its share links stop working immediately."""
        meta = store.delete(pick(path, id))
        return f"Deleted {meta.path} ({meta.id}); its share links are revoked."

    @server.tool(annotations=LOCAL, title="Make a public link")
    @friendly_errors
    async def share(
        path: Ref = None,
        id: FileId = None,  # noqa: A002
        expires_in: Annotated[str, Field(description="How long the link works: '30m', '6h', '7d', '4w' or 'never'.")] = "7d",
        max_downloads: Annotated[int | None, Field(ge=1, description="Stop working after this many downloads.")] = None,
        password: Annotated[str | None, Field(description="Ask for this password before downloading.")] = None,
    ) -> str:
        """Create a public link to a file that anyone can open without signing in. Revoke it any time with `unshare`.

        Media, PDFs and plain text open in the browser; other files (HTML, archives...) download.
        """
        meta = store.get(pick(path, id))
        link = shares.create(meta.id, expires_in=parse_duration(expires_in), max_downloads=max_downloads, password=password)
        limits = []
        limits.append(f"expires {time.strftime('%Y-%m-%d %H:%M', time.gmtime(link.expires))}Z" if link.expires else "never expires")
        if max_downloads:
            limits.append(f"{max_downloads} downloads")
        if password:
            limits.append("password protected")
        return f"{link.url}\n{meta.path} - {', '.join(limits)} (handle {link.handle})"

    @server.tool(annotations=LOCAL, title="Revoke public links")
    @friendly_errors
    async def unshare(
        handle: Annotated[str | None, Field(description="One link's handle, 'sh_...', from share or list_shares.")] = None,
        path: Annotated[str | None, Field(description="Revoke every link to this file instead.")] = None,
        id: FileId = None,  # noqa: A002
    ) -> str:
        """Stop a public link (or every link to a file) from working, immediately."""
        count = shares.revoke(handle=handle) if handle else shares.revoke(file_id=store.get(pick(path, id)).id)
        return f"Revoked {count} link{'s' if count != 1 else ''}."

    @server.tool(annotations=READ_ONLY, title="List public links")
    @friendly_errors
    async def list_shares() -> str:
        """Every public link that currently works: which file, when it expires, downloads used."""
        live = shares.list()
        if not live:
            return "No public links are live."
        lines = []
        for s in live:
            try:
                name = store.get(s.file_id).path
            except LookupError:
                name = f"{s.file_id} (deleted)"
            expiry = time.strftime("%Y-%m-%d %H:%M", time.gmtime(s.expires)) + "Z" if s.expires else "never"
            used = f"{s.downloads}/{s.max_downloads}" if s.max_downloads else str(s.downloads)
            lines.append(f"{s.handle}  {name}  expires {expiry}  downloads {used}{'  password' if s.has_password else ''}")
        return "\n".join(lines)

    @server.tool(annotations=LOCAL, title="Zip files")
    @friendly_errors
    async def zip(  # noqa: A001
        paths: Annotated[list[str], Field(description="Files or folders to include (paths or ids).")],
        dest: Annotated[str, Field(description="Where to save the zip, e.g. '/exports/bundle.zip'.")],
    ) -> str:
        """Bundle files and folders into one zip in Zivo Files (handy before sharing several files as one link)."""
        return f"Saved {describe(make_zip(store, paths, dest))}"

    @server.tool(annotations=LOCAL, title="Unzip a file")
    @friendly_errors
    async def unzip(
        folder: Annotated[str, Field(description="Folder to extract into, e.g. '/imports/site'.")],
        path: Ref = None,
        id: FileId = None,  # noqa: A002
    ) -> str:
        """Extract a zip stored in Zivo Files into a folder. Unsafe archives (paths escaping the folder, zip bombs) are refused whole."""
        created = unzip_into(store, pick(path, id), folder)
        shown = "\n".join(describe(m) for m in created[:50])
        more = f"\n... and {len(created) - 50} more" if len(created) > 50 else ""
        return f"Extracted {len(created)} files into {folder}\n{shown}{more}"

    @server.tool(annotations=READ_ONLY, title="Storage used")
    @friendly_errors
    async def usage() -> str:
        """How much space Zivo Files uses: totals, per top folder, and the largest files."""
        u = store.usage()
        lines = [f"{u['files']} files, {human_size(u['bytes'])}"]
        lines += [f"  {folder}: {human_size(size)}" for folder, size in u["folders"].items()]
        if u["largest"]:
            lines.append("Largest:")
            lines += [f"  {describe(m)}" for m in u["largest"]]
        return "\n".join(lines)

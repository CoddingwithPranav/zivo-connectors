"""Files in and out of the browser: upload into a page's file input, read what a page downloaded.

Claude on the web cannot hand the server a file from its own disk, so an upload
comes from a URL (fetched by the server) or from content passed in the call
(text, or base64 for binary). Downloads land in `<home>/downloads/` and come
back as text, an image, or a summary for anything else.
"""

from __future__ import annotations

import base64
import binascii
import mimetypes
import re
from pathlib import Path
from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .session import Session
from .tools import ACTS_RISKY, READ_ONLY, Tab, Target, friendly, locate, settle

MAX_UPLOAD = 25 * 1024 * 1024
FILES_MISSING = (
    "Zivo Files is not connected to this browser: set ZIVO_BROWSER_FILES_URL and ZIVO_INTERNAL_TOKEN "
    "(the docker compose deployment does this)."
)
MAX_TEXT = 100_000
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpeg", "image/gif": "gif", "image/webp": "webp"}


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\- ]", "_", Path(name).name).strip(" .")
    return name[:120] or "file"


def register(server: MCPServer[Any], session: Session) -> None:
    uploads = session.home / "uploads"

    @server.tool(annotations=ACTS_RISKY, title="Upload a file")
    @friendly
    async def upload(
        target: Target,
        filename: Annotated[str | None, Field(description="Name the site will see, e.g. 'resume.pdf'. Defaults to the stored name for file_id.")] = None,
        file_id: Annotated[str | None, Field(description="A file in Zivo Files ('f_...'), e.g. one saved earlier or made by a job.")] = None,
        url: Annotated[str | None, Field(description="Fetch the file from this http(s) URL.")] = None,
        text: Annotated[str | None, Field(description="The file's content, as text (csv, txt, json, md...).")] = None,
        base64_content: Annotated[str | None, Field(description="The file's content, base64-encoded (pdf, images...).")] = None,
        tab: Tab = None,
    ) -> str:
        """Put a file into a page's file input (an <input type=file>, or the button that opens one).

        The file comes from Zivo Files (file_id), a URL, or content passed in the call.
        """
        if sum(v is not None for v in (file_id, url, text, base64_content)) != 1:
            raise ToolError("Give exactly one of file_id, url, text or base64_content.")
        if file_id is not None:
            if session.files is None:
                raise ToolError(FILES_MISSING)
            meta = await session.files.meta(file_id)
            filename = filename or meta.name
            data = await session.files.get(file_id)
        elif url is not None:
            if not url.startswith(("http://", "https://")):
                raise ToolError("url must be http(s)")
            async with httpx.AsyncClient(follow_redirects=True, timeout=60) as http:
                response = await http.get(url)
                response.raise_for_status()
                data = response.content
        elif text is not None:
            data = text.encode()
        else:
            try:
                data = base64.b64decode(base64_content or "", validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ToolError(f"base64_content is not valid base64: {exc}") from exc
        if not filename:
            raise ToolError("Give filename: the name the site will see, e.g. 'resume.pdf'.")
        if len(data) > MAX_UPLOAD:
            raise ToolError(f"File is {len(data)} bytes; the limit is {MAX_UPLOAD}.")
        uploads.mkdir(parents=True, exist_ok=True)
        path = uploads / safe_name(filename)
        path.write_bytes(data)

        name, page = await session.page(tab)
        async with session.lock(name):
            el = locate(page, target)
            is_input = await el.evaluate("(el) => el.tagName === 'INPUT' && el.type === 'file'")
            if is_input:
                await el.set_input_files(str(path), timeout=10_000)
            else:  # a styled button that opens the chooser
                async with page.expect_file_chooser(timeout=10_000) as chooser_info:
                    await el.click(timeout=10_000)
                chooser = await chooser_info.value
                await chooser.set_files(str(path))
            await settle(page, 1500)
        return f"Uploaded {path.name} ({len(data)} bytes) into {target} on {name}."

    @server.tool(annotations=READ_ONLY, structured_output=False, title="Read downloaded files")
    @friendly
    async def downloads(
        index: Annotated[int | None, Field(description="Which download to open (from the list); omit to list them.")] = None,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> Any:
        """List files pages downloaded, or open one: text comes back as text, images as images."""
        records = session.downloads
        if index is None:
            if not records:
                return "Nothing downloaded yet. Click a download link; it lands here."
            return "\n".join(
                f"{i}. [{r.status}] {r.filename} from {r.tab} ({r.url[:120]})" + (f" - Zivo Files {r.file_id}" if r.file_id else "")
                for i, r in enumerate(records)
            )
        if not 0 <= index < len(records):
            raise ToolError(f"No download {index}; there are {len(records)}.")
        record = records[index]
        if record.status != "complete" or not record.path:
            return f"{record.filename}: {record.status}"
        path = Path(record.path)
        data = path.read_bytes()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if mime in IMAGE_TYPES:
            return [f"{path.name} ({len(data)} bytes)", Image(data=data, format=IMAGE_TYPES[mime])]
        try:
            body = data.decode("utf-8")
        except UnicodeDecodeError:
            return f"{path.name}: {mime}, {len(data)} bytes, saved on the server at {path}. Not text, so not shown."
        chunk = body[offset : offset + MAX_TEXT]
        rest = len(body) - offset - len(chunk)
        tail = f"\n... {rest} more characters; call again with offset={offset + len(chunk)}" if rest > 0 else ""
        return f"{path.name} ({mime}, {len(data)} bytes)\n{chunk}{tail}"

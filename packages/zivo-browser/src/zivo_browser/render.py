"""Pages and HTML into files: `save_page` keeps what a tab shows, `render` turns HTML into an image or PDF.

Both store their output in Zivo Files and return the file id, so Claude can
share it (Zivo Files `share`) or use it in another step.
"""

from __future__ import annotations

import base64
import re
import time
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from zivo_core.internal import FileMeta
from zivo_core.tooling import human_size

from .engine import Page
from .session import Session
from .tools import ACTS, Tab, friendly, settle
from .transfer import FILES_MISSING

MIME = {"pdf": "application/pdf", "png": "image/png", "html": "text/html"}


def slug(text: str, fallback: str = "page") -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]
    return cleaned or fallback


async def pdf_of(page: Page) -> bytes:
    """Print the page to PDF with WebDriver BiDi (backgrounds on, A4)."""
    result = await page._conn.send(
        "browsingContext.print", {"context": page._id, "background": True, "page": {"width": 21.0, "height": 29.7}}
    )
    return base64.b64decode(result["data"])


async def capture(page: Page, fmt: str) -> bytes:
    if fmt == "pdf":
        return await pdf_of(page)
    if fmt == "png":
        return await page.screenshot(full_page=True, type="png")
    return (await page.content()).encode()


def register(server: MCPServer[Any], session: Session) -> None:
    def files_or_fail() -> Any:
        if session.files is None:
            raise ToolError(FILES_MISSING)
        return session.files

    def saved(meta: FileMeta, what: str) -> str:
        return f"Saved {what} to Zivo Files: {meta.path} ({meta.id}, {human_size(meta.size)}). Share it with Zivo Files `share`."

    @server.tool(annotations=ACTS, title="Save the page as a file")
    @friendly
    async def save_page(
        format: Annotated[Literal["pdf", "png", "html"], Field(description="pdf (printable), png (full-page image) or html (the page source).")],  # noqa: A002
        name: Annotated[str | None, Field(description="File name without extension; defaults to the page title.")] = None,
        folder: Annotated[str, Field(description="Folder in Zivo Files.")] = "/pages",
        tab: Tab = None,
    ) -> str:
        """Keep what a tab shows as a file in Zivo Files: a PDF, a full-page PNG, or the HTML."""
        files = files_or_fail()
        tab_name, page = await session.page(tab)
        async with session.lock(tab_name):
            title = ""
            try:
                title = await page.title()
            except Exception:
                title = ""
            data = await capture(page, format)
        stem = slug(name or title or time.strftime("page-%Y%m%d-%H%M%S"))
        meta = await files.put(f"{folder.rstrip('/')}/{stem}.{format}", data, mime=MIME[format], tags=["page"])
        return saved(meta, f"{page.url} as {format.upper()}")

    @server.tool(annotations=ACTS, title="Render HTML to an image or PDF")
    @friendly
    async def render(
        format: Annotated[Literal["png", "pdf"], Field(description="png (image of the whole page) or pdf.")],  # noqa: A002
        html: Annotated[str | None, Field(description="A complete HTML document or fragment, with inline CSS.")] = None,
        file_id: Annotated[str | None, Field(description="An HTML file in Zivo Files instead of html.")] = None,
        width: Annotated[int, Field(ge=200, le=4000, description="Viewport width in CSS pixels (png).")] = 1200,
        height: Annotated[int, Field(ge=200, le=4000, description="Viewport height in CSS pixels (png; the image grows to fit the page).")] = 800,
        name: Annotated[str | None, Field(description="File name without extension.")] = None,
    ) -> str:
        """Turn HTML you write (a card, chart, slide, invoice, poster) into a PNG or PDF, rendered by the real browser.

        Runs in a private tab that is closed afterwards; the person's tabs are untouched.
        """
        if bool(html) == bool(file_id):
            raise ToolError("Give exactly one of html or file_id.")
        files = files_or_fail()
        source = html if html is not None else (await files.get(file_id or "")).decode("utf-8", "replace")
        previous = session.current
        tab_name, page = await session.page(new=True)
        try:
            await page.set_viewport_size({"width": width, "height": height})
            await page.set_content(source, timeout=30_000)
            await settle(page, 1500)
            data = await capture(page, format)
        finally:
            await page.close()
            session.current = previous
        stem = slug(name or "render-" + time.strftime("%Y%m%d-%H%M%S"), "render")
        meta = await files.put(f"/renders/{stem}.{format}", data, mime=MIME[format], tags=["render"])
        return saved(meta, f"the render ({tab_name} closed)")

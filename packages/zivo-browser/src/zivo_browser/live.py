"""The live view: the real browser, inside the Claude chat, for the person to take over.

An MCP App (`io.modelcontextprotocol/ui`). Claude calls `live_view` when a
site needs a human - a sign-in, a captcha, a 2FA prompt, a choice only the
person can make - and the host renders `ui://zivo-browser/live.html` in the chat. The
view streams screenshots and sends clicks, typing, keys and scrolls back
through app-only tools (hidden from the model). "Done" posts a message into
the conversation so Claude carries on. Nobody has to leave Claude.

Clients without Apps support still get a useful result: the tool returns the
page's address and a screenshot.
"""

from __future__ import annotations

import contextlib
import json
import logging
from importlib import resources
from typing import Annotated, Any, Literal

from mcp.server.apps import Apps, ResourceCsp
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .engine import BrowserError, Page
from .engine.bidi import BidiError
from .live_page import screen_link
from .session import Session
from .tools import friendly, settle
from .vnc_bridge import Tickets

log = logging.getLogger(__name__)
RESOURCE = "ui://zivo-browser/live.html"
FRAME_QUALITY = 60
APP_ONLY: list[Literal["app"]] = ["app"]
INTERNAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)


async def frame(name: str, page: Page) -> list[Any]:
    """One frame of the live view: the facts as JSON text, then the picture."""
    with contextlib.suppress(BrowserError, BidiError):
        await page.refresh_url()
    info: dict[str, Any] = {"tab": name, "url": page.url, "title": "", "width": 1280, "height": 900}
    with contextlib.suppress(BrowserError, BidiError, TypeError):
        size = await page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight, t: document.title})")
        info.update(width=size["w"], height=size["h"], title=size["t"])
    data = await page.screenshot(type="jpeg", quality=FRAME_QUALITY)
    return [json.dumps(info), Image(data=data, format="jpeg")]


def page_html(realtime: bool) -> str:
    """The view's HTML; with the real-time channel on, the bundled noVNC client is inlined (MPL-2.0, see vendor/)."""
    html = resources.files(__package__).joinpath("live.html").read_text(encoding="utf-8")
    if realtime:
        bundle = resources.files(__package__).joinpath("vendor/novnc.js").read_text(encoding="utf-8")
        html = html.replace("<!--NOVNC-->", f'<script type="module">{bundle}</script>')
    return html


def build(session: Session, *, public_url: str | None = None, tickets: Tickets | None = None, links: Tickets | None = None) -> Apps:
    """The live view app. `tickets` turns on the real-time channel (the display must be running); `links` the full-screen page."""
    realtime = tickets is not None and bool(public_url)
    ws_origin = "wss://" + (public_url or "").split("://", 1)[-1].rstrip("/")
    apps = Apps()
    apps.add_html_resource(
        RESOURCE,
        page_html(realtime),
        name="Zivo Browser live view",
        description="The browser Claude is using, live: click and type in it to sign in or solve a captcha.",
        prefers_border=True,
        csp=ResourceCsp(connect_domains=[ws_origin]) if realtime else None,
    )

    def vnc_info() -> dict[str, str] | None:
        if not realtime or tickets is None:
            return None
        return {"url": f"{ws_origin}/live/vnc", "ticket": tickets.mint()}

    def open_url() -> str | None:
        return screen_link(public_url, links) if realtime and links is not None and public_url else None

    @apps.tool(resource_uri=RESOURCE, annotations=INTERNAL, structured_output=False, title="Show the browser live")
    @friendly
    async def live_view(
        reason: Annotated[str, Field(description="What the person should do, e.g. 'Sign in to LinkedIn, then press Done'.")],
        tab: Annotated[str | None, Field(description="Tab to show; omit for the current tab.")] = None,
        url: Annotated[str | None, Field(description="Open this page first, e.g. a site's sign-in page.")] = None,
    ) -> list[Any]:
        """Show the browser live inside the chat, where the person can click and type: sign-ins, captchas, 2FA, consent.

        The person presses Done in the view when finished, which posts a message into the conversation. In clients
        without interactive views (and in unattended runs) it returns the address and a screenshot only.
        """
        name, page = await session.page(tab)
        if url:
            await page.goto(url if "://" in url else f"https://{url}", timeout=45_000)
            await settle(page, 1500)
        info, image = await frame(name, page)
        summary = f"Live view of {name} is open. Asked the person: {reason}"
        if (vnc := vnc_info()) is not None:
            link = open_url()
            info = json.dumps({**json.loads(info), "vnc": vnc, "open_url": link})
            if link:
                summary += f" Full-screen live page (works on phones; link valid 10 minutes, single use): {link}"
        return [summary, info, image]

    @apps.tool(resource_uri=RESOURCE, visibility=APP_ONLY, annotations=INTERNAL, structured_output=False, title="Live view ticket")
    @friendly
    async def live_ticket() -> str:
        """A fresh single-use ticket for the real-time channel (called by the view itself when it reconnects)."""
        vnc = vnc_info()
        if vnc is None:
            raise ToolError("The real-time view is off on this server.")
        return json.dumps(vnc)

    @apps.tool(resource_uri=RESOURCE, visibility=APP_ONLY, annotations=INTERNAL, structured_output=False, title="Full-screen link")
    @friendly
    async def live_link() -> str:
        """A fresh single-use link to the full-screen live page (called by the view's Full screen button)."""
        url = open_url()
        if url is None:
            raise ToolError("The full-screen live page is off on this server.")
        return json.dumps({"url": url})

    @apps.tool(resource_uri=RESOURCE, visibility=APP_ONLY, annotations=INTERNAL, structured_output=False, title="Live view report")
    @friendly
    async def live_report(
        event: Annotated[str, Field(max_length=40)],
        detail: Annotated[str, Field(max_length=300)] = "",
    ) -> str:
        """What happened inside the in-chat view (real time connected, blocked, fell back), for the server's log."""
        log.info("live view (in chat): %s %s", event, detail)
        return "noted"

    @apps.tool(resource_uri=RESOURCE, visibility=APP_ONLY, annotations=INTERNAL, structured_output=False, title="Live view frame")
    @friendly
    async def live_frame(tab: str | None = None) -> list[Any]:
        """The live view's next frame (called by the view itself)."""
        name, page = await session.page(tab)
        return await frame(name, page)

    @apps.tool(resource_uri=RESOURCE, visibility=APP_ONLY, annotations=INTERNAL, structured_output=False, title="Live view input")
    @friendly
    async def live_input(
        kind: Literal["click", "dblclick", "type", "key", "scroll", "navigate", "back"],
        x: float = 0,
        y: float = 0,
        text: str = "",
        delta: float = 0,
        tab: str | None = None,
    ) -> list[Any]:
        """One input from the person in the live view: a click at page coordinates, typing, a key, a scroll."""
        name, page = await session.page(tab)
        async with session.lock(name):
            if kind in ("click", "dblclick"):
                await session.run_action(name, page.mouse.click(x, y, click_count=2 if kind == "dblclick" else 1))
                await settle(page, 1500)
            elif kind == "type":
                await page.keyboard.type(text)
            elif kind == "key":
                await session.run_action(name, page.keyboard.press(text))
                await settle(page, 800)
            elif kind == "scroll":
                await page.mouse.move(x, y)
                await page.mouse.wheel(0, delta)
                await page.wait_for_timeout(250)
            elif kind == "navigate":
                url = text if "://" in text else f"https://{text}"
                await page.goto(url, timeout=45_000)
                await settle(page, 1500)
            elif kind == "back":
                await page.go_back(timeout=30_000)
            return await frame(name, page)

    return apps

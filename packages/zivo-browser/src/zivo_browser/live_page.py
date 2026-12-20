"""The full-screen live page: the browser's real screen in its own tab, for touch and typing anywhere.

`live_view` hands the person a single-use link (10 minutes). Opening it sets a
private cookie (HttpOnly, Secure, SameSite=Strict, path /live, 2 hours) and
shows the page, which connects to the same VNC relay as the in-chat view. Being
on the browser's own host, it needs nothing from the chat's sandbox: it works
in any browser, on a phone too.
"""

from __future__ import annotations

from importlib import resources

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from .vnc_bridge import COOKIE, Tickets

__all__ = ["COOKIE", "screen_link", "screen_routes"]
LINK_TTL = 600
SESSION_TTL = 7200
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex",
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
}
EXPIRED = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Zivo Browser</title><body style="font:16px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:90vh">
<p>This live link has expired or was already used. Ask Claude to open the live view again.</p></body>"""


def screen_link(public_url: str, links: Tickets) -> str:
    return f"{public_url.rstrip('/')}/live/open?t={links.mint()}"


def screen_html() -> str:
    page = resources.files(__package__).joinpath("live_screen.html").read_text(encoding="utf-8")
    bundle = resources.files(__package__).joinpath("vendor/novnc.js").read_text(encoding="utf-8")
    return page.replace("<!--NOVNC-->", f'<script type="module">{bundle}</script>')


def screen_routes(links: Tickets, sessions: Tickets) -> list[BaseRoute]:
    page = screen_html()

    async def open_link(request: Request) -> Response:
        if not links.take(request.query_params.get("t", "")):
            return HTMLResponse(EXPIRED, status_code=404, headers=HEADERS)
        response = RedirectResponse("/live/screen", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        response.set_cookie(
            COOKIE, sessions.mint(), max_age=SESSION_TTL, path="/live", secure=True, httponly=True, samesite="strict"
        )
        return response

    async def screen(request: Request) -> Response:
        if not sessions.check(request.cookies.get(COOKIE, "")):
            return HTMLResponse(EXPIRED, status_code=404, headers=HEADERS)
        return HTMLResponse(page, headers=HEADERS)

    return [Route("/live/open", open_link, methods=["GET"]), Route("/live/screen", screen, methods=["GET"])]

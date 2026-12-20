"""The full-screen live page: a single-use link sets a private cookie; the page then drives the real screen."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from zivo_browser.live_page import COOKIE, screen_link, screen_routes
from zivo_browser.vnc_bridge import Tickets, vnc_route

from .test_vnc_bridge import vnc  # noqa: F401  (fixture)

ORIGIN = "https://testserver"


def app(links: Tickets, sessions: Tickets, port: int = 1) -> Starlette:
    return Starlette(routes=[*screen_routes(links, sessions), vnc_route(Tickets(), port=port, sessions=sessions, origin=ORIGIN)])


def test_screen_link_is_single_use_and_on_the_public_host() -> None:
    links = Tickets(ttl=600)
    url = screen_link("https://browser.example.com", links)
    assert url.startswith("https://browser.example.com/live/open?t=")
    assert links.take(url.split("t=", 1)[1]) is True


def test_open_sets_a_private_cookie_once() -> None:
    links, sessions = Tickets(ttl=600), Tickets(ttl=7200)
    token = links.mint()
    with TestClient(app(links, sessions), base_url=ORIGIN) as http:
        first = http.get(f"/live/open?t={token}", follow_redirects=False)
        assert first.status_code == 303 and first.headers["location"] == "/live/screen"
        cookie = first.headers["set-cookie"]
        for part in (f"{COOKIE}=", "HttpOnly", "Secure", "SameSite=strict", "Path=/live"):
            assert part.lower() in cookie.lower(), part
        again = http.get(f"/live/open?t={token}", follow_redirects=False)
        assert again.status_code == 404 and "Ask Claude" in again.text


def test_screen_needs_the_cookie() -> None:
    links, sessions = Tickets(ttl=600), Tickets(ttl=7200)
    with TestClient(app(links, sessions), base_url=ORIGIN) as http:
        assert http.get("/live/screen").status_code == 404
        http.get(f"/live/open?t={links.mint()}", follow_redirects=False)
        page = http.get("/live/screen")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert "window.RFB" in page.text and "/live/vnc" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"] and page.headers["cache-control"] == "no-store"


def test_vnc_accepts_the_cookie_from_the_page_only(vnc: int) -> None:  # noqa: F811
    links, sessions = Tickets(ttl=600), Tickets(ttl=7200)
    with TestClient(app(links, sessions, port=vnc), base_url=ORIGIN) as http:
        opened = http.get(f"/live/open?t={links.mint()}", follow_redirects=False)
        cookie = opened.headers["set-cookie"].split(";", 1)[0]  # the test client does not send its jar on WebSockets
        with http.websocket_connect("/live/vnc", subprotocols=["binary"], headers={"origin": ORIGIN, "cookie": cookie}) as ws:
            assert ws.receive_bytes() == b"RFB 003.008\n"
        foreign = {"origin": "https://evil.example", "cookie": cookie}
        with pytest.raises(WebSocketDisconnect) as info, http.websocket_connect("/live/vnc", headers=foreign) as ws:
            ws.receive_bytes()
    assert info.value.code == 4401

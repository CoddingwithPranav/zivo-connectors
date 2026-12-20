"""live_view advertises the real-time channel only when the display is on, and declares it in the view's CSP."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from zivo_browser.app import build
from zivo_browser.display import Display

from .conftest import connected, make_config, needs_firefox
from .site import Site
from .test_browser import call

PUBLIC = "https://browser.example.com"
needs_display = pytest.mark.skipif(not Display.available(), reason="Xvfb and x11vnc are not installed")


@needs_display
async def test_view_declares_websocket_domain(tmp_path: Path) -> None:
    app = build(make_config(tmp_path, public_url=PUBLIC, password="p" * 20, display="xvfb"))
    async with connected(app.server) as c:
        res = await c.read_resource("ui://zivo-browser/live.html")
        content = res.contents[0]
        assert content.meta["ui"]["csp"]["connectDomains"] == ["wss://browser.example.com"]
        assert "window.RFB" in content.text and "novnc-ready" in content.text
    await app.session.close()


@needs_firefox
@needs_display
async def test_live_view_gives_a_ticket_when_display_is_on(tmp_path: Path, site: Site) -> None:
    app = build(make_config(tmp_path, public_url=PUBLIC, password="p" * 20, display="xvfb", headless=True))
    async with connected(app.server) as c:
        text, _, error = await call(c, "live_view", reason="Sign in", url=site.url)
        assert not error, text
        info = json.loads(text.splitlines()[1])
        assert info["vnc"]["url"] == "wss://browser.example.com/live/vnc"
        assert app.tickets.take(info["vnc"]["ticket"])
        fresh, _, _ = await call(c, "live_ticket")
        assert app.tickets.take(json.loads(fresh)["ticket"])
        # A full-screen link for phones and for hosts whose sandbox blocks the real-time channel.
        link = info["open_url"]
        assert link.startswith("https://browser.example.com/live/open?t=") and link in text.splitlines()[0]
        assert app.links is not None and app.links.take(link.split("t=", 1)[1])
        another, _, error = await call(c, "live_link")
        assert not error and app.links.take(json.loads(another)["url"].split("t=", 1)[1])
        _, _, error = await call(c, "live_report", event="vnc-blocked", detail="test")
        assert not error
    await app.session.close()


@needs_firefox
async def test_live_view_without_display_has_no_vnc(client, site: Site) -> None:  # type: ignore[no-untyped-def]
    text, _, error = await call(client, "live_view", reason="Look", url=site.url)
    assert not error
    assert json.loads(text.splitlines()[1]).get("vnc") is None


@needs_display
async def test_display_serves_vnc(tmp_path: Path) -> None:
    import asyncio

    display = Display(number=98, vnc_port=5998)
    await display.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", 5998)
        assert (await reader.read(12)).startswith(b"RFB 003.")
        writer.close()
    finally:
        await display.stop()


async def test_requested_display_without_binaries_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Display, "available", staticmethod(lambda: False))
    app = build(make_config(tmp_path, public_url=PUBLIC, password="p" * 20, display="xvfb"))
    assert app.tickets is None and app.routes == []
    await app.session.close()

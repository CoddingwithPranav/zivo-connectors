"""Each connector shows its own icon: in its MCP server info and as the site's favicon."""

from __future__ import annotations

from pathlib import Path

import httpx
from mcp import Client
from zivo_core.server import build_mcp, http_app

from .test_settings import make


def icon_dir(tmp_path: Path) -> Path:
    icons = tmp_path / "static"
    icons.mkdir()
    (icons / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    (icons / "icon.png").write_bytes(b"\x89PNG fake")
    (icons / "favicon.ico").write_bytes(b"\x00\x00\x01\x00 fake")
    return icons


async def test_icons_are_served(tmp_path: Path) -> None:
    settings = make(tmp_path)
    app = http_app(build_mcp(settings, instructions="i", description="d", icons=icon_dir(tmp_path)), settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766") as web:
        for path, mime, start in (
            ("/favicon.ico", "image/", b"\x00\x00\x01"),
            ("/icon.png", "image/png", b"\x89PNG"),
            ("/icon.svg", "image/svg+xml", b"<svg"),
        ):
            response = await web.get(path)
            assert (
                response.status_code == 200 and response.headers["content-type"].startswith(mime) and response.content.startswith(start)
            ), path
            assert "max-age" in response.headers.get("cache-control", "")


async def test_server_info_lists_its_icons(tmp_path: Path) -> None:
    settings = make(tmp_path, public_url="https://zivo.example.com", password="p" * 16)
    server = build_mcp(settings, instructions="i", description="d", icons=icon_dir(tmp_path))
    async with Client(server) as client:
        icons = client.server_info.icons or []
    assert [(i.src, i.mime_type) for i in icons] == [
        ("https://zivo.example.com/icon.png", "image/png"),
        ("https://zivo.example.com/icon.svg", "image/svg+xml"),
    ]


async def test_home_page_points_favicon_fetchers_at_the_icons(tmp_path: Path) -> None:
    settings = make(tmp_path)
    app = http_app(build_mcp(settings, instructions="i", description="d", icons=icon_dir(tmp_path)), settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766") as web:
        home = await web.get("/")
        assert home.status_code == 200 and home.headers["content-type"].startswith("text/html")
        for link in (
            'rel="icon" href="/favicon.ico"',
            'rel="icon" type="image/svg+xml" href="/icon.svg"',
            'rel="apple-touch-icon" href="/apple-touch-icon.png"',
        ):
            assert link in home.text
        assert "Zivo Test" in home.text and "/mcp" in home.text
        for alias in ("/favicon.png", "/apple-touch-icon.png"):
            response = await web.get(alias)
            assert response.status_code == 200 and response.content.startswith(b"\x89PNG"), alias

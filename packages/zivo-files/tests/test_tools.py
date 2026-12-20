"""The Zivo Files tools, called through a real (in-memory) MCP client session."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from mcp import Client
from zivo_core.server import ConnectorSettings
from zivo_files.app import build

EXPECTED = {
    "file_save",
    "file_list",
    "file_search",
    "file_read",
    "file_move",
    "file_delete",
    "share",
    "unshare",
    "list_shares",
    "zip",
    "unzip",
    "usage",
}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


@pytest.fixture
def settings(tmp_path: Path) -> ConnectorSettings:
    return ConnectorSettings(
        name="zivo-files",
        title="Zivo Files",
        scope="files",
        home=tmp_path,
        host="127.0.0.1",
        port=8766,
        public_url=None,
        password=None,
        token=None,
        internal_token="i" * 32,
    )


def text_of(result) -> str:  # type: ignore[no-untyped-def]
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


async def call(client: Client, name: str, **args: object) -> str:
    result = await client.call_tool(name, args)
    assert not result.is_error, text_of(result)
    return text_of(result)


async def test_tools_list_has_every_tool_with_annotations(settings: ConnectorSettings) -> None:
    app = build(settings)
    async with Client(app.server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == EXPECTED
    assert tools["file_delete"].annotations.destructive_hint is True
    assert tools["file_list"].annotations.read_only_hint is True
    assert all(t.description and len(t.description) > 40 for t in tools.values())


async def test_save_read_share_flow(settings: ConnectorSettings) -> None:
    app = build(settings)
    async with Client(app.server) as client:
        saved = await call(client, "file_save", path="/notes/hello.md", text="# Hello\nworld", tags=["demo"])
        assert "/notes/hello.md" in saved and "f_" in saved
        assert "# Hello" in await call(client, "file_read", path="/notes/hello.md")
        assert "/notes" in await call(client, "file_list", folder="/")
        assert "hello.md" in await call(client, "file_search", query="demo")
        shared = await call(client, "share", path="/notes/hello.md", expires_in="1d", max_downloads=3)
        assert "http://127.0.0.1:8766/s/" in shared
        listed = await call(client, "list_shares")
        assert "hello.md" in listed and "3" in listed
        handle = listed.split("sh_", 1)[1].split()[0]
        assert "1" in await call(client, "unshare", handle=f"sh_{handle}")


async def test_read_image_returns_image_content(settings: ConnectorSettings) -> None:
    app = build(settings)
    async with Client(app.server) as client:
        await call(client, "file_save", path="/p.png", base64=base64.b64encode(PNG).decode())
        result = await client.call_tool("file_read", {"path": "/p.png"})
        assert any(getattr(c, "type", "") == "image" for c in result.content)


async def test_text_paging(settings: ConnectorSettings) -> None:
    app = build(settings)
    async with Client(app.server) as client:
        await call(client, "file_save", path="/big.txt", text="x" * 150_000)
        first = await call(client, "file_read", path="/big.txt")
        assert "offset=100000" in first


async def test_errors_are_actionable(settings: ConnectorSettings) -> None:
    app = build(settings)
    async with Client(app.server) as client:
        result = await client.call_tool("file_read", {"path": "/missing.txt"})
        assert result.is_error and "file_list" in text_of(result)
        result = await client.call_tool("file_save", {"path": "/x.txt"})
        assert result.is_error and "exactly one" in text_of(result)


async def test_move_delete_usage_zip(settings: ConnectorSettings) -> None:
    app = build(settings)
    async with Client(app.server) as client:
        await call(client, "file_save", path="/a/one.txt", text="1")
        await call(client, "file_save", path="/a/two.txt", text="2")
        assert "/b/one.txt" in await call(client, "file_move", path="/a/one.txt", new_path="/b/one.txt")
        zipped = await call(client, "zip", paths=["/a", "/b"], dest="/bundle.zip")
        assert "/bundle.zip" in zipped
        assert "2 files" in await call(client, "unzip", path="/bundle.zip", folder="/unz")
        assert "Deleted" in await call(client, "file_delete", path="/b/one.txt")
        usage = await call(client, "usage")
        assert "files" in usage


async def test_structured_listing_is_json_parsable(settings: ConnectorSettings) -> None:
    app = build(settings)
    async with Client(app.server) as client:
        await call(client, "file_save", path="/j.txt", text="j")
        out = await call(client, "file_list", folder="/", format="json")
        assert json.loads(out)["files"][0]["path"] == "/j.txt"


async def test_large_file_read_gives_summary_not_empty(settings: ConnectorSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    import zivo_files.tools as tools

    monkeypatch.setattr(tools, "MAX_READ", 1000)
    app = build(settings)
    async with Client(app.server) as client:
        await call(client, "file_save", path="/big.log", text="y" * 5000)
        out = await call(client, "file_read", path="/big.log")
        assert "too large" in out and "share" in out

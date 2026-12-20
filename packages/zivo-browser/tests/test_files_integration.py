"""Zivo Browser and Zivo Files together: downloads, uploads, saved pages and renders go through the real Files internal API."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator

import httpx
import pytest
from mcp import Client
from starlette.applications import Starlette
from zivo_browser.app import build
from zivo_core.internal import FilesClient
from zivo_files.internal_api import internal_routes
from zivo_files.store import Store

from .conftest import connected, make_config, needs_firefox
from .site import Site
from .test_browser import call, ref_of

pytestmark = needs_firefox
TOKEN = "i" * 32


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Store:
    return Store(tmp_path_factory.mktemp("files"))


@pytest.fixture(scope="module")
async def fclient(store: Store, tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[Client]:
    files = FilesClient("http://files", TOKEN, transport=httpx.ASGITransport(app=Starlette(routes=internal_routes(store, TOKEN))))
    app = build(make_config(tmp_path_factory.mktemp("bhome")), files=files)
    async with connected(app.server) as c:
        yield c
    await app.session.close()


def file_id_in(text: str) -> str:
    match = re.search(r"\bf_[a-z2-7]{12}\b", text)
    assert match, f"no file id in: {text}"
    return match.group(0)


async def test_download_lands_in_files(fclient: Client, site: Site, store: Store) -> None:
    snap, _, _ = await call(fclient, "browse", url=f"{site.url}/tools")
    await call(fclient, "click", target=ref_of(snap, "Download report"))
    listing = ""
    for _ in range(100):
        listing, _, _ = await call(fclient, "downloads")
        if "f_" in listing:
            break
        await asyncio.sleep(0.1)
    meta = store.get(file_id_in(listing))
    assert meta.path == "/downloads/report.csv"
    with store.open(meta.id) as fh:
        assert b"1,Red kettle" in fh.read()


async def test_upload_from_files_by_id(fclient: Client, site: Site, store: Store) -> None:
    meta = store.save("/up/hello.txt", b"from files")
    await call(fclient, "browse", url=f"{site.url}/tools")
    text, _, error = await call(fclient, "upload", target="input[type=file]", file_id=meta.id)
    assert not error, text
    assert (await call(fclient, "read_text", target="#out"))[0].endswith("hello.txt:from files")


@pytest.mark.parametrize(("fmt", "magic", "mime"), [("pdf", b"%PDF", "application/pdf"), ("png", b"\x89PNG", "image/png"),
                                                    ("html", b"<!DOCTYPE html>", "text/html")])
async def test_save_page_formats(fclient: Client, site: Site, store: Store, fmt: str, magic: bytes, mime: str) -> None:
    await call(fclient, "browse", url=site.url)
    text, _, error = await call(fclient, "save_page", format=fmt)
    assert not error, text
    meta = store.get(file_id_in(text))
    assert meta.path.startswith("/pages/") and meta.mime == mime
    with store.open(meta.id) as fh:
        head = fh.read(4096)
    assert head.lower().startswith(magic.lower()) or magic.lower() in head.lower()


@pytest.mark.parametrize(("fmt", "magic"), [("png", b"\x89PNG"), ("pdf", b"%PDF")])
async def test_render_html(fclient: Client, store: Store, fmt: str, magic: bytes) -> None:
    result = await fclient.call_tool("render", {"html": "<h1 style='color:teal'>Hello render</h1>", "format": fmt, "name": "hello"})
    text, error = "\n".join(b.text for b in result.content if b.type == "text"), bool(result.is_error)
    assert not error, text
    meta = store.get(file_id_in(text))
    assert meta.path == f"/renders/hello.{fmt}"
    with store.open(meta.id) as fh:
        assert fh.read(4) == magic


async def test_render_from_a_stored_html_file(fclient: Client, store: Store) -> None:
    source = store.save("/drafts/card.html", b"<html><body><p>Stored card</p></body></html>")
    text, _, error = await call(fclient, "render", file_id=source.id, format="png")
    assert not error, text
    assert store.get(file_id_in(text)).mime == "image/png"


async def test_render_leaves_no_extra_tab(fclient: Client) -> None:
    before, _, _ = await call(fclient, "tabs")
    await call(fclient, "render", html="<p>x</p>", format="png")
    after, _, _ = await call(fclient, "tabs")
    assert before.count("\n") == after.count("\n")


async def test_file_tools_explain_when_files_is_not_configured(client: Client) -> None:
    text, _, error = await call(client, "save_page", format="png")
    assert error and "ZIVO_BROWSER_FILES_URL" in text



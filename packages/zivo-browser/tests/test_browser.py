"""End to end: a real Firefox, driven through a real MCP client session, on a local test site."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from zivo_browser.app import build_server

from .conftest import connected, make_config, needs_firefox
from .site import Site

pytestmark = needs_firefox


async def call(client: Client, tool: str, /, **args: Any) -> tuple[str, list[Any], bool]:
    result = await client.call_tool(tool, args)
    texts = [b.text for b in result.content if b.type == "text"]
    images = [b for b in result.content if b.type == "image"]
    return "\n".join(texts), images, bool(result.is_error)


def ref_of(snapshot: str, label: str) -> str:
    match = re.search(rf'"{re.escape(label)}[^"]*" \[ref=(e\d+)\]', snapshot)
    assert match, f"no ref for {label!r} in:\n{snapshot}"
    return match.group(1)


async def test_tools_are_listed_with_the_live_view_bound(client: Client) -> None:
    tools = {t.name: t for t in (await client.list_tools()).tools}
    for name in ("browse", "snapshot", "click", "fill", "press", "api_get", "api_send", "evaluate", "site_learn", "live_view"):
        assert name in tools
    assert tools["live_view"].meta["ui"]["resourceUri"] == "ui://zivo-browser/live.html"
    assert tools["live_input"].meta["ui"]["visibility"] == ["app"]
    for tool in tools.values():  # Claude's connector guidelines: a title and the applicable hint on every tool
        assert tool.title and tool.annotations is not None and tool.annotations.read_only_hint is not None


async def test_live_view_resource_is_an_mcp_app(client: Client) -> None:
    result = await client.read_resource("ui://zivo-browser/live.html")
    content = result.contents[0]
    assert content.mime_type == "text/html;profile=mcp-app"
    assert "ui/initialize" in content.text and "live_input" in content.text


async def test_browse_returns_a_snapshot_with_refs(client: Client, site: Site) -> None:
    text, _, error = await call(client, "browse", url=site.url)
    assert not error, text
    assert "Test Shop" in text and site.url in text
    assert '- textbox "Search" [ref=' in text
    assert '- link "Red kettle page" [ref=' in text


async def test_fill_submit_learns_the_api_and_fetch_calls_it(client: Client, site: Site) -> None:
    snap, _, _ = await call(client, "browse", url=site.url)
    text, _, error = await call(client, "fill", target=ref_of(snap, "Search"), text="kettle", submit=True)
    assert not error, text
    assert 'link "Red kettle" [ref=' in text and 'link "Blue kettle" [ref=' in text and "teapot" not in text

    knowledge, _, _ = await call(client, "site_knowledge", site=site.url)
    assert "GET 127.0.0.1/api/search" in knowledge
    assert "?page&q" in knowledge
    assert '"results":[{"id":"number","name":"string","price":"number"}]' in knowledge

    fetched, _, error = await call(client, "api_get", url="/api/search?q=teapot")
    assert not error, fetched
    assert "-> 200 application/json" in fetched and "Green teapot" in fetched

    posted, _, error = await call(client, "api_send", url="/api/echo", method="POST", body='{"a": 1}')
    assert not error and '"type": "application/json"' in posted


async def test_click_navigates_and_read_text_evaluate_screenshot(client: Client, site: Site) -> None:
    snap, _, _ = await call(client, "browse", url=site.url)
    text, _, error = await call(client, "click", target=ref_of(snap, "Red kettle page"))
    assert not error, text
    assert "/products/101" in text and "Red kettle" in text

    body, _, _ = await call(client, "read_text")
    assert "Price: 30" in body

    value, _, _ = await call(client, "evaluate", script="() => document.querySelector('h1').textContent")
    assert json.loads(value) == "Red kettle"

    _, images, _ = await call(client, "screenshot")
    assert images and base64.b64decode(images[0].data)[:2] == b"\xff\xd8"  # a JPEG

    back, _, _ = await call(client, "history", action="back")
    assert "Test Shop" in back


async def test_read_text_pages_through_long_content(client: Client, site: Site) -> None:
    await call(client, "browse", url=site.url)
    first, _, _ = await call(client, "read_text", max_chars=500)
    assert "more characters; call again with offset=500" in first


async def test_select_scroll_press_wait(client: Client, site: Site) -> None:
    snap, _, _ = await call(client, "browse", url=site.url)
    text, _, error = await call(client, "select_option", target=ref_of(snap, "Sort"), option="Name")
    assert not error, text
    picked, _, _ = await call(client, "evaluate", script="() => document.querySelector('select').value")
    assert json.loads(picked) == "name"
    for direction in ("down", "bottom", "top"):
        _, _, error = await call(client, "scroll", direction=direction)
        assert not error
    _, _, error = await call(client, "press", key="Tab")
    assert not error
    waited, _, error = await call(client, "wait_for", text="Test Shop", seconds=5)
    assert not error, waited


async def test_popup_tab_is_named_and_tabs_can_be_switched_and_closed(client: Client, site: Site) -> None:
    snap, _, _ = await call(client, "browse", url=site.url)
    text, _, _ = await call(client, "click", target=ref_of(snap, "Open help"))
    match = re.search(r"New tab opened: (t\d+)", text)
    assert match, text
    popup = match.group(1)
    listing, _, _ = await call(client, "tabs")
    assert popup in listing
    switched, _, _ = await call(client, "tabs", action="switch", tab=popup)
    assert f"* {popup}" in switched
    snap, _, _ = await call(client, "snapshot")
    assert "Help page" in snap
    closed, _, _ = await call(client, "tabs", action="close", tab=popup)
    assert popup not in closed


async def test_errors_are_short_and_tell_what_to_do(client: Client, site: Site) -> None:
    await call(client, "browse", url=site.url)
    text, _, error = await call(client, "click", target="e99999")
    assert error and "snapshot" in text
    text, _, error = await call(client, "tabs", action="switch", tab="t999")
    assert error and "open tabs" in text
    text, _, error = await call(client, "site_learn", site="x.com")
    assert error and "Pass a note" in text


async def test_what_is_learned_is_shown_on_the_next_visit(client: Client, site: Site) -> None:
    saved, _, error = await call(client, "site_learn", site=site.url, note="Search box submits to /api/search",
                                 recipe_name="find product", recipe_steps="fetch /api/search?q=<name>")
    assert not error, saved
    text, _, _ = await call(client, "browse", url=site.url)
    assert "Known about 127.0.0.1:" in text
    assert "note: Search box submits to /api/search" in text and "recipes: find product" in text
    forgot, _, _ = await call(client, "site_learn", site=site.url, forget="find product")
    assert "forgot find product" in forgot


async def test_live_view_frames_and_input(client: Client, site: Site) -> None:
    await call(client, "browse", url=site.url)
    text, images, error = await call(client, "live_view", reason="Sign in, then press Done")
    assert not error, text
    assert "Live view" in text and images
    info = json.loads(text.splitlines()[1])
    assert info["url"].startswith(site.url) and info["width"] > 0

    # Click the search box by its on-screen position, type, press Enter: as a person in the view would.
    box = json.loads((await call(client, "evaluate", script=(
        "() => { const r = document.querySelector('input[name=q]').getBoundingClientRect();"
        " return {x: r.x + r.width / 2, y: r.y + r.height / 2}; }")))[0])
    _, _, error = await call(client, "live_input", kind="click", x=box["x"], y=box["y"])
    assert not error
    await call(client, "live_input", kind="type", text="teapot")
    _, images, error = await call(client, "live_input", kind="key", text="Enter")
    assert not error and images
    results, _, _ = await call(client, "read_text", target="#results")
    assert "Green teapot" in results


async def test_sign_in_survives_a_restart(site: Site, tmp_path: Path) -> None:
    config = make_config(tmp_path)
    server, session = build_server(config)
    async with connected(server) as c:
        snap, _, _ = await call(c, "browse", url=f"{site.url}/login")
        await call(c, "fill", target=ref_of(snap, "User"), text="alice")
        await call(c, "fill", target=ref_of(snap, "Password"), text="secret-pw", submit=True)
        text, _, _ = await call(c, "snapshot")
        assert "Signed in as alice" in text
    await session.close()

    server, session = build_server(config)
    async with connected(server) as c:
        text, _, _ = await call(c, "browse", url=f"{site.url}/account")
        assert "Signed in as alice" in text
    await session.close()


@pytest.mark.parametrize("bad", ["", "not a url at all ::"])
async def test_browse_bad_address_is_an_error_not_a_crash(client: Client, bad: str) -> None:
    text, _, error = await call(client, "browse", url=bad)
    assert error and text


async def test_looks_like_a_person_not_a_bot(client: Client, site: Site) -> None:
    await call(client, "browse", url=site.url)
    raw, _, _ = await call(client, "evaluate", script=(
        "() => ({webdriver: navigator.webdriver, ua: navigator.userAgent,"
        " native: Object.getOwnPropertyDescriptor(Navigator.prototype, 'webdriver').get.toString()})"))
    facts = json.loads(raw)
    assert facts["webdriver"] is False
    assert "Headless" not in facts["ua"] and "Firefox/" in facts["ua"]
    assert "[native code]" in facts["native"]


async def test_dialogs_confirm_prompt_and_alert(client: Client, site: Site) -> None:
    snap, _, _ = await call(client, "browse", url=f"{site.url}/tools")
    text, _, _ = await call(client, "click", target=ref_of(snap, "Delete"))
    assert "confirm dialog is open: 'Delete it?'" in text
    text, _, error = await call(client, "dialog", action="dismiss")
    assert not error, text
    assert (await call(client, "read_text", target="#out"))[0].endswith("kept")

    text, _, _ = await call(client, "click", target=ref_of(snap, "Name"))
    assert "prompt dialog is open" in text and "'anon'" in text
    await call(client, "dialog", action="accept", text="Alice")
    assert (await call(client, "read_text", target="#out"))[0].endswith("name=Alice")

    text, _, _ = await call(client, "click", target=ref_of(snap, "Save"))
    assert "alert: 'Saved!' (accepted)" in text
    assert (await call(client, "read_text", target="#out"))[0].endswith("after alert")

    text, _, error = await call(client, "dialog", action="accept")
    assert error and "No dialog" in text


async def test_upload_and_download(client: Client, site: Site) -> None:
    snap, _, _ = await call(client, "browse", url=f"{site.url}/tools")
    text, _, error = await call(client, "upload", target="input[type=file]", filename="notes.txt", text="hello file")
    assert not error, text
    assert (await call(client, "read_text", target="#out"))[0].endswith("notes.txt:hello file")

    payload = base64.b64encode(b"binary-ish").decode()
    _, _, error = await call(client, "upload", target="input[type=file]", filename="b.bin", base64_content=payload)
    assert not error
    text, _, error = await call(client, "upload", target="input[type=file]", filename="x", text="a", base64_content=payload)
    assert error and "exactly one" in text

    text, _, _ = await call(client, "click", target=ref_of(snap, "Download report"))
    for _ in range(50):
        listing, _, _ = await call(client, "downloads")
        if "[complete] report.csv" in listing:
            break
        await asyncio.sleep(0.1)
    assert "[complete] report.csv" in listing, listing
    index = int(listing.splitlines()[-1].split(".")[0])
    opened, _, _ = await call(client, "downloads", index=index)
    assert "1,Red kettle" in opened


async def test_network_console_status_find_and_coordinate_click(client: Client, site: Site) -> None:
    await call(client, "browse", url=f"{site.url}/tools")
    await asyncio.sleep(0.5)
    net, _, _ = await call(client, "network", filter="/api/search")
    assert "GET 200" in net and "/api/search?q=red" in net
    logs, _, _ = await call(client, "console", level="error")
    assert "tools page error marker" in logs
    health, _, _ = await call(client, "status")
    assert "MB across" in health and "tabs:" in health

    await call(client, "browse", url=site.url)
    found, _, _ = await call(client, "snapshot", find="kettle page")
    assert "1 matching" in found and "[ref=" in found and "Search" not in found

    box = json.loads((await call(client, "evaluate", script=(
        "() => { const r = document.querySelector('nav a').getBoundingClientRect();"
        " return {x: r.x + r.width / 2, y: r.y + r.height / 2}; }")))[0])
    text, _, error = await call(client, "click", x=box["x"], y=box["y"])
    assert not error and "/products/101" in text
    text, _, error = await call(client, "click")
    assert error and "target" in text


async def test_idle_browser_closes_and_reopens_signed_in(site: Site, tmp_path: Path) -> None:
    from zivo_browser.session import Session

    session = Session(tmp_path, idle_minutes=1)
    name, page = await session.page()
    await page.goto(f"{site.url}/login")
    await page.locator("input[name=user]").fill("idle-user")
    await session.run_action(name, page.locator("input[name=pw]").press("Enter"))
    await page.wait_for_url("**/account", timeout=10_000)
    assert not await session.close_if_idle()  # just used
    session.last_used -= 120
    assert await session.close_if_idle()
    name, page = await session.page()  # reopens in about a second
    await page.goto(f"{site.url}/account")
    assert "Signed in as idle-user" in await page.locator("h1").inner_text()
    assert any("closed while idle" in n for n in session.take_notices(name))
    await session.close()

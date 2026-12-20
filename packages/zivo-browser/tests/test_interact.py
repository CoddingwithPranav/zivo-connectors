"""drag and profiles, on a real Firefox."""

from __future__ import annotations

from pathlib import Path

from mcp import Client
from zivo_browser.app import build_server

from .conftest import connected, make_config, needs_firefox
from .site import Site
from .test_browser import call, ref_of

pytestmark = needs_firefox


async def test_drag_moves_slider(client: Client, site: Site) -> None:
    await call(client, "browse", url=f"{site.url}/drag")
    text, _, error = await call(client, "drag", source="[aria-label=Volume]", to_x=420, to_y=0, relative=True)
    assert not error, text
    value = int((await call(client, "read_text", target="#vol"))[0].strip().splitlines()[-1])
    assert value > 50


async def test_drag_onto_element(client: Client, site: Site) -> None:
    await call(client, "browse", url=f"{site.url}/drag")
    text, _, error = await call(client, "drag", source="#card", target="#zone")
    assert not error, text
    assert "dropped in zone" in (await call(client, "read_text", target="#dropped"))[0]


async def test_profiles_switch_isolated_cookies(site: Site, tmp_path: Path) -> None:
    server, session = build_server(make_config(tmp_path))
    async with connected(server) as c:
        snap, _, _ = await call(c, "browse", url=f"{site.url}/login")
        await call(c, "fill", target=ref_of(snap, "User"), text="carol")
        await call(c, "fill", target=ref_of(snap, "Password"), text="pw", submit=True)
        text, _, error = await call(c, "profiles", action="use", name="work")
        assert not error and "work" in text
        page, _, _ = await call(c, "browse", url=f"{site.url}/account")
        assert "Signed in as carol" not in page
        listing, _, _ = await call(c, "profiles", action="list")
        assert "default" in listing and "work (in use)" in listing
        await call(c, "profiles", action="use", name="default")
        page, _, _ = await call(c, "browse", url=f"{site.url}/account")
        assert "Signed in as carol" in page
    await session.close()


async def test_profile_names_are_validated(client: Client) -> None:
    text, _, error = await call(client, "profiles", action="use", name="../etc")
    assert error and "name" in text

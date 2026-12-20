"""Replies stay valid JSON whatever a page holds: no half emoji (lone UTF-16 surrogates) ever leave a tool."""

from __future__ import annotations

import json

from mcp import Client

from .conftest import needs_firefox
from .site import Site
from .test_browser import call


def has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


@needs_firefox
async def test_snapshot_never_cuts_an_emoji_in_half(client: Client, site: Site) -> None:
    text, _, error = await call(client, "browse", url=f"{site.url}/emoji")
    assert not error, text
    assert not has_lone_surrogate(text)
    assert "a" * 99 in text  # the name is still there, just cut cleanly
    json.dumps(text).encode("utf-8")  # what the transport does


@needs_firefox
async def test_script_results_with_broken_text_are_repaired(client: Client, site: Site) -> None:
    await call(client, "browse", url=site.url)
    text, _, error = await call(client, "evaluate", script="() => 'x' + '\\uD83D' + 'y'")
    assert not error, text
    assert not has_lone_surrogate(text) and "x�y" in text


def test_clean_text_keeps_whole_emoji_and_replaces_halves() -> None:
    from zivo_browser.tools import clean_text

    assert clean_text("ok \U0001F602") == "ok \U0001F602"
    assert clean_text("cut \ud83d") == "cut �"
    assert clean_text(["a\udc00", 3]) == ["a�", 3]


async def test_every_tool_reply_is_cleaned() -> None:
    from zivo_browser.tools import friendly

    @friendly
    async def tool() -> list[object]:
        return ["half \ud83d", {"keep": "as is"}]

    assert await tool() == ["half �", {"keep": "as is"}]

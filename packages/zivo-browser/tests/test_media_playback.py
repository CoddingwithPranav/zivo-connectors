"""Video plays in the browser a person watches (live view); a headless browser keeps media blocked to save CPU."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from zivo_browser import session as session_module
from zivo_browser.engine.prefs import engine_prefs
from zivo_browser.session import Session

from .conftest import needs_firefox
from .site import Site


def test_playing_media_turns_on_decoders_and_lets_a_click_start_playback() -> None:
    prefs = engine_prefs(block_media=False)
    assert prefs["media.rdd-process.enabled"] is True  # VP9/AV1 decode in this process
    assert prefs["media.utility-process.enabled"] is True
    assert prefs.get("media.autoplay.default", 0) != 5  # a click in the live view may start a video
    blocked = engine_prefs(block_media=True)
    assert blocked["media.autoplay.default"] == 5 and blocked["media.rdd-process.enabled"] is False


class _Stop(Exception):
    pass


@pytest.mark.parametrize(("headless", "blocked"), [(True, True), (False, False)])
async def test_session_blocks_media_only_when_nobody_watches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headless: bool, blocked: bool
) -> None:
    seen: dict[str, Any] = {}

    async def fake_launch(*_: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr(session_module, "launch_persistent_context", fake_launch)
    with pytest.raises(_Stop):
        await Session(tmp_path, headless=headless).context()
    assert seen["block_media"] is blocked


@needs_firefox
async def test_unblocked_browser_can_decode_vp9(tmp_path: Path, site: Site) -> None:
    from zivo_browser.engine import launch_persistent_context

    context = await launch_persistent_context(tmp_path / "p", headless=True, block_media=False, timeout_ms=30_000)
    try:
        page = await context.new_page()
        await page.goto(site.url)
        supported = await page.evaluate("() => MediaSource.isTypeSupported('video/webm; codecs=\"vp9\"')")
        assert supported is True
    finally:
        await context.close()

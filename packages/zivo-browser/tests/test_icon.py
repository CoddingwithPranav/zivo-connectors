from __future__ import annotations

from pathlib import Path

import zivo_browser

STATIC = Path(zivo_browser.__file__).parent / "static"


def test_browser_ships_its_icon() -> None:
    assert (STATIC / "icon.svg").read_text().startswith("<svg")
    png = (STATIC / "icon.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and int.from_bytes(png[16:20]) == 512
    assert (STATIC / "favicon.ico").read_bytes()[:4] == b"\x00\x00\x01\x00"

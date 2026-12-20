"""Keep a login across restarts: a browser that closes must not sign anyone out.

Firefox keeps persistent cookies in the profile's `cookies.sqlite`, but drops
*session* cookies (no expiry) on exit, and a crash or an OOM kill can lose the
last minutes of rotations Google handed the page. So Zivo Browser snapshots the
whole jar - session cookies included - to `claude-browser-session.json` in the profile on
every close and on a timer, and puts it back on the next launch.

Merging is newest-wins per cookie (name, domain, path): a jar cookie written
after the snapshot (a fresh sign-in through noVNC, a rotation the keeper wrote)
is never replaced by an older copy, and an expired cookie is never restored.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from typing import Any

SNAPSHOT = "claude-browser-session.json"

Cookie = dict[str, Any]


def _key(cookie: Cookie) -> tuple[str, str, str]:
    return (cookie.get("name", ""), (cookie.get("domain") or "").lstrip("."), cookie.get("path") or "/")


def _live(cookie: Cookie, now: float) -> bool:
    expires = cookie.get("expires")
    return expires in (None, -1) or float(expires) > now


def merge(*sources: Iterable[Cookie], now: float | None = None) -> list[Cookie]:
    """One cookie per key: the one seen last wins unless it is older.

    Each cookie may carry `_seen` (when we observed it); a cookie without it is
    treated as current. Expired cookies are dropped.
    """
    now = time.time() if now is None else now
    best: dict[tuple[str, str, str], Cookie] = {}
    for source in sources:
        for cookie in source:
            if not _live(cookie, now):
                continue
            key = _key(cookie)
            held = best.get(key)
            if held is None or float(cookie.get("_seen", now)) >= float(held.get("_seen", now)):
                best[key] = cookie
    return list(best.values())


def load(profile_dir: Path) -> list[Cookie]:
    """The account's saved jar - or, before its first snapshot, the old profile's.

    A profile Playwright's Firefox ran has its login in `cookies.sqlite` and no
    snapshot yet: the first launch under Zivo Browser reads that once, so an
    account that was signed in on the server stays signed in (2026-10-31).
    """
    try:
        data = json.loads((profile_dir / SNAPSHOT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return legacy(profile_dir)
    cookies = data.get("cookies") if isinstance(data, dict) else None
    return [c for c in cookies or [] if isinstance(c, dict) and c.get("name")]


_SAME_SITE = {0: "None", 1: "Lax", 2: "Strict"}


def legacy(profile_dir: Path, *, now: float | None = None) -> list[Cookie]:
    """Every live cookie in a Firefox profile's `cookies.sqlite`, with its WAL."""
    database = profile_dir / "cookies.sqlite"
    if not database.is_file():
        return []
    now = time.time() if now is None else now
    found: list[Cookie] = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # Copied with the write-ahead log: Firefox keeps its newest writes there.
            target = Path(tmp) / "cookies.sqlite"
            shutil.copyfile(database, target)
            wal = database.with_name("cookies.sqlite-wal")
            if wal.is_file():
                shutil.copyfile(wal, target.with_name("cookies.sqlite-wal"))
            with closing(sqlite3.connect(target)) as db:
                rows = db.execute(
                    "SELECT host, path, expiry, name, value, isSecure, isHttpOnly, sameSite "
                    "FROM moz_cookies WHERE originAttributes = ''"
                ).fetchall()
    except (OSError, sqlite3.Error):
        return []
    for host, path, expiry, name, value, secure, http_only, same_site in rows:
        seconds = expiry / 1000 if expiry and expiry > 1e11 else expiry  # newer Firefox: ms
        if not name or not value or (seconds and seconds < now):
            continue
        found.append({
            "name": name, "value": value, "domain": host, "path": path or "/",
            "secure": bool(secure), "httpOnly": bool(http_only),
            "sameSite": _SAME_SITE.get(same_site, "Lax"),
            **({"expires": float(seconds)} if seconds else {}),
        })
    return found


def save(profile_dir: Path, cookies: Iterable[Cookie], *, now: float | None = None) -> int:
    """Write the snapshot atomically (a crash mid-write keeps the last good one)."""
    now = time.time() if now is None else now
    rows = [{**c, "_seen": c.get("_seen", now)} for c in cookies if _live(c, now)]
    profile_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=profile_dir, prefix=".claude-browser-session.", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"saved_at": now, "cookies": rows}, handle)
        os.chmod(tmp, 0o600)
        os.replace(tmp, profile_dir / SNAPSHOT)
    except BaseException:
        with _suppress():
            os.unlink(tmp)
        raise
    return len(rows)


class _suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True

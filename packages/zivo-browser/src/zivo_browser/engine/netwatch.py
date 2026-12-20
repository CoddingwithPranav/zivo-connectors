"""Notice when a provider changes its web app: the endpoints a platform calls, and their reply shapes.

A wrapper breaks silently when Flow or Studio renames an RPC or reshapes a
reply - the gateway goes on "succeeding" while doing something else. For each
platform named in `ZIVO_BROWSER_NETWATCH` (comma-separated, e.g. "flow,youtube"), every
JSON response from that platform's own hosts is reduced to a signature -
method, host, path with ids folded to `:id`, and the reply's *shape* (keys and
types, never values) - and compared with what was seen before:

- **new**: an endpoint never seen before (a feature arrived, or one moved);
- **changed**: a known endpoint whose reply shape differs;
- **failing**: a known endpoint that used to answer 2xx now answers 4xx/5xx.

The baseline is `var/netwatch/<platform>.json` (or `ZIVO_BROWSER_NETWATCH_DIR`), learned
on first sight; changes go to an in-memory list the debug page shows and to the
log, once per endpoint per kind. Off unless named: reading bodies costs a round
trip per JSON response.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .network_log import shape

if TYPE_CHECKING:
    from .context import EngineContext

log = logging.getLogger(__name__)

ENV = "ZIVO_BROWSER_NETWATCH"
DIR_ENV = "ZIVO_BROWSER_NETWATCH_DIR"
MAX_BODY = 2 * 1024 * 1024
# A platform's first hour of traffic is learning: everything is new then.
LEARNING_SECONDS = 3600.0

# The hosts that are a platform's own app (not CDNs, analytics or ads).
PLATFORM_HOSTS: dict[str, tuple[str, ...]] = {
    "flow": ("labs.google", "flow.google.com", "aisandbox-pa.googleapis.com"),
    "youtube": ("studio.youtube.com", "www.youtube.com"),
    "facebook": ("business.facebook.com", "www.facebook.com"),
    "chatgpt": ("chatgpt.com",),
    "qwen": ("chat.qwen.ai",),
    "tiktok-ads": ("ads.tiktok.com",),
    "gemini": ("gemini.google.com",),
}

_ID = re.compile(r"/(?:\d{3,}|[0-9a-f]{8,}(?:-[0-9a-f]{4,}){0,4}|[A-Za-z0-9_-]{20,})(?=/|$)")
_changes: deque[dict[str, Any]] = deque(maxlen=200)
_baselines: dict[str, dict[str, Any]] = {}
_reported: set[tuple[str, str, str]] = set()


def enabled_for(platform: str) -> bool:
    names = {n.strip() for n in os.getenv(ENV, "").split(",") if n.strip()}
    return platform in names or "*" in names


def endpoint(method: str, url: str) -> str:
    parts = urlsplit(url)
    path = _ID.sub("/:id", parts.path or "/")
    # batchexecute-style RPCs name the call in the query (`rpcids=`); keep that, drop the rest.
    rpc = re.search(r"(?:^|&)rpcids=([^&]+)", parts.query or "")
    return f"{method} {parts.hostname}{path}" + (f"?rpcids={rpc.group(1)}" if rpc else "")


def _digest(value: Any) -> str:
    return hashlib.sha1(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]


def _store(platform: str) -> Path:
    root = Path(os.getenv(DIR_ENV) or "var/netwatch")
    return root / f"{platform}.json"


def _baseline(platform: str) -> dict[str, Any]:
    if platform not in _baselines:
        try:
            _baselines[platform] = json.loads(_store(platform).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _baselines[platform] = {}
    return _baselines[platform]


def _save(platform: str) -> None:
    path = _store(platform)
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(_baselines[platform], indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)


def changes() -> list[dict[str, Any]]:
    return list(_changes)


def _parse_json(text: str) -> Any:
    # Google's RPC replies start with an anti-JSON prefix: )]}'
    stripped = text.lstrip()
    if stripped.startswith(")]}'"):
        stripped = stripped[4:].lstrip()
    try:
        return json.loads(stripped)
    except ValueError:
        # batchexecute: length-prefixed chunks; the first JSON array line is the payload
        for line in stripped.splitlines():
            if line.startswith("["):
                with contextlib.suppress(ValueError):
                    return json.loads(line)
        return None


def compare(platform: str, sig: str, status: int, reply_shape: Any, *, now: float | None = None) -> dict[str, Any] | None:
    """Record one observation; return the change it represents, if any (pure apart from the baseline dict)."""
    now = time.time() if now is None else now
    base = _baseline(platform)
    learning_since = base.setdefault("__since__", now)
    digest = _digest(reply_shape) if reply_shape is not None else None
    known = base.get(sig)
    change: dict[str, Any] | None = None
    if known is None:
        base[sig] = {"first": now, "last": now, "status": status, "shape": digest, "sample": reply_shape}
        if now - learning_since >= LEARNING_SECONDS:
            change = {"kind": "new", "endpoint": sig, "status": status}
    else:
        known["last"] = now
        if 200 <= known.get("status", 0) < 300 and status >= 400:
            change = {"kind": "failing", "endpoint": sig, "status": status, "was": known.get("status")}
        elif digest and known.get("shape") and digest != known["shape"] and 200 <= status < 300:
            change = {"kind": "changed", "endpoint": sig, "status": status,
                      "was": known.get("sample"), "now": reply_shape}
            known.update(shape=digest, sample=reply_shape)
        if 200 <= status < 300:
            known["status"] = status
    return change


def observe(context: EngineContext, params: dict[str, Any]) -> None:
    """Called for every finished response; does work only for a watched platform's JSON."""
    platform = context.platform
    if not enabled_for(platform):
        return
    response = params.get("response", {})
    url = response.get("url") or params.get("request", {}).get("url", "")
    host = urlsplit(url).hostname or ""
    hosts = PLATFORM_HOSTS.get(platform, ())
    if hosts and not any(host == h or host.endswith("." + h) for h in hosts):
        return
    mime = (response.get("mimeType") or "").lower()
    if "json" not in mime and "javascript" not in mime and "text/plain" not in mime:
        return
    asyncio.ensure_future(_read_and_compare(context, platform, params))


async def _read_and_compare(context: EngineContext, platform: str, params: dict[str, Any]) -> None:
    request = params.get("request", {})
    response = params.get("response", {})
    status = int(response.get("status") or 0)
    sig = endpoint(request.get("method", "GET"), response.get("url") or request.get("url", ""))
    reply_shape = None
    if (response.get("bytesReceived") or 0) <= MAX_BODY:
        with contextlib.suppress(Exception):
            data = await context._conn.send("network.getData", {"dataType": "response", "request": request.get("request")})
            payload = data.get("bytes", {})
            raw = payload.get("value", "")
            if payload.get("type") == "base64":
                import base64

                raw = base64.b64decode(raw).decode("utf-8", errors="replace")
            parsed = _parse_json(raw)
            if parsed is not None:
                reply_shape = shape(parsed)
    if reply_shape is None and 200 <= status < 300:
        return  # not JSON after all
    change = compare(platform, sig, status, reply_shape)
    _save(platform)
    if change is None:
        return
    key = (platform, change["endpoint"], change["kind"])
    if key in _reported:
        return
    _reported.add(key)
    change.update(platform=platform, account=context.label, at=time.time())
    _changes.appendleft(change)
    log.warning("netwatch: %s endpoint on %s: %s (%s)", change["kind"], platform, change["endpoint"], change["status"])

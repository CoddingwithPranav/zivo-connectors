"""What each Zivo Browser asked the network, and what came back - for the debug page.

Bounded per browser (a ring of the last `CAPACITY` requests and console lines),
and it costs nothing until the network is watched: events only arrive for a
context that a listener, a `networkidle` wait or the debug page subscribed.

`shape()` reduces a JSON body to its structure - keys and value types, arrays
as their first element - so the feature watch can say "this endpoint's reply
changed" without keeping anyone's data.
"""

from __future__ import annotations

import time
import weakref
from collections import deque
from typing import Any

CAPACITY = 500
CONSOLE_CAPACITY = 200

_contexts: weakref.WeakSet[Any] = weakref.WeakSet()


def register(context: Any) -> None:
    _contexts.add(context)


def live_contexts() -> list[Any]:
    return [c for c in list(_contexts) if not c.is_closed()]


def shape(value: Any, depth: int = 0) -> Any:
    """The structure of a JSON value: dict keys -> shapes, lists -> [shape of first], scalars -> type name."""
    if depth > 8:
        return "…"
    if isinstance(value, dict):
        return {k: shape(v, depth + 1) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [shape(value[0], depth + 1)] if value else []
    if value is None:
        return "null"
    return {bool: "bool", int: "number", float: "number", str: "string"}.get(type(value), type(value).__name__)


def _headers(raw: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"name": h.get("name", ""), "value": (h.get("value") or {}).get("value", "")} for h in raw or []]


class NetworkLog:
    def __init__(self, label: str) -> None:
        self.label = label
        self.entries: deque[dict[str, Any]] = deque(maxlen=CAPACITY)
        self.console: deque[dict[str, Any]] = deque(maxlen=CONSOLE_CAPACITY)
        self._by_id: dict[str, dict[str, Any]] = {}
        self.seq = 0

    def _entry(self, params: dict[str, Any]) -> dict[str, Any] | None:
        request = params.get("request", {})
        ident = request.get("request")
        if not ident:
            return None
        entry = self._by_id.get(ident)
        if entry is None:
            self.seq += 1
            entry = {
                "seq": self.seq, "id": ident, "context": params.get("context"), "started": time.time(),
                "method": request.get("method", "GET"), "url": request.get("url", ""),
                "type": request.get("destination") or request.get("initiatorType") or "",
                "requestHeaders": _headers(request.get("headers", [])), "status": None, "mime": "",
                "size": None, "duration": None, "error": None,
            }
            self.entries.append(entry)
            self._by_id[ident] = entry
            if len(self._by_id) > CAPACITY * 2:  # forget ids that fell off the ring
                live = {e["id"] for e in self.entries}
                self._by_id = {k: v for k, v in self._by_id.items() if k in live}
        return entry

    def request(self, params: dict[str, Any]) -> None:
        self._entry(params)

    def response(self, params: dict[str, Any]) -> None:
        entry = self._entry(params)
        if entry is None:
            return
        response = params.get("response", {})
        entry.update(
            status=response.get("status"), mime=response.get("mimeType", ""),
            size=response.get("bytesReceived") or response.get("content", {}).get("size"),
            duration=round((time.time() - entry["started"]) * 1000),
            responseHeaders=_headers(response.get("headers", [])),
        )

    def failure(self, params: dict[str, Any]) -> None:
        entry = self._entry(params)
        if entry is not None:
            entry.update(error=params.get("errorText", "failed"), duration=round((time.time() - entry["started"]) * 1000))

    def console_entry(self, params: dict[str, Any]) -> None:
        self.console.append({"at": time.time(), "level": params.get("level", "info"), "text": params.get("text", ""),
                             "source": (params.get("source") or {}).get("context")})


    def since(self, seq: int) -> list[dict[str, Any]]:
        return [e for e in self.entries if e["seq"] > seq]

    def har(self) -> dict[str, Any]:
        """HAR 1.2, enough for a browser's devtools to open."""
        def iso(ts: float) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts % 1 * 1000):03d}Z"

        return {"log": {"version": "1.2", "creator": {"name": "Zivo Browser", "version": "1"}, "entries": [
            {
                "startedDateTime": iso(e["started"]), "time": e["duration"] or 0,
                "request": {"method": e["method"], "url": e["url"], "httpVersion": "HTTP/2", "headers": e["requestHeaders"],
                            "queryString": [], "cookies": [], "headersSize": -1, "bodySize": -1},
                "response": {"status": e["status"] or 0, "statusText": e["error"] or "", "httpVersion": "HTTP/2",
                             "headers": e.get("responseHeaders", []), "cookies": [], "redirectURL": "",
                             "content": {"size": e["size"] or 0, "mimeType": e["mime"]}, "headersSize": -1, "bodySize": e["size"] or -1},
                "cache": {}, "timings": {"send": 0, "wait": e["duration"] or 0, "receive": 0},
            }
            for e in self.entries
        ]}}


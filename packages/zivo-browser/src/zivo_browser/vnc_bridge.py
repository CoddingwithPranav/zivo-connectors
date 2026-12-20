"""The live view's real-time channel: a WebSocket at /live/vnc relayed to the VNC server inside the container.

The noVNC client in the in-chat view connects with a single-use ticket that
`live_view` (or `live_ticket`) minted a moment earlier: no cookie, no long-lived
credential in the iframe. A bad or reused ticket is closed with code 4401.
x11vnc listens on 127.0.0.1 inside the container only.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Callable

from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

log = logging.getLogger(__name__)
TICKET_TTL = 60
COOKIE = "zivo_live"  # the full-screen page's session cookie (see live_page)


class Tickets:
    def __init__(self, ttl: float = TICKET_TTL, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl = ttl
        self.clock = clock
        self._live: dict[str, float] = {}

    def mint(self) -> str:
        now = self.clock()
        self._live = {t: exp for t, exp in self._live.items() if exp > now}
        ticket = secrets.token_urlsafe(32)
        self._live[ticket] = now + self.ttl
        return ticket

    def take(self, ticket: str) -> bool:
        expires = self._live.pop(ticket, None)
        return expires is not None and expires > self.clock()

    def check(self, ticket: str) -> bool:
        """Still valid, without using it up (the full-screen page's cookie)."""
        expires = self._live.get(ticket)
        return expires is not None and expires > self.clock()


def vnc_route(
    tickets: Tickets,
    host: str = "127.0.0.1",
    port: int = 5900,
    *,
    sessions: Tickets | None = None,
    origin: str | None = None,
) -> WebSocketRoute:
    """The relay. Admits a single-use ticket (the in-chat view) or, from `origin` only, the full-screen page's cookie."""
    def admitted(ws: WebSocket) -> bool:
        if tickets.take(ws.query_params.get("ticket", "")):
            return True
        cookie = ws.cookies.get(COOKIE, "")
        return bool(sessions and origin and cookie and ws.headers.get("origin") == origin and sessions.check(cookie))

    async def bridge(ws: WebSocket) -> None:
        offered = ws.headers.get("sec-websocket-protocol", "")
        subprotocol = "binary" if "binary" in [p.strip() for p in offered.split(",")] else None
        await ws.accept(subprotocol=subprotocol)
        if not admitted(ws):
            await ws.close(code=4401, reason="ticket missing, used or expired")
            return
        try:
            reader, writer = await asyncio.open_connection(host, port)
        except OSError as exc:
            log.warning("live view: VNC server not reachable on %s:%s: %s", host, port, exc)
            await ws.close(code=1011, reason="the browser display is not running")
            return

        async def to_vnc() -> None:
            with contextlib.suppress(WebSocketDisconnect):
                while True:
                    message = await ws.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    data = message.get("bytes") or (message.get("text") or "").encode()
                    writer.write(data)
                    await writer.drain()

        async def to_browser() -> None:
            while chunk := await reader.read(65536):
                await ws.send_bytes(chunk)

        tasks = [asyncio.create_task(to_vnc()), asyncio.create_task(to_browser())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            with contextlib.suppress(Exception):
                await ws.close()

    return WebSocketRoute("/live/vnc", bridge)

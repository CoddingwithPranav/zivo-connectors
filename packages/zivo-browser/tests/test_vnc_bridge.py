"""The live view's real-time channel: single-use tickets and the WebSocket-to-VNC relay."""

from __future__ import annotations

import socketserver
import threading
from collections.abc import Iterator

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from zivo_browser.vnc_bridge import Tickets, vnc_route


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_ticket_single_use() -> None:
    tickets = Tickets()
    ticket = tickets.mint()
    assert len(ticket) >= 32
    assert tickets.take(ticket) is True
    assert tickets.take(ticket) is False


def test_ticket_expired() -> None:
    clock = FakeClock()
    tickets = Tickets(ttl=60, clock=clock)
    ticket = tickets.mint()
    clock.now += 61
    assert tickets.take(ticket) is False


def test_unknown_ticket_refused() -> None:
    assert Tickets().take("nope") is False


class Echo(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.sendall(b"RFB 003.008\n")
        while data := self.request.recv(4096):
            self.request.sendall(data.upper())


@pytest.fixture
def vnc() -> Iterator[int]:
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def test_bridge_relays_bytes(vnc: int) -> None:
    tickets = Tickets()
    app = Starlette(routes=[vnc_route(tickets, port=vnc)])
    with TestClient(app) as http, http.websocket_connect(f"/live/vnc?ticket={tickets.mint()}", subprotocols=["binary"]) as ws:
        assert ws.accepted_subprotocol == "binary"
        assert ws.receive_bytes() == b"RFB 003.008\n"
        ws.send_bytes(b"hello")
        assert ws.receive_bytes() == b"HELLO"


def test_bridge_refuses_bad_ticket_with_4401(vnc: int) -> None:
    app = Starlette(routes=[vnc_route(Tickets(), port=vnc)])
    with TestClient(app) as http, pytest.raises(WebSocketDisconnect) as info, http.websocket_connect("/live/vnc?ticket=bad") as ws:
        ws.receive_bytes()
    assert info.value.code == 4401


def test_bridge_reused_ticket_refused(vnc: int) -> None:
    tickets = Tickets()
    app = Starlette(routes=[vnc_route(tickets, port=vnc)])
    ticket = tickets.mint()
    with TestClient(app) as http:
        with http.websocket_connect(f"/live/vnc?ticket={ticket}") as ws:
            ws.receive_bytes()
        with pytest.raises(WebSocketDisconnect) as info, http.websocket_connect(f"/live/vnc?ticket={ticket}") as ws:
            ws.receive_bytes()
    assert info.value.code == 4401


def test_bridge_reports_vnc_down() -> None:
    tickets = Tickets()
    app = Starlette(routes=[vnc_route(tickets, port=1)])
    with TestClient(app) as http, pytest.raises(WebSocketDisconnect) as info, http.websocket_connect(f"/live/vnc?ticket={tickets.mint()}") as ws:
        ws.receive_bytes()
    assert info.value.code == 1011

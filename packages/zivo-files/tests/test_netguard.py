"""Server-side downloads refuse private addresses, including through redirects."""

from __future__ import annotations

import ipaddress
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from zivo_files.netguard import BlockedAddress, fetch


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.2:{self.server.server_address[1]}/file")
            self.end_headers()
            return
        body = b"hello world"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def only_127_0_0_1(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return str(ip) == "127.0.0.1"


async def test_fetch_downloads_allowed_address(server: str, tmp_path: Path) -> None:
    mime, size = await fetch(f"{server}/file", tmp_path / "f", max_bytes=1000, allowed=only_127_0_0_1)
    assert (mime, size) == ("text/plain", 11) and (tmp_path / "f").read_bytes() == b"hello world"


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:9/x", "http://localhost/x", "http://169.254.169.254/latest/meta-data/", "http://10.0.0.1/", "http://[::1]/"]
)
async def test_url_fetch_refuses_private(url: str, tmp_path: Path) -> None:
    with pytest.raises(BlockedAddress):
        await fetch(url, tmp_path / "f", max_bytes=1000)


async def test_redirect_to_private_refused(server: str, tmp_path: Path) -> None:
    with pytest.raises(BlockedAddress):
        await fetch(f"{server}/redirect", tmp_path / "f", max_bytes=1000, allowed=only_127_0_0_1)


async def test_size_limit(server: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="limit"):
        await fetch(f"{server}/file", tmp_path / "f", max_bytes=5, allowed=only_127_0_0_1)
    assert not (tmp_path / "f").exists()


async def test_only_http_schemes(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="http"):
        await fetch("file:///etc/passwd", tmp_path / "f", max_bytes=1000)

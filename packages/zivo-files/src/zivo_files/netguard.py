"""Server-side downloads that cannot be pointed at the server's own network (SSRF guard).

Every hop (the first URL and each redirect) is resolved, and the download is
refused unless every address it resolves to is public. The containers' egress
firewall (no private ranges, no cloud metadata) is the second layer.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

type IP = ipaddress.IPv4Address | ipaddress.IPv6Address
MAX_REDIRECTS = 5


class BlockedAddress(ValueError):
    """The URL points at a private, loopback, link-local or otherwise non-public address."""


def is_public(ip: IP) -> bool:
    return ip.is_global and not ip.is_multicast


async def _check_host(url: str, allowed: Callable[[IP], bool]) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"only http(s) URLs can be downloaded, not {parts.scheme or 'this'!r}")
    host = parts.hostname
    if not host:
        raise ValueError(f"no host in {url!r}")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"cannot resolve {host}: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not allowed(ip):
            raise BlockedAddress(f"refusing to download from {host}: it resolves to a non-public address ({ip})")


async def fetch(
    url: str, dest: Path, *, max_bytes: int, allowed: Callable[[IP], bool] = is_public, timeout: float = 600
) -> tuple[str, int]:
    """Download `url` to `dest`; returns (mime type, size). Removes `dest` on any failure."""
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(timeout, connect=15)) as http:
            current = url
            for _ in range(MAX_REDIRECTS + 1):
                await _check_host(current, allowed)
                async with http.stream("GET", current, headers={"User-Agent": "ZivoFiles/0.1"}) as response:
                    if response.is_redirect:
                        current = urljoin(current, response.headers.get("location", ""))
                        continue
                    if response.status_code >= 400:
                        raise ValueError(f"{url} answered HTTP {response.status_code}")
                    declared = int(response.headers.get("content-length") or 0)
                    if declared > max_bytes:
                        raise ValueError(f"{url} is {declared} bytes, over the {max_bytes} byte limit")
                    size = 0
                    with dest.open("wb") as fh:
                        async for chunk in response.aiter_bytes(1 << 20):
                            size += len(chunk)
                            if size > max_bytes:
                                raise ValueError(f"{url} is over the {max_bytes} byte limit")
                            fh.write(chunk)
                    mime = response.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
                    return mime, size
            raise ValueError(f"{url} redirected more than {MAX_REDIRECTS} times")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise

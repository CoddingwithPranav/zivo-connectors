from __future__ import annotations

import asyncio
import contextlib
import shutil
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from mcp import Client
from zivo_browser.app import BrowserConfig, build_server
from zivo_core.server import ConnectorSettings

from .site import Site

needs_firefox = pytest.mark.skipif(shutil.which("firefox") is None and shutil.which("firefox-esr") is None,
                                   reason="Firefox is not installed")


def make_config(home: Path, **overrides: object) -> BrowserConfig:
    """A local, unauthenticated browser connector config; overrides go to settings or browser options by name."""
    setting_names = {"public_url", "password", "token", "internal_token", "host", "port"}
    settings = ConnectorSettings(name="zivo-browser", title="Zivo Browser", scope="browser", home=home, host="127.0.0.1", port=8765,
                                 public_url=None, password=None, token=None, internal_token=None)
    settings = ConnectorSettings(**{**settings.__dict__, **{k: v for k, v in overrides.items() if k in setting_names}})
    options = {k: v for k, v in overrides.items() if k not in setting_names}
    return BrowserConfig(settings=settings, **options)  # type: ignore[arg-type]


@pytest.fixture(scope="session")
def site() -> Iterator[Site]:
    with Site() as s:
        yield s


@pytest.fixture(scope="session")
def home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("home")


@contextlib.asynccontextmanager
async def connected(server: object) -> AsyncIterator[Client]:
    """A Client held open by one task of its own.

    anyio cancel scopes must be exited by the task that entered them; pytest-asyncio
    sets a fixture up and tears it down in different tasks, so the client lives in a
    dedicated task and the fixture only signals it.
    """
    ready: asyncio.Future[Client] = asyncio.get_running_loop().create_future()
    done = asyncio.Event()

    async def hold() -> None:
        try:
            async with Client(server) as c:  # type: ignore[arg-type]
                ready.set_result(c)
                await done.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            raise

    task = asyncio.create_task(hold())
    try:
        yield await ready
    finally:
        done.set()
        await task


@pytest.fixture(scope="session")
async def client(home: Path) -> AsyncIterator[Client]:
    """One browser for the whole run, reached through a real MCP client session."""
    server, _ = build_server(make_config(home))
    async with connected(server) as c:
        yield c

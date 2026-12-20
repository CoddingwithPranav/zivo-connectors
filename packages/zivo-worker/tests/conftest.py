from __future__ import annotations

import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from zivo_core.internal import FilesClient
from zivo_files.internal_api import internal_routes
from zivo_files.store import Store

TOKEN = "i" * 32
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "files")


@pytest.fixture
async def files(store: Store) -> AsyncIterator[FilesClient]:
    client = FilesClient("http://files", TOKEN, transport=httpx.ASGITransport(app=Starlette(routes=internal_routes(store, TOKEN))))
    yield client
    await client.aclose()


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@pytest.fixture
def tone(tmp_path: Path, store: Store) -> str:
    """A 3 second 440 Hz tone, stored; returns its file id."""
    out = tmp_path / "tone.wav"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=3", str(out))
    return store.save_path("/in/tone.wav", out).id


@pytest.fixture
def clip(tmp_path: Path, store: Store) -> str:
    """A 3 second 320x240 test video with audio, stored; returns its file id."""
    out = tmp_path / "clip.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=3:size=320x240:rate=25",
        "-f",
        "lavfi",
        "-i",
        "sine=duration=3",
        "-shortest",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(out),
    )
    return store.save_path("/in/clip.mp4", out).id

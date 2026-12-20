"""Zivo Browser's job tools against a real Zivo Worker (real ffmpeg) and a real Zivo Files store."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import AsyncIterator

import httpx
import pytest
from mcp import Client
from starlette.applications import Starlette
from zivo_browser.app import build
from zivo_core.internal import FilesClient
from zivo_core.jobs import JobsClient
from zivo_files.internal_api import internal_routes
from zivo_files.store import Store
from zivo_worker.api import job_routes
from zivo_worker.app import OPS
from zivo_worker.jobs import JobStore, Runner

from .conftest import connected, make_config
from .test_browser import call

TOKEN = "i" * 32
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Store:
    return Store(tmp_path_factory.mktemp("jfiles"))


@pytest.fixture(scope="module")
async def jclient(store: Store, tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[Client]:
    def files() -> FilesClient:
        return FilesClient("http://files", TOKEN, transport=httpx.ASGITransport(app=Starlette(routes=internal_routes(store, TOKEN))))

    home = tmp_path_factory.mktemp("worker")
    runner = Runner(JobStore(home / "jobs.db"), files=files(), ops=OPS, scratch=home / "scratch")
    await runner.start()
    jobs = JobsClient("http://worker", TOKEN, transport=httpx.ASGITransport(app=Starlette(routes=job_routes(runner, TOKEN))))
    app = build(make_config(tmp_path_factory.mktemp("jb")), files=files(), jobs=jobs)
    async with connected(app.server) as c:
        yield c
    await app.session.close()
    await runner.stop()


@pytest.fixture(scope="module")
def clip(store: Store, tmp_path_factory: pytest.TempPathFactory) -> str:
    out = tmp_path_factory.mktemp("clip") / "clip.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                    "-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)], check=True)
    return store.save_path("/in/clip.mp4", out).id


@needs_ffmpeg
async def test_job_tools_are_listed(jclient: Client) -> None:
    names = {t.name for t in (await jclient.list_tools()).tools}
    assert {"speak", "transcribe", "media_convert", "media_info", "image_tools", "job"} <= names


@needs_ffmpeg
async def test_quick_job_returns_its_result(jclient: Client, clip: str, store: Store) -> None:
    text, _, error = await call(jclient, "media_info", file_id=clip, contact_sheet=True)
    assert not error, text
    assert "succeeded" in text and "320x240" in text
    sheet = re.search(r"\bf_[a-z2-7]{12}\b", text.split("Files:", 1)[1])
    assert sheet and store.get(sheet.group(0)).path == "/media/clip-sheet.jpg"


@needs_ffmpeg
async def test_media_convert_through_the_tool(jclient: Client, clip: str) -> None:
    text, _, error = await call(jclient, "media_convert", file_ids=[clip], operation="extract_audio")
    assert not error, text
    assert "/media/clip.mp3" in text


@needs_ffmpeg
async def test_long_job_returns_an_id_then_wait(jclient: Client, clip: str) -> None:
    text, _, error = await call(jclient, "media_convert", file_ids=[clip], operation="gif", wait=0)
    assert not error, text
    job_id = re.search(r"\bj_[0-9a-f]{12}\b", text).group(0)  # type: ignore[union-attr]
    assert "job" in text and "wait" in text
    done, _, error = await call(jclient, "job", action="wait", id=job_id, timeout=60)
    assert not error and "succeeded" in done and "/media/clip.gif" in done
    listing, _, _ = await call(jclient, "job", action="list")
    assert job_id in listing


@needs_ffmpeg
async def test_failed_job_is_an_error_with_the_reason(jclient: Client, store: Store) -> None:
    text_file = store.save("/in/n.txt", b"not media").id
    text, _, error = await call(jclient, "media_convert", file_ids=[text_file], operation="convert", to="mp3")
    assert error and "not a media file" in text


@needs_ffmpeg
async def test_bad_operation_rejected_before_queueing(jclient: Client, clip: str) -> None:
    _, _, error = await call(jclient, "media_convert", file_ids=[clip], operation="explode")
    assert error


async def test_jobs_explain_when_worker_missing(client: Client) -> None:
    text, _, error = await call(client, "speak", text="hello")
    assert error and "ZIVO_BROWSER_WORKER_URL" in text



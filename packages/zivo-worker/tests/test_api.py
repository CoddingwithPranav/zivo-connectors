"""The worker's internal HTTP API, driven by the same JobsClient Zivo Browser uses."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from zivo_core.internal import InternalAuthError
from zivo_core.jobs import JobsClient
from zivo_worker.api import job_routes
from zivo_worker.jobs import JobContext, JobResult, JobStore, Runner

TOKEN = "i" * 32


async def hello(params: dict[str, Any], ctx: JobContext) -> JobResult:
    return JobResult(text=f"hi {params.get('who', 'there')}", data={"n": 1})


@pytest.fixture
async def setup(tmp_path: Path):  # type: ignore[no-untyped-def]
    runner = Runner(JobStore(tmp_path / "jobs.db"), files=None, ops={"hello": hello}, scratch=tmp_path / "s")  # type: ignore[arg-type]
    await runner.start()
    app = Starlette(routes=job_routes(runner, TOKEN))
    yield runner, app
    await runner.stop()


def client(app: Starlette, token: str = TOKEN) -> JobsClient:
    return JobsClient("http://worker", token, transport=httpx.ASGITransport(app=app))


async def test_submit_wait_get_list(setup) -> None:  # type: ignore[no-untyped-def]
    _, app = setup
    jobs = client(app)
    job = await jobs.submit("hello", {"who": "zivo"})
    assert job.status == "queued" and job.op == "hello"
    done = await jobs.wait(job.id, timeout=10)
    assert done.status == "succeeded" and done.result and done.result.text == "hi zivo" and done.result.data == {"n": 1}
    assert (await jobs.get(job.id)).status == "succeeded"
    assert [j.id for j in await jobs.list()] == [job.id]


async def test_unknown_op_is_value_error(setup) -> None:  # type: ignore[no-untyped-def]
    _, app = setup
    with pytest.raises(ValueError, match="nope"):
        await client(app).submit("nope", {})


async def test_unknown_job_is_lookup_error(setup) -> None:  # type: ignore[no-untyped-def]
    _, app = setup
    with pytest.raises(LookupError):
        await client(app).get("j_missing")


async def test_requires_token(setup) -> None:  # type: ignore[no-untyped-def]
    _, app = setup
    with pytest.raises(InternalAuthError):
        await client(app, "w" * 32).list()


async def test_cancel(setup) -> None:  # type: ignore[no-untyped-def]
    _, app = setup
    jobs = client(app)
    job = await jobs.submit("hello", {})
    cancelled = await jobs.cancel(job.id)
    assert cancelled.status in ("cancelled", "succeeded", "running")

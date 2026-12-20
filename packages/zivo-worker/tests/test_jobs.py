"""Job lifecycle: queue, run one at a time, cancel (killing the process), survive restarts, wait with a timeout."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from zivo_worker.jobs import JobContext, JobResult, JobStore, Runner


async def quick(params: dict[str, Any], ctx: JobContext) -> JobResult:
    return JobResult(text=f"hello {params['who']}")


async def slow(params: dict[str, Any], ctx: JobContext) -> JobResult:
    await ctx.run([sys.executable, "-c", "import time; time.sleep(30)"])
    return JobResult(text="never")


async def broken(params: dict[str, Any], ctx: JobContext) -> JobResult:
    raise ValueError("bad input: no audio stream")


OPS = {"quick": quick, "slow": slow, "broken": broken}


def runner(tmp_path: Path) -> Runner:
    return Runner(JobStore(tmp_path / "jobs.db"), files=None, ops=OPS, scratch=tmp_path / "scratch")  # type: ignore[arg-type]


async def test_job_lifecycle(tmp_path: Path) -> None:
    r = runner(tmp_path)
    await r.start()
    try:
        job = r.submit("quick", {"who": "zivo"})
        assert job.status == "queued" and job.id.startswith("j_")
        done = await r.wait(job.id, timeout=10)
        assert done.status == "succeeded" and done.result is not None and done.result.text == "hello zivo"
        assert done.finished is not None and done.started is not None
    finally:
        await r.stop()


async def test_failed_job_keeps_the_message(tmp_path: Path) -> None:
    r = runner(tmp_path)
    await r.start()
    try:
        done = await r.wait(r.submit("broken", {}).id, timeout=10)
        assert done.status == "failed" and "no audio stream" in (done.error or "")
    finally:
        await r.stop()


async def test_unknown_operation_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="teleport"):
        runner(tmp_path).submit("teleport", {})


async def test_cancel_kills_process(tmp_path: Path) -> None:
    r = runner(tmp_path)
    await r.start()
    try:
        job = r.submit("slow", {})
        for _ in range(100):
            if r.store.get(job.id).status == "running" and r.running_pids():
                break
            await asyncio.sleep(0.05)
        pids = r.running_pids()
        assert pids
        assert r.cancel(job.id).status in ("cancelled", "running")
        done = await r.wait(job.id, timeout=10)
        assert done.status == "cancelled"
        await asyncio.sleep(0.2)
        for pid in pids:
            with pytest.raises(ProcessLookupError):
                import os

                os.kill(pid, 0)
    finally:
        await r.stop()


async def test_cancel_queued_job(tmp_path: Path) -> None:
    r = runner(tmp_path)
    await r.start()
    try:
        first = r.submit("slow", {})
        second = r.submit("quick", {"who": "x"})
        assert r.cancel(second.id).status == "cancelled"
        r.cancel(first.id)
        assert (await r.wait(second.id, timeout=5)).status == "cancelled"
    finally:
        await r.stop()


async def test_wait_timeout_returns_running(tmp_path: Path) -> None:
    r = runner(tmp_path)
    await r.start()
    try:
        job = r.submit("slow", {})
        partial = await r.wait(job.id, timeout=0.5)
        assert partial.status in ("queued", "running")
        r.cancel(job.id)
    finally:
        await r.stop()


async def test_restart_marks_running_failed(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs.db")
    job = store.create("quick", {"who": "a"})
    store.set_running(job.id)
    queued = store.create("quick", {"who": "b"})
    r = Runner(JobStore(tmp_path / "jobs.db"), files=None, ops=OPS, scratch=tmp_path / "s")  # type: ignore[arg-type]
    await r.start()
    try:
        crashed = r.store.get(job.id)
        assert crashed.status == "failed" and "restarted" in (crashed.error or "")
        assert (await r.wait(queued.id, timeout=10)).status == "succeeded"  # queued work still runs
    finally:
        await r.stop()


async def test_list_newest_first(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs.db")
    a = store.create("quick", {})
    b = store.create("quick", {})
    assert [j.id for j in store.list(10)] == [b.id, a.id]


async def test_one_job_at_a_time(tmp_path: Path) -> None:
    r = runner(tmp_path)
    await r.start()
    try:
        first = r.submit("slow", {})
        second = r.submit("quick", {"who": "y"})
        await asyncio.sleep(0.5)
        assert r.store.get(second.id).status == "queued"
        r.cancel(first.id)
        assert (await r.wait(second.id, timeout=10)).status == "succeeded"
    finally:
        await r.stop()

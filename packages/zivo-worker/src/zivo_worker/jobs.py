"""The job queue: jobs persist in SQLite and run one at a time; each heavy step is a child process.

Running a step as its own process group means cancelling really stops it
(the whole group is killed) and the memory a model used is freed afterwards.
A job that was running when the worker stopped is marked failed on start, so
nobody waits on it forever.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zivo_core.internal import FilesClient
from zivo_core.jobs import Job, JobResult

log = logging.getLogger(__name__)

__all__ = ["Job", "JobContext", "JobResult", "JobStore", "Op", "Runner"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, op TEXT NOT NULL, params TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL,
    started REAL, finished REAL, error TEXT, progress TEXT, result TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created);
"""
STEP_TIMEOUT = 3 * 3600


@dataclass
class JobContext:
    job_id: str
    workdir: Path
    files: FilesClient
    processes: set[asyncio.subprocess.Process] = field(default_factory=set)
    on_progress: Callable[[str], None] | None = None

    def progress(self, text: str) -> None:
        if self.on_progress:
            self.on_progress(text)

    async def run(self, args: Sequence[str], *, timeout: float = STEP_TIMEOUT, env: dict[str, str] | None = None) -> str:
        """Run a command in its own process group; returns stdout. A non-zero exit raises ValueError with the error output."""
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            cwd=self.workdir,
            start_new_session=True,
            env={**os.environ, **(env or {})},
        )
        self.processes.add(proc)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
        except BaseException:
            kill_group(proc)
            raise
        finally:
            self.processes.discard(proc)
        if proc.returncode != 0:
            tail = stderr.decode(errors="replace").strip().splitlines()[-6:]
            raise ValueError(f"{Path(args[0]).name} failed: " + (" | ".join(tail) or f"exit code {proc.returncode}"))
        return stdout.decode(errors="replace")


def kill_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)


type Op = Callable[[dict[str, Any], JobContext], Coroutine[Any, Any, JobResult]]


class JobStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def _exec(self, sql: str, args: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, tuple(args)).fetchall()

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"],
            op=row["op"],
            params=json.loads(row["params"]),
            status=row["status"],
            created=row["created"],
            started=row["started"],
            finished=row["finished"],
            error=row["error"],
            progress=row["progress"],
            result=JobResult.model_validate_json(row["result"]) if row["result"] else None,
        )

    def create(self, op: str, params: dict[str, Any]) -> Job:
        job_id = "j_" + secrets.token_hex(6)
        self._exec(
            "INSERT INTO jobs (id, op, params, status, created) VALUES (?, ?, ?, 'queued', ?)",
            (job_id, op, json.dumps(params), time.time()),
        )
        return self.get(job_id)

    def get(self, job_id: str) -> Job:
        rows = self._exec("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if not rows:
            raise LookupError(f"no job {job_id!r}")
        return self._job(rows[0])

    def list(self, limit: int = 20) -> list[Job]:
        return [self._job(r) for r in self._exec("SELECT * FROM jobs ORDER BY created DESC, rowid DESC LIMIT ?", (limit,))]

    def next_queued(self) -> Job | None:
        rows = self._exec("SELECT * FROM jobs WHERE status = 'queued' ORDER BY created, rowid LIMIT 1")
        return self._job(rows[0]) if rows else None

    def set_running(self, job_id: str) -> None:
        self._exec("UPDATE jobs SET status = 'running', started = ? WHERE id = ?", (time.time(), job_id))

    def set_progress(self, job_id: str, text: str) -> None:
        self._exec("UPDATE jobs SET progress = ? WHERE id = ?", (text[:300], job_id))

    def finish(self, job_id: str, status: str, *, result: JobResult | None = None, error: str | None = None) -> None:
        self._exec(
            "UPDATE jobs SET status = ?, finished = ?, result = ?, error = ? WHERE id = ?",
            (status, time.time(), result.model_dump_json() if result else None, error, job_id),
        )

    def fail_running(self, message: str) -> int:
        rows = self._exec("SELECT id FROM jobs WHERE status = 'running'")
        for row in rows:
            self.finish(row["id"], "failed", error=message)
        return len(rows)


class Runner:
    def __init__(self, store: JobStore, *, files: FilesClient, ops: dict[str, Op], scratch: Path) -> None:
        self.store = store
        self.files = files
        self.ops = ops
        self.scratch = scratch
        self._wake = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._current: tuple[str, JobContext, asyncio.Task[JobResult]] | None = None
        self._cancelling: str | None = None

    async def start(self) -> None:
        self.scratch.mkdir(parents=True, exist_ok=True)
        crashed = self.store.fail_running("worker restarted while this job was running; submit it again")
        if crashed:
            log.warning("marked %d interrupted job(s) failed", crashed)
        self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._current:
            for proc in list(self._current[1].processes):
                kill_group(proc)
            self._current[2].cancel()
        if self._loop_task:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task

    def submit(self, op: str, params: dict[str, Any]) -> Job:
        if op not in self.ops:
            raise ValueError(f"unknown operation {op!r}; available: {', '.join(sorted(self.ops))}")
        job = self.store.create(op, params)
        self._wake.set()
        return job

    def running_pids(self) -> list[int]:
        return [p.pid for p in self._current[1].processes] if self._current else []

    def cancel(self, job_id: str) -> Job:
        job = self.store.get(job_id)
        if job.status == "queued":
            self.store.finish(job_id, "cancelled", error="cancelled before it started")
        elif job.status == "running" and self._current and self._current[0] == job_id:
            self._cancelling = job_id
            for proc in list(self._current[1].processes):
                kill_group(proc)
            self._current[2].cancel()
        return self.store.get(job_id)

    async def wait(self, job_id: str, timeout: float) -> Job:
        deadline = time.monotonic() + timeout
        while True:
            job = self.store.get(job_id)
            if job.done or time.monotonic() >= deadline:
                return job
            await asyncio.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    async def _loop(self) -> None:
        while True:
            job = self.store.next_queued()
            if job is None:
                self._wake.clear()
                await self._wake.wait()
                continue
            await self._execute(job)

    async def _execute(self, job: Job) -> None:
        workdir = self.scratch / job.id
        workdir.mkdir(parents=True, exist_ok=True)
        ctx = JobContext(job.id, workdir, self.files, on_progress=lambda text: self.store.set_progress(job.id, text))
        self.store.set_running(job.id)
        task = asyncio.create_task(self.ops[job.op](job.params, ctx))
        self._current = (job.id, ctx, task)
        try:
            result = await task
            self.store.finish(job.id, "succeeded", result=result)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if self._cancelling == job.id and not (current and current.cancelling()):
                self.store.finish(job.id, "cancelled", error="cancelled while running")
            else:
                self.store.finish(job.id, "failed", error="worker stopped while this job was running; submit it again")
                raise
        except Exception as exc:
            log.info("job %s (%s) failed: %s", job.id, job.op, exc)
            self.store.finish(job.id, "failed", error=str(exc) or type(exc).__name__)
        finally:
            self._current = None
            self._cancelling = None
            shutil.rmtree(workdir, ignore_errors=True)

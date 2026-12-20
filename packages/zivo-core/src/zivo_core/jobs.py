"""Jobs: the shape shared by Zivo Worker (which runs them) and Zivo Browser (which offers them as tools)."""

from __future__ import annotations

from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from .internal import FileMeta, InternalAuthError

Status = Literal["queued", "running", "succeeded", "failed", "cancelled"]
TERMINAL = ("succeeded", "failed", "cancelled")


class JobResult(BaseModel):
    files: list[FileMeta] = Field(default_factory=list)
    text: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class Job(BaseModel):
    id: str
    op: str
    params: dict[str, Any]
    status: Status
    created: float
    started: float | None = None
    finished: float | None = None
    error: str | None = None
    progress: str | None = None
    result: JobResult | None = None

    @property
    def done(self) -> bool:
        return self.status in TERMINAL


class JobsClient:
    """Submit and follow jobs on Zivo Worker over the private network."""

    def __init__(self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers={"Authorization": f"Bearer {token}"}, transport=transport, timeout=120
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def _check(self, response: httpx.Response, what: str = "") -> None:
        if response.status_code in (401, 403):
            raise InternalAuthError("Zivo Worker refused the internal token (ZIVO_INTERNAL_TOKEN differs between services)")
        if response.status_code == 404:
            raise LookupError(f"no job {what} (job action=list shows recent jobs)")
        if response.status_code == 400:
            raise ValueError(response.json().get("error", response.text))
        if response.status_code >= 400:
            raise RuntimeError(f"Zivo Worker answered {response.status_code}: {response.text[:300]}")

    async def submit(self, op: str, params: dict[str, Any]) -> Job:
        response = await self._http.post("/jobs", json={"op": op, "params": params})
        self._check(response)
        return Job.model_validate(response.json())

    async def get(self, job_id: str) -> Job:
        response = await self._http.get(f"/jobs/{job_id}")
        self._check(response, job_id)
        return Job.model_validate(response.json())

    async def wait(self, job_id: str, timeout: float) -> Job:
        response = await self._http.get(f"/jobs/{job_id}/wait", params={"timeout": timeout}, timeout=timeout + 30)
        self._check(response, job_id)
        return Job.model_validate(response.json())

    async def cancel(self, job_id: str) -> Job:
        response = await self._http.post(f"/jobs/{job_id}/cancel")
        self._check(response, job_id)
        return Job.model_validate(response.json())

    async def list(self, limit: int = 20) -> list[Job]:
        response = await self._http.get("/jobs", params={"limit": limit})
        self._check(response)
        return [Job.model_validate(j) for j in response.json()]

"""The worker's internal HTTP API (private docker network only, bearer ZIVO_INTERNAL_TOKEN)."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route
from zivo_core.internal import InternalAuthError, check_internal

from .jobs import Runner

MAX_WAIT = 90.0


def job_routes(runner: Runner, token: str) -> list[BaseRoute]:
    def guard(request: Request) -> Response | None:
        try:
            check_internal(request, token)
        except InternalAuthError as exc:
            return JSONResponse({"error": str(exc)}, status_code=401)
        return None

    def found(job_id: str) -> Response:
        try:
            return JSONResponse(runner.store.get(job_id).model_dump())
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def submit(request: Request) -> Response:
        if (denied := guard(request)) is not None:
            return denied
        body = await request.json()
        try:
            job = runner.submit(str(body.get("op", "")), dict(body.get("params") or {}))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(job.model_dump(), status_code=201)

    async def listing(request: Request) -> Response:
        if (denied := guard(request)) is not None:
            return denied
        limit = max(1, min(100, int(request.query_params.get("limit", 20))))
        return JSONResponse([j.model_dump() for j in runner.store.list(limit)])

    async def get(request: Request) -> Response:
        return guard(request) or found(request.path_params["id"])

    async def wait(request: Request) -> Response:
        if (denied := guard(request)) is not None:
            return denied
        timeout = max(0.0, min(MAX_WAIT, float(request.query_params.get("timeout", 30))))
        try:
            job = await runner.wait(request.path_params["id"], timeout)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse(job.model_dump())

    async def cancel(request: Request) -> Response:
        if (denied := guard(request)) is not None:
            return denied
        try:
            return JSONResponse(runner.cancel(request.path_params["id"]).model_dump())
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    return [
        Route("/jobs", submit, methods=["POST"]),
        Route("/jobs", listing, methods=["GET"]),
        Route("/jobs/{id:str}", get, methods=["GET"]),
        Route("/jobs/{id:str}/wait", wait, methods=["GET"]),
        Route("/jobs/{id:str}/cancel", cancel, methods=["POST"]),
    ]

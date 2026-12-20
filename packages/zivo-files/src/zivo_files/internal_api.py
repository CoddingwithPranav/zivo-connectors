"""Internal routes for Browser and Worker (private docker network only; nginx blocks `/internal/`)."""

from __future__ import annotations

import json

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import BaseRoute, Route
from zivo_core.internal import InternalAuthError, check_internal

from .store import Store


def internal_routes(store: Store, token: str) -> list[BaseRoute]:
    def guard(request: Request) -> Response | None:
        try:
            check_internal(request, token)
        except InternalAuthError as exc:
            return JSONResponse({"error": str(exc)}, status_code=401)
        return None

    async def put(request: Request) -> Response:
        if (denied := guard(request)) is not None:
            return denied
        try:
            tags = json.loads(request.query_params.get("tags", "[]"))
            meta = await store.save_stream(
                request.query_params.get("path", ""),
                request.stream(),
                mime=request.query_params.get("mime"),
                tags=tags,
                unique=request.query_params.get("unique") == "1",
            )
        except (ValueError, FileExistsError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(meta.model_dump(), status_code=201)

    async def get(request: Request) -> Response:
        if (denied := guard(request)) is not None:
            return denied
        try:
            meta = store.get(request.path_params["id"])
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return FileResponse(store.blob_path(meta.id), media_type=meta.mime or "application/octet-stream")

    async def meta(request: Request) -> Response:
        if (denied := guard(request)) is not None:
            return denied
        try:
            return JSONResponse(store.get(request.path_params["id"]).model_dump())
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    return [
        Route("/internal/files", put, methods=["POST"]),
        Route("/internal/files/{id:str}/meta", meta, methods=["GET"]),
        Route("/internal/files/{id:str}", get, methods=["GET"]),
    ]

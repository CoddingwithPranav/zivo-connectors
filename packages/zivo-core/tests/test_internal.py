"""The internal service API: bearer check and the Files client both sides agree on."""

from __future__ import annotations

import json

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from zivo_core.internal import FileMeta, FilesClient, InternalAuthError, check_internal

TOKEN = "t" * 32
META = {
    "id": "f_abc",
    "path": "/audio/a.wav",
    "name": "a.wav",
    "size": 3,
    "mime": "audio/wav",
    "sha256": "x",
    "tags": ["tts"],
    "created": 1.0,
    "modified": 1.0,
}


def fake_files() -> Starlette:
    async def put(request: Request) -> Response:
        check_internal(request, TOKEN)
        body = await request.body()
        meta = {
            **META,
            "path": request.query_params["path"],
            "size": len(body),
            "mime": request.query_params.get("mime"),
            "tags": json.loads(request.query_params.get("tags", "[]")),
        }
        return JSONResponse(meta, status_code=201)

    async def get(request: Request) -> Response:
        check_internal(request, TOKEN)
        return Response(b"abc", media_type="audio/wav")

    async def meta(request: Request) -> Response:
        check_internal(request, TOKEN)
        if request.path_params["id"] != "f_abc":
            return JSONResponse({"error": "no such file"}, status_code=404)
        return JSONResponse(META)

    return Starlette(
        routes=[
            Route("/internal/files", put, methods=["POST"]),
            Route("/internal/files/{id}", get),
            Route("/internal/files/{id}/meta", meta),
        ]
    )


def client(token: str = TOKEN) -> FilesClient:
    return FilesClient("http://files", token, transport=httpx.ASGITransport(app=fake_files()))


async def test_put_sends_path_mime_tags_and_body() -> None:
    meta = await client().put("/audio/a.wav", b"hello", mime="audio/wav", tags=["tts"])
    assert isinstance(meta, FileMeta)
    assert (meta.path, meta.size, meta.mime, meta.tags) == ("/audio/a.wav", 5, "audio/wav", ["tts"])


async def test_get_returns_bytes() -> None:
    assert await client().get("f_abc") == b"abc"


async def test_meta_missing_raises_lookup_error() -> None:
    with pytest.raises(LookupError, match="f_nope"):
        await client().meta("f_nope")


async def test_wrong_token_is_refused() -> None:
    with pytest.raises(InternalAuthError):
        await client("w" * 32).get("f_abc")


def test_check_internal_rejects_missing_header() -> None:
    from starlette.datastructures import Headers

    class Fake:
        headers = Headers({})

    with pytest.raises(InternalAuthError):
        check_internal(Fake(), TOKEN)  # type: ignore[arg-type]

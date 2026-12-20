"""The internal API between Zivo services, on the private docker network only.

Files owns storage; Browser and Worker store and fetch files through it with a
shared bearer token (`ZIVO_INTERNAL_TOKEN`). nginx never forwards `/internal/`.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
from pydantic import BaseModel
from starlette.requests import HTTPConnection


class InternalAuthError(PermissionError):
    """The caller did not present the internal token."""


class FileMeta(BaseModel):
    id: str
    path: str
    name: str
    size: int
    mime: str | None = None
    sha256: str
    tags: list[str] = []
    created: float
    modified: float


def check_internal(request: HTTPConnection, token: str) -> None:
    """Raise `InternalAuthError` unless the request carries `Authorization: Bearer <token>`."""
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not token or not hmac.compare_digest(value.encode(), token.encode()):
        raise InternalAuthError("internal token missing or wrong")


class FilesClient:
    """Store and fetch files in Zivo Files from another service."""

    def __init__(self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 120) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers={"Authorization": f"Bearer {token}"}, transport=transport, timeout=timeout
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def _raise(self, response: httpx.Response, what: str) -> None:
        if response.status_code in (401, 403):
            raise InternalAuthError("Zivo Files refused the internal token (ZIVO_INTERNAL_TOKEN differs between services)")
        if response.status_code == 404:
            raise LookupError(f"no file {what} in Zivo Files")
        if response.status_code >= 400:
            detail = response.text[:300]
            raise RuntimeError(f"Zivo Files answered {response.status_code}: {detail}")

    async def put(
        self,
        path: str,
        data: bytes | AsyncIterator[bytes],
        *,
        mime: str | None = None,
        tags: list[str] | None = None,
        unique: bool = False,
    ) -> FileMeta:
        """Store data at path. unique=True never replaces an existing file: Files picks name-2.ext and so on."""
        params = {"path": path, "tags": json.dumps(tags or [])}
        if unique:
            params["unique"] = "1"
        if mime:
            params["mime"] = mime
        response = await self._http.post("/internal/files", params=params, content=data)
        self._raise(response, path)
        return FileMeta.model_validate(response.json())

    async def put_file(
        self, path: str, source: Path, *, mime: str | None = None, tags: list[str] | None = None, unique: bool = False
    ) -> FileMeta:
        async def chunks() -> AsyncIterator[bytes]:
            with source.open("rb") as fh:
                while chunk := fh.read(1 << 20):
                    yield chunk

        return await self.put(path, chunks(), mime=mime, tags=tags, unique=unique)

    async def meta(self, file_id: str) -> FileMeta:
        response = await self._http.get(f"/internal/files/{file_id}/meta")
        self._raise(response, file_id)
        return FileMeta.model_validate(response.json())

    async def get(self, file_id: str) -> bytes:
        response = await self._http.get(f"/internal/files/{file_id}")
        self._raise(response, file_id)
        return response.content

    async def download(self, file_id: str, dest: Path) -> FileMeta:
        meta = await self.meta(file_id)
        async with self._http.stream("GET", f"/internal/files/{file_id}") as response:
            if response.status_code >= 400:
                await response.aread()
            self._raise(response, file_id)
            with dest.open("wb") as fh:
                async for chunk in response.aiter_bytes(1 << 20):
                    fh.write(chunk)
        return meta

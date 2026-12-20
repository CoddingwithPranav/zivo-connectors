"""The internal API, exercised through the same FilesClient Browser and Worker use."""

from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette
from zivo_core.internal import FilesClient, InternalAuthError
from zivo_files.internal_api import internal_routes
from zivo_files.store import Store

TOKEN = "i" * 32


def client(store: Store, token: str = TOKEN) -> FilesClient:
    app = Starlette(routes=internal_routes(store, TOKEN))
    return FilesClient("http://files", token, transport=httpx.ASGITransport(app=app))


async def test_put_get_meta_roundtrip(store: Store) -> None:
    files = client(store)
    meta = await files.put("/audio/hi.wav", b"RIFFdata", mime="audio/wav", tags=["tts"])
    assert meta.path == "/audio/hi.wav" and meta.size == 8 and meta.mime == "audio/wav" and meta.tags == ["tts"]
    assert await files.get(meta.id) == b"RIFFdata"
    assert (await files.meta(meta.id)).sha256 == meta.sha256


async def test_put_streamed(store: Store, tmp_path) -> None:  # type: ignore[no-untyped-def]
    source = tmp_path / "big.bin"
    source.write_bytes(b"z" * 3_000_000)
    meta = await client(store).put_file("/big.bin", source)
    assert meta.size == 3_000_000


async def test_download_to_path(store: Store, tmp_path) -> None:  # type: ignore[no-untyped-def]
    meta = store.save("/d.txt", b"download me")
    await client(store).download(meta.id, tmp_path / "out")
    assert (tmp_path / "out").read_bytes() == b"download me"


async def test_internal_requires_token(store: Store) -> None:
    with pytest.raises(InternalAuthError):
        await client(store, "w" * 32).put("/x.txt", b"x")


async def test_missing_file_is_lookup_error(store: Store) -> None:
    with pytest.raises(LookupError):
        await client(store).meta("f_missing")


async def test_upload_unique_picks_a_free_name(store: Store) -> None:
    files = client(store)
    a = await files.put("/u/report.txt", b"one")
    b = await files.put("/u/report.txt", b"two", unique=True)
    c = await files.put("/u/report.txt", b"three", unique=True)
    assert (b.path, c.path) == ("/u/report-2.txt", "/u/report-3.txt")
    assert store.get(a.id).sha256 == a.sha256 and len({a.id, b.id, c.id}) == 3

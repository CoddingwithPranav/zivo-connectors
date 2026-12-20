"""Public share links: capability ids, expiry, download limits, passwords, safe serving."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from zivo_files.share import share_routes
from zivo_files.store import Shares, Store

PUBLIC = "https://files.example.com"


@pytest.fixture
def http(store: Store, shares: Shares) -> TestClient:
    return TestClient(Starlette(routes=share_routes(store, shares)), base_url=PUBLIC)


def token_of(url: str) -> str:
    assert url.startswith(f"{PUBLIC}/s/")
    return url.rsplit("/", 1)[1]


def test_share_serves_the_file(store: Store, shares: Shares, http: TestClient) -> None:
    meta = store.save("/img/a.png", b"\x89PNG....")
    share = shares.create(meta.id)
    assert len(token_of(share.url)) >= 22
    response = http.get(f"/s/{token_of(share.url)}")
    assert response.status_code == 200 and response.content == b"\x89PNG...."
    assert response.headers["content-type"] == "image/png"
    assert response.headers["content-disposition"].startswith("inline")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]


def test_share_token_not_stored_in_clear(store: Store, shares: Shares) -> None:
    share = shares.create(store.save("/a.txt", b"x").id)
    assert token_of(share.url).encode() not in store.db_path.read_bytes()


def test_unknown_token_404(http: TestClient) -> None:
    assert http.get("/s/AAAAAAAAAAAAAAAAAAAAAA").status_code == 404


def test_share_expired_404(store: Store, shares: Shares, http: TestClient) -> None:
    share = shares.create(store.save("/a.txt", b"x").id, expires_in=timedelta(seconds=1))
    time.sleep(1.1)
    assert http.get(f"/s/{token_of(share.url)}").status_code == 404


def test_share_max_downloads(store: Store, shares: Shares, http: TestClient) -> None:
    share = shares.create(store.save("/a.txt", b"x").id, max_downloads=2)
    path = f"/s/{token_of(share.url)}"
    assert http.get(path).status_code == 200
    assert http.get(path).status_code == 200
    assert http.get(path).status_code == 404


def test_share_password(store: Store, shares: Shares, http: TestClient) -> None:
    share = shares.create(store.save("/secret.txt", b"s3").id, password="open sesame")
    path = f"/s/{token_of(share.url)}"
    form = http.get(path)
    assert form.status_code == 401 and "password" in form.text.lower() and b"s3" not in form.content
    assert http.post(path, data={"password": "wrong"}).status_code == 401
    ok = http.post(path, data={"password": "open sesame"})
    assert ok.status_code == 200 and ok.content == b"s3"


def test_share_after_delete_404(store: Store, shares: Shares, http: TestClient) -> None:
    meta = store.save("/a.txt", b"x")
    share = shares.create(meta.id)
    store.delete(meta.id)
    shares.revoke(file_id=meta.id)
    assert http.get(f"/s/{token_of(share.url)}").status_code == 404


def test_share_survives_overwrite_and_move(store: Store, shares: Shares, http: TestClient) -> None:
    meta = store.save("/a.txt", b"one")
    share = shares.create(meta.id)
    store.save("/a.txt", b"two")
    store.move(meta.id, "/b/a.txt")
    assert http.get(f"/s/{token_of(share.url)}").content == b"two"


def test_revoked_404(store: Store, shares: Shares, http: TestClient) -> None:
    share = shares.create(store.save("/a.txt", b"x").id)
    assert shares.revoke(handle=share.handle) == 1
    assert http.get(f"/s/{token_of(share.url)}").status_code == 404


@pytest.mark.parametrize(("name", "body"), [("page.html", b"<script>alert(1)</script>"), ("x.svg", b"<svg onload=alert(1)>")])
def test_share_html_is_attachment_and_sandboxed(store: Store, shares: Shares, http: TestClient, name: str, body: bytes) -> None:
    share = shares.create(store.save(f"/{name}", body).id)
    response = http.get(f"/s/{token_of(share.url)}")
    assert response.headers["content-disposition"].startswith("attachment")
    assert "sandbox" in response.headers["content-security-policy"]


def test_range_request(store: Store, shares: Shares, http: TestClient) -> None:
    share = shares.create(store.save("/v.mp4", bytes(range(100))).id)
    response = http.get(f"/s/{token_of(share.url)}", headers={"Range": "bytes=10-19"})
    assert response.status_code == 206 and response.content == bytes(range(10, 20))


def test_list_shows_live_links(store: Store, shares: Shares) -> None:
    meta = store.save("/a.txt", b"x")
    shares.create(meta.id, max_downloads=5)
    listed = shares.list()
    assert len(listed) == 1 and listed[0].file_id == meta.id and listed[0].max_downloads == 5


def test_head_does_not_count_as_download(store: Store, shares: Shares, http: TestClient) -> None:
    share = shares.create(store.save("/a.txt", b"x").id, max_downloads=1)
    path = f"/s/{token_of(share.url)}"
    assert http.head(path).status_code == 200
    assert http.get(path).status_code == 200

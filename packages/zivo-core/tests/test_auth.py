"""The OAuth flow claude.ai runs against a Zivo connector, end to end over HTTP."""

from __future__ import annotations

import base64
import hashlib
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient
from zivo_core.server import ConnectorSettings, build_mcp, http_app

PUBLIC = "https://files.example.com"
PASSWORD = "correct horse battery staple"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"}


def settings(home: Path, **overrides: object) -> ConnectorSettings:
    values: dict[str, object] = {
        "name": "zivo-test",
        "title": "Zivo Test",
        "scope": "test",
        "home": home,
        "host": "127.0.0.1",
        "port": 8766,
        "public_url": PUBLIC,
        "password": PASSWORD,
        "token": None,
        "internal_token": None,
    }
    values.update(overrides)
    return ConnectorSettings(**values)  # type: ignore[arg-type]


def make_app(config: ConnectorSettings) -> TestClient:
    server = build_mcp(config, instructions="test", description="test connector")
    return TestClient(http_app(server, config), base_url=PUBLIC)


@pytest.fixture
def http(tmp_path: Path) -> TestClient:
    with make_app(settings(tmp_path)) as client:
        yield client


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register(http: TestClient) -> str:
    response = http.post(
        "/register",
        json={
            "redirect_uris": [REDIRECT],
            "client_name": "Claude",
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def authorize(http: TestClient, client_id: str, challenge: str) -> str:
    response = http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "resource": f"{PUBLIC}/mcp",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(f"{PUBLIC}/login?pending=")
    return parse_qs(urlsplit(location).query)["pending"][0]


def test_unauthenticated_mcp_points_to_the_resource_metadata(http: TestClient) -> None:
    response = http.post("/mcp", json=INIT, headers=MCP_HEADERS)
    assert response.status_code == 401
    assert "resource_metadata=" in response.headers["www-authenticate"]


def test_discovery_metadata_matches_what_claude_needs(http: TestClient) -> None:
    resource = http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == f"{PUBLIC}/mcp"
    assert resource["authorization_servers"][0].rstrip("/") == PUBLIC
    meta = http.get("/.well-known/oauth-authorization-server").json()
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["registration_endpoint"].endswith("/register")
    assert http.get("/health").json()["ok"] is True


def test_full_flow_password_then_tokens_then_mcp_then_refresh(http: TestClient) -> None:
    client_id = register(http)
    verifier, challenge = pkce()
    pending = authorize(http, client_id, challenge)

    page = http.get("/login", params={"pending": pending})
    assert page.status_code == 200 and "Owner password" in page.text and page.headers["x-frame-options"] == "DENY"

    wrong = http.post("/login", data={"pending": pending, "password": "nope"}, follow_redirects=False)
    assert wrong.status_code == 200 and "Wrong password" in wrong.text

    right = http.post("/login", data={"pending": pending, "password": PASSWORD}, follow_redirects=False)
    assert right.status_code == 302
    callback = urlsplit(right.headers["location"])
    assert f"{callback.scheme}://{callback.netloc}{callback.path}" == REDIRECT
    query = parse_qs(callback.query)
    assert query["state"] == ["xyz"]

    token = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
            "resource": f"{PUBLIC}/mcp",
        },
    )
    assert token.status_code == 200, token.text
    tokens = token.json()
    assert tokens["refresh_token"] and tokens["expires_in"] > 0

    ok = http.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"})
    assert ok.status_code == 200, ok.text
    assert "zivo-test" in ok.text

    reused = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
        },
    )
    assert reused.status_code == 400

    refreshed = http.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["refresh_token"] != tokens["refresh_token"]  # rotated
    again = http.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id})
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"


def test_tokens_survive_a_restart(tmp_path: Path) -> None:
    config = settings(tmp_path)

    def app() -> TestClient:
        return make_app(config)

    with app() as http:
        client_id = register(http)
        verifier, challenge = pkce()
        pending = authorize(http, client_id, challenge)
        code = parse_qs(
            urlsplit(http.post("/login", data={"pending": pending, "password": PASSWORD}, follow_redirects=False).headers["location"]).query
        )["code"][0]
        access = http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        ).json()["access_token"]
    assert (tmp_path / "auth.json").stat().st_mode & 0o777 == 0o600
    assert access not in (tmp_path / "auth.json").read_text()  # stored hashed
    with app() as http:
        ok = http.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {access}"})
        assert ok.status_code == 200


def test_static_token_works_alongside_oauth(tmp_path: Path) -> None:
    token = secrets.token_urlsafe(32)
    with make_app(settings(tmp_path, token=token)) as http:
        assert http.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"}).status_code == 200
        assert http.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": "Bearer wrong"}).status_code == 401


def test_unknown_host_header_is_refused(http: TestClient) -> None:
    response = http.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Host": "evil.example"})
    assert response.status_code in (401, 403, 421)


def test_expired_login_link_is_refused(http: TestClient) -> None:
    assert http.get("/login", params={"pending": "nope"}).status_code == 400
    assert http.post("/login", data={"pending": "nope", "password": PASSWORD}).status_code == 400


def test_wrong_password_lockout_after_ten_failures(http: TestClient) -> None:
    client_id = register(http)
    pending = authorize(http, client_id, pkce()[1])
    for _ in range(10):
        http.post("/login", data={"pending": pending, "password": "wrong"}, follow_redirects=False)
    locked = http.post("/login", data={"pending": pending, "password": PASSWORD}, follow_redirects=False)
    assert locked.status_code == 429


def test_login_page_names_the_connector(http: TestClient) -> None:
    pending = authorize(http, register(http), pkce()[1])
    assert "Zivo Test" in http.get("/login", params={"pending": pending}).text


def test_scopes_are_the_connectors_scope(http: TestClient) -> None:
    meta = http.get("/.well-known/oauth-authorization-server").json()
    assert meta["scopes_supported"] == ["test"]

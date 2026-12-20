"""Single-owner OAuth 2.1 for a Zivo connector: one password, many clients.

claude.ai connects to a remote MCP server through OAuth (dynamic client
registration + PKCE). This provider is the whole authorization server for one
person: any client may *register*, but nothing gets a token until the owner
types `ZIVO_OWNER_PASSWORD` on the `/login` page this server serves.

A static bearer token (`ZIVO_ACCESS_TOKEN`) is also accepted, for clients that
send a header instead of doing OAuth (Claude Code, scripts).

State (clients, refresh tokens, access tokens) persists in `<home>/auth.json`
so a restart does not sign Claude out. Tokens are stored as SHA-256 hashes;
the file is written 0600.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    IdentityAssertionParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

ACCESS_TTL = 24 * 3600  # a day; the client refreshes silently
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 600


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class OwnerAuthProvider:
    """`OAuthAuthorizationServerProvider` for a single owner who proves themselves with a password."""

    def __init__(self, home: Path, public_url: str, password: str, static_token: str | None = None, *, scope: str, product: str) -> None:
        if len(password) < 16:
            raise ValueError("ZIVO_OWNER_PASSWORD must be at least 16 characters")
        self.scope = scope
        self.product = product
        self.path = home / "auth.json"
        self.public_url = public_url.rstrip("/")
        self._password = password
        self._static = _hash(static_token) if static_token else None
        self._pending: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._failures: list[float] = []
        self._state = self._load()

    # -- persistence ---------------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        state: dict[str, Any] = {"clients": {}, "access": {}, "refresh": {}}
        if self.path.exists():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                state.update(json.loads(self.path.read_text()))
        return state

    def _save(self) -> None:
        now = time.time()
        for kind in ("access", "refresh"):
            self._state[kind] = {k: v for k, v in self._state[kind].items() if (v.get("expires_at") or now + 1) > now}
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(self._state, fh)
        tmp.replace(self.path)

    # -- clients ---------------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self._state["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self._state["clients"][client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
        self._save()

    # -- the owner's consent -------------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
        pending = secrets.token_urlsafe(24)
        self._pending[pending] = (client.client_id, params, now + PENDING_TTL)
        return f"{self.public_url}/login?pending={pending}"

    def _login_page(self, pending: str, client_name: str, error: str = "") -> HTMLResponse:
        note = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(self.product)} - connect</title><style>
body{{font:16px system-ui,sans-serif;background:#0f1020;color:#e8e8f0;display:grid;place-items:center;min-height:100vh;margin:0}}
form{{background:#1a1b30;padding:2rem;border-radius:12px;width:min(22rem,90vw)}}h1{{font-size:1.2rem;margin:0 0 .5rem}}
p{{color:#a8a8c0;font-size:.9rem}}input{{width:100%;box-sizing:border-box;padding:.7rem;border-radius:8px;border:1px solid #3a3b60;background:#0f1020;color:inherit;font:inherit}}
button{{margin-top:1rem;width:100%;padding:.7rem;border:0;border-radius:8px;background:#7c3aed;color:#fff;font:inherit;cursor:pointer}}.err{{color:#ff8a8a}}
</style></head><body><form method="post" action="/login"><h1>Connect {html.escape(client_name)} to {html.escape(self.product)}</h1>
<p>Only the owner can allow this. Enter the owner password.</p>{note}
<input type="hidden" name="pending" value="{html.escape(pending)}"><input type="password" name="password" autofocus required placeholder="Owner password" autocomplete="current-password">
<button type="submit">Allow</button></form></body></html>"""
        return HTMLResponse(body, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    async def login(self, request: Request) -> Response:
        """GET shows the password form; POST checks it and sends the client its code."""
        if request.method == "GET":
            pending = request.query_params.get("pending", "")
            entry = self._pending.get(pending)
            if not entry:
                return HTMLResponse("This sign-in link expired. Start the connection again from Claude.", status_code=400)
            client = await self.get_client(entry[0])
            return self._login_page(pending, (client.client_name if client else None) or "Claude")

        form = await request.form()
        pending = str(form.get("pending", ""))
        password = str(form.get("password", ""))
        entry = self._pending.get(pending)
        if not entry or entry[2] < time.time():
            return HTMLResponse("This sign-in link expired. Start the connection again from Claude.", status_code=400)
        client_id, params, _ = entry
        now = time.time()
        self._failures = [t for t in self._failures if t > now - 900]
        if len(self._failures) >= 10:
            return HTMLResponse("Too many wrong passwords. Try again in 15 minutes.", status_code=429)
        if not hmac.compare_digest(password.encode(), self._password.encode()):
            self._failures.append(now)
            await asyncio.sleep(1)  # slow guessing down
            client = await self.get_client(client_id)
            return self._login_page(pending, (client.client_name if client else None) or "Claude", "Wrong password.")

        self._pending.pop(pending, None)
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [self.scope],
            expires_at=now + CODE_TTL,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject="owner",
        )
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), status_code=302)

    # -- tokens ------------------------------------------------------------------------

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        if code and code.client_id == client.client_id and code.expires_at > time.time():
            return code
        return None

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        record = {"client_id": client_id, "scopes": scopes, "resource": resource}
        self._state["access"][_hash(access)] = {**record, "expires_at": now + ACCESS_TTL}
        self._state["refresh"][_hash(refresh)] = {**record, "expires_at": now + REFRESH_TTL}
        self._save()
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=refresh)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        raw = self._state["refresh"].get(_hash(refresh_token))
        if not raw or raw["client_id"] != client.client_id or raw["expires_at"] < time.time():
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=raw["client_id"],
            scopes=raw["scopes"],
            expires_at=raw["expires_at"],
            resource=raw.get("resource"),
            subject="owner",
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        if self._state["refresh"].pop(_hash(refresh_token.token), None) is None:
            raise TokenError("invalid_grant", "refresh token already used")
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        hashed = _hash(token)
        if self._static and hmac.compare_digest(hashed, self._static):
            return AccessToken(token=token, client_id="static", scopes=[self.scope], subject="owner")
        raw = self._state["access"].get(hashed)
        if not raw or raw["expires_at"] < time.time():
            return None
        return AccessToken(
            token=token,
            client_id=raw["client_id"],
            scopes=raw["scopes"],
            expires_at=raw["expires_at"],
            resource=raw.get("resource"),
            subject="owner",
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        hashed = _hash(token.token)
        self._state["access"].pop(hashed, None)
        self._state["refresh"].pop(hashed, None)
        self._save()

    async def exchange_identity_assertion(self, client: OAuthClientInformationFull, params: IdentityAssertionParams) -> OAuthToken:
        """Enterprise identity assertions (SEP-990) are not offered: a single owner signs in with the password."""
        raise TokenError("unsupported_grant_type", "identity assertions are not supported by this connector")


class StaticTokenVerifier:
    """Bearer-token-only auth, for a server that is not doing OAuth (local or Claude Code use)."""

    def __init__(self, token: str, scope: str) -> None:
        self._hash = _hash(token)
        self.scope = scope

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(_hash(token), self._hash):
            return AccessToken(token=token, client_id="static", scopes=[self.scope], subject="owner")
        return None

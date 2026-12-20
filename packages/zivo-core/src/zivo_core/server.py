"""Building and serving a Zivo connector: settings, OAuth, health, transport security.

Each connector (Browser, Files) is its own MCP server *and* its own OAuth
authorization server for one owner. Settings come from `ZIVO_*` variables:

    ZIVO_PUBLIC_URL       https address Claude reaches (no /mcp); turns on OAuth
    ZIVO_OWNER_PASSWORD   typed once per connector when adding it in Claude (16+ chars)
    ZIVO_ACCESS_TOKEN     optional static bearer for Claude Code and scripts (24+ chars)
    ZIVO_INTERNAL_TOKEN   service-to-service token on the private network
    ZIVO_HOME, ZIVO_HOST, ZIVO_PORT
"""

from __future__ import annotations

import html
import ipaddress
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import BaseRoute

from .auth import OwnerAuthProvider, StaticTokenVerifier
from .config import env

log = logging.getLogger(__name__)

MIN_PASSWORD = 16
MIN_TOKEN = 24


@dataclass(frozen=True)
class ConnectorSettings:
    name: str
    title: str
    scope: str
    home: Path
    host: str
    port: int
    public_url: str | None
    password: str | None
    token: str | None
    internal_token: str | None
    version: str = "0.1.0"

    @classmethod
    def from_env(cls, *, name: str, title: str, scope: str, default_port: int, version: str = "0.1.0") -> ConnectorSettings:
        public = (env("ZIVO_PUBLIC_URL") or "").rstrip("/") or None
        return cls(
            name=name,
            title=title,
            scope=scope,
            home=Path(env("ZIVO_HOME") or Path.home() / ".local/share" / name).expanduser(),
            host=env("ZIVO_HOST", "127.0.0.1") or "127.0.0.1",
            port=int(env("ZIVO_PORT") or default_port),
            public_url=public,
            password=env("ZIVO_OWNER_PASSWORD"),
            token=env("ZIVO_ACCESS_TOKEN"),
            internal_token=env("ZIVO_INTERNAL_TOKEN"),
            version=version,
        )

    def check(self) -> None:
        """Refuse configurations that would put a connector on the network unprotected."""
        if self.public_url:
            if not self.public_url.startswith("https://") and not is_loopback(urlsplit(self.public_url).hostname or ""):
                raise SystemExit("ZIVO_PUBLIC_URL must be https:// (claude.ai only connects over HTTPS)")
            if not self.password:
                raise SystemExit("ZIVO_PUBLIC_URL is set but ZIVO_OWNER_PASSWORD is not: the connector would be open to anyone.")
            if len(self.password) < MIN_PASSWORD:
                raise SystemExit(f"ZIVO_OWNER_PASSWORD must be at least {MIN_PASSWORD} characters")
        elif not self.token and not is_loopback(self.host):
            raise SystemExit(
                f"Refusing to listen on {self.host} without auth: set ZIVO_PUBLIC_URL + ZIVO_OWNER_PASSWORD, or "
                "ZIVO_ACCESS_TOKEN, or bind 127.0.0.1."
            )
        if self.token is not None and len(self.token) < MIN_TOKEN:
            raise SystemExit(f"ZIVO_ACCESS_TOKEN must be at least {MIN_TOKEN} characters")

    @property
    def base_url(self) -> str:
        return self.public_url or f"http://{self.host}:{self.port}"


def is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def build_mcp(
    settings: ConnectorSettings,
    *,
    instructions: str,
    description: str,
    lifespan: Callable[[MCPServer[Any]], AbstractAsyncContextManager[None]] | None = None,
    extensions: list[Any] | None = None,
    icons: Path | None = None,
) -> MCPServer[Any]:
    """An MCPServer with the owner's OAuth (or static token) wired in, plus `/health` and `/login`.

    icons: a folder holding icon.png (512 px), icon.svg and favicon.ico. They are listed in the server's
    MCP info (what Claude shows beside the connector) and served at /icon.png, /icon.svg and /favicon.ico.
    """
    settings.home.mkdir(parents=True, exist_ok=True)
    auth: AuthSettings | None = None
    provider: OwnerAuthProvider | None = None
    verifier: StaticTokenVerifier | None = None
    if settings.public_url:
        provider = OwnerAuthProvider(
            settings.home, settings.public_url, settings.password or "", settings.token, scope=settings.scope, product=settings.title
        )
        auth = AuthSettings(
            issuer_url=AnyHttpUrl(settings.public_url),
            resource_server_url=AnyHttpUrl(f"{settings.public_url}/mcp"),
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[settings.scope], default_scopes=[settings.scope]
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[settings.scope],
            scopes_supported=[settings.scope],
            validate_token_resource=False,
        )
    elif settings.token:
        verifier = StaticTokenVerifier(settings.token, settings.scope)
        local = settings.base_url
        auth = AuthSettings(
            issuer_url=AnyHttpUrl(local),
            resource_server_url=AnyHttpUrl(f"{local}/mcp"),
            required_scopes=[settings.scope],
            validate_token_resource=False,
        )

    kwargs: dict[str, Any] = {}
    if lifespan is not None:
        kwargs["lifespan"] = lifespan
    if icons is not None:
        base = settings.public_url or settings.base_url
        kwargs["icons"] = [
            Icon(src=f"{base}/icon.png", mime_type="image/png", sizes=["512x512"]),
            Icon(src=f"{base}/icon.svg", mime_type="image/svg+xml", sizes=["any"]),
        ]
    server: MCPServer[Any] = MCPServer(
        name=settings.name,
        title=settings.title,
        description=description,
        instructions=instructions,
        version=settings.version,
        auth_server_provider=provider,
        token_verifier=verifier,
        auth=auth,
        extensions=extensions or [],
        **kwargs,
    )

    @server.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(_: Request) -> Response:
        return JSONResponse({"ok": True, "name": settings.name, "version": settings.version})

    if provider is not None:
        server.custom_route("/login", methods=["GET", "POST"], include_in_schema=False)(provider.login)
    if icons is not None:
        files = (
            ("favicon.ico", "favicon.ico", "image/x-icon"),
            ("icon.png", "icon.png", "image/png"),
            ("icon.svg", "icon.svg", "image/svg+xml"),
            ("favicon.png", "icon.png", "image/png"),
            ("apple-touch-icon.png", "icon.png", "image/png"),
        )
        for route, name, mime in files:
            server.custom_route(f"/{route}", methods=["GET", "HEAD"], include_in_schema=False)(icon_endpoint(icons / name, mime))
        server.custom_route("/", methods=["GET", "HEAD"], include_in_schema=False)(home_endpoint(settings))
    return server


def home_endpoint(settings: ConnectorSettings) -> Callable[[Request], Awaitable[Response]]:
    """A bare page that names the connector and links its icons, so favicon services and link previews find them."""
    title = html.escape(settings.title)
    mcp_url = html.escape(f"{settings.public_url or settings.base_url}/mcp")
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><meta name="robots" content="noindex">
<link rel="icon" href="/favicon.ico" sizes="16x16 32x32 48x48">
<link rel="icon" type="image/svg+xml" href="/icon.svg">
<link rel="icon" type="image/png" sizes="512x512" href="/icon.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta property="og:title" content="{title}"><meta property="og:image" content="/icon.png">
<style>body{{font:16px/1.5 system-ui,sans-serif;margin:0;min-height:100vh;display:grid;place-items:center;color:#1d2433}}
main{{text-align:center;padding:24px}}img{{width:96px;height:96px}}code{{background:#eef0f5;padding:2px 6px;border-radius:4px}}</style>
</head><body><main><img src="/icon.svg" alt=""><h1>{title}</h1>
<p>A connector for Claude. Add <code>{mcp_url}</code> in Claude's connector settings.</p></main></body></html>"""

    async def serve(_: Request) -> Response:
        return HTMLResponse(page, headers={"Cache-Control": "public, max-age=3600"})

    return serve


def icon_endpoint(path: Path, mime: str) -> Callable[[Request], Awaitable[Response]]:
    async def serve(_: Request) -> Response:
        return FileResponse(path, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})

    return serve


def transport_security(settings: ConnectorSettings) -> TransportSecuritySettings:
    # Any local port: a container's port is often mapped to another one on the host.
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    if settings.public_url:
        public = urlsplit(settings.public_url)
        hosts.append(public.netloc)
        origins.append(f"{public.scheme}://{public.netloc}")
    # Service names on the private docker network, for internal calls.
    hosts += [f"{settings.name.removeprefix('zivo-')}:*", settings.name.removeprefix("zivo-")]
    origins += ["https://claude.ai", "https://claude.com"]
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)


def http_app(server: MCPServer[Any], settings: ConnectorSettings, extra_routes: list[BaseRoute] | None = None) -> Starlette:
    """The ASGI app: MCP at /mcp, OAuth endpoints, custom routes, and any extra (e.g. WebSocket) routes."""
    app = server.streamable_http_app(streamable_http_path="/mcp", transport_security=transport_security(settings), host=settings.host)
    for route in extra_routes or []:
        app.router.routes.insert(0, route)
    return app


def run_http(server: MCPServer[Any], settings: ConnectorSettings, extra_routes: list[BaseRoute] | None = None) -> None:
    settings.check()
    log.info("%s %s on %s/mcp", settings.title, settings.version, settings.base_url)
    uvicorn.run(
        http_app(server, settings, extra_routes),
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level="warning",
        timeout_graceful_shutdown=10,
    )

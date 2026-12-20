"""The public side of Zivo Files: `GET /s/<token>` serves a shared file.

Safety rules for anything served from here:
- only media, PDF and plain text are shown inline; everything else (HTML, SVG,
  scripts...) downloads as an attachment, so nothing uploaded runs as a page;
- `Content-Security-Policy: sandbox` and `nosniff` on every response;
- unknown, expired, revoked and used-up links all give the same 404.
"""

from __future__ import annotations

import asyncio
import html
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, Response
from starlette.routing import BaseRoute, Route
from zivo_core.internal import FileMeta

from .store import Shares, Store

INLINE_PREFIXES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "audio/", "video/", "application/pdf", "text/plain")
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "Cache-Control": "private, no-store",
}
NOT_FOUND = "This link does not exist, has expired, or was revoked."


def _not_found() -> Response:
    return Response(NOT_FOUND, status_code=404, media_type="text/plain", headers=SECURITY_HEADERS)


def _password_page(error: str = "") -> HTMLResponse:
    note = f"<p style='color:#b00'>{html.escape(error)}</p>" if error else ""
    body = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Protected file</title></head><body style="font:16px system-ui;display:grid;place-items:center;min-height:90vh">
<form method="post"><p>This file is protected. Enter the password to download it.</p>{note}
<input type="password" name="password" autofocus required placeholder="Password" style="padding:.5rem;width:100%">
<button type="submit" style="margin-top:.5rem;padding:.5rem 1rem">Open</button></form></body></html>"""
    headers = {**SECURITY_HEADERS, "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"}
    return HTMLResponse(body, status_code=401, headers=headers)


def _serve(store: Store, meta: FileMeta, request: Request) -> Response:
    mime = meta.mime or "application/octet-stream"
    inline = mime.startswith(INLINE_PREFIXES)
    if mime.startswith("text/plain"):
        mime = "text/plain; charset=utf-8"
    disposition = f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(meta.name)}"
    response = FileResponse(store.blob_path(meta.id), media_type=mime, headers={**SECURITY_HEADERS, "Content-Disposition": disposition})
    return response


def _counts(request: Request) -> bool:
    """A download counts once: a plain GET (or form POST), or a ranged GET that starts at byte 0; never a HEAD."""
    if request.method == "HEAD":
        return False
    rng = request.headers.get("range", "")
    return not rng or rng.replace(" ", "").startswith("bytes=0-")


def share_routes(store: Store, shares: Shares) -> list[BaseRoute]:
    async def shared(request: Request) -> Response:
        token = request.path_params["token"]
        found = shares.resolve(token)
        if found is None:
            return _not_found()
        share, meta = found
        if share.has_password:
            if request.method != "POST":
                return _password_page()
            form = await request.form()
            if not shares.check_password(token, str(form.get("password", ""))):
                await asyncio.sleep(1)  # slow guessing down
                return _password_page("Wrong password.")
        elif request.method == "POST":
            return Response(status_code=405, headers=SECURITY_HEADERS)
        if _counts(request):
            shares.record_download(token)
        return _serve(store, meta, request)

    return [Route("/s/{token:str}", shared, methods=["GET", "HEAD", "POST"])]

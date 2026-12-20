"""End-to-end check of a deployed Zivo: both connectors over HTTPS, as Claude would use them.

    ZIVO_ACCESS_TOKEN=... uv run python scripts/e2e.py [--domain zivochat.xyz]

Exercises: OAuth discovery and 401s, the blocked internal API, Files save/share/link/unshare,
Browser browse/save_page, a job round trip (speak then transcribe), the vault (save, fill without
revealing), and the live view's real-time VNC channel. Leaves no files or secrets behind.
Exits non-zero on the first failure. Never prints the token.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Awaitable, Callable, Generator
from typing import Any

import httpx
import httpx2
import websockets
from mcp import Client

FILE_ID = re.compile(r"\bf_[a-z2-7]{12}\b")


class Bearer(httpx2.Auth):
    def __init__(self, token: str) -> None:
        self.token = token

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response, None]:
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


class Check:
    def __init__(self) -> None:
        self.passed = 0

    async def __call__(self, name: str, step: Callable[[], Awaitable[str | None]]) -> None:
        started = time.monotonic()
        try:
            detail = await step()
        except Exception as exc:
            print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
            raise SystemExit(1) from exc
        self.passed += 1
        print(f"ok    {name} ({time.monotonic() - started:.1f} s){'  ' + detail if detail else ''}")


async def tool(client: Client, name: str, /, **args: Any) -> str:
    result = await client.call_tool(name, args)
    text = "\n".join(b.text for b in result.content if b.type == "text")
    if result.is_error:
        raise AssertionError(f"{name} failed: {text[:500]}")
    return text


def expect(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--domain", default="zivochat.xyz")
    domain = parser.parse_args().domain
    token = os.environ.get("ZIVO_ACCESS_TOKEN", "")
    if not token:
        raise SystemExit("set ZIVO_ACCESS_TOKEN")
    browser_url, files_url = f"https://browser.{domain}", f"https://files.{domain}"
    check = Check()
    web = httpx.AsyncClient(timeout=60, follow_redirects=False)
    created: list[str] = []

    for base in (browser_url, files_url):

        async def discovery(base: str = base) -> str:
            meta = (await web.get(f"{base}/.well-known/oauth-authorization-server")).json()
            expect(meta["issuer"].rstrip("/") == base and "S256" in meta["code_challenge_methods_supported"], f"bad metadata {meta}")
            denied = await web.post(f"{base}/mcp", json={})
            expect(denied.status_code == 401 and "Bearer" in denied.headers.get("www-authenticate", ""), f"/mcp gave {denied.status_code}")
            health = (await web.get(f"{base}/health")).json()
            return f"version {health.get('version')}"

        await check(f"OAuth discovery, 401 and health on {base}", discovery)

    async def internal_blocked() -> None:
        response = await web.get(f"{files_url}/internal/files/f_aaaaaaaaaaaa", headers={"Authorization": "Bearer x"})
        expect(response.status_code == 404, f"/internal/ answered {response.status_code}")

    await check("internal API is not reachable from the internet", internal_blocked)

    async with Client(f"{files_url}/mcp", auth=Bearer(token)) as files, Client(f"{browser_url}/mcp", auth=Bearer(token)) as browser:
        try:

            async def files_tools() -> str:
                names = {t.name for t in (await files.list_tools()).tools}
                expect({"file_save", "share", "unshare", "file_read", "zip"} <= names, f"files tools: {sorted(names)}")
                return f"{len(names)} tools"

            await check("Files lists its tools", files_tools)

            marker = f"zivo e2e {secrets.token_hex(4)}"

            async def share_round_trip() -> str:
                saved = await tool(files, "file_save", path="/e2e/hello.txt", text=marker)
                file_id = FILE_ID.search(saved).group(0)  # type: ignore[union-attr]
                created.append(file_id)
                shared = await tool(files, "share", id=file_id, expires_in="1h")
                url = re.search(rf"{re.escape(files_url)}/s/\S+", shared).group(0)  # type: ignore[union-attr]
                response = await web.get(url)
                expect(response.status_code == 200 and response.text == marker, f"link gave {response.status_code}")
                for header, value in (("x-content-type-options", "nosniff"), ("referrer-policy", "no-referrer")):
                    expect(response.headers.get(header) == value, f"{header} is {response.headers.get(header)}")
                expect("sandbox" in response.headers.get("content-security-policy", ""), "no CSP sandbox")
                await tool(files, "unshare", id=file_id)
                gone = await web.get(url)
                expect(gone.status_code == 404, f"revoked link gave {gone.status_code}")
                return "public link served, then revoked"

            await check("Files save, share link, fetch, unshare", share_round_trip)

            async def browser_tools() -> str:
                names = {t.name for t in (await browser.list_tools()).tools}
                want = {"browse", "click", "live_view", "fill_secret", "vault", "save_page", "speak", "transcribe", "media_convert", "job"}
                expect(want <= names, f"missing: {sorted(want - names)}")
                return f"{len(names)} tools"

            await check("Browser lists its tools", browser_tools)

            async def browse_and_save() -> str:
                await tool(browser, "browse", url="https://example.com")
                words = (await tool(browser, "read_text")).split()
                phrase = " ".join(words[len(words) // 2 : len(words) // 2 + 3]) if len(words) > 6 else ""
                expect(phrase, "example.com showed no text")
                saved = await tool(browser, "save_page", format="pdf", name="e2e-example")
                file_id = FILE_ID.search(saved).group(0)  # type: ignore[union-attr]
                created.append(file_id)
                pdf_text = " ".join((await tool(files, "file_read", id=file_id)).split())
                expect(phrase.split()[0] in pdf_text, f"saved PDF lacks the page text ({phrase!r})")
                return f"PDF {file_id} readable through Files"

            await check("Browser browses, saves the page as PDF into Files", browse_and_save)

            async def voice_round_trip() -> str:
                spoken = await tool(browser, "speak", text="Hello from the Zivo connectors test.", name="e2e-voice", wait=60)
                audio = FILE_ID.search(spoken.split("Files:", 1)[1]).group(0)  # type: ignore[union-attr]
                created.append(audio)
                heard = await tool(browser, "transcribe", file_id=audio, language="en", wait=85)
                created.extend(FILE_ID.findall(heard.split("Files:", 1)[1]))
                expect("zivo" in heard.lower() or "hello" in heard.lower(), heard[:300])
                return heard.splitlines()[1][:60] if len(heard.splitlines()) > 1 else ""

            await check("Job round trip: speak, then transcribe it back", voice_round_trip)

            secret_value = secrets.token_urlsafe(18)

            async def vault_fill() -> str:
                name = "e2e-" + secrets.token_hex(3)
                await tool(browser, "vault_save", name=name, value=secret_value)
                try:
                    await tool(
                        browser,
                        "evaluate",
                        script="() => { document.body.insertAdjacentHTML('beforeend', '<input name=pw type=password>'); return true }",
                    )
                    typed = await tool(browser, "fill_secret", target="[name=pw]", name=name)
                    expect(secret_value not in typed, "fill_secret revealed the value")
                    same = await tool(
                        browser, "evaluate", script=f"() => document.querySelector('[name=pw]').value === {json.dumps(secret_value)}"
                    )
                    expect("true" in same, "the field does not hold the secret")
                finally:
                    await tool(browser, "vault", action="remove", name=name)
                return "typed without entering the conversation; removed"

            await check("Vault saves a secret and types it into a page", vault_fill)

            async def live_vnc() -> str:
                text = await tool(browser, "live_view", reason="e2e check")
                frame = next(json.loads(line) for line in text.splitlines() if line.startswith("{"))
                vnc = frame.get("vnc")
                expect(vnc and vnc["url"] == f"wss://browser.{domain}/live/vnc", f"no real-time channel: {frame.keys()}")
                async with websockets.connect(f"{vnc['url']}?ticket={vnc['ticket']}", subprotocols=["binary"], open_timeout=20) as ws:  # type: ignore[list-item]
                    hello = await asyncio.wait_for(ws.recv(), 10)
                expect(bytes(hello if isinstance(hello, bytes) else hello.encode()).startswith(b"RFB 003.008"), f"got {hello[:20]!r}")
                try:
                    async with websockets.connect(f"{vnc['url']}?ticket={vnc['ticket']}", subprotocols=["binary"], open_timeout=20) as ws:  # type: ignore[list-item]
                        await asyncio.wait_for(ws.recv(), 5)
                    raise AssertionError("a used ticket was accepted twice")
                except websockets.ConnectionClosed as closed:
                    expect(closed.rcvd and closed.rcvd.code == 4401, f"reuse closed with {closed.rcvd}")
                return "RFB handshake over wss; ticket single-use"

            await check("Live view opens the real screen over VNC", live_vnc)
        finally:
            for file_id in created:
                await files.call_tool("file_delete", {"id": file_id})
            print(f"      cleaned up {len(created)} test files")

    await web.aclose()
    print(f"\nall {check.passed} checks passed")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(130)

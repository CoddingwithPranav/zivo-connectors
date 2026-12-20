"""EngineContext: one Firefox on one persistent profile, shaped like Playwright's context.

`launch_persistent_context()` is the drop-in for Playwright's
`launch_persistent_context`: same profile directory, same first page, the
same methods the wrappers call (`add_cookies`, `cookies`, `clear_cookies`,
`add_init_script`, `route`, `new_page`, `pages`, `request`, `close`).

What it adds:
- the login survives a restart (`session_store`): the jar is snapshotted on
  close and every few minutes, and restored before the wrapper's own cookies;
- network events cost nothing until a page asks for them;
- `memory()` reports the browser's resident size for the debug page.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import netwatch, network_log, session_store
from .bidi import BidiError, BrowserClosedError
from .browser import EngineBrowser, shared_browser
from .errors import BrowserError, BrowserTimeoutError
from .page import Page

log = logging.getLogger(__name__)

BINARY_ENV = "ZIVO_BROWSER_ENGINE_BINARY"
SAVE_EVERY = 300.0  # seconds between session snapshots while running
WINDOW_CHROME_PX = 86  # a headless window's toolbars, measured on Firefox 154
SAVE_AFTER_LOAD = 3.0  # seconds after the last page load before the jar is saved
# Opening an account is a handful of BiDi commands that answer in well under a
# second. On the lab server (2026-10-31) Firefox never answered one `browsingContext.create`
# and the send had no timeout: the YouTube start that sent it held the gateway's
# one launch gate for good, and every Flow render queued behind it.
OPEN_TIMEOUT_ENV = "ZIVO_BROWSER_ENGINE_OPEN_TIMEOUT"
DEFAULT_OPEN_TIMEOUT = 60.0
ALIVE_PROBE_TIMEOUT = 10.0


def engine_binary() -> str:
    """The Firefox to drive: $ZIVO_BROWSER_ENGINE_BINARY, else a stripped build or stock Firefox on PATH."""
    for candidate in (os.getenv(BINARY_ENV), os.getenv("FIREFOX_BINARY")):
        if candidate and Path(candidate).exists():
            return candidate
    for name in ("zivo-firefox", "firefox-esr", "firefox"):
        if found := shutil.which(name):
            return found
    raise BrowserError("Firefox not found: install firefox (or firefox-esr), or set ZIVO_BROWSER_ENGINE_BINARY to its path")


# -- cookies: Playwright's shape <-> BiDi's ---------------------------------------

_SAME_SITE_IN = {"strict": "Strict", "lax": "Lax", "none": "None", "default": "Lax"}


def from_bidi(cookie: dict[str, Any]) -> dict[str, Any]:
    value = cookie.get("value", {})
    return {
        "name": cookie["name"],
        "value": value.get("value", "") if isinstance(value, dict) else str(value),
        "domain": cookie.get("domain", ""),
        "path": cookie.get("path", "/"),
        "expires": float(cookie["expiry"]) if cookie.get("expiry") is not None else -1,
        "httpOnly": bool(cookie.get("httpOnly")),
        "secure": bool(cookie.get("secure")),
        "sameSite": _SAME_SITE_IN.get(str(cookie.get("sameSite", "lax")).lower(), "Lax"),
    }


def to_bidi(cookie: dict[str, Any]) -> dict[str, Any]:
    domain = cookie.get("domain")
    path = cookie.get("path") or "/"
    secure = cookie.get("secure")
    if not domain and cookie.get("url"):
        parts = urlsplit(cookie["url"])
        domain = parts.hostname or ""
        path = cookie.get("path") or "/"
        secure = parts.scheme == "https" if secure is None else secure
    out: dict[str, Any] = {
        "name": cookie["name"],
        "value": {"type": "string", "value": str(cookie.get("value", ""))},
        "domain": domain or "",
        "path": path,
        "httpOnly": bool(cookie.get("httpOnly")),
        "secure": bool(secure),
        "sameSite": str(cookie.get("sameSite") or "Lax").lower(),
    }
    expires = cookie.get("expires")
    if expires not in (None, -1) and float(expires) > 0:
        out["expiry"] = int(float(expires))
    if out["sameSite"] == "none" and not out["secure"]:
        out["sameSite"] = "lax"  # Firefox refuses SameSite=None without Secure
    return out


# -- request interception (Playwright's route) ------------------------------------------


def _url_pattern(pattern: Any) -> dict[str, Any] | None:
    """A BiDi URL pattern for the host `pattern` names, or None to intercept everything.

    BiDi matches a path exactly, while a route's regex is usually a prefix
    (`RotateCookies` must catch `RotateCookiesPage`), so only the scheme and
    host are pinned; `_url_matches_route` decides per request.
    """
    text = pattern.pattern if isinstance(pattern, re.Pattern) else str(pattern)
    match = re.match(r"\^?((?:\\.|[^.*+?()\[\]{}|$^\\])+)", text)
    if match is None:
        return None
    parts = urlsplit(re.sub(r"\\(.)", r"\1", match.group(1)))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return {"type": "pattern", "protocol": parts.scheme, "hostname": parts.hostname}


class Route:
    def __init__(self, context: EngineContext, params: dict[str, Any]) -> None:
        self._context = context
        self._id = params["request"]["request"]
        self.request = _RouteRequest(params["request"])
        self._handled = False

    async def abort(self, error_code: str | None = None) -> None:
        self._handled = True
        await self._context._conn.send("network.failRequest", {"request": self._id})

    async def continue_(self, **_: Any) -> None:
        self._handled = True
        await self._context._conn.send("network.continueRequest", {"request": self._id})

    fallback = continue_

    async def fulfill(self, *, status: int = 200, body: str | bytes = b"", headers: dict[str, str] | None = None, **_: Any) -> None:
        import base64

        self._handled = True
        raw = body.encode() if isinstance(body, str) else body
        await self._context._conn.send("network.provideResponse", {
            "request": self._id, "statusCode": status,
            "headers": [{"name": k, "value": {"type": "string", "value": v}} for k, v in (headers or {}).items()],
            "body": {"type": "base64", "value": base64.b64encode(raw).decode()},
        })


class _RouteRequest:
    def __init__(self, request: dict[str, Any]) -> None:
        self.url = request.get("url", "")
        self.method = request.get("method", "GET")


# -- HTTP with the browser's cookies (Playwright's context.request) --------------------------


class APIResponse:
    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self.status = response.status_code
        self.status_text = response.reason_phrase
        self.ok = 200 <= response.status_code < 300
        self.url = str(response.url)
        self.headers = {k.lower(): v for k, v in response.headers.items()}

    async def body(self) -> bytes:
        return self._response.content

    async def text(self) -> str:
        return self._response.text

    async def json(self) -> Any:
        return self._response.json()

    async def dispose(self) -> None:
        return None


class APIRequest:
    """Fetch a URL as the page would: the browser's cookies and user agent, no tab."""

    def __init__(self, context: EngineContext) -> None:
        self._context = context

    async def fetch(self, url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                    data: Any = None, timeout: float | None = None, max_redirects: int = 20, **_: Any) -> APIResponse:
        host = urlsplit(url).hostname or ""
        jar = httpx.Cookies()
        for cookie in await self._context.cookies():
            domain = cookie["domain"].lstrip(".")
            if host == domain or host.endswith("." + domain):
                jar.set(cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"])
        sent = {"user-agent": await self._context.user_agent(), **(headers or {})}
        limit = (timeout / 1000) if timeout else (self._context._timeout_ms / 1000 or 60)
        async with httpx.AsyncClient(cookies=jar, follow_redirects=True, max_redirects=max_redirects, timeout=limit) as client:
            content = data if isinstance(data, (bytes, str)) else None
            json_body = data if data is not None and content is None else None
            response = await client.request(method, url, headers=sent, content=content, json=json_body)
        return APIResponse(response)

    async def get(self, url: str, **kw: Any) -> APIResponse:
        return await self.fetch(url, method="GET", **kw)

    async def post(self, url: str, **kw: Any) -> APIResponse:
        return await self.fetch(url, method="POST", **kw)


# -- one account ---------------------------------------------------------------------------


class EngineContext:
    """One account: its own cookie jar (a BiDi user context) inside its platform's browser."""

    def __init__(self, browser: EngineBrowser, user_context: str, profile_dir: Path, *, timeout_ms: int,
                 viewport: dict[str, int] | None, label: str, platform: str = "") -> None:
        self._browser = browser
        self.platform = platform or browser.platform
        self._conn = browser.conn
        self.user_context = user_context
        self.profile_dir = profile_dir
        self.label = label
        self._timeout_ms = timeout_ms
        self._nav_timeout_ms: int | None = None
        self._viewport = viewport
        self._pages: dict[str, Page] = {}
        self._listeners: dict[str, list[Callable[..., Any]]] = {}
        self._routes: list[tuple[Any, Callable[..., Any], str]] = []
        self._watched: set[str] = set()
        self._inflight: dict[str, set[str]] = {}
        self._agent: str | None = None
        self._closing = False
        self._closed = False
        self._busy = 0
        self.started_at = time.time()
        self.request = APIRequest(self)
        self.log = network_log.NetworkLog(label)
        self._saver: asyncio.Task[None] | None = None
        self._save_soon: asyncio.TimerHandle | None = None

    # -- lifecycle -------------------------------------------------------------------------

    async def _start(self) -> None:
        restored = session_store.load(self.profile_dir)
        if restored:
            await self._set_cookies(restored)
        await self.new_page()  # Playwright's persistent context opens with one page
        self._saver = asyncio.create_task(self._save_periodically(), name=f"engine-session-{self.label}")

    def _page_for(self, context_id: str) -> Page:
        page = self._pages.get(context_id)
        if page is None:
            page = Page(self, context_id)
            page._timeout_ms = self._timeout_ms
            page._nav_timeout_ms = self._nav_timeout_ms
            self._pages[context_id] = page
            self._browser.page_owner[context_id] = self
        return page

    def _adopt_page(self, params: dict[str, Any]) -> None:
        page = self._page_for(params["context"])
        page._url = params.get("url", page._url)
        self._emit("page", page)

    @property
    def pages(self) -> list[Page]:
        return [p for p in self._pages.values() if not p.is_closed()]

    @property
    def browser(self) -> EngineBrowser:
        return self._browser

    @property
    def pid(self) -> int | None:
        return self._browser.pid

    @property
    def busy(self) -> bool:
        return self._busy > 0

    @contextlib.asynccontextmanager
    async def acting(self) -> Any:
        """Mark the account mid-action, so the browser does not trim memory under it."""
        self._busy += 1
        try:
            yield
        finally:
            self._busy -= 1

    def is_closed(self) -> bool:
        return self._closed

    def set_default_timeout(self, ms: float) -> None:
        self._timeout_ms = int(ms)
        for page in self._pages.values():
            page.set_default_timeout(ms)

    def set_default_navigation_timeout(self, ms: float) -> None:
        self._nav_timeout_ms = int(ms)
        for page in self._pages.values():
            page.set_default_navigation_timeout(ms)

    async def new_page(self) -> Page:
        """A page in its own window: a background tab is hidden, and a page can tell."""
        if self._closed:
            raise BrowserError("Target page, context or browser has been closed")
        result = await self._conn.send("browsingContext.create", {"type": "window", "userContext": self.user_context,
                                                                   "background": True})
        page = self._page_for(result["context"])
        if self._viewport:
            await self._size_window(page, self._viewport)
        if "*" in self._watched or netwatch.enabled_for(self.platform):
            await self._watch_network(page, force=True)
        if self._listeners.get("response") or netwatch.enabled_for(self.platform):
            page.collect_bodies(True)
        return page

    async def _size_window(self, page: Page, viewport: dict[str, int]) -> None:
        """Make the page `viewport` big by sizing its *window*, as a person's is.

        Emulating the viewport instead left the page wider than its own window
        (inner 1600 inside an outer 1280) - something no person's browser does.
        """
        try:
            tree = await self._conn.send("browsingContext.getTree", {"root": page._id, "maxDepth": 0})
            window = tree["contexts"][0]["clientWindow"]
            state = await self._conn.send("browser.setClientWindowState", {
                "clientWindow": window, "state": "normal", "x": 0, "y": 0,
                "width": viewport["width"], "height": viewport["height"] + WINDOW_CHROME_PX})
            inner = await page._sandbox("() => window.innerHeight")
            if inner and inner != viewport["height"]:  # this build's toolbars differ: correct once
                await self._conn.send("browser.setClientWindowState", {
                    "clientWindow": window, "state": "normal", "x": 0, "y": 0, "width": viewport["width"],
                    "height": state.get("height", viewport["height"]) + viewport["height"] - inner})
        except (BidiError, KeyError, IndexError, BrowserError):
            with contextlib.suppress(BidiError):
                await page.set_viewport_size(viewport)

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self._listeners.setdefault(event, []).append(handler)
        if event in ("response", "request"):
            asyncio.ensure_future(self._watch_all())
        if event == "response":
            for page in self.pages:
                page.collect_bodies(True)

    def remove_listener(self, event: str, handler: Callable[..., Any]) -> None:
        with contextlib.suppress(ValueError):
            self._listeners.get(event, []).remove(handler)

    def _emit(self, event: str, *args: Any) -> None:
        for handler in list(self._listeners.get(event, ())):
            try:
                result = handler(*args)
                if asyncio.iscoroutine(result):
                    asyncio.ensure_future(result)
            except Exception:
                log.exception("Engine context listener failed (%s)", event)

    def _forget(self, page: Page) -> None:
        self._pages.pop(page._id, None)
        self._browser.page_owner.pop(page._id, None)

    async def close(self, **_: Any) -> None:
        if self._closed or self._closing:
            return
        self._closing = True
        if self._saver:
            self._saver.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.save_session(), 10)
        for entry in list(self._routes):
            with contextlib.suppress(Exception):
                await self._conn.send("network.removeIntercept", {"intercept": entry[2]}, timeout=10)
        with contextlib.suppress(Exception):
            # Closes every window of the account and drops its jar from memory.
            await asyncio.wait_for(self._conn.send("browser.removeUserContext", {"userContext": self.user_context}), 10)
        self._mark_closed()
        await self._browser.release(self)

    def _mark_closed(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._saver:
            self._saver.cancel()
        if self._save_soon is not None:
            self._save_soon.cancel()
        for page in list(self._pages.values()):
            page._closed = True
            self._browser.page_owner.pop(page._id, None)
        self._emit("close", self)

    # -- sessions --------------------------------------------------------------------------

    async def save_session(self) -> int:
        """Snapshot every cookie, session cookies included, so the next launch is still signed in."""
        cookies = await self.cookies()
        return await asyncio.to_thread(session_store.save, self.profile_dir, cookies)

    async def _save_periodically(self) -> None:
        while True:
            await asyncio.sleep(SAVE_EVERY)
            try:
                await self.save_session()
            except (BrowserClosedError, BrowserError):
                return
            except Exception:
                log.exception("Zivo Browser could not save the session for %s", self.label)

    # -- cookies ---------------------------------------------------------------------------

    @property
    def _partition(self) -> dict[str, Any]:
        return {"type": "storageKey", "userContext": self.user_context}

    async def _set_cookies(self, cookies: list[dict[str, Any]]) -> None:
        async def one(cookie: dict[str, Any]) -> None:
            try:
                await self._conn.send("storage.setCookie", {"cookie": to_bidi(cookie), "partition": self._partition})
            except BidiError as exc:
                log.debug("Zivo Browser refused cookie %s on %s: %s", cookie.get("name"), cookie.get("domain"), exc.message)

        await asyncio.gather(*(one(c) for c in cookies if c.get("name")))

    async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        await self._set_cookies(list(cookies))

    async def cookies(self, urls: str | list[str] | None = None) -> list[dict[str, Any]]:
        result = await self._conn.send("storage.getCookies", {"partition": self._partition})
        cookies = [from_bidi(c) for c in result.get("cookies", [])]
        if urls:
            hosts = [urlsplit(u).hostname or "" for u in ([urls] if isinstance(urls, str) else urls)]
            cookies = [c for c in cookies if any(h == c["domain"].lstrip(".") or h.endswith("." + c["domain"].lstrip(".")) for h in hosts)]
        return cookies

    async def clear_cookies(self, *, name: str | None = None, domain: str | None = None, path: str | None = None) -> None:
        cookie_filter: dict[str, Any] = {}
        if name:
            cookie_filter["name"] = name
        if domain:
            cookie_filter["domain"] = domain
        if path:
            cookie_filter["path"] = path
        params: dict[str, Any] = {"partition": self._partition}
        if cookie_filter:
            params["filter"] = cookie_filter
        await self._conn.send("storage.deleteCookies", params)

    async def user_agent(self) -> str:
        if self._agent is None:
            page = self.pages[0] if self.pages else await self.new_page()
            self._agent = await page._sandbox("() => navigator.userAgent") or ""
        return self._agent

    # -- scripts and routes ----------------------------------------------------------------

    async def add_init_script(self, script: str | None = None, *, path: str | Path | None = None,
                              contexts: list[str] | None = None) -> None:
        source = Path(path).read_text(encoding="utf-8") if path else (script or "")
        params: dict[str, Any] = {"functionDeclaration": "() => {\n" + source + "\n}"}
        if contexts:
            params["contexts"] = contexts
        else:
            params["userContexts"] = [self.user_context]  # this account's pages only
        await self._conn.send("script.addPreloadScript", params)

    async def route(self, pattern: Any, handler: Callable[..., Any]) -> None:
        url_pattern = _url_pattern(pattern)
        params: dict[str, Any] = {"phases": ["beforeRequestSent"]}
        if url_pattern:
            params["urlPatterns"] = [url_pattern]
        result = await self._conn.send("network.addIntercept", params)
        self._routes.append((pattern, handler, result["intercept"]))
        await self._browser.subscribe(["network.beforeRequestSent"], None)

    async def unroute(self, pattern: Any, handler: Callable[..., Any] | None = None) -> None:
        for entry in list(self._routes):
            if entry[0] == pattern and (handler is None or entry[1] == handler):
                self._routes.remove(entry)
                with contextlib.suppress(BidiError):
                    await self._conn.send("network.removeIntercept", {"intercept": entry[2]})

    # -- network events --------------------------------------------------------------------

    async def _watch_all(self) -> None:
        if "*" in self._watched:
            return
        self._watched.add("*")
        for page in self.pages:
            await self._watch_network(page, force=True)

    async def _watch_network(self, page: Page, *, force: bool = False) -> None:
        """Network events for one page: subscribed the first time something listens."""
        if page._id in self._watched and not force:
            return
        self._watched.add(page._id)
        await self._browser.subscribe(["network.beforeRequestSent", "network.responseCompleted", "network.fetchError"], page._id)

    async def watch_console(self) -> None:
        for page in self.pages:
            await self._browser.subscribe(["log.entryAdded"], page._id)

    async def _on_request(self, params: dict[str, Any]) -> None:
        context_id = params.get("context") or ""
        request = params.get("request", {})
        if params.get("isBlocked"):
            await self._route_request(params)
        if request.get("request"):
            self._inflight.setdefault(context_id, set()).add(request["request"])
        self.log.request(params)
        page = self._pages.get(context_id)
        if page is not None and (page.wants("request") or self._listeners.get("request")):
            from .page import Request

            req = Request(page, request)
            page._emit("request", req)
            self._emit("request", req)

    async def _route_request(self, params: dict[str, Any]) -> None:
        url = params.get("request", {}).get("url", "")
        for pattern, handler, intercept in self._routes:
            if intercept in params.get("intercepts", []) and _url_matches_route(url, pattern):
                route = Route(self, params)
                result = handler(route)
                if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                    await result
                if not route._handled:
                    await route.continue_()
                return
        with contextlib.suppress(BidiError):
            await self._conn.send("network.continueRequest", {"request": params["request"]["request"]})

    def _done(self, params: dict[str, Any]) -> None:
        request_id = params.get("request", {}).get("request")
        self._inflight.get(params.get("context") or "", set()).discard(request_id)

    async def _on_response(self, params: dict[str, Any]) -> None:
        self._done(params)
        self.log.response(params)
        page = self._pages.get(params.get("context") or "")
        if page is not None and (page.wants("response") or self._listeners.get("response")):
            from .page import Response

            response = Response(page, params)
            page._emit("response", response)
            self._emit("response", response)
        netwatch.observe(self, params)
    async def _on_fetch_error(self, params: dict[str, Any]) -> None:
        self._done(params)
        self.log.failure(params)

    async def _network_quiet(self, page: Page, quiet: float, timeout: float) -> None:
        await self._watch_network(page)
        deadline = time.monotonic() + timeout
        calm_since = time.monotonic()
        while time.monotonic() < deadline:
            if self._inflight.get(page._id):
                calm_since = time.monotonic()
            elif time.monotonic() - calm_since >= quiet:
                return
            await asyncio.sleep(0.1)

    def _on_nav(self, params: dict[str, Any]) -> None:
        page = self._pages.get(params.get("context") or "")
        if page is not None and params.get("url"):
            page._url = params["url"]
        # A page load is when a site sets or rotates its login cookies: save the
        # jar a few seconds after the last one, so even a killed browser comes
        # back signed in (the timer is only the fallback).
        if self._save_soon is not None:
            self._save_soon.cancel()
        if not self._closed:
            self._save_soon = asyncio.get_running_loop().call_later(
                SAVE_AFTER_LOAD, lambda: asyncio.ensure_future(self._save_quietly()))

    async def _save_quietly(self) -> None:
        with contextlib.suppress(Exception):
            await self.save_session()

    def _on_destroyed(self, params: dict[str, Any]) -> None:
        page = self._pages.pop(params.get("context") or "", None)
        if page is not None and not page._closed:
            page._closed = True
            page._emit("close", page)

    # -- measurement -----------------------------------------------------------------------

    def memory(self) -> dict[str, int]:
        """The platform browser's memory, and how many accounts share it."""
        return {**self._browser.memory(), "accounts": len(self._browser.contexts)}


def _url_matches_route(url: str, pattern: Any) -> bool:
    if isinstance(pattern, re.Pattern):
        return bool(pattern.search(url))
    if callable(pattern):
        return bool(pattern(url))
    text = str(pattern)
    regex = re.escape(text).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.fullmatch(regex, url) is not None


async def launch_persistent_context(
    user_data_dir: str | Path,
    *,
    share: str | None = None,
    platform: str | None = None,
    headless: bool = True,
    viewport: dict[str, int] | None = None,
    locale: str | None = None,
    user_agent: str | None = None,
    timeout_ms: int = 30_000,
    block_media: bool = True,
    extra_prefs: dict[str, Any] | None = None,
    binary: str | None = None,
    env: dict[str, str] | None = None,
    label: str | None = None,
    **_: Any,
) -> EngineContext:
    """Open one account in Zivo Browser: Playwright's `launch_persistent_context`.

    `user_data_dir` is the account's own directory - it holds the account's
    saved session. `share` names the platform browser it joins ("flow",
    "youtube", ...); accounts with the same `share` (and options) run in one
    Firefox. Without it the account gets a browser of its own.
    """
    profile = Path(user_data_dir)
    profile.mkdir(parents=True, exist_ok=True)
    prefs: dict[str, Any] = {}
    if locale:
        prefs["intl.accept_languages"] = f"{locale},{locale.split('-')[0]}"
        prefs["intl.locale.requested"] = locale
    if user_agent:
        prefs["general.useragent.override"] = user_agent
    prefs.update(extra_prefs or {})
    resolved = binary or engine_binary()
    key = "|".join([share or f"solo:{profile.resolve()}", resolved, str(headless), str(block_media),
                    repr(sorted(prefs.items())), repr(sorted((env or {}).items()))])
    browser = await shared_browser(key, resolved, headless=headless, block_media=block_media,
                                   extra_prefs=prefs, env=env, platform=share or profile.name)
    name = label or profile.name
    limit = open_timeout()
    context: EngineContext | None = None
    try:
        async with asyncio.timeout(limit):
            created = await browser.conn.send("browser.createUserContext", {})
            context = EngineContext(browser, created["userContext"], profile, timeout_ms=timeout_ms, viewport=viewport,
                                  label=name, platform=platform or share or "")
            browser.contexts[context.user_context] = context
            await context._start()
    except TimeoutError as exc:
        wedged = not await _answers(browser)
        if wedged:
            # Every account in it is as stuck as this one; a fresh process is the cure.
            log.warning("Zivo Browser did not answer while opening %s; closing it", name)
            await browser.close()
        elif context is not None:
            await context.close()
        raise BrowserTimeoutError(
            f"Zivo Browser did not open {name} within {limit:.0f}s"
            + ("; it had stopped answering and was closed" if wedged else "")
        ) from exc
    except BaseException:
        if context is not None:
            await context.close()
        raise
    network_log.register(context)
    return context


def open_timeout() -> float:
    try:
        value = float(os.getenv(OPEN_TIMEOUT_ENV, DEFAULT_OPEN_TIMEOUT))
    except ValueError:
        return DEFAULT_OPEN_TIMEOUT
    return value if value > 0 else DEFAULT_OPEN_TIMEOUT


async def _answers(browser: EngineBrowser) -> bool:
    """Whether the browser still answers a command that does no work."""
    if browser.closed:
        return False
    try:
        await browser.conn.send("browsingContext.getTree", {"maxDepth": 0}, timeout=ALIVE_PROBE_TIMEOUT)
    except BidiError:
        return True  # an error is still an answer
    except (TimeoutError, BrowserClosedError):
        return False
    return True

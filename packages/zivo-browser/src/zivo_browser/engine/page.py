"""Page, Locator, Keyboard and Mouse: the Playwright surface the wrappers call, over BiDi.

Only what the gateway uses is here (counted from the wrappers, 2026-10-31), with
Playwright's names and semantics, so moving a wrapper is a launcher change.
Locators are lazy chains resolved in the "zivo-browser" sandbox on every action: the
page shares the DOM with the sandbox and can see none of it.

Waiting happens inside the page (one round trip polls many frames), and an
action checks visibility, enabled, stability and hit-testing before it acts.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import time
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .bidi import BidiError, BrowserClosedError
from .errors import CommandTimeoutError, BrowserError, BrowserTimeoutError

if TYPE_CHECKING:
    from .context import EngineContext

SANDBOX = "zivo-browser"
_RESOLVER = resources.files(__package__).joinpath("resolve.js").read_text(encoding="utf-8")
_MISSING = "__cb_missing__"
_SLICE = 4.0  # seconds a single in-page wait runs before Python checks the clock
BODY_LIMIT = 2 * 1024 * 1024  # a larger response is announced without its body (media, not the JSON we read)
COLLECT_WINDOW = 30.0  # seconds one collector serves a page before it is replaced
COLLECT_GRACE = 5.0

# WebDriver key values for the names Playwright accepts.
KEYS = {
    "Enter": "\ue007", "Tab": "\ue004", "Escape": "\ue00c", "Backspace": "\ue003", "Delete": "\ue017",
    "ArrowUp": "\ue013", "ArrowDown": "\ue015", "ArrowLeft": "\ue012", "ArrowRight": "\ue014",
    "Home": "\ue011", "End": "\ue010", "PageUp": "\ue00e", "PageDown": "\ue00f", "Space": " ",
    "Shift": "\ue008", "Control": "\ue009", "Alt": "\ue00a", "Meta": "\ue03d", "ControlOrMeta": "\ue009",
    "F5": "\ue035", "Insert": "\ue016",
}
WAIT_UNTIL = {"commit": "none", "domcontentloaded": "interactive", "load": "complete", "networkidle": "complete"}


def _key_value(name: str) -> str:
    if name in KEYS:
        return KEYS[name]
    if len(name) == 1:
        return name
    if name.startswith("Key") and len(name) == 4:
        return name[3].lower()
    if name.startswith("Digit") and len(name) == 6:
        return name[5]
    raise BrowserError(f"Unknown key {name!r}")


def _text_arg(value: Any) -> Any:
    if isinstance(value, re.Pattern):
        flags = "i" if value.flags & re.IGNORECASE else ""
        return {"regex": value.pattern, "flags": flags}
    return value


def parse_selector(selector: str) -> list[dict[str, Any]]:
    """A Playwright selector string as resolver steps (`>>` chains included)."""
    steps: list[dict[str, Any]] = []
    for part in (p.strip() for p in selector.split(" >> ")):
        if part.startswith("xpath=") or part.startswith("//") or part.startswith("(//"):
            steps.append({"kind": "xpath", "value": part.removeprefix("xpath=")})
        elif part.startswith("text="):
            value = part[5:]
            exact = len(value) > 1 and value[0] == value[-1] and value[0] in "\"'"
            steps.append({"kind": "text", "value": value[1:-1] if exact else value, "exact": exact})
        elif part.startswith("ref="):
            steps.append({"kind": "ref", "value": part[4:]})
        elif part.startswith("css="):
            steps.append({"kind": "css", "value": part[4:]})
        elif part.startswith("nth="):
            if not steps:
                raise BrowserError(f"nth= with nothing before it: {selector!r}")
            steps[-1] = {**steps[-1], "nth": int(part[4:])}
        elif part == "visible=true":
            steps[-1] = {**steps[-1], "visible": True}
        else:
            steps.append({"kind": "css", "value": part})
    return steps


class Response:
    """A finished response as Playwright shapes it; the body is fetched on demand."""

    def __init__(self, page: Page, params: dict[str, Any]) -> None:
        self._page = page
        request = params.get("request", {})
        response = params.get("response", {})
        self._id = request.get("request")
        self.url: str = response.get("url") or request.get("url", "")
        self.status: int = int(response.get("status", 0))
        self.status_text: str = response.get("statusText", "")
        self.ok = 200 <= self.status < 300 or self.status == 0
        self.headers = {h["name"].lower(): h.get("value", {}).get("value", "") for h in response.get("headers", [])}
        self.request = Request(page, request)
        self.from_cache = bool(response.get("fromCache"))
        self._body: bytes | None = None

    async def body(self) -> bytes:
        if self._body is not None:
            return self._body
        try:
            data = await self._page._conn.send("network.getData", {"dataType": "response", "request": self._id})
        except BidiError as exc:
            raise BrowserError(f"Response body unavailable for {self.url}: {exc.message}") from exc
        payload = data.get("bytes", {})
        value = payload.get("value", "")
        body = base64.b64decode(value) if payload.get("type") == "base64" else value.encode()
        self._body = body
        return body

    async def text(self) -> str:
        return (await self.body()).decode("utf-8", errors="replace")

    async def json(self) -> Any:
        return json.loads(await self.text())

    async def finished(self) -> None:
        return None


class Request:
    def __init__(self, page: Page, request: dict[str, Any]) -> None:
        self.url: str = request.get("url", "")
        self.method: str = request.get("method", "GET")
        self.headers = {h["name"].lower(): h.get("value", {}).get("value", "") for h in request.get("headers", [])}
        kind = request.get("destination") or request.get("initiatorType") or "other"
        # Playwright's names, which the wrappers filter on: Firefox's BiDi reports an XHR's initiatorType as
        # "xmlhttprequest", so `resource_type in ("xhr", "fetch")` silently dropped every Studio XHR - and with it
        # YouTube's channel settings ("Customization page loaded no settings", 2026-11-08).
        self.resource_type: str = {"xmlhttprequest": "xhr"}.get(kind, kind)
        self._page = page

    @property
    def post_data(self) -> str | None:
        return None


class Keyboard:
    def __init__(self, page: Page) -> None:
        self._page = page

    async def _keys(self, actions: list[dict[str, Any]]) -> None:
        await self._page._perform([{"type": "key", "id": "keyboard", "actions": actions}])

    async def press(self, combo: str, *, delay: float = 0) -> None:
        names = combo.split("+") if combo != "+" else ["+"]
        values = [_key_value(n) for n in names]
        actions: list[dict[str, Any]] = [{"type": "keyDown", "value": v} for v in values]
        if delay:
            actions.append({"type": "pause", "duration": int(delay)})
        actions += [{"type": "keyUp", "value": v} for v in reversed(values)]
        await self._keys(actions)

    async def down(self, key: str) -> None:
        await self._keys([{"type": "keyDown", "value": _key_value(key)}])

    async def up(self, key: str) -> None:
        await self._keys([{"type": "keyUp", "value": _key_value(key)}])

    async def type(self, text: str, *, delay: float = 0) -> None:
        actions: list[dict[str, Any]] = []
        for char in text:
            actions.append({"type": "keyDown", "value": char})
            actions.append({"type": "keyUp", "value": char})
            if delay:
                actions.append({"type": "pause", "duration": int(delay)})
        if actions:
            await self._keys(actions)

    async def insert_text(self, text: str) -> None:
        await self._page._sandbox(
            "(t) => { const el = document.activeElement; if (!el) return false;"
            " return document.execCommand('insertText', false, t); }", text)


class Mouse:
    def __init__(self, page: Page) -> None:
        self._page = page
        self.x = 0
        self.y = 0

    async def _pointer(self, actions: list[dict[str, Any]]) -> None:
        await self._page._perform([{"type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"},
                                    "actions": actions}])

    async def move(self, x: float, y: float, *, steps: int = 1) -> None:
        steps = max(1, steps)
        moves = []
        for i in range(1, steps + 1):
            px = self.x + (x - self.x) * i / steps
            py = self.y + (y - self.y) * i / steps
            moves.append({"type": "pointerMove", "x": int(px), "y": int(py), "origin": "viewport"})
        await self._pointer(moves)
        self.x, self.y = x, y

    async def down(self, *, button: str = "left") -> None:
        await self._pointer([{"type": "pointerDown", "button": _button(button)}])

    async def up(self, *, button: str = "left") -> None:
        await self._pointer([{"type": "pointerUp", "button": _button(button)}])

    async def click(self, x: float, y: float, *, button: str = "left", click_count: int = 1, delay: float = 0) -> None:
        actions: list[dict[str, Any]] = [{"type": "pointerMove", "x": int(x), "y": int(y), "origin": "viewport"}]
        for _ in range(click_count):
            actions.append({"type": "pointerDown", "button": _button(button)})
            if delay:
                actions.append({"type": "pause", "duration": int(delay)})
            actions.append({"type": "pointerUp", "button": _button(button)})
        await self._pointer(actions)
        self.x, self.y = x, y

    async def dblclick(self, x: float, y: float, **kw: Any) -> None:
        await self.click(x, y, click_count=2, **kw)

    async def wheel(self, delta_x: float, delta_y: float) -> None:
        await self._page._perform([{"type": "wheel", "id": "wheel", "actions": [
            {"type": "scroll", "x": int(self.x), "y": int(self.y), "deltaX": int(delta_x), "deltaY": int(delta_y)}]}])


def _button(name: str) -> int:
    return {"left": 0, "middle": 1, "right": 2}.get(name, 0)


class Page:
    def __init__(self, context: EngineContext, context_id: str) -> None:
        self.context = context
        self._id = context_id
        self._conn = context._conn
        self._url = "about:blank"
        self._closed = False
        self._timeout_ms = context._timeout_ms
        self._nav_timeout_ms: int | None = None
        self._listeners: dict[str, list[Callable[..., Any]]] = {}
        # Playwright's add_locator_handler: an overlay that may appear at any
        # time (Facebook's notification prompt) is dismissed before each action.
        self._locator_handlers: list[list[Any]] = []  # [locator, handler, times left or None]
        self._handling = False
        self.collector: str | None = None
        self._collector_task: asyncio.Task[None] | None = None
        self.keyboard = Keyboard(self)
        self.mouse = Mouse(self)

    # -- identity ----------------------------------------------------------

    @property
    def url(self) -> str:
        return self._url

    @property
    def main_frame(self) -> Page:
        return self

    @property
    def request(self) -> Any:
        return self.context.request

    def is_closed(self) -> bool:
        return self._closed

    def set_default_timeout(self, ms: float) -> None:
        self._timeout_ms = int(ms)

    def set_default_navigation_timeout(self, ms: float) -> None:
        self._nav_timeout_ms = int(ms)

    def _timeout(self, ms: float | None) -> float:
        value = self._timeout_ms if ms is None else ms
        return value / 1000 if value else 3600.0

    # -- events --------------------------------------------------------------

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self._listeners.setdefault(event, []).append(handler)
        if event in ("response", "request"):
            asyncio.ensure_future(self.context._watch_network(self))
        if event == "response":
            self.collect_bodies(True)

    def remove_listener(self, event: str, handler: Callable[..., Any]) -> None:
        handlers = self._listeners.get(event, [])
        if handler in handlers:
            handlers.remove(handler)
        if event == "response" and not handlers and not self.context._listeners.get("response"):
            self.collect_bodies(False)

    # -- response bodies -----------------------------------------------------
    #
    # Firefox keeps a copy of every response a collector covers in the page's
    # own process, and frees it only when the collector goes: a page collecting
    # for 600 loads grew from 38 MB to 382 MB (2026-10-31). So a page collects
    # only while something listens for its responses, a long listen is cut into
    # windows, and the collector is dropped the moment the last listener leaves.

    def collect_bodies(self, on: bool) -> None:
        if on and self._collector_task is None and not self._closed:
            self._collector_task = asyncio.ensure_future(self._collect())
        elif not on and self._collector_task is not None:
            self._collector_task.cancel()
            self._collector_task = None

    async def _collect(self) -> None:
        held: list[str] = []
        try:
            while not self._closed:
                try:
                    result = await self._conn.send("network.addDataCollector", {
                        "dataTypes": ["response"], "maxEncodedDataSize": BODY_LIMIT, "contexts": [self._id]})
                except (BidiError, BrowserClosedError):
                    return  # an older Firefox: events flow, bodies do not
                self.collector = result["collector"]
                held.append(self.collector)
                await asyncio.sleep(COLLECT_WINDOW)
                # A fresh window first, then the old one goes after a grace for reads in flight.
                if len(held) > 1:
                    await self._drop(held.pop(0))
        finally:
            self.collector = None
            if not self._closed:  # a closed page's collectors went with it
                for old in held:
                    asyncio.ensure_future(self._drop(old, grace=COLLECT_GRACE))

    async def _drop(self, collector: str, *, grace: float = 0) -> None:
        if grace:
            await asyncio.sleep(grace)
        with contextlib.suppress(Exception):
            await self._conn.send("network.removeDataCollector", {"collector": collector})

    off = remove_listener

    def _emit(self, event: str, *args: Any) -> None:
        for handler in list(self._listeners.get(event, ())):
            try:
                result = handler(*args)
                if asyncio.iscoroutine(result):
                    asyncio.ensure_future(result)
            except Exception:  # a listener's bug never breaks the page
                import logging
                logging.getLogger(__name__).exception("Engine page listener failed (%s)", event)

    def wants(self, event: str) -> bool:
        return bool(self._listeners.get(event))

    # -- crash healing -------------------------------------------------------

    async def crashed(self) -> bool:
        """Its content process died: Firefox shows about:tabcrashed in its place."""
        try:
            result = await self._call("() => document.documentURI", [], sandbox=SANDBOX, timeout=5)
        except (BrowserError, TimeoutError):
            return False
        return str(result.get("value", "")).startswith("about:tabcrashed")

    async def heal(self) -> bool:
        """Reload a crashed page where it was. Each account has its own content
        process, so a crash costs only this page - and only until this runs."""
        if not await self.crashed():
            return False
        import logging

        logging.getLogger(__name__).warning("Engine page %s crashed on %s; reloading it", self.context.label, self._url)
        self._emit("crash", self)
        target = self._url if self._url.startswith("http") else "about:blank"
        await self._conn.send("browsingContext.navigate", {"context": self._id, "url": target, "wait": "interactive"},
                              timeout=self._timeout(None))
        return True

    # -- BiDi plumbing -------------------------------------------------------

    def _check(self) -> None:
        if self._closed:
            raise BrowserError("Target page, context or browser has been closed")

    async def _perform(self, actions: list[dict[str, Any]]) -> None:
        self._check()
        await self._conn.send("input.performActions", {"context": self._id, "actions": actions})

    async def _call(self, declaration: str, args: list[dict[str, Any]], *, sandbox: str | None, timeout: float | None = None) -> dict[str, Any]:
        self._check()
        target: dict[str, Any] = {"context": self._id}
        if sandbox:
            target["sandbox"] = sandbox
        try:
            result = await self._conn.send("script.callFunction", {
                "functionDeclaration": declaration, "target": target, "arguments": args,
                "awaitPromise": True, "resultOwnership": "none",
                "serializationOptions": {"maxDomDepth": 0, "maxObjectDepth": 0},
            }, timeout=timeout)
        except BrowserClosedError as exc:
            raise BrowserError(f"Target page, context or browser has been closed: {exc}") from exc
        if result.get("type") == "exception":
            details = result.get("exceptionDetails", {})
            text = details.get("text") or json.dumps(details.get("exception", {}))[:300]
            raise BrowserError(f"Page script failed: {text}")
        return result.get("result", {})

    async def _sandbox(self, declaration: str, *args: Any, timeout: float | None = None) -> Any:
        """Run `declaration(...args)` in the zivo-browser sandbox with the resolver loaded; JSON in, JSON out."""
        wrapped = (
            "async (...a) => { if (!window.__cb) return " + json.dumps(_MISSING) + ";"
            " const r = await (" + declaration + ")(...a.map((x) => JSON.parse(x)));"
            " return JSON.stringify(r === undefined ? null : r); }"
        )
        payload = [{"type": "string", "value": json.dumps(a)} for a in args]
        for _ in range(3):
            try:
                result = await self._call(wrapped, payload, sandbox=SANDBOX, timeout=timeout)
            except BrowserError as exc:
                if _navigated_away(exc):  # the document changed under the call; ask the new one
                    await asyncio.sleep(0.05)
                    continue
                raise
            value = result.get("value")
            if value == _MISSING:
                await self._install()
                continue
            return json.loads(value) if isinstance(value, str) else None
        raise BrowserError("The page kept navigating while Zivo Browser read it")

    async def _install(self) -> None:
        await self._call("() => { " + _RESOLVER + " }", [], sandbox=SANDBOX)

    async def _node(self, chain: list[dict[str, Any]], index: int = 0) -> dict[str, Any] | None:
        """The shared reference of the element `chain` resolves to, or None."""
        wrapped = (
            "(chain, i) => { if (!window.__cb) return " + json.dumps(_MISSING) + ";"
            " return window.__cb.resolve(JSON.parse(chain))[i] ?? null; }"
        )
        for _ in range(3):
            try:
                result = await self._call(wrapped, [{"type": "string", "value": json.dumps(chain)},
                                                   {"type": "number", "value": index}], sandbox=SANDBOX)
            except BrowserError as exc:
                if _navigated_away(exc):
                    await asyncio.sleep(0.05)
                    continue
                raise
            if result.get("value") == _MISSING:
                await self._install()
                continue
            if result.get("type") == "node":
                return {"sharedId": result["sharedId"]}
            return None
        return None

    # -- navigation ----------------------------------------------------------

    async def goto(self, url: str, *, wait_until: str = "load", timeout: float | None = None, referer: str | None = None) -> None:
        self._check()
        wait = WAIT_UNTIL.get(wait_until, "complete")
        limit = (self._nav_timeout_ms or self._timeout_ms) if timeout is None else timeout
        try:
            result = await self._conn.send("browsingContext.navigate", {"context": self._id, "url": url, "wait": wait},
                                           timeout=(limit / 1000) if limit else None)
        except TimeoutError as exc:
            raise BrowserTimeoutError(f"page.goto: Timeout {limit}ms exceeded navigating to {url}") from exc
        except BidiError as exc:
            # Navigating a page whose process just died: heal it, then go once more.
            if not await self.heal():
                raise BrowserError(f"page.goto: {exc.message} ({url})") from exc
            try:
                result = await self._conn.send("browsingContext.navigate", {"context": self._id, "url": url, "wait": wait},
                                               timeout=(limit / 1000) if limit else None)
            except BidiError as again:
                raise BrowserError(f"page.goto: {again.message} ({url})") from again
        self._url = result.get("url", url)
        if wait_until == "networkidle":
            await self.context._network_quiet(self, 0.5, self._timeout(timeout))

    async def reload(self, *, wait_until: str = "load", timeout: float | None = None) -> None:
        self._check()
        limit = self._timeout(timeout)
        try:
            await self._conn.send("browsingContext.reload", {"context": self._id, "wait": WAIT_UNTIL.get(wait_until, "complete")},
                                  timeout=limit)
        except TimeoutError as exc:
            raise BrowserTimeoutError(f"page.reload: Timeout exceeded ({self._url})") from exc
        await self._refresh_url()

    async def go_back(self, *, wait_until: str = "load", timeout: float | None = None) -> None:
        await self._conn.send("browsingContext.traverseHistory", {"context": self._id, "delta": -1})
        await self.wait_for_load_state(wait_until if wait_until != "commit" else "domcontentloaded", timeout=timeout)
        await self._refresh_url()

    async def refresh_url(self) -> str:
        """Re-read the page's address from the browser (after a click that navigated, a pushState, ...)."""
        await self._refresh_url()
        return self._url

    async def _refresh_url(self) -> None:
        tree = await self._conn.send("browsingContext.getTree", {"root": self._id, "maxDepth": 0})
        contexts = tree.get("contexts") or []
        if contexts:
            self._url = contexts[0].get("url", self._url)

    async def wait_for_load_state(self, state: str = "load", *, timeout: float | None = None) -> None:
        want = {"domcontentloaded": ("interactive", "complete"), "load": ("complete",),
                "networkidle": ("complete",)}.get(state, ("complete",))
        deadline = time.monotonic() + self._timeout(timeout)
        while True:
            try:
                ready = await self._sandbox("() => document.readyState")
            except BrowserError:
                ready = None
            if ready in want:
                break
            if time.monotonic() > deadline:
                raise BrowserTimeoutError(f"page.wait_for_load_state: Timeout exceeded waiting for {state}")
            await asyncio.sleep(0.1)
        if state == "networkidle":
            await self.context._network_quiet(self, 0.5, max(0.1, deadline - time.monotonic()))

    async def wait_for_url(self, url: Any, *, timeout: float | None = None, wait_until: str = "load") -> None:
        deadline = time.monotonic() + self._timeout(timeout)
        while True:
            await self._refresh_url()
            if _url_matches(self._url, url):
                return
            if time.monotonic() > deadline:
                raise BrowserTimeoutError(f"page.wait_for_url: Timeout exceeded waiting for {url!r} (at {self._url})")
            await asyncio.sleep(0.1)

    async def wait_for_timeout(self, ms: float) -> None:
        await asyncio.sleep(ms / 1000)

    # -- scripts ---------------------------------------------------------------

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        """Run in the page's own realm, as Playwright does: the page's globals are visible."""
        return await self._evaluate(expression, arg, element=None)

    async def _evaluate(self, expression: str, arg: Any, element: dict[str, Any] | None) -> Any:
        source = expression.strip()
        wrapped = (
            "async (__el, __arg) => { const __f = (" + source + ");"
            " const __r = typeof __f === 'function' ? await (__el ? __f(__el, JSON.parse(__arg)) : __f(JSON.parse(__arg))) : await __f;"
            " if (__r === undefined) return '__undefined__';"
            " try { return JSON.stringify(__r); } catch (e) { return JSON.stringify(String(__r)); } }"
        )
        args = [element or {"type": "null"}, {"type": "string", "value": json.dumps(arg)}]
        result = await self._call(wrapped, args, sandbox=None)
        value = result.get("value")
        if value == "__undefined__" or not isinstance(value, str):
            return None
        return json.loads(value)

    async def wait_for_function(self, expression: str, *, arg: Any = None, timeout: float | None = None, polling: Any = None) -> Any:
        deadline = time.monotonic() + self._timeout(timeout)
        # A caller's own interval is kept; otherwise start quick and back off to
        # a second, so a minutes-long wait is not ten page round trips a second.
        fixed = isinstance(polling, (int, float))
        interval = (polling / 1000) if fixed else 0.1
        while True:
            try:
                value = await self._evaluate(expression, arg, element=None)
            except BrowserError as exc:
                if not _navigated_away(exc):
                    raise
                value = None
            if value:
                return value
            if time.monotonic() > deadline:
                raise BrowserTimeoutError("page.wait_for_function: Timeout exceeded")
            await asyncio.sleep(interval)
            if not fixed:
                interval = min(1.0, interval * 1.5)

    async def add_init_script(self, script: str | None = None, *, path: str | Path | None = None) -> None:
        await self.context.add_init_script(script, path=path, contexts=[self._id])

    # -- content ---------------------------------------------------------------

    async def set_content(self, html: str, *, wait_until: str = "load", timeout: float | None = None) -> None:
        """Replace the document with `html` (Playwright's `set_content`)."""
        import urllib.parse

        await self.goto("data:text/html;charset=utf-8," + urllib.parse.quote(html), wait_until=wait_until, timeout=timeout)

    async def title(self) -> str:
        return await self._sandbox("() => document.title") or ""

    async def content(self) -> str:
        return await self._sandbox("() => (document.doctype ? new XMLSerializer().serializeToString(document.doctype) : '') + document.documentElement.outerHTML") or ""

    async def screenshot(self, *, path: str | Path | None = None, full_page: bool = False, type: str = "png",
                         quality: int | None = None, **_: Any) -> bytes:
        image_format: dict[str, Any] = {"type": f"image/{'jpeg' if type == 'jpeg' else 'png'}"}
        if type == "jpeg" and quality is not None:
            image_format["quality"] = max(1, min(100, quality)) / 100
        params: dict[str, Any] = {"context": self._id, "origin": "document" if full_page else "viewport",
                                  "format": image_format}
        data = base64.b64decode((await self._conn.send("browsingContext.captureScreenshot", params))["data"])
        if path:
            Path(path).write_bytes(data)
        return data

    async def aria_snapshot(self, *, text: bool = False, limit: int = 4000) -> str:
        """The page as an agent reads it; interactive nodes carry [ref=eN], usable as `locator("ref=eN")`."""
        lines = await self._sandbox("(text, limit) => window.__cb.snapshot(document.body || document.documentElement, 0, [], limit, {text})",
                                    text, limit)
        return "\n".join(lines or [])

    async def set_viewport_size(self, size: dict[str, int]) -> None:
        await self._conn.send("browsingContext.setViewport", {"context": self._id, "viewport": {"width": size["width"], "height": size["height"]}})

    async def bring_to_front(self) -> None:
        await self._conn.send("browsingContext.activate", {"context": self._id})

    async def close(self, **_: Any) -> None:
        if self._closed:
            return
        self._closed = True
        self.collect_bodies(False)
        try:
            await self._conn.send("browsingContext.close", {"context": self._id, "promptUnload": False}, timeout=10)
        except (BidiError, BrowserClosedError, TimeoutError):
            pass
        self.context._forget(self)
        self._emit("close", self)

    # -- locators --------------------------------------------------------------

    def locator(self, selector: str, **filters: Any) -> Locator:
        return Locator(self, parse_selector(selector))._filtered(**filters)

    async def add_locator_handler(self, locator: Locator, handler: Callable[..., Any], *,
                                  times: int | None = None, no_wait_after: bool = False) -> None:
        """Run `handler(locator)` before an action whenever `locator` is visible.

        Facebook calls it for the push-notification alertdialog that makes every
        control behind it inert; before the engine had it, the call raised an
        AttributeError that was suppressed, and the dialog was never closed.
        """
        self._locator_handlers.append([locator, handler, times])

    async def remove_locator_handler(self, locator: Locator) -> None:
        self._locator_handlers = [h for h in self._locator_handlers if h[0] is not locator]

    async def _run_locator_handlers(self) -> None:
        if self._handling or not self._locator_handlers:
            return
        self._handling = True
        try:
            for entry in list(self._locator_handlers):
                locator, handler, times = entry
                try:
                    showing = await locator.is_visible()
                except BrowserError:
                    continue
                if not showing:
                    continue
                result = handler(locator)
                if asyncio.iscoroutine(result):
                    await result
                if times is not None:
                    entry[2] = times - 1
                    if entry[2] <= 0:
                        self._locator_handlers.remove(entry)
        finally:
            self._handling = False

    def get_by_role(self, role: str, *, name: Any = None, exact: bool = False, **state: Any) -> Locator:
        step: dict[str, Any] = {"kind": "role", "value": role, "exact": exact}
        if name is not None:
            step["name"] = _text_arg(name)
        for key in ("checked", "disabled", "selected", "expanded", "level"):
            if state.get(key) is not None:
                step[key] = state[key]
        if state.get("include_hidden"):
            step["includeHidden"] = True
        return Locator(self, [step])

    def get_by_text(self, text: Any, *, exact: bool = False) -> Locator:
        return Locator(self, [{"kind": "text", "value": _text_arg(text), "exact": exact}])

    def get_by_label(self, text: Any, *, exact: bool = False) -> Locator:
        return Locator(self, [{"kind": "label", "value": _text_arg(text), "exact": exact}])

    def get_by_placeholder(self, text: Any, *, exact: bool = False) -> Locator:
        return Locator(self, [{"kind": "placeholder", "value": _text_arg(text), "exact": exact}])

    def get_by_alt_text(self, text: Any, *, exact: bool = False) -> Locator:
        return Locator(self, [{"kind": "alt", "value": _text_arg(text), "exact": exact}])

    def get_by_title(self, text: Any, *, exact: bool = False) -> Locator:
        return Locator(self, [{"kind": "title", "value": _text_arg(text), "exact": exact}])

    def get_by_test_id(self, value: str) -> Locator:
        return Locator(self, [{"kind": "testid", "value": value}])

    async def wait_for_selector(self, selector: str, *, state: str = "visible", timeout: float | None = None) -> Locator | None:
        locator = self.locator(selector).first
        await locator.wait_for(state=state, timeout=timeout)
        return locator if state in ("visible", "attached") else None

    async def query_selector(self, selector: str) -> Locator | None:
        locator = self.locator(selector).first
        return locator if await locator.count() else None

    async def click(self, selector: str, **kw: Any) -> None:
        await self.locator(selector).first.click(**kw)

    async def fill(self, selector: str, value: str, **kw: Any) -> None:
        await self.locator(selector).first.fill(value, **kw)

    async def set_input_files(self, selector: str, files: Any, **kw: Any) -> None:
        await self.locator(selector).first.set_input_files(files, **kw)

    def expect_file_chooser(self, *, timeout: float | None = None) -> _FileChooserWait:
        return _FileChooserWait(self, timeout)

    def expect_download(self, *, timeout: float | None = None) -> _DownloadWait:
        """`async with page.expect_download() as info:` - the click inside starts one."""
        return _DownloadWait(self, timeout)


class Locator:
    def __init__(self, page: Page, chain: list[dict[str, Any]]) -> None:
        self.page = page
        self._chain = chain

    def __repr__(self) -> str:
        return f"<Locator {json.dumps(self._chain)[:200]}>"

    def _with_last(self, **extra: Any) -> Locator:
        if not self._chain:
            return self
        return Locator(self.page, [*self._chain[:-1], {**self._chain[-1], **extra}])

    def _filtered(self, *, has_text: Any = None, has_not_text: Any = None, has: Locator | None = None,
                  has_not: Locator | None = None, visible: bool | None = None) -> Locator:
        loc = self
        extra: dict[str, Any] = {}
        if has_text is not None:
            extra["hasText"] = _text_arg(has_text)
        if has_not_text is not None:
            extra["hasNotText"] = _text_arg(has_not_text)
        if has is not None:
            extra["has"] = has._chain
        if has_not is not None:
            # Dropped once, and `_close_tips` closed Studio's upload dialog as
            # if it were a tip - the video was left a draft (2026-10-31).
            extra["hasNot"] = has_not._chain
        if visible is not None:
            extra["visible"] = visible
        # A filter applies to what the chain has selected so far, so one after
        # an nth(), or one the last step already carries (a second `has`),
        # starts a new step over those elements instead of replacing it.
        if extra and loc._chain and ("nth" in loc._chain[-1] or extra.keys() & loc._chain[-1].keys()):
            loc = Locator(self.page, [*loc._chain, {"kind": "self"}])
        return loc._with_last(**extra) if extra else loc

    def filter(self, **kw: Any) -> Locator:
        return self._filtered(**kw)

    def or_(self, other: Locator) -> Locator:
        """Elements matching either locator, in document order (Playwright's `or_`)."""
        return Locator(self.page, [{"kind": "or", "a": self._chain, "b": other._chain}])

    def locator(self, selector: str | Locator, **filters: Any) -> Locator:
        steps = selector._chain if isinstance(selector, Locator) else parse_selector(selector)
        return Locator(self.page, [*self._chain, *steps])._filtered(**filters)

    def get_by_role(self, role: str, **kw: Any) -> Locator:
        return Locator(self.page, [*self._chain, *self.page.get_by_role(role, **kw)._chain])

    def get_by_text(self, text: Any, *, exact: bool = False) -> Locator:
        return Locator(self.page, [*self._chain, *self.page.get_by_text(text, exact=exact)._chain])

    def get_by_label(self, text: Any, *, exact: bool = False) -> Locator:
        return Locator(self.page, [*self._chain, *self.page.get_by_label(text, exact=exact)._chain])

    def get_by_placeholder(self, text: Any, *, exact: bool = False) -> Locator:
        return Locator(self.page, [*self._chain, *self.page.get_by_placeholder(text, exact=exact)._chain])

    @property
    def first(self) -> Locator:
        return self.nth(0)

    @property
    def last(self) -> Locator:
        return self.nth(-1)

    def nth(self, index: int) -> Locator:
        if self._chain and "nth" in self._chain[-1]:
            return Locator(self.page, [*self._chain, {"kind": "self", "nth": index}])
        return self._with_last(nth=index)

    # -- reading ---------------------------------------------------------------

    async def count(self) -> int:
        return int(await self.page._sandbox("(c) => window.__cb.resolve(c).length", self._chain) or 0)

    async def all(self) -> list[Locator]:
        return [self.nth(i) for i in range(await self.count())]

    async def _read(self, body: str, timeout: float | None = None) -> Any:
        """Wait for the element to be attached, then run `body` (el => ...) on it."""
        await self.wait_for(state="attached", timeout=timeout)
        return await self.page._sandbox(f"(c) => {{ const el = window.__cb.resolve(c)[0]; return el ? ({body})(el) : null; }}", self._chain)

    async def inner_text(self, *, timeout: float | None = None) -> str:
        return await self._read("(el) => el.innerText ?? el.textContent ?? ''", timeout) or ""

    async def text_content(self, *, timeout: float | None = None) -> str | None:
        return await self._read("(el) => el.textContent", timeout)

    async def inner_html(self, *, timeout: float | None = None) -> str:
        return await self._read("(el) => el.innerHTML", timeout) or ""

    async def all_inner_texts(self) -> list[str]:
        return await self.page._sandbox("(c) => window.__cb.resolve(c).map((el) => el.innerText ?? el.textContent ?? '')", self._chain) or []

    async def all_text_contents(self) -> list[str]:
        return await self.page._sandbox("(c) => window.__cb.resolve(c).map((el) => el.textContent ?? '')", self._chain) or []

    async def get_attribute(self, name: str, *, timeout: float | None = None) -> str | None:
        return await self._read(f"(el) => el.getAttribute({json.dumps(name)})", timeout)

    async def input_value(self, *, timeout: float | None = None) -> str:
        return await self._read("(el) => el.value ?? ''", timeout) or ""

    async def is_visible(self, **_: Any) -> bool:
        return bool(await self.page._sandbox("(c) => { const el = window.__cb.resolve(c)[0]; return !!el && window.__cb.visible(el); }", self._chain))

    async def is_hidden(self, **_: Any) -> bool:
        return not await self.is_visible()

    async def is_enabled(self, *, timeout: float | None = None) -> bool:
        return bool(await self._read("(el) => window.__cb.enabled(el)", timeout))

    async def is_disabled(self, *, timeout: float | None = None) -> bool:
        return not await self.is_enabled(timeout=timeout)

    async def is_checked(self, *, timeout: float | None = None) -> bool:
        return bool(await self._read("(el) => el.checked ?? (el.getAttribute('aria-checked') === 'true')", timeout))

    async def bounding_box(self, *, timeout: float | None = None) -> dict[str, float] | None:
        return await self._read("(el) => { const r = el.getBoundingClientRect(); return r.width || r.height ? {x: r.x, y: r.y, width: r.width, height: r.height} : null; }", timeout)

    async def evaluate(self, expression: str, arg: Any = None, *, timeout: float | None = None) -> Any:
        node = await self._attached_node(timeout)
        return await self.page._evaluate(expression, arg, element=node)

    async def evaluate_all(self, expression: str, arg: Any = None) -> Any:
        nodes = [await self.page._node(self._chain, i) for i in range(await self.count())]
        source = expression.strip()
        wrapped = ("async (__arg, ...__els) => { const __r = await (" + source + ")(__els, JSON.parse(__arg));"
                   " return __r === undefined ? '__undefined__' : JSON.stringify(__r); }")
        result = await self.page._call(wrapped, [{"type": "string", "value": json.dumps(arg)}, *[n for n in nodes if n]], sandbox=None)
        value = result.get("value")
        return None if value == "__undefined__" or not isinstance(value, str) else json.loads(value)

    async def _attached_node(self, timeout: float | None) -> dict[str, Any]:
        await self.wait_for(state="attached", timeout=timeout)
        node = await self.page._node(self._chain)
        if node is None:
            raise BrowserError(f"Element went away: {self!r}")
        return node

    # -- waiting ---------------------------------------------------------------

    async def wait_for(self, *, state: str = "visible", timeout: float | None = None) -> None:
        """Poll inside the page in slices, so a navigation mid-wait is survived."""
        budget = self.page._timeout(timeout)
        deadline = time.monotonic() + budget
        body = (
            "(c, state, ms) => window.__cb.until(() => { const el = window.__cb.resolve(c)[0];"
            "  if (state === 'attached') return !!el; if (state === 'detached') return !el;"
            "  if (state === 'visible') return !!el && window.__cb.visible(el);"
            "  return !el || !window.__cb.visible(el); }, ms)"
        )
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise BrowserTimeoutError(f"locator.wait_for: Timeout {int(budget * 1000)}ms exceeded waiting for {self!r} to be {state}")
            try:
                if await self.page._sandbox(body, self._chain, state, int(min(left, _SLICE) * 1000), timeout=min(left, _SLICE) + 5):
                    return
            except BrowserError as exc:
                # A busy browser answering late is a slice lost, not a failure:
                # the wait's own deadline decides.
                if not _navigated_away(exc) and not isinstance(exc, CommandTimeoutError):
                    raise
                await asyncio.sleep(0.05)
            await self.page.heal()

    # -- acting ------------------------------------------------------------------

    async def _actionable_point(self, timeout: float | None, *, force: bool = False) -> tuple[int, int]:
        budget = self.page._timeout(timeout)
        deadline = time.monotonic() + budget
        reason = "not found"
        while True:
            await self.page._run_locator_handlers()
            try:
                point = await self.page._sandbox(
                    "async (c, force) => { const el = window.__cb.resolve(c)[0];"
                    " if (!el) return {wait: 'not found'}; return await window.__cb.actionable(el, force); }",
                    self._chain, force, timeout=10)   # actionable() awaits 2 frames: no rAF = no answer, ever
            except CommandTimeoutError:
                point = {"wait": "slow to answer (Firefox busy)"}
            if point and "x" in point:
                return point["x"], point["y"]
            reason = (point or {}).get("wait", reason)
            if reason == "not found" and await self.page.heal():
                continue
            if time.monotonic() > deadline:
                raise BrowserTimeoutError(f"locator action: Timeout {int(budget * 1000)}ms exceeded; {self!r} is {reason}")
            await asyncio.sleep(0.25)

    async def click(self, *, timeout: float | None = None, force: bool = False, button: str = "left",
                    click_count: int = 1, delay: float = 0, position: dict[str, float] | None = None, **_: Any) -> None:
        deadline = time.monotonic() + self.page._timeout(timeout)
        while True:
            x, y = await self._actionable_point(max(0.1, deadline - time.monotonic()) * 1000, force=force)
            if position:
                box = await self.bounding_box()
                if box:
                    x, y = int(box["x"] + position["x"]), int(box["y"] + position["y"])
            try:
                await self.page.mouse.click(x, y, button=button, click_count=click_count, delay=delay)
                return
            except BidiError as exc:
                # The page's process died between finding the element and pressing
                # it: heal and find it again, inside the same timeout.
                if time.monotonic() > deadline or not await self.page.heal():
                    raise BrowserError(f"locator.click: {exc.message}") from exc

    async def dblclick(self, **kw: Any) -> None:
        await self.click(click_count=2, **kw)

    async def hover(self, *, timeout: float | None = None, force: bool = False, **_: Any) -> None:
        x, y = await self._actionable_point(timeout, force=force)
        await self.page.mouse.move(x, y)

    async def focus(self, *, timeout: float | None = None) -> None:
        await self._read("(el) => { el.focus(); return true; }", timeout)

    async def scroll_into_view_if_needed(self, *, timeout: float | None = None) -> None:
        await self._read("(el) => { el.scrollIntoView({block: 'center', behavior: 'instant'}); return true; }", timeout)

    async def fill(self, value: str, *, timeout: float | None = None, force: bool = False, **_: Any) -> None:
        """Select everything in the field and type over it, as one input event (Playwright's fill)."""
        budget = self.page._timeout(timeout)
        deadline = time.monotonic() + budget
        while True:
            await self.page._run_locator_handlers()
            await self.wait_for(state="visible", timeout=max(0.1, deadline - time.monotonic()) * 1000)
            if await self._fill_once(value):
                return
            # The field was swapped out under us (a re-render, a healed crash): find it again.
            if time.monotonic() > deadline:
                raise BrowserError(f"locator.fill: could not fill {self!r}")
            await asyncio.sleep(0.1)

    async def _fill_once(self, value: str) -> bool:
        return bool(await self.page._sandbox(
            "(c, v) => { const el = window.__cb.resolve(c)[0]; if (!el) return false; el.focus();"
            " if (el.isContentEditable) { const s = getSelection(); s.selectAllChildren(el); }"
            " else if ('select' in el) { el.select(); }"
            " if (v === '') { document.execCommand('delete', false); if (!el.isContentEditable && el.value) {"
            "   const set = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value').set; set.call(el, '');"
            "   el.dispatchEvent(new Event('input', {bubbles: true})); } return true; }"
            " if (document.execCommand('insertText', false, v)) return true;"
            " const set = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value')?.set;"
            " if (set) { set.call(el, v); el.dispatchEvent(new Event('input', {bubbles: true}));"
            "  el.dispatchEvent(new Event('change', {bubbles: true})); return true; } return false; }",
            self._chain, value))

    async def clear(self, **kw: Any) -> None:
        await self.fill("", **kw)

    async def press(self, key: str, *, timeout: float | None = None, delay: float = 0, **_: Any) -> None:
        await self.page._run_locator_handlers()
        await self.focus(timeout=timeout)
        await self.page.keyboard.press(key, delay=delay)

    async def type(self, text: str, *, delay: float = 0, timeout: float | None = None, **_: Any) -> None:
        await self.page._run_locator_handlers()
        await self.focus(timeout=timeout)
        await self.page.keyboard.type(text, delay=delay)

    press_sequentially = type

    async def check(self, **kw: Any) -> None:
        await self.set_checked(True, **kw)

    async def uncheck(self, **kw: Any) -> None:
        await self.set_checked(False, **kw)

    async def set_checked(self, checked: bool, **kw: Any) -> None:
        if await self.is_checked(timeout=kw.get("timeout")) != checked:
            await self.click(**kw)

    async def select_option(self, value: Any = None, *, label: str | None = None, **_: Any) -> list[str]:
        return await self._read(
            "(el) => { const want = " + json.dumps({"value": value, "label": label}) + ";"
            " for (const o of el.options) { if ((want.value != null && o.value === String(want.value)) || (want.label != null && o.label === want.label)) {"
            "  el.value = o.value; el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); return [o.value]; } }"
            " return []; }") or []

    async def dispatch_event(self, event_type: str, **_: Any) -> None:
        await self._read(f"(el) => {{ el.dispatchEvent(new Event({json.dumps(event_type)}, {{bubbles: true}})); return true; }}")

    async def set_input_files(self, files: Any, *, timeout: float | None = None, **_: Any) -> None:
        paths = [files] if isinstance(files, (str, Path)) else list(files)
        node = await self._attached_node(timeout)
        await self.page._conn.send("input.setFiles", {"context": self.page._id, "element": node,
                                                      "files": [str(Path(p).resolve()) for p in paths]})

    async def screenshot(self, *, path: str | Path | None = None, **_: Any) -> bytes:
        node = await self._attached_node(None)
        data = base64.b64decode((await self.page._conn.send("browsingContext.captureScreenshot", {
            "context": self.page._id, "clip": {"type": "element", "element": node}}))["data"])
        if path:
            Path(path).write_bytes(data)
        return data


class FileChooser:
    def __init__(self, page: Page, node: dict[str, Any], *, multiple: bool = False) -> None:
        self.page = page
        self._node = node
        self._multiple = multiple

    def is_multiple(self) -> bool:
        """Whether the input takes several files (Playwright's, synchronous as there).

        Read when the chooser was found. Flow's image upload asks it, and with no
        such method every image-to-video, frames and ingredients request failed
        in the first seconds (2026-10-31).
        """
        return self._multiple

    async def set_files(self, files: Any, **_: Any) -> None:
        paths = [files] if isinstance(files, (str, Path)) else list(files)
        await self.page._conn.send("input.setFiles", {"context": self.page._id, "element": self._node,
                                                      "files": [str(Path(p).resolve()) for p in paths]})


class _Value:
    def __init__(self) -> None:
        self._future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    @property
    async def value(self) -> Any:
        return await self._future


class _FileChooserWait:
    """`async with page.expect_file_chooser() as info:` - the click inside opens a picker.

    BiDi has no file-dialog event on every Firefox, so the chooser is the file
    input the click activated: the page's `input[type=file]` that received the
    click (tracked in the sandbox), else the last one in the document. A hidden
    input works - `input.setFiles` does not need it visible.
    """

    def __init__(self, page: Page, timeout: float | None) -> None:
        self._page = page
        self._timeout = timeout
        self._info = _Value()
        self._opened: dict[str, Any] | None = None
        self._off: Callable[[], None] | None = None

    async def __aenter__(self) -> _Value:
        # Firefox's own signal first: `input.fileDialogOpened` names the input even when the page created it
        # detached and clicked it without adding it to the document - Meta's Reel composer since 2026-11-08,
        # where the DOM search below found nothing ("no file input appeared"). Nothing on the page changes.
        def opened(params: dict[str, Any]) -> None:
            if params.get("context") == self._page._id and params.get("element"):
                self._opened = params["element"]

        self._off = self._page._conn.on("input.fileDialogOpened", opened)
        with contextlib.suppress(Exception):
            await self._page._conn.send("session.subscribe", {"events": ["input.fileDialogOpened"], "contexts": [self._page._id]})
        await self._page._sandbox(
            "() => { window.__cbPicked = null; if (!window.__cbPickHook) { window.__cbPickHook = true;"
            " document.addEventListener('click', (e) => { const t = e.composedPath().find((n) => n.tagName === 'INPUT' && n.type === 'file');"
            "  if (t) window.__cbPicked = t; }, true); } return true; }")
        return self._info

    async def __aexit__(self, exc_type: Any, *_: Any) -> None:
        try:
            await self._wait(exc_type)
        finally:
            if self._off:
                self._off()

    async def _wait(self, exc_type: Any) -> None:
        if exc_type is not None:
            self._info._future.cancel()
            return
        deadline = time.monotonic() + self._page._timeout(self._timeout)
        while True:
            if self._opened:
                node = {"sharedId": self._opened.get("sharedId")}
                multiple = await self._page._call("(el) => !!(el && el.multiple)", [node], sandbox=SANDBOX)
                self._info._future.set_result(FileChooser(self._page, node, multiple=multiple.get("value") is True))
                return
            result = await self._page._call(
                "() => window.__cbPicked || [...document.querySelectorAll('input[type=file]')].pop() || null",
                [], sandbox=SANDBOX)
            if result.get("type") == "node":
                node = {"sharedId": result["sharedId"]}
                multiple = await self._page._call("(el) => !!(el && el.multiple)", [node], sandbox=SANDBOX)
                self._info._future.set_result(FileChooser(self._page, node, multiple=multiple.get("value") is True))
                return
            if time.monotonic() > deadline:
                raise BrowserTimeoutError("expect_file_chooser: no file input appeared")
            await asyncio.sleep(0.1)


class Download:
    """A finished download: Playwright's `suggested_filename`, `url`, `save_as`, `path`."""

    def __init__(self, url: str, suggested_filename: str, filepath: str) -> None:
        self.url = url
        self.suggested_filename = suggested_filename
        self._path = Path(filepath)

    async def path(self) -> Path:
        return self._path

    async def save_as(self, path: str | Path) -> None:
        import shutil

        await asyncio.to_thread(shutil.copyfile, self._path, Path(path))

    async def failure(self) -> str | None:
        return None


class _DownloadWait:
    """Firefox's own download events, into a folder of this page's: no file dialog, no guessing."""

    def __init__(self, page: Page, timeout: float | None) -> None:
        self._page = page
        self._timeout = timeout
        self._info = _Value()
        self._began: dict[str, Any] = {}
        self._offs: list[Callable[[], None]] = []
        self._done: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    async def __aenter__(self) -> _Value:
        import tempfile

        conn = self._page._conn
        folder = tempfile.mkdtemp(prefix="zivo-browser-download-")
        await conn.send("browser.setDownloadBehavior", {
            "downloadBehavior": {"type": "allowed", "destinationFolder": folder},
            "userContexts": [self._page.context.user_context],
        })
        await self._page.context._browser.subscribe(
            ["browsingContext.downloadWillBegin", "browsingContext.downloadEnd"], None)

        def began(params: dict[str, Any]) -> None:
            if params.get("context") == self._page._id:
                self._began[params.get("navigation") or ""] = params

        def ended(params: dict[str, Any]) -> None:
            if params.get("context") != self._page._id or self._done.done():
                return
            if params.get("status") == "complete" and params.get("filepath"):
                start = self._began.get(params.get("navigation") or "", {})
                self._done.set_result(Download(params.get("url") or start.get("url", ""),
                                               start.get("suggestedFilename") or Path(params["filepath"]).name,
                                               params["filepath"]))
            else:
                self._done.set_exception(BrowserError(f"The download did not finish: {params.get('status')}"))

        self._offs = [conn.on("browsingContext.downloadWillBegin", began), conn.on("browsingContext.downloadEnd", ended)]
        return self._info

    async def __aexit__(self, exc_type: Any, *_: Any) -> None:
        try:
            if exc_type is not None:
                self._info._future.cancel()
                return
            try:
                download = await asyncio.wait_for(self._done, self._page._timeout(self._timeout))
            except TimeoutError as exc:
                raise BrowserTimeoutError("expect_download: no download finished in time") from exc
            self._info._future.set_result(download)
        finally:
            for off in self._offs:
                off()


def _navigated_away(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(s in text for s in ("no such frame", "discarded", "realm", "context was destroyed", "no such handle",
                                   "no such node", "navigat", "dead object", "inactive document"))


def _url_matches(url: str, pattern: Any) -> bool:
    if isinstance(pattern, re.Pattern):
        return bool(pattern.search(url))
    if callable(pattern):
        return bool(pattern(url))
    text = str(pattern)
    if "*" in text:
        regex = re.escape(text).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
        return re.fullmatch(regex, url) is not None
    return url == text

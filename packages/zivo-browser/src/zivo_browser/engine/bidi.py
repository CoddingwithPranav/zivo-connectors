"""WebDriver BiDi over one WebSocket: the whole protocol layer of Zivo Browser.

BiDi is compiled into every Firefox, so this drives the stock build Google
accepts - no patched browser, no Node driver process beside it. One reader
task owns the socket; a command is a future keyed by id, an event goes to
the handlers subscribed to its method. Nothing is subscribed by default:
network events in particular cost the browser work per request, so they are
turned on only for a context that asks.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
from collections import defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import websockets

from .errors import CommandTimeoutError

log = logging.getLogger(__name__)

LISTENING = re.compile(rb"WebDriver BiDi listening on (ws://\S+)")
START_TIMEOUT = 60.0
NICE_ENV = "ZIVO_BROWSER_ENGINE_NICE"
DEFAULT_NICE = 5
SHUTDOWN_GRACE = 10.0

EventHandler = Callable[[dict[str, Any]], Awaitable[None] | None]


class BidiError(RuntimeError):
    """The browser answered a command with an error."""

    def __init__(self, method: str, error: str, message: str) -> None:
        super().__init__(f"{method}: {error}: {message}")
        self.method = method
        self.error = error
        self.message = message


class BrowserClosedError(RuntimeError):
    """The browser or its socket went away."""


class Connection:
    """One BiDi session. Commands are concurrent; replies are matched by id."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._next = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: dict[str, list[EventHandler]] = defaultdict(list)
        self._closed = asyncio.Event()
        self._reader = asyncio.create_task(self._read(), name="engine-bidi-reader")

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    async def wait_closed(self) -> None:
        await self._closed.wait()

    async def send(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        if self.closed:
            raise BrowserClosedError(f"Zivo Browser is closed ({method})")
        self._next += 1
        ident = self._next
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[ident] = future
        try:
            await self._ws.send(json.dumps({"id": ident, "method": method, "params": params or {}}))
            try:
                reply = await asyncio.wait_for(future, timeout) if timeout else await future
            except TimeoutError:
                raise CommandTimeoutError(f"Firefox did not answer {method} within {timeout:g}s") from None
        finally:
            self._pending.pop(ident, None)
        if reply.get("type") == "error":
            raise BidiError(method, reply.get("error", "error"), reply.get("message", ""))
        return reply.get("result", {})

    def on(self, event: str, handler: EventHandler) -> Callable[[], None]:
        """Call `handler` for every `event`; returns the function that stops it."""
        self._handlers[event].append(handler)

        def off() -> None:
            with contextlib.suppress(ValueError):
                self._handlers[event].remove(handler)

        return off

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                message = json.loads(raw)
                ident = message.get("id")
                if ident is not None:
                    future = self._pending.get(ident)
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
                method = message.get("method")
                for handler in list(self._handlers.get(method, ())):
                    try:
                        result = handler(message.get("params", {}))
                        if asyncio.iscoroutine(result):
                            asyncio.create_task(result)
                    except Exception:  # a handler's bug must not kill the reader
                        log.exception("Zivo Browser event handler failed for %s", method)
        except (websockets.ConnectionClosed, OSError):
            pass
        finally:
            self._closed.set()
            error = BrowserClosedError("Zivo Browser closed its connection")
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(error)
            for handler in list(self._handlers.get("engine.closed", ())):
                with contextlib.suppress(Exception):
                    result = handler({})
                    if asyncio.iscoroutine(result):
                        asyncio.create_task(result)

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._ws.close()
        self._reader.cancel()
        with contextlib.suppress(BaseException):
            await self._reader
        self._closed.set()


class Process:
    """A Firefox started with BiDi on, in its own process group."""

    def __init__(self, proc: asyncio.subprocess.Process, url: str) -> None:
        self.proc = proc
        self.url = url
        self._drain = asyncio.create_task(self._drain_stderr(), name="engine-stderr")

    @property
    def pid(self) -> int:
        return self.proc.pid

    async def _drain_stderr(self) -> None:
        # A pipe nobody reads fills at 64 KB and Firefox blocks writing to it.
        stream = self.proc.stderr
        if stream is None:
            return
        with contextlib.suppress(Exception):
            while await stream.read(65536):
                pass

    def _signal(self, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.proc.pid, sig)

    async def terminate(self) -> None:
        if self.proc.returncode is None:
            self._signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(self.proc.wait(), SHUTDOWN_GRACE)
            except TimeoutError:
                self._signal(signal.SIGKILL)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.proc.wait(), SHUTDOWN_GRACE)
        else:
            # The parent is gone; its content processes may not be.
            self._signal(signal.SIGKILL)
        self._drain.cancel()


async def launch(
    binary: str,
    profile_dir: Path,
    *,
    headless: bool = True,
    width: int = 1600,
    height: int = 900,
    env: dict[str, str] | None = None,
    extra_args: list[str] | None = None,
    start_timeout: float = START_TIMEOUT,
) -> tuple[Process, Connection]:
    """Start `binary` on `profile_dir` and open a BiDi session on it."""
    args = [binary, "--no-remote", "--profile", str(profile_dir), "--remote-debugging-port=0",
            "--width", str(width), "--height", str(height)]
    if headless:
        args.append("--headless")
    args += extra_args or []
    child_env = {**os.environ, **(env or {})}
    if headless:
        child_env["MOZ_HEADLESS"] = "1"
        child_env.setdefault("MOZ_HEADLESS_WIDTH", str(width))
        child_env.setdefault("MOZ_HEADLESS_HEIGHT", str(height))
    child_env.setdefault("MOZ_CRASHREPORTER_DISABLE", "1")
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE, env=child_env, start_new_session=True,
    )
    # Below the gateway's own server: on one core the API must answer at once,
    # and the browser takes what is left. Content processes inherit it.
    with contextlib.suppress(OSError, ValueError):
        os.setpriority(os.PRIO_PROCESS, proc.pid, int(os.getenv(NICE_ENV, DEFAULT_NICE)))
    assert proc.stderr is not None
    url: str | None = None
    tail: list[bytes] = []
    try:
        async with asyncio.timeout(start_timeout):
            while url is None:
                line = await proc.stderr.readline()
                if not line:
                    break
                tail = [*tail[-20:], line]
                if match := LISTENING.search(line):
                    url = match.group(1).decode().rstrip("/")
    except TimeoutError:
        pass
    if url is None:
        process = Process(proc, "")
        await process.terminate()
        detail = b"".join(tail).decode(errors="replace").strip()[-800:]
        raise BrowserClosedError(f"Zivo Browser did not start ({binary}): {detail or 'no output'}")
    process = Process(proc, url)
    try:
        ws = await websockets.connect(f"{url}/session", max_size=None, ping_interval=None, compression=None)
        connection = Connection(ws)
        await connection.send("session.new", {"capabilities": {"alwaysMatch": {
            "acceptInsecureCerts": False, "unhandledPromptBehavior": {
                # Nothing to decide in an alert or a leave-page prompt; a confirm or prompt() is the
                # agent's call, so it stays open (the session reports it) until answered.
                "default": "accept", "alert": "accept", "beforeUnload": "accept", "file": "accept",
                "confirm": "ignore", "prompt": "ignore"},
        }}})
    except BaseException:
        await process.terminate()
        raise
    return process, connection

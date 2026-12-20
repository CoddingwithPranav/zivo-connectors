"""EngineBrowser: one Firefox process shared by every account of one platform.

Measured on a desktop (2026-10-31, Firefox 154, Wikipedia per account): four
accounts in four Firefoxes were 1,932 MB; in one Zivo Browser, 810 MB. The
~380 MB a Firefox spends on itself is paid once per platform, and each account
adds only its own pages.

Each account is a WebDriver BiDi *user context* - its own cookie jar, storage
and cache, which no other account in the process can read - and each of its
pages is its own window, because a background tab is hidden (no
requestAnimationFrame, throttled timers) and a page can tell.

The process runs on a throwaway profile in RAM (`/dev/shm` when there is one):
nothing in it needs to outlive the process, because what an account must keep
- its login - is saved per account by `session_store`. A fresh profile per
launch also means a user context id can never meet another account's
leftover storage.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .bidi import BidiError, BrowserClosedError, launch
from .prefs import engine_prefs, write_user_js

if TYPE_CHECKING:
    from .context import EngineContext

log = logging.getLogger(__name__)

RUNTIME_ENV = "ZIVO_BROWSER_ENGINE_RUNTIME_DIR"
KIOSK_ENV = "ZIVO_BROWSER_KIOSK"
# Where compiled page scripts are kept between visits (on disk, never in RAM).
# Measured 2026-10-31, YouTube/GitHub/Flow revisited on two cores: 14 % faster
# and 15 % less CPU than with no disk cache. Unset = no disk cache at all.
CACHE_ENV = "ZIVO_BROWSER_ENGINE_CACHE_DIR"
CACHE_KB = 262_144
# Content processes per browser: one per account up to this, so accounts render
# in parallel on separate cores and one page's crash takes only its own tab.
# More processes than cores buys no parallelism, only memory: one core gets 2.
PROCESSES_ENV = "ZIVO_BROWSER_ENGINE_PROCESSES"
PROCESSES_PER_BROWSER = 6


def processes_per_browser() -> int:
    raw = os.getenv(PROCESSES_ENV, "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    try:
        cores = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cores = os.cpu_count() or 1
    return max(1, min(PROCESSES_PER_BROWSER, cores + 1))


# A browser whose last account closed stays up this long, so the next request
# joins it (~8 ms) instead of booting one (~1 s of a core). It goes sooner when
# memory is short (`_trim_periodically`). 0 closes it with its last account.
WARM_ENV = "ZIVO_BROWSER_ENGINE_WARM_SECONDS"
DEFAULT_WARM_SECONDS = 1800.0


def warm_seconds() -> float:
    try:
        return max(0.0, float(os.getenv(WARM_ENV, DEFAULT_WARM_SECONDS)))
    except ValueError:
        return DEFAULT_WARM_SECONDS


# A blank profile Firefox has already initialised once - its databases created,
# its start-up scripts compiled - copied for every launch instead of an empty
# directory. Measured on one core (2026-10-31, median of five): boot 1.94 s ->
# 0.97 s, 2.45 -> 1.15 CPU-seconds, 436 -> 334 MB. Built from a boot that never
# held an account, and copied without anything an account could leave behind.
TEMPLATE_ENV = "ZIVO_BROWSER_ENGINE_TEMPLATE"  # "off" disables it
TEMPLATE_SKIP = shutil.ignore_patterns(
    "lock", ".parentlock", "parent.lock", "cookies.sqlite*", "sessionstore*", "sessionCheckpoints.json",
    "webappsstore.sqlite*", "cache2", "crashes", "minidumps", "datareporting", "thumbnails",
    "bookmarkbackups", "session_store.json", "claude-browser-session.json", "*.log", "default", "user.js",
)
_template_lock = asyncio.Lock()
TRIM_EVERY = 300.0  # seconds between checks for a memory trim
TRIM_ABOVE = 0.6  # trim only past this fraction of the container's memory limit
WARM_CHECK_EVERY = 30.0  # seconds between checks of a warm, empty browser

_browsers: dict[str, EngineBrowser] = {}
_lock = asyncio.Lock()

# A person's Firefox says `navigator.webdriver === false`; an automated one says
# true, the first thing a bot check reads. Until our own build returns false
# natively (patched builds), the property is replaced before any
# page script runs with a *native* getter that answers false - so its
# toString() reads "[native code]" and the descriptor keeps its shape, where
# an arrow function would show its source. Workers still see the real value.
STEALTH = """() => {
  const proto = Navigator.prototype;
  const own = Object.getOwnPropertyDescriptor(proto, 'webdriver');
  if (!own || own.get === proto.javaEnabled) return;
  Object.defineProperty(proto, 'webdriver', {
    get: proto.javaEnabled, set: undefined, enumerable: own.enumerable, configurable: own.configurable,
  });
}"""

MINIMIZE = """new Promise((done) => {
  Cc['@mozilla.org/memory-reporter-manager;1'].getService(Ci.nsIMemoryReporterManager)
    .minimizeMemoryUsage(() => done(true));
})"""


def _runtime_root() -> Path:
    for candidate in (os.getenv(RUNTIME_ENV), "/dev/shm"):
        if candidate and os.access(candidate, os.W_OK):
            return Path(candidate)
    return Path(tempfile.gettempdir())


def _memory_ratio(root: Path = Path("/sys/fs/cgroup")) -> float | None:
    """This container's memory use over its limit, page cache it can drop left out.

    Read here rather than through `core.idle`, whose import of `core.firefox`
    is circular unless `core.firefox` loaded first.
    """
    try:
        limit = (root / "memory.max").read_text().strip()
        if limit == "max":
            return None
        used = int((root / "memory.current").read_text())
        stat = dict(line.split() for line in (root / "memory.stat").read_text().splitlines())
        return (used - int(stat.get("inactive_file", 0))) / int(limit)
    except (OSError, ValueError):
        return None


def live_browsers() -> list[EngineBrowser]:
    return [b for b in _browsers.values() if not b.closed]


class EngineBrowser:
    def __init__(self, key: str, binary: str, *, headless: bool, block_media: bool,
                 extra_prefs: dict[str, Any] | None, env: dict[str, str] | None, platform: str = "") -> None:
        self.key = key
        self.platform = platform or key.split("|", 1)[0]
        self.binary = binary
        self.headless = headless
        self.block_media = block_media
        self.extra_prefs = dict(extra_prefs or {})
        self.env = env
        self.profile: Path | None = None
        self.process: Any = None
        self.conn: Any = None
        self.contexts: dict[str, EngineContext] = {}
        self.page_owner: dict[str, EngineContext] = {}
        self.chrome: str | None = None
        self.subscribed: set[tuple[str, str | None]] = set()
        self.started_at = 0.0
        self.emptied_at: float | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self._trimmer: asyncio.Task[None] | None = None
        self._closing = False

    @property
    def closed(self) -> bool:
        return self.conn is None or self.conn.closed

    def is_connected(self) -> bool:
        """Playwright's name for "still running" (`ManagedBrowser.alive` asks it)."""
        return not self.closed

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process else None

    # -- start / stop --------------------------------------------------------------

    async def start(self, *, template: bool = True) -> None:
        self.profile = Path(tempfile.mkdtemp(prefix="zivo-browser-", dir=_runtime_root()))
        if template and (built := await profile_template(self.binary, self.env)) is not None:
            await asyncio.to_thread(shutil.copytree, built, self.profile, dirs_exist_ok=True)
        prefs = engine_prefs(block_media=self.block_media)
        prefs.update({
            "dom.ipc.processCount": processes_per_browser(),
            "remote.experimental.enabled": True,
            "browser.tabs.closeWindowWithLastTab": True,
        })
        if cache := os.getenv(CACHE_ENV):
            Path(cache).mkdir(parents=True, exist_ok=True)
            prefs.update({
                "browser.cache.disk.enable": True,
                "browser.cache.disk.parent_directory": cache,
                "browser.cache.disk.capacity": CACHE_KB,
                "browser.cache.disk.smart_size.enabled": False,
                "dom.script_loader.bytecode_cache.enabled": True,
                "dom.script_loader.bytecode_cache.strategy": -1,  # keep bytecode from the first run
            })
        prefs.update(self.extra_prefs)
        await asyncio.to_thread(write_user_js, self.profile, prefs)
        # A person's screen is 1920x1080 and the page a window inside it; a
        # headless Firefox reports its window size as the screen, so the window
        # is a full screen and each page's viewport is set smaller.
        extra = ["--remote-allow-system-access"]
        if not self.headless and os.getenv(KIOSK_ENV) == "1":
            extra.append("--kiosk")  # full-screen on the virtual display the live view streams
        self.process, self.conn = await launch(self.binary, self.profile, headless=self.headless, env=self.env,
                                               width=1920, height=1080, extra_args=extra)
        self.started_at = time.time()
        self.loop = asyncio.get_running_loop()
        conn = self.conn
        for event, handler in (
            ("browsingContext.load", self._nav), ("browsingContext.domContentLoaded", self._nav),
            ("browsingContext.fragmentNavigated", self._nav), ("browsingContext.historyUpdated", self._nav),
            ("browsingContext.contextDestroyed", self._destroyed), ("browsingContext.contextCreated", self._created),
            ("network.beforeRequestSent", self._route("_on_request")),
            ("network.responseCompleted", self._route("_on_response")),
            ("network.fetchError", self._route("_on_fetch_error")),
            ("log.entryAdded", self._log),
            ("engine.closed", self._died),
        ):
            conn.on(event, handler)
        await conn.send("session.subscribe", {"events": [
            "browsingContext.load", "browsingContext.domContentLoaded", "browsingContext.fragmentNavigated",
            "browsingContext.historyUpdated", "browsingContext.contextCreated", "browsingContext.contextDestroyed",
        ]})
        await conn.send("script.addPreloadScript", {"functionDeclaration": STEALTH})
        with contextlib.suppress(BidiError):
            tree = await conn.send("browsingContext.getTree", {"moz:scope": "chrome", "maxDepth": 0})
            self.chrome = (tree.get("contexts") or [{}])[0].get("context")
        self._trimmer = asyncio.create_task(self._trim_periodically(), name=f"engine-trim-{self.key}")

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        _browsers.pop(self.key, None)
        if self._trimmer:
            self._trimmer.cancel()
        if self.conn is not None and not self.conn.closed:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.conn.send("browser.close", {}), 10)
            await self.conn.close()
        if self.process is not None:
            await self.process.terminate()
        if self.profile is not None:
            await asyncio.to_thread(shutil.rmtree, self.profile, True)

    async def release(self, context: EngineContext) -> None:
        """An account closed; the process stays warm for the next, then goes."""
        self.contexts.pop(context.user_context, None)
        if self.contexts:
            return
        self.emptied_at = time.monotonic()
        if warm_seconds() <= 0:
            await self.close()

    def _died(self, _: dict[str, Any]) -> None:
        if self._closing:
            return  # close() is already terminating the process and cleaning up
        _browsers.pop(self.key, None)
        for context in list(self.contexts.values()):
            context._mark_closed()
        if self.process is not None:
            asyncio.ensure_future(self.process.terminate())
        if self.profile is not None:
            shutil.rmtree(self.profile, ignore_errors=True)

    # -- event routing -------------------------------------------------------------

    def _owner(self, params: dict[str, Any]) -> EngineContext | None:
        return self.page_owner.get(params.get("context") or "")

    def _route(self, method: str) -> Any:
        async def handler(params: dict[str, Any]) -> None:
            owner = self._owner(params)
            if owner is not None:
                await getattr(owner, method)(params)
            elif params.get("isBlocked"):  # never leave a request we did not mean to stop hanging
                with contextlib.suppress(BidiError, BrowserClosedError):
                    await self.conn.send("network.continueRequest", {"request": params["request"]["request"]})
        return handler

    def _nav(self, params: dict[str, Any]) -> None:
        if (owner := self._owner(params)) is not None:
            owner._on_nav(params)

    def _created(self, params: dict[str, Any]) -> None:
        # A popup the page opened (window.open) belongs to the account that opened it.
        if params.get("parent") or params.get("context") in self.page_owner:
            return
        owner = next((c for c in self.contexts.values() if c.user_context == params.get("userContext")), None)
        if owner is not None:
            owner._adopt_page(params)

    def _destroyed(self, params: dict[str, Any]) -> None:
        owner = self.page_owner.pop(params.get("context") or "", None)
        if owner is not None:
            owner._on_destroyed(params)

    def _log(self, params: dict[str, Any]) -> None:
        owner = self.page_owner.get((params.get("source") or {}).get("context") or "")
        if owner is not None:
            owner.log.console_entry(params)

    async def subscribe(self, events: list[str], context: str | None) -> None:
        key = (",".join(events), context)
        if key in self.subscribed or (",".join(events), None) in self.subscribed:
            return
        self.subscribed.add(key)
        params: dict[str, Any] = {"events": events}
        if context:
            params["contexts"] = [context]
        await self.conn.send("session.subscribe", params)

    # -- memory --------------------------------------------------------------------

    async def minimize_memory(self) -> bool:
        """Firefox's own "Minimize memory usage" (about:memory): GC, CC, drop caches."""
        if self.chrome is None or self.closed:
            return False
        try:
            await self.conn.send("script.evaluate", {"expression": MINIMIZE, "target": {"context": self.chrome},
                                                     "awaitPromise": True}, timeout=30)
            return True
        except (BidiError, BrowserClosedError, TimeoutError):
            return False

    async def _trim_periodically(self) -> None:
        while True:
            await asyncio.sleep(WARM_CHECK_EVERY if not self.contexts else TRIM_EVERY)
            if not self.contexts:
                # Warm and empty: kept only while it is cheap to keep.
                ratio = _memory_ratio()
                idle = time.monotonic() - (self.emptied_at or time.monotonic())
                if (ratio is not None and ratio >= TRIM_ABOVE) or idle >= warm_seconds():
                    log.info("Zivo Browser %s closed: no account for %.0fs%s.", self.key, idle,
                             f", memory at {ratio:.0%}" if ratio is not None and ratio >= TRIM_ABOVE else "")
                    await self.close()
                    return
                continue
            # A trim is 0.6 CPU-seconds of one core (measured, three heavy
            # pages): spent only when memory is actually short, and never
            # while an account is mid-action - a GC pause in a click is a slow click.
            ratio = _memory_ratio()
            if ratio is not None and ratio < TRIM_ABOVE:
                continue
            if not any(c.busy for c in self.contexts.values()):
                await self.minimize_memory()

    def memory(self) -> dict[str, int]:
        """Resident memory of every process in this browser's group, in bytes."""
        total, count = 0, 0
        group = self.pid
        if group is None:
            return {"rss": 0, "processes": 0}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                stat = Path(f"/proc/{entry}/stat").read_text()
                if int(stat.rsplit(")", 1)[1].split()[2]) != group:
                    continue
                for line in Path(f"/proc/{entry}/status").read_text().splitlines():
                    if line.startswith("VmRSS:"):
                        total += int(line.split()[1]) * 1024
                        count += 1
                        break
            except (OSError, ValueError, IndexError):
                continue
        return {"rss": total, "processes": count}


def _binary_key(binary: str) -> str:
    real = Path(binary).resolve()
    stat = real.stat()
    return f"{real}:{stat.st_size}:{int(stat.st_mtime)}"


async def profile_template(binary: str, env: dict[str, str] | None = None) -> Path | None:
    """The initialised blank profile for `binary`, built on first use; None if it cannot be."""
    if os.getenv(TEMPLATE_ENV, "").strip().lower() in ("off", "0", "false", "no"):
        return None
    root = _runtime_root() / "zivo-browser-template"
    stamp = root / ".zivo-browser-template"
    try:
        key = _binary_key(binary)
    except OSError:
        return None
    async with _template_lock:
        try:
            if stamp.read_text() == key:
                return root
        except OSError:
            pass
        try:
            await _build_template(binary, env, root, stamp, key)
        except Exception as exc:  # noqa: BLE001 - a missing template is a slower boot, never a failure
            log.warning("Zivo Browser profile template not built (%s); booting from an empty profile.", exc)
            await asyncio.to_thread(shutil.rmtree, root, True)
            return None
        return root


async def _build_template(binary: str, env: dict[str, str] | None, root: Path, stamp: Path, key: str) -> None:
    started = time.monotonic()
    blank = EngineBrowser("zivo-browser-template", binary, headless=True, block_media=True, extra_prefs=None, env=env,
                        platform="template")
    await blank.start(template=False)
    await asyncio.sleep(2)  # let start-up finish writing its databases and caches
    profile, blank.profile = blank.profile, None  # keep it through close()
    await blank.close()
    assert profile is not None
    staging = root.with_name(root.name + ".new")
    await asyncio.to_thread(shutil.rmtree, staging, True)
    await asyncio.to_thread(shutil.copytree, profile, staging, ignore=TEMPLATE_SKIP)
    await asyncio.to_thread(shutil.rmtree, profile, True)
    (staging / ".zivo-browser-template").write_text(key)
    await asyncio.to_thread(shutil.rmtree, root, True)
    staging.rename(root)
    log.info("Zivo Browser profile template built in %.1fs.", time.monotonic() - started)


async def shared_browser(key: str, binary: str, *, headless: bool, block_media: bool,
                         extra_prefs: dict[str, Any] | None, env: dict[str, str] | None,
                         platform: str = "") -> EngineBrowser:
    """The running browser for `key`, started on first use (and again after a crash)."""
    async with _lock:
        browser = _browsers.get(key)
        # A browser kept warm belongs to the loop that started it; on another
        # loop (a test's, a restarted server's) its connection is dead.
        if browser is not None and browser.loop is not None and browser.loop is not asyncio.get_running_loop():
            _browsers.pop(key, None)
            browser = None
        if browser is not None and not browser.closed and not browser._closing:
            return browser
        browser = EngineBrowser(key, binary, headless=headless, block_media=block_media,
                              extra_prefs=extra_prefs, env=env, platform=platform)
        try:
            await browser.start()
        except BaseException:
            await browser.close()
            raise
        _browsers[key] = browser
        return browser

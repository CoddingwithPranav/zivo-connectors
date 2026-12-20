"""The browser Claude drives: one Zivo Browser, one signed-in profile, many tabs.

The profile lives under `<home>/profiles/<name>/`; the engine's session store keeps
its cookies across restarts, so a site signed into once (with `zivo-browser-headless
login`) stays signed in. Tabs are named `t1`, `t2`, ... in the order they open,
including popups a site opens itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zivo_core.internal import FilesClient

from .engine import EngineContext, Page, launch_persistent_context
from .knowledge import Knowledge

log = logging.getLogger(__name__)

VIEWPORT = {"width": 1280, "height": 900}


def env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


@dataclass
class Dialog:
    """A JavaScript dialog (confirm / prompt) waiting for an answer."""

    kind: str
    message: str
    default: str = ""


@dataclass
class DownloadRecord:
    tab: str
    url: str
    filename: str
    path: str = ""
    status: str = "in progress"
    started: float = field(default_factory=time.time)
    file_id: str = ""  # set once the download is stored in Zivo Files


class Session:
    def __init__(
        self,
        home: Path,
        *,
        profile: str = "default",
        headless: bool = True,
        learn: bool = True,
        idle_minutes: float = 15,
        files: FilesClient | None = None,
    ) -> None:
        self.home = home
        self.profile = profile
        self.profile_dir = home / "profiles" / profile
        self.headless = headless
        self.learn = learn
        self.idle_seconds = idle_minutes * 60
        self.last_used = time.monotonic()
        self.idle_closed = False
        self.knowledge = Knowledge(home)
        self.files = files
        self.state: Any = None  # tools.register sets the page-state formatter
        self._context: EngineContext | None = None
        self._open_lock = asyncio.Lock()
        self._tab_ids: dict[str, str] = {}  # BiDi context id -> "tN"
        self._next_tab = 1
        self.current: str | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._flusher: asyncio.Task[None] | None = None
        self.dialogs: dict[str, Dialog] = {}  # tab -> open confirm/prompt
        self.notices: dict[str, list[str]] = {}  # tab -> things that happened that the next reply should mention
        self.downloads: list[DownloadRecord] = []
        self._pending_downloads: dict[str, DownloadRecord] = {}
        self._offs: list[Any] = []
        self._background: set[asyncio.Future[Any]] = set()
        self._uploads: set[asyncio.Future[Any]] = set()

    # -- lifecycle -------------------------------------------------------------

    async def context(self) -> EngineContext:
        self.last_used = time.monotonic()
        async with self._open_lock:
            if self._context is None or self._context.is_closed():
                self._tab_ids.clear()
                self.current = None
                self._context = await launch_persistent_context(
                    self.profile_dir,
                    headless=self.headless,
                    block_media=self.headless,  # someone can watch a visible browser: let video play
                    viewport=VIEWPORT,
                    label=self.profile_dir.name,
                    timeout_ms=30_000,
                )
                self._context.on("page", lambda page: self._name(page))
                if self.learn:
                    self._context.on("response", self._on_response)
                for page in self._context.pages:
                    self._name(page)
                await self._watch(self._context)
                if self._flusher is None:
                    self._flusher = asyncio.create_task(self._flush_periodically())
                if self.idle_closed:
                    self.idle_closed = False
                    for page in self._context.pages:
                        self.notice(self._name(page), "The browser had been closed while idle; earlier tabs are gone (sign-ins are kept).")
            return self._context

    async def _watch(self, context: EngineContext) -> None:
        """Dialogs, downloads and console messages, for every tab of this session."""
        browser = context.browser
        conn = browser.conn
        for off in self._offs:
            off()
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        await conn.send(
            "browser.setDownloadBehavior",
            {
                "downloadBehavior": {"type": "allowed", "destinationFolder": str(self.downloads_dir)},
                "userContexts": [context.user_context],
            },
        )
        await browser.subscribe(
            [
                "browsingContext.userPromptOpened",
                "browsingContext.userPromptClosed",
                "browsingContext.downloadWillBegin",
                "browsingContext.downloadEnd",
                "log.entryAdded",
            ],
            None,
        )
        self._offs = [
            conn.on("browsingContext.userPromptOpened", self._on_prompt),
            conn.on("browsingContext.userPromptClosed", self._on_prompt_closed),
            conn.on("browsingContext.downloadWillBegin", self._on_download_begin),
            conn.on("browsingContext.downloadEnd", self._on_download_end),
        ]

    @property
    def downloads_dir(self) -> Path:
        return self.home / "downloads"

    def _tab_for(self, context_id: str | None) -> str | None:
        return self._tab_ids.get(context_id or "")

    def notice(self, tab: str, text: str) -> None:
        self.notices.setdefault(tab, []).append(text)

    def take_notices(self, tab: str) -> list[str]:
        return self.notices.pop(tab, [])

    async def _on_prompt(self, params: dict[str, Any]) -> None:
        tab = self._tab_for(params.get("context"))
        if tab is None:
            return
        kind = params.get("type", "alert")
        message = params.get("message", "")
        if kind in ("alert", "beforeunload"):
            # Nothing to decide: accept it so the page is not frozen, and say what it said.
            with contextlib.suppress(Exception):
                await self.answer_dialog(tab, accept=True, context_id=params.get("context"))
            self.notice(tab, f"The page showed an {kind}: {message!r} (accepted)")
        else:
            self.dialogs[tab] = Dialog(kind, message, params.get("defaultValue", ""))

    def _on_prompt_closed(self, params: dict[str, Any]) -> None:
        if (tab := self._tab_for(params.get("context"))) is not None:
            self.dialogs.pop(tab, None)

    async def answer_dialog(self, tab: str, *, accept: bool, text: str | None = None, context_id: str | None = None) -> None:
        if context_id is None:
            context_id = next((cid for cid, name in self._tab_ids.items() if name == tab), None)
        if context_id is None or self._context is None:
            raise LookupError(f"no tab {tab!r}")
        params: dict[str, Any] = {"context": context_id, "accept": accept}
        if text is not None:
            params["userText"] = text
        await self._context.browser.conn.send("browsingContext.handleUserPrompt", params)
        self.dialogs.pop(tab, None)

    def _on_download_begin(self, params: dict[str, Any]) -> None:
        tab = self._tab_for(params.get("context")) or "?"
        record = DownloadRecord(tab=tab, url=params.get("url", ""), filename=params.get("suggestedFilename", "download"))
        self._pending_downloads[params.get("navigation") or record.url] = record
        self.downloads.append(record)
        self.downloads = self.downloads[-50:]

    def _on_download_end(self, params: dict[str, Any]) -> None:
        key = params.get("navigation") or params.get("url", "")
        record = self._pending_downloads.pop(key, None)
        if record is None:
            return
        record.status = params.get("status", "complete")
        record.path = params.get("filepath") or ""
        if record.path:
            record.filename = Path(record.path).name
        if self.files is not None and record.status == "complete" and record.path:
            task = asyncio.ensure_future(self._store_download(record))
            self._uploads.add(task)
            task.add_done_callback(self._uploads.discard)
            return
        self.notice(record.tab, f"Download {record.status}: {record.filename} (downloads tool to read it)")

    async def _store_download(self, record: DownloadRecord) -> None:
        """Copy a finished download into Zivo Files under /downloads/, so it lasts and can be shared."""
        assert self.files is not None
        try:
            meta = await self.files.put_file(f"/downloads/{record.filename}", Path(record.path), tags=["download"])
        except Exception as exc:
            log.warning("could not store download %s in Zivo Files: %s", record.filename, exc)
            self.notice(record.tab, f"Download complete: {record.filename} (saving it to Zivo Files failed: {exc})")
            return
        record.file_id = meta.id
        self.notice(record.tab, f"Download complete: {record.filename}, saved to Zivo Files as {meta.path} ({meta.id})")

    def profile_names(self) -> list[str]:
        root = self.home / "profiles"
        names = {p.name for p in root.iterdir() if p.is_dir()} if root.exists() else set()
        return sorted(names | {self.profile})

    async def use_profile(self, name: str) -> None:
        """Switch to another signed-in profile: the current Firefox closes (its sign-ins are saved first)."""
        if name == self.profile:
            return
        async with self._open_lock:
            await self._close_browser()
            self.profile = name
            self.profile_dir = self.home / "profiles" / name
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self.notices.clear()

    async def close_if_idle(self) -> bool:
        """Light when unused: close Firefox after the idle time; sign-ins are saved, the next call reopens it."""
        idle = time.monotonic() - self.last_used
        if self.idle_seconds <= 0 or self._context is None or idle <= self.idle_seconds or self._background:
            return False
        log.info("browser idle for %d s; closing it to free memory", idle)
        await self._close_browser()
        self.idle_closed = True
        return True

    async def close(self) -> None:
        self.knowledge.flush()
        if self._flusher:
            self._flusher.cancel()
            self._flusher = None
        await self._close_browser()

    async def _close_browser(self) -> None:
        self.dialogs.clear()
        if self._context is not None:
            context, self._context = self._context, None
            browser = context.browser
            with contextlib.suppress(Exception):
                await context.close()  # saves the sign-ins
            # The engine keeps an emptied browser warm for reuse; a server shutting down wants it gone now.
            with contextlib.suppress(Exception):
                await browser.close()

    async def _flush_periodically(self) -> None:
        while True:
            await asyncio.sleep(15)
            try:
                self.knowledge.flush()
            except OSError:
                log.exception("could not save site knowledge")
            await self.close_if_idle()

    # -- tabs --------------------------------------------------------------------

    def _name(self, page: Page) -> str:
        tab = self._tab_ids.get(page._id)
        if tab is None:
            tab = self._tab_ids[page._id] = f"t{self._next_tab}"
            self._next_tab += 1
        if self.current is None:
            self.current = tab
        return tab

    def tab_id(self, page: Page) -> str:
        return self._name(page)

    async def pages(self) -> dict[str, Page]:
        context = await self.context()
        return {self._name(p): p for p in context.pages}

    async def page(self, tab: str | None = None, *, new: bool = False) -> tuple[str, Page]:
        context = await self.context()
        if new:
            page = await context.new_page()
            name = self._name(page)
            self.current = name
            return name, page
        pages = {self._name(p): p for p in context.pages}
        if not pages:
            page = await context.new_page()
            name = self._name(page)
            self.current = name
            return name, page
        name = tab or self.current
        if name not in pages:
            if tab:
                raise LookupError(f"no tab {tab!r}; open tabs: {', '.join(sorted(pages))}")
            name = next(iter(pages))
        self.current = name
        return name, pages[name]

    async def run_action(self, tab: str, action: Awaitable[Any]) -> None:
        """Run a click / key press, but return early if it opens a dialog.

        Firefox does not finish an input command while a confirm() or prompt() it
        caused is open, so the action would hang until the dialog is answered. The
        action is left to finish in the background; the caller reports the dialog.
        """
        task = asyncio.ensure_future(action)
        while not task.done():
            if tab in self.dialogs:
                self._background.add(task)
                task.add_done_callback(self._background.discard)
                task.add_done_callback(lambda t: t.cancelled() or t.exception())  # retrieved, never "never retrieved"
                return
            await asyncio.wait({task}, timeout=0.05)
        task.result()

    def lock(self, tab: str) -> asyncio.Lock:
        return self._locks.setdefault(tab, asyncio.Lock())

    # -- learning --------------------------------------------------------------

    async def _on_response(self, response: Any) -> None:
        try:
            if response.request.resource_type not in ("xhr", "fetch", "other"):
                return
            content_type = response.headers.get("content-type", "")
            if "json" not in content_type:
                return
            body = None
            if response.status < 400:
                with contextlib.suppress(Exception):
                    body = await asyncio.wait_for(response.json(), 5)
            page_url = getattr(response._page, "url", "") or ""
            self.knowledge.observe(page_url, response.request.method, response.url, response.status, content_type, body)
        except Exception:  # never let learning break browsing
            log.debug("learning skipped a response", exc_info=True)

"""The tools Claude calls. Each one is small, returns compact text, and fails with a hint.

Design rules, so the agent stays fast:
- an action returns the page *after* it (one round trip instead of two);
- the page is shown as an accessibility snapshot with `[ref=eN]` handles, not
  HTML - a few hundred lines for most pages;
- what was learned about a site is shown on arrival, so a known site starts
  from its recipes and API endpoints instead of from scratch.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .engine import BrowserError, BrowserTimeoutError, Page
from .engine.bidi import BidiError, BrowserClosedError
from .knowledge import site_of
from .session import Session

log = logging.getLogger(__name__)

DEFAULT_LINES = 400
MAX_LINES = 1500
MAX_RESULT = 100_000  # Claude takes about 150k characters per tool result
SETTLE_MS = 2500

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
ACTS = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
ACTS_RISKY = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)
LOCAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

Tab = Annotated[str | None, Field(description="Tab id like 't2'. Omit for the current tab.")]
ApiUrl = Annotated[str, Field(description="Absolute URL, or a path relative to the current page's site.")]
MaxChars = Annotated[int, Field(ge=200, le=MAX_RESULT)]
Target = Annotated[str, Field(description="An element: a ref from the snapshot ('e12'), or a selector (CSS, 'text=Sign in', '//xpath').")]


def clean_text[T](value: T) -> T:
    """Replace half an emoji (a lone UTF-16 surrogate, which pages and scripts can produce) with U+FFFD.

    Such text cannot be encoded as UTF-8, so one broken title would make the whole reply unsendable.
    Strings, and strings inside lists, are cleaned; anything else is returned as it is.
    """
    if isinstance(value, str):
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")  # type: ignore[return-value]
    if isinstance(value, list):
        return [clean_text(item) for item in value]  # type: ignore[return-value]
    return value


def friendly[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Turn browser failures into short ToolErrors that tell Claude what to do next; keep replies encodable."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return clean_text(await fn(*args, **kwargs))
        except ToolError:
            raise
        except LookupError as exc:
            raise ToolError(str(exc)) from exc
        except BrowserTimeoutError as exc:
            raise ToolError(f"{exc}. If you used a ref, the page may have changed: call snapshot for fresh refs.") from exc
        except BrowserClosedError as exc:
            raise ToolError(f"The browser closed ({exc}). It reopens on the next call; retry.") from exc
        except (BrowserError, BidiError) as exc:
            raise ToolError(str(exc)) from exc
        except Exception as exc:
            log.exception("tool %s failed", fn.__name__)
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc

    return wrapper


def locate(page: Page, target: str) -> Any:
    target = target.strip()
    if target.startswith("[ref=") and target.endswith("]"):
        target = target[5:-1]
    if target.startswith("e") and target[1:].isdigit():
        target = f"ref={target}"
    return page.locator(target).first


async def settle(page: Page, ms: int = SETTLE_MS) -> None:
    """Let a click's navigation or XHR land: DOM ready, then a short network quiet."""
    with contextlib.suppress(BrowserError, TimeoutError):
        await page.wait_for_load_state("networkidle", timeout=ms)
    with contextlib.suppress(BrowserError, BidiError):
        await page.refresh_url()


def register(server: MCPServer[Any], session: Session) -> None:
    async def state(
        tab: str,
        page: Page,
        *,
        lines: int = DEFAULT_LINES,
        text: bool = False,
        show_snapshot: bool = True,
        arrived: bool = False,
        before: set[str] | None = None,
        find: str | None = None,
    ) -> str:
        """The page after an action: header, what happened, what is known about the site, the snapshot."""
        if (dialog := session.dialogs.get(tab)) is not None:
            extra = f" (default {dialog.default!r})" if dialog.default else ""
            return (
                f"[{tab}] {page.url}\nA {dialog.kind} dialog is open: {dialog.message!r}{extra}. "
                "The page is paused until you answer it with the dialog tool."
            )
        title = ""
        with contextlib.suppress(BrowserError, BidiError):
            title = await page.title()
        out = [f"[{tab}] {title} - {page.url}"]
        out += session.take_notices(tab)
        if before is not None:
            opened = sorted(set((await session.pages()).keys()) - before)
            if opened:
                out.append(f"New tab opened: {', '.join(opened)} (pass tab= to use it)")
        if arrived and page.url.startswith("http") and (brief := session.knowledge.brief(site_of(page.url))):
            out.append(brief)
        if show_snapshot:
            snap = await page.aria_snapshot(text=text or bool(find), limit=lines if not find else 20_000)
            if find:
                needle = find.lower()
                hits = [line.strip() for line in snap.splitlines() if needle in line.lower()]
                out.append(f"{len(hits)} matching {find!r}:" if hits else f"Nothing on the page matches {find!r}.")
                out += hits[:lines]
                return "\n".join(out)
            count = snap.count("\n") + 1 if snap else 0
            out.append(snap or "(nothing on the page has an accessible role; try read_text or screenshot)")
            if count > lines:
                out.append(f"... snapshot cut at {lines} lines; pass max_lines or find=, or use read_text.")
        return "\n".join(out)

    session.state = state  # used by modules that return the page after an action (interact)

    # -- seeing ------------------------------------------------------------------

    @server.tool(annotations=ACTS, title="Open a web page")
    @friendly
    async def browse(
        url: Annotated[str, Field(description="Address to open. 'example.com' is fine; https is assumed.")],
        tab: Tab = None,
        new_tab: Annotated[bool, Field(description="Open in a new tab instead of the current one.")] = False,
    ) -> str:
        """Open a web page and return it as an accessibility snapshot with [ref=eN] handles for interactive elements.

        Also lists what was learned about the site on earlier visits: notes, saved recipes and JSON API endpoints.
        """
        if "://" not in url and not url.startswith(("about:", "data:")):
            url = f"https://{url}"
        name, page = await session.page(tab, new=new_tab)
        async with session.lock(name):
            await page.goto(url, wait_until="load", timeout=45_000)
            await settle(page, 1500)
            return await state(name, page, arrived=True)

    @server.tool(annotations=READ_ONLY, title="Read the page structure")
    @friendly
    async def snapshot(
        tab: Tab = None,
        include_text: Annotated[bool, Field(description="Also list plain text nodes (longer, but shows content).")] = False,
        max_lines: Annotated[int, Field(ge=20, le=MAX_LINES)] = DEFAULT_LINES,
        find: Annotated[
            str | None,
            Field(
                description="Only lines containing this text (case-insensitive): the quickest way to get one element's ref on a big page."
            ),
        ] = None,
    ) -> str:
        """The current page as an accessibility tree; interactive elements carry [ref=eN] for click/fill."""
        name, page = await session.page(tab)
        with contextlib.suppress(BrowserError, BidiError):
            await page.refresh_url()
        return await state(name, page, lines=max_lines, text=include_text, find=find)

    @server.tool(annotations=READ_ONLY, title="Read the page text")
    @friendly
    async def read_text(
        tab: Tab = None,
        target: Annotated[str | None, Field(description="Only this element's text (ref or selector).")] = None,
        offset: Annotated[int, Field(ge=0, description="Character to start from, for long pages.")] = 0,
        max_chars: Annotated[int, Field(ge=500, le=MAX_RESULT)] = 20_000,
    ) -> str:
        """The visible text of the page (or one element), for reading articles, results and tables."""
        name, page = await session.page(tab)
        text = await (locate(page, target) if target else page.locator("body")).inner_text(timeout=10_000)
        chunk = text[offset : offset + max_chars]
        rest = len(text) - offset - len(chunk)
        tail = f"\n... {rest} more characters; call again with offset={offset + len(chunk)}" if rest > 0 else ""
        return f"[{name}] {page.url} ({len(text)} chars)\n{chunk}{tail}"

    @server.tool(annotations=READ_ONLY, title="Take a screenshot")
    @friendly
    async def screenshot(
        tab: Tab = None,
        full_page: Annotated[bool, Field(description="The whole page, not only the visible part.")] = False,
        target: Annotated[str | None, Field(description="Only this element (ref or selector).")] = None,
    ) -> Image:
        """A picture of the page, for layouts, charts, captchas and anything the snapshot cannot describe."""
        _, page = await session.page(tab)
        if target:
            data = await locate(page, target).screenshot()
            return Image(data=data, format="png")
        data = await page.screenshot(full_page=full_page, type="jpeg")
        return Image(data=data, format="jpeg")

    # -- acting ------------------------------------------------------------------

    @server.tool(annotations=ACTS_RISKY, title="Click")
    @friendly
    async def click(
        target: Annotated[
            str | None,
            Field(
                description="An element: a ref from the snapshot ('e12') or a selector. "
                "Omit and pass x/y to click a screen position instead."
            ),
        ] = None,
        tab: Tab = None,
        double: bool = False,
        button: Literal["left", "right", "middle"] = "left",
        x: Annotated[float | None, Field(description="Viewport x in CSS pixels, from a screenshot (canvas, maps).")] = None,
        y: Annotated[float | None, Field(description="Viewport y in CSS pixels.")] = None,
    ) -> str:
        """Click an element (or a screen position), wait for the page to settle, and return the page after."""
        if target is None and (x is None or y is None):
            raise ToolError("Pass a target (ref or selector), or both x and y.")
        name, page = await session.page(tab)
        async with session.lock(name):
            before = set((await session.pages()).keys())
            url = page.url
            clicks = 2 if double else 1
            if target is not None:
                await session.run_action(name, locate(page, target).click(timeout=10_000, click_count=clicks, button=button))
            else:
                await session.run_action(name, page.mouse.click(x or 0, y or 0, click_count=clicks, button=button))
            await settle(page)
            return await state(name, page, before=before, arrived=page.url != url)

    @server.tool(annotations=ACTS_RISKY, title="Type into a field")
    @friendly
    async def fill(
        target: Target,
        text: str,
        tab: Tab = None,
        submit: Annotated[bool, Field(description="Press Enter afterwards (search boxes, forms).")] = False,
        append: Annotated[bool, Field(description="Type after the existing text instead of replacing it.")] = False,
    ) -> str:
        """Type into a text field (replacing what is there), optionally submit, and return the page after."""
        name, page = await session.page(tab)
        async with session.lock(name):
            el = locate(page, target)
            url = page.url
            if append:
                await el.click(timeout=10_000)
                await page.keyboard.press("End")
                await page.keyboard.type(text)
            else:
                await el.fill(text, timeout=10_000)
            if submit:
                await session.run_action(name, el.press("Enter"))
                await settle(page)
            return await state(name, page, arrived=page.url != url)

    @server.tool(annotations=ACTS_RISKY, title="Press a key")
    @friendly
    async def press(
        key: Annotated[str, Field(description="A key or combo: 'Enter', 'Escape', 'Tab', 'ArrowDown', 'Control+a'.")],
        target: Annotated[str | None, Field(description="Focus this element first (ref or selector).")] = None,
        tab: Tab = None,
    ) -> str:
        """Press a key (on an element, or wherever focus is) and return the page after."""
        name, page = await session.page(tab)
        async with session.lock(name):
            if target:
                await session.run_action(name, locate(page, target).press(key, timeout=10_000))
            else:
                await session.run_action(name, page.keyboard.press(key))
            await settle(page, 1500)
            return await state(name, page)

    @server.tool(annotations=ACTS, title="Choose a dropdown option")
    @friendly
    async def select_option(
        target: Target,
        option: Annotated[str, Field(description="The option's visible label, or its value.")],
        tab: Tab = None,
    ) -> str:
        """Choose an option in a <select> dropdown."""
        name, page = await session.page(tab)
        async with session.lock(name):
            el = locate(page, target)
            chosen = await el.select_option(label=option) or await el.select_option(option)
            if not chosen:
                raise ToolError(f"No option {option!r} in {target}. Snapshot or read_text the dropdown to see its options.")
            await settle(page, 1000)
            return await state(name, page)

    @server.tool(annotations=ACTS, title="Hover")
    @friendly
    async def hover(target: Target, tab: Tab = None) -> str:
        """Move the mouse over an element (menus that open on hover)."""
        name, page = await session.page(tab)
        async with session.lock(name):
            await locate(page, target).hover(timeout=10_000)
            await settle(page, 800)
            return await state(name, page)

    @server.tool(annotations=ACTS, title="Scroll")
    @friendly
    async def scroll(
        direction: Literal["down", "up", "top", "bottom"] = "down",
        pages: Annotated[float, Field(gt=0, le=20, description="How many screens to scroll.")] = 1,
        target: Annotated[str | None, Field(description="Scroll this element into view instead.")] = None,
        tab: Tab = None,
    ) -> str:
        """Scroll the page (loads more results on infinite-scroll sites) and return the page after."""
        name, page = await session.page(tab)
        async with session.lock(name):
            if target:
                await locate(page, target).scroll_into_view_if_needed(timeout=10_000)
            else:
                await page.evaluate(
                    "(a) => { const h = window.innerHeight * a.pages;"
                    " if (a.dir === 'top') window.scrollTo(0, 0);"
                    " else if (a.dir === 'bottom') window.scrollTo(0, document.documentElement.scrollHeight);"
                    " else window.scrollBy(0, a.dir === 'up' ? -h : h); }",
                    {"dir": direction, "pages": pages},
                )
            await settle(page, 1500)
            return await state(name, page)

    @server.tool(annotations=READ_ONLY, title="Wait for the page")
    @friendly
    async def wait_for(
        text: Annotated[str | None, Field(description="Wait until this text is visible.")] = None,
        gone: Annotated[str | None, Field(description="Wait until this text disappears (spinners, 'Loading').")] = None,
        seconds: Annotated[float, Field(gt=0, le=90, description="The longest to wait (proxies cut requests near 100 s).")] = 10,
        tab: Tab = None,
    ) -> str:
        """Wait for text to appear or disappear, or just wait, then return the page."""
        name, page = await session.page(tab)
        ms = seconds * 1000
        if text:  # only visible matches count: <title> and hidden templates hold text too
            await page.get_by_text(text).filter(visible=True).first.wait_for(state="visible", timeout=ms)
        elif gone:
            await page.get_by_text(gone).filter(visible=True).first.wait_for(state="hidden", timeout=ms)
        else:
            await page.wait_for_timeout(ms)
        with contextlib.suppress(BrowserError, BidiError):
            await page.refresh_url()
        return await state(name, page)

    @server.tool(annotations=ACTS, title="Back, forward or reload")
    @friendly
    async def history(action: Literal["back", "forward", "reload"], tab: Tab = None) -> str:
        """Go back, forward, or reload the page."""
        name, page = await session.page(tab)
        async with session.lock(name):
            if action == "back":
                await page.go_back(timeout=30_000)
            elif action == "reload":
                await page.reload(timeout=30_000)
            else:
                await page.evaluate("() => history.forward()")
            await settle(page)
            return await state(name, page, arrived=True)

    @server.tool(annotations=ACTS, title="Manage tabs")
    @friendly
    async def tabs(
        action: Literal["list", "switch", "close"] = "list",
        tab: Annotated[str | None, Field(description="The tab to switch to or close.")] = None,
    ) -> str:
        """List open tabs, switch the current tab, or close one."""
        pages = await session.pages()
        if action != "list":
            if not tab or tab not in pages:
                raise ToolError(f"Name a tab to {action}; open tabs: {', '.join(sorted(pages)) or 'none'}")
            if action == "close":
                await pages[tab].close()
                if session.current == tab:
                    session.current = None
            else:
                session.current = tab
            pages = await session.pages()
        lines = []
        for name, page in pages.items():
            title = ""
            with contextlib.suppress(BrowserError, BidiError):
                title = await page.title()
            lines.append(f"{'*' if name == session.current else ' '} {name}  {title} - {page.url}")
        return "\n".join(lines) or "No tabs open. browse opens one."

    # -- the fast path: the site's own API, from inside the signed-in page ----------

    async def call_api(url: str, method: str, body: str | None, headers: dict[str, str] | None, tab: str | None, max_chars: int) -> str:
        _, page = await session.page(tab)
        if body is not None and not headers and body.lstrip().startswith(("{", "[")):
            headers = {"content-type": "application/json"}
        started = time.monotonic()
        result = await page.evaluate(
            "async (a) => { try { const r = await fetch(a.url, {method: a.method, headers: a.headers || {},"
            " body: a.body ?? undefined, credentials: 'include'}); const t = await r.text();"
            " return {status: r.status, url: r.url, type: r.headers.get('content-type') || '', length: t.length,"
            " body: (t.length > a.max && /[\\uD800-\\uDBFF]/.test(t[a.max - 1]) ? t.slice(0, a.max - 1) : t.slice(0, a.max))}; } catch (e) { return {error: String(e)}; } }",
            {"url": url, "method": method, "body": body, "headers": headers, "max": max_chars},
        )
        if not isinstance(result, dict):
            raise ToolError("The request returned nothing.")
        if result.get("error"):
            raise ToolError(f"Request failed: {result['error']}. Cross-site calls need the tab on that site first.")
        took = int((time.monotonic() - started) * 1000)
        cut = f" (cut at {max_chars} of {result['length']} chars)" if result["length"] > max_chars else ""
        text = result["body"]
        if "json" in result["type"] and not cut:
            with contextlib.suppress(ValueError):
                text = json.dumps(json.loads(text), indent=1, ensure_ascii=False)
        return f"{method} {result['url']} -> {result['status']} {result['type']} in {took} ms{cut}\n{text}"

    @server.tool(annotations=READ_ONLY, title="Read a site API (GET)")
    @friendly
    async def api_get(url: ApiUrl, headers: dict[str, str] | None = None, tab: Tab = None, max_chars: MaxChars = 20_000) -> str:
        """GET a URL from inside the page, with the page's cookies and sign-in, and return the reply (JSON pretty-printed).

        Reads a site's own API (endpoints are listed by site_knowledge and network) in one round trip. The tab
        must be on the same site, or the browser's CORS rules block the call.
        """
        return await call_api(url, "GET", None, headers, tab, max_chars)

    @server.tool(annotations=ACTS_RISKY, title="Send to a site API")
    @friendly
    async def api_send(
        url: ApiUrl,
        method: Literal["POST", "PUT", "PATCH", "DELETE"] = "POST",
        body: Annotated[str | None, Field(description="Request body; JSON as a string is sent as application/json.")] = None,
        headers: dict[str, str] | None = None,
        tab: Tab = None,
        max_chars: MaxChars = 20_000,
    ) -> str:
        """Send a POST/PUT/PATCH/DELETE request from inside the page, with the page's sign-in. It can change data on the site."""
        return await call_api(url, method, body, headers, tab, max_chars)

    @server.tool(annotations=ACTS_RISKY, title="Run JavaScript in the page")
    @friendly
    async def evaluate(
        script: Annotated[
            str,
            Field(
                description="A JS expression or function, e.g. '() => document.title' "
                "or '() => [...document.querySelectorAll(\"h2\")].map(e => e.textContent)'."
            ),
        ],
        tab: Tab = None,
    ) -> str:
        """Run JavaScript in the page and return its JSON result: for extracting structured data in one call."""
        _, page = await session.page(tab)
        result = await page.evaluate(script)
        text = json.dumps(result, indent=1, ensure_ascii=False, default=str)
        return text if len(text) <= 50_000 else text[:50_000] + "\n... (cut at 50000 chars)"

    # -- memory: what was learned about each site --------------------------------------

    @server.tool(annotations=READ_ONLY, title="What is known about a site")
    def site_knowledge(
        site: Annotated[str | None, Field(description="A site or URL, e.g. 'github.com'. Omit to list known sites.")] = None,
        filter: Annotated[str | None, Field(description="Only endpoints containing this text.")] = None,  # noqa: A002
    ) -> str:
        """Everything learned about a site: notes, saved recipes, and the JSON endpoints its pages call (with reply shapes)."""
        session.knowledge.flush()
        if not site:
            sites = session.knowledge.sites()
            return "Known sites: " + ", ".join(sites) if sites else "Nothing learned yet."
        return session.knowledge.full(site, filter or "")

    @server.tool(annotations=LOCAL, title="Remember how to use a site")
    def site_learn(
        site: Annotated[str, Field(description="The site this is about, e.g. 'github.com'.")],
        note: Annotated[str | None, Field(description="A fact worth remembering about using this site.")] = None,
        recipe_name: Annotated[str | None, Field(description="Name of a task, e.g. 'search products'.")] = None,
        recipe_steps: Annotated[
            str | None,
            Field(
                description="How to do it next time: URLs, selectors, endpoints, in order. Prefer stable selectors and API calls over refs."
            ),
        ] = None,
        steps: Annotated[
            list[dict[str, Any]] | None,
            Field(
                description="Optional replayable steps for run_recipe, e.g. [{\"do\": \"goto\", \"url\": \"/search?q={{query}}\"}, "
                "{\"do\": \"click\", \"target\": \"text=First result\"}, {\"do\": \"extract\", \"js\": \"() => document.title\", "
                "\"save_as\": \"title\"}]. Kinds: goto, click, fill (value, submit), press (key), select (value), wait_for (text), "
                "api_get, api_send (method, body), extract (js, save_as). {{name}} is filled from run_recipe inputs."
            ),
        ] = None,
        forget: Annotated[str | None, Field(description="A note, recipe name or endpoint signature to delete; '*' for all.")] = None,
    ) -> str:
        """Save a note or a named recipe (steps, URLs, selectors, endpoints) about a site; it is shown on later visits.

        Add structured `steps` to make the recipe replayable with run_recipe (fast repeat and scheduled runs)."""
        done = []
        if forget:
            done.append("forgot " + forget if session.knowledge.forget(site, forget) else f"nothing named {forget!r}")
        if note:
            session.knowledge.add_note(site, note)
            done.append("saved note")
        if recipe_name and recipe_steps:
            script = None
            if steps:
                from .recipes import RecipeError, parse_steps

                try:
                    parse_steps(steps)
                except RecipeError as exc:
                    raise ToolError(f"Recipe not saved: {exc}") from exc
                script = steps
            session.knowledge.set_recipe(site, recipe_name, recipe_steps, script)
            done.append(f"saved recipe {recipe_name!r}" + (f" with {len(script)} replayable steps" if script else ""))
        elif recipe_name or recipe_steps:
            raise ToolError("A recipe needs both recipe_name and recipe_steps.")
        if not done:
            raise ToolError("Pass a note, a recipe (name and steps), or forget.")
        return f"{site_of(site)}: " + "; ".join(done)

    @server.tool(annotations=ACTS_RISKY, title="Answer a page dialog")
    @friendly
    async def dialog(
        action: Literal["accept", "dismiss"],
        text: Annotated[str | None, Field(description="The answer to type, for a prompt() dialog.")] = None,
        tab: Tab = None,
    ) -> str:
        """Answer the confirm/prompt dialog a page opened (alerts are accepted automatically)."""
        name, page = await session.page(tab)
        if name not in session.dialogs:
            raise ToolError(f"No dialog is open in {name}.")
        await session.answer_dialog(name, accept=action == "accept", text=text)
        await settle(page)
        return await state(name, page)

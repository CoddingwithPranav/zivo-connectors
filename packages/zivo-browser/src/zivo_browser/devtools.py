"""What the browser saw: recent network requests, console messages, and its own health."""

from __future__ import annotations

import time
from typing import Annotated, Any
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from . import __version__
from .session import Session
from .tools import READ_ONLY, friendly

STARTED = time.time()


def register(server: MCPServer[Any], session: Session) -> None:
    @server.tool(annotations=READ_ONLY, title="Recent network requests")
    @friendly
    async def network(
        filter: Annotated[str | None, Field(description="Only URLs containing this text.")] = None,  # noqa: A002
        only_api: Annotated[bool, Field(description="Only XHR/fetch calls (a site's API), not pages, scripts or images.")] = True,
        limit: Annotated[int, Field(ge=1, le=200)] = 40,
    ) -> str:
        """Recent network requests the pages made: method, status, type, URL. Find a site's API here, then use fetch."""
        context = await session.context()
        await context._watch_all()  # from now on, if it was not already
        entries = list(context.log.entries)
        if only_api:
            entries = [e for e in entries if e["type"] in ("xmlhttprequest", "fetch", "xhr", "")]
        if filter:
            entries = [e for e in entries if filter.lower() in e["url"].lower()]
        if not entries:
            return "No matching requests yet (requests are recorded from the first browse on)."
        lines = []
        for e in entries[-limit:]:
            status = e["error"] or e["status"] or "..."
            parts = urlsplit(e["url"])
            lines.append(
                f"{e['method']} {status} {e['mime'] or '-'} {e['duration'] or '?'}ms {parts.netloc}{parts.path[:150]}"
                + (f"?{parts.query[:80]}" if parts.query else "")
            )
        return "\n".join(lines)

    @server.tool(annotations=READ_ONLY, title="Console messages")
    @friendly
    async def console(
        level: Annotated[str | None, Field(description="Only this level: error, warn, info, debug.")] = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 30,
    ) -> str:
        """Recent console messages and page errors: why a page is broken or a button does nothing."""
        context = await session.context()
        entries = [e for e in context.log.console if not level or e["level"] == level]
        if not entries:
            return "No console messages."
        names = {page._id: session.tab_id(page) for page in context.pages}
        return "\n".join(f"[{names.get(e['source'], '?')}] {e['level']}: {e['text'][:500]}" for e in entries[-limit:])

    @server.tool(annotations=READ_ONLY, title="Browser status")
    @friendly
    async def status() -> str:
        """The browser's health: version, profile, tabs, memory, what it has learned."""
        context = await session.context()
        memory = context.memory()
        tabs = await session.pages()
        return "\n".join(
            [
                f"Zivo Browser {__version__}, profile {session.profile_dir.name}, "
                f"{'headless' if session.headless else 'visible window'}, up {int(time.time() - STARTED)} s",
                f"tabs: {', '.join(f'{name} {page.url}' for name, page in tabs.items()) or 'none'}",
                f"memory: {round(memory.get('rss', 0) / 1_048_576)} MB across {memory.get('processes', 0)} Firefox processes",
                f"sites learned: {len(session.knowledge.sites())}; downloads: {len(session.downloads)}",
            ]
        )

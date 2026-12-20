"""More hands on the page: drag and drop, recipes, and separate signed-in profiles."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .knowledge import site_of
from .recipes import MAX_OUTPUT, RecipeError, run
from .session import Session
from .tools import ACTS_RISKY, LOCAL, Tab, friendly, locate, settle

PROFILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


async def _centre(page: Any, target: str) -> tuple[float, float]:
    box = await locate(page, target).bounding_box()
    if not box:
        raise ToolError(f"{target} is not visible on the page; scroll to it or check the selector.")
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def register(server: MCPServer[Any], session: Session, state: Any) -> None:
    @server.tool(annotations=ACTS_RISKY, title="Drag and drop")
    @friendly
    async def drag(
        source: Annotated[str | None, Field(description="What to drag: a ref ('e12') or selector. Or give from_x/from_y.")] = None,
        target: Annotated[str | None, Field(description="Where to drop it: a ref or selector. Or give to_x/to_y.")] = None,
        from_x: float | None = None,
        from_y: float | None = None,
        to_x: float | None = None,
        to_y: float | None = None,
        relative: Annotated[bool, Field(description="to_x/to_y are an offset from the start point (sliders: to_x=200, to_y=0).")] = False,
        tab: Tab = None,
    ) -> str:
        """Press on an element (or point), move the mouse in steps, and release over another element (or point).

        For sliders, kanban cards, sortable lists, maps and drawing canvases. Returns the page after.
        """
        tab_name, page = await session.page(tab)
        async with session.lock(tab_name):
            if source:
                sx, sy = await _centre(page, source)
            elif from_x is not None and from_y is not None:
                sx, sy = from_x, from_y
            else:
                raise ToolError("Say what to drag: source, or from_x and from_y.")
            if target:
                tx, ty = await _centre(page, target)
            elif to_x is not None and to_y is not None:
                tx, ty = (sx + to_x, sy + to_y) if relative else (to_x, to_y)
            else:
                raise ToolError("Say where to drop: target, or to_x and to_y.")
            await page.mouse.move(sx, sy)
            await page.mouse.down()
            await page.mouse.move(tx, ty, steps=12)
            await page.mouse.up()
            await settle(page, 1000)
            return await state(tab_name, page)

    @server.tool(annotations=ACTS_RISKY, title="Replay a saved recipe")
    @friendly
    async def run_recipe(
        site: Annotated[str, Field(description="The site the recipe was saved for, e.g. 'github.com'.")],
        name: Annotated[str, Field(description="The recipe's name (site_knowledge lists them).")],
        inputs: Annotated[dict[str, str] | None, Field(description="Values for the recipe's {{placeholders}}.")] = None,
        tab: Tab = None,
    ) -> str:
        """Run a recipe saved with site_learn(steps=...) step by step, without re-planning each click: fast and cheap for repeat
        and scheduled tasks. Stops at the first failing step and says which, so you can fix it and save the recipe again."""
        recipe = session.knowledge.recipe(site, name)
        if recipe is None:
            raise ToolError(f"No recipe {name!r} for {site_of(site)}. site_knowledge(site) lists what is saved.")
        script = recipe.get("script")
        if not script:
            raise ToolError(f"Recipe {name!r} has only prose, no structured steps to replay. Save steps with site_learn(steps=[...]).")
        from .recipes import parse_steps

        steps = parse_steps(script)
        try:
            saved, tab_name = await run(session, steps, inputs or {}, tab)
        except RecipeError as exc:
            _, page = await session.page(tab)
            raise ToolError(f"{exc}. The page is now {page.url}. Fix the step and save the recipe again with site_learn.") from exc
        _, page = await session.page(tab_name)
        lines = [f"Ran {len(steps)}/{len(steps)} steps of {name!r} on {site_of(site)}. [{tab_name}] {page.url}"]
        for key, value in saved.items():
            cut = value if len(value) <= MAX_OUTPUT else value[:MAX_OUTPUT] + f"... ({len(value)} chars)"
            lines.append(f"{key}:\n{cut}")
        return "\n".join(lines)

    @server.tool(annotations=LOCAL, title="Browser profiles")
    @friendly
    async def profiles(
        action: Annotated[Literal["list", "use"], Field(description="list profiles, or use one (created if new).")],
        name: Annotated[str | None, Field(description="Profile name, e.g. 'work' or 'test-account'.")] = None,
    ) -> str:
        """Separate signed-in browser identities (cookies, sign-ins, storage). Switching closes the current Firefox; sign-ins are kept."""
        if action == "list":
            known = session.profile_names()
            return "Profiles: " + ", ".join(f"{p} (in use)" if p == session.profile else p for p in known)
        if not name or not PROFILE.match(name):
            raise ToolError("Give a profile name: lowercase letters, digits, '-' or '_', up to 32 characters.")
        await session.use_profile(name)
        return f"Now using profile {name!r}. Earlier tabs closed; sign-ins of each profile are kept."


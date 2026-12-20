"""Replayable recipes: a saved task as structured steps, run without Claude re-deciding each click.

A recipe step is a small JSON object, e.g.

    {"do": "goto", "url": "https://shop.example/search?q={{query}}"}
    {"do": "fill", "target": "[aria-label=Search]", "value": "{{query}}", "submit": true}
    {"do": "click", "target": "text=Next"}
    {"do": "wait_for", "text": "results"}
    {"do": "extract", "js": "() => [...document.querySelectorAll('h2')].map(h => h.innerText)", "save_as": "titles"}
    {"do": "api_get", "url": "/api/orders?page=1", "save_as": "orders"}

`{{name}}` is replaced by an input or by an earlier step's `save_as` value.
A run stops at the first step that fails and says which, so the recipe can be repaired.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal
from urllib.parse import urljoin

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .engine import Page
from .session import Session
from .tools import locate, settle

VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
MAX_OUTPUT = 4000


class RecipeError(ValueError):
    pass


class _Step(BaseModel):
    timeout: int = Field(default=10_000, ge=500, le=90_000, description="Milliseconds this step may take.")


class Goto(_Step):
    do: Literal["goto"]
    url: str


class Click(_Step):
    do: Literal["click"]
    target: str


class Fill(_Step):
    do: Literal["fill"]
    target: str
    value: str
    submit: bool = False


class Press(_Step):
    do: Literal["press"]
    key: str


class Select(_Step):
    do: Literal["select"]
    target: str
    value: str


class WaitFor(_Step):
    do: Literal["wait_for"]
    text: str


class ApiGet(_Step):
    do: Literal["api_get"]
    url: str
    save_as: str | None = None


class ApiSend(_Step):
    do: Literal["api_send"]
    url: str
    method: Literal["POST", "PUT", "PATCH", "DELETE"] = "POST"
    body: str | None = None
    save_as: str | None = None


class Extract(_Step):
    do: Literal["extract"]
    js: str
    save_as: str


Step = Annotated[Goto | Click | Fill | Press | Select | WaitFor | ApiGet | ApiSend | Extract, Field(discriminator="do")]
_STEPS = TypeAdapter(list[Step])


def parse_steps(raw: list[dict[str, Any]]) -> list[Any]:
    try:
        return _STEPS.validate_python(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = first["loc"][0] if first["loc"] else 0
        index = where + 1 if isinstance(where, int) else 1
        raise RecipeError(f"step {index} is not valid: {first['msg']} (fields: {'.'.join(str(p) for p in first['loc'][1:])})") from exc


def substitute(text: str, values: dict[str, str]) -> str:
    def one(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise RecipeError(f"the recipe needs an input named {name!r}; pass it in inputs")
        return values[name]

    return VAR.sub(one, text)


def describe(step: Any) -> str:
    detail = getattr(step, "target", None) or getattr(step, "url", None) or getattr(step, "text", None) or getattr(step, "key", None) or ""
    return f"{step.do} {detail}".strip()


async def _fetch(page: Page, url: str, method: str, body: str | None) -> str:
    headers = {"content-type": "application/json"} if body and body.lstrip().startswith(("{", "[")) else {}
    result = await page.evaluate(
        "async (a) => { const r = await fetch(a.url, {method: a.method, headers: a.headers, body: a.body ?? undefined,"
        " credentials: 'include'}); return {status: r.status, text: await r.text()}; }",
        {"url": url, "method": method, "body": body, "headers": headers},
    )
    if result["status"] >= 400:
        raise RecipeError(f"{method} {url} answered HTTP {result['status']}")
    text = result["text"]
    try:
        return json.dumps(json.loads(text), indent=1, ensure_ascii=False)
    except ValueError:
        return text


async def run(session: Session, steps: list[Any], inputs: dict[str, str], tab: str | None = None) -> tuple[dict[str, str], str]:
    """Run steps in order on one tab; returns (saved values, tab name). Raises RecipeError naming the failing step."""
    values = dict(inputs)
    saved: dict[str, str] = {}
    name, page = await session.page(tab)
    for index, step in enumerate(steps, start=1):
        try:
            async with session.lock(name):
                await _one(session, name, page, step, values, saved)
        except RecipeError as exc:
            raise RecipeError(f"step {index} ({describe(step)}) failed: {exc}") from exc
        except Exception as exc:
            raise RecipeError(f"step {index} ({describe(step)}) failed: {type(exc).__name__}: {exc}") from exc
    return saved, name


async def _one(session: Session, tab: str, page: Page, step: Any, values: dict[str, str], saved: dict[str, str]) -> None:
    sub = lambda text: substitute(text, values)  # noqa: E731
    match step:
        case Goto():
            url = sub(step.url)
            target = urljoin(page.url, url) if page.url.startswith("http") else url
            await page.goto(target if "://" in target else f"https://{target}", timeout=step.timeout)
            await settle(page)
        case Click():
            await session.run_action(tab, locate(page, sub(step.target)).click(timeout=step.timeout))
            await settle(page)
        case Fill():
            el = locate(page, sub(step.target))
            await el.fill(sub(step.value), timeout=step.timeout)
            if step.submit:
                await session.run_action(tab, el.press("Enter"))
                await settle(page)
        case Press():
            await session.run_action(tab, page.keyboard.press(sub(step.key)))
            await settle(page, 1000)
        case Select():
            el = locate(page, sub(step.target))
            value = sub(step.value)
            if not (await el.select_option(label=value) or await el.select_option(value)):
                raise RecipeError(f"no option {value!r}")
        case WaitFor():
            await page.get_by_text(sub(step.text)).filter(visible=True).first.wait_for(state="visible", timeout=step.timeout)
        case ApiGet():
            out = await _fetch(page, sub(step.url), "GET", None)
            if step.save_as:
                values[step.save_as] = saved[step.save_as] = out
        case ApiSend():
            out = await _fetch(page, sub(step.url), step.method, sub(step.body) if step.body else None)
            if step.save_as:
                values[step.save_as] = saved[step.save_as] = out
        case Extract():
            result = await page.evaluate(step.js)
            out = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
            values[step.save_as] = saved[step.save_as] = out

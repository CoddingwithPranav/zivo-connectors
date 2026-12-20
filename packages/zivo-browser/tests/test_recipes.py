"""Structured recipes: saved with site_learn, replayed by run_recipe step by step."""

from __future__ import annotations

import pytest
from mcp import Client
from zivo_browser.recipes import RecipeError, parse_steps, substitute

from .conftest import needs_firefox
from .site import Site
from .test_browser import call


def test_parse_steps_accepts_every_kind() -> None:
    steps = parse_steps([
        {"do": "goto", "url": "/"}, {"do": "click", "target": "text=Go"}, {"do": "fill", "target": "#q", "value": "x", "submit": True},
        {"do": "press", "key": "Enter"}, {"do": "select", "target": "#s", "value": "a"}, {"do": "wait_for", "text": "done"},
        {"do": "api_get", "url": "/api", "save_as": "r"}, {"do": "api_send", "url": "/api", "body": "{}", "save_as": "s"},
        {"do": "extract", "js": "() => 1", "save_as": "n"},
    ])
    assert [s.do for s in steps] == ["goto", "click", "fill", "press", "select", "wait_for", "api_get", "api_send", "extract"]


def test_parse_steps_rejects_unknown_kind() -> None:
    with pytest.raises(RecipeError, match="step 1"):
        parse_steps([{"do": "teleport"}])


def test_recipe_substitutes_inputs() -> None:
    assert substitute("/search?q={{query}}&n={{ n }}", {"query": "red kettle", "n": "2"}) == "/search?q=red kettle&n=2"


def test_missing_input_is_reported() -> None:
    with pytest.raises(RecipeError, match="query"):
        substitute("{{query}}", {})


@needs_firefox
async def test_save_and_run_recipe(client: Client, site: Site) -> None:
    host = site.url.split("//")[1]
    steps = [
        {"do": "goto", "url": site.url},
        {"do": "fill", "target": "[aria-label=Search]", "value": "{{query}}", "submit": True},
        {"do": "wait_for", "text": "found"},
        {"do": "extract", "js": "() => document.querySelector('#results').innerText", "save_as": "results"},
        {"do": "api_get", "url": "/api/search?q={{query}}", "save_as": "api"},
    ]
    text, _, error = await call(client, "site_learn", site=host, recipe_name="search", recipe_steps="search the shop", steps=steps)
    assert not error, text
    out, _, error = await call(client, "run_recipe", site=host, name="search", inputs={"query": "teapot"})
    assert not error, out
    assert "5/5 steps" in out and "Green teapot" in out and '"total": 1' in out


@needs_firefox
async def test_recipe_stops_at_failing_step(client: Client, site: Site) -> None:
    host = site.url.split("//")[1]
    steps = [{"do": "goto", "url": site.url}, {"do": "click", "target": "text=No such button", "timeout": 1500},
             {"do": "goto", "url": f"{site.url}/tools"}]
    await call(client, "site_learn", site=host, recipe_name="broken", recipe_steps="fails", steps=steps)
    out, _, error = await call(client, "run_recipe", site=host, name="broken")
    assert error and "step 2" in out and "click" in out
    page, _, _ = await call(client, "snapshot")
    assert "Tools" not in page.split("\n")[0]  # step 3 never ran


@needs_firefox
async def test_prose_only_recipe_cannot_be_replayed(client: Client, site: Site) -> None:
    host = site.url.split("//")[1]
    await call(client, "site_learn", site=host, recipe_name="prose", recipe_steps="click around")
    out, _, error = await call(client, "run_recipe", site=host, name="prose")
    assert error and "steps" in out

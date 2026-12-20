from __future__ import annotations

from pathlib import Path

from zivo_browser.knowledge import Knowledge, fold_path, host_of, site_of


def test_hosts_and_sites() -> None:
    assert host_of("https://www.GitHub.com/x") == "github.com"
    assert site_of("api.github.com") == "github.com"
    assert site_of("shop.example.co.uk") == "example.co.uk"
    assert site_of("http://127.0.0.1:8000/x") == "127.0.0.1"
    assert site_of("localhost") == "localhost"


def test_ids_are_folded_out_of_paths() -> None:
    assert fold_path("/users/12345/repos") == "/users/:id/repos"
    assert fold_path("/item/550e8400-e29b-41d4-a716-446655440000") == "/item/:id"
    assert fold_path("/v1/search") == "/v1/search"


def test_observe_keeps_shapes_not_values_and_ignores_third_parties(tmp_path: Path) -> None:
    k = Knowledge(tmp_path)
    page = "https://www.shop.com/products"
    k.observe(page, "GET", "https://api.shop.com/v2/items/991?page=2&q=red", 200, "application/json",
              {"items": [{"id": 1, "name": "secret-value"}]})
    k.observe(page, "POST", "https://www.google-analytics.com/collect", 200, "application/json", {})
    k.observe(page, "GET", "https://other.com/api", 200, "application/json", {"x": 1})
    k.flush()
    data = k.load("shop.com")
    assert list(data["endpoints"]) == ["GET api.shop.com/v2/items/:id"]
    entry = data["endpoints"]["GET api.shop.com/v2/items/:id"]
    assert entry["query"] == ["page", "q"]
    assert "secret-value" not in entry["shape"] and '"name":"string"' in entry["shape"]
    assert "other.com" not in k.sites()


def test_notes_recipes_and_forget_persist(tmp_path: Path) -> None:
    k = Knowledge(tmp_path)
    k.add_note("example.com", "Login button is top right")
    k.add_note("example.com", "Login button is top right")  # no duplicates
    k.set_recipe("example.com", "search", "1. browse /search?q=...")
    again = Knowledge(tmp_path)
    assert again.load("example.com")["notes"] == ["Login button is top right"]
    assert "recipes: search" in again.brief("www.example.com")
    assert "### search" in again.full("example.com")
    assert again.forget("example.com", "search") and not again.load("example.com")["recipes"]
    assert again.forget("example.com", "*") and again.brief("example.com") == ""

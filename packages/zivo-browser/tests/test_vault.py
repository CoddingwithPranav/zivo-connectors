"""The secrets vault: encrypted at rest, values never in a tool reply, typed into pages by name."""

from __future__ import annotations

import base64
import os
import secrets
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from mcp import Client
from zivo_browser.app import build
from zivo_browser.vault import Vault, VaultError

from .conftest import connected, make_config, needs_firefox
from .site import Site
from .test_browser import call, ref_of

KEY = base64.b64encode(secrets.token_bytes(32)).decode()
SECRET = "hunter2-very-secret-value"


def test_vault_roundtrip(tmp_path: Path) -> None:
    vault = Vault(tmp_path / "vault.json", KEY)
    vault.set("github-token", SECRET)
    assert vault.get("github-token") == SECRET
    assert vault.names() == ["github-token"]
    assert SECRET.encode() not in (tmp_path / "vault.json").read_bytes()
    assert (tmp_path / "vault.json").stat().st_mode & 0o777 == 0o600
    assert Vault(tmp_path / "vault.json", KEY).get("github-token") == SECRET
    vault.remove("github-token")
    assert vault.names() == []


def test_vault_wrong_key_fails(tmp_path: Path) -> None:
    Vault(tmp_path / "vault.json", KEY).set("a", "b")
    other = base64.b64encode(secrets.token_bytes(32)).decode()
    with pytest.raises(VaultError, match="key"):
        Vault(tmp_path / "vault.json", other).get("a")


def test_vault_bad_key_format(tmp_path: Path) -> None:
    with pytest.raises(VaultError, match="32"):
        Vault(tmp_path / "vault.json", base64.b64encode(b"short").decode())


def test_vault_names_are_validated(tmp_path: Path) -> None:
    with pytest.raises(VaultError, match="name"):
        Vault(tmp_path / "vault.json", KEY).set("bad name!", "x")


def test_missing_secret_names_what_exists(tmp_path: Path) -> None:
    vault = Vault(tmp_path / "vault.json", KEY)
    vault.set("one", "1")
    with pytest.raises(LookupError, match="one"):
        vault.get("two")


@pytest.fixture(scope="module")
async def vclient(tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[Client]:
    app = build(make_config(tmp_path_factory.mktemp("vault"), vault_key=KEY))
    async with connected(app.server) as c:
        yield c
    await app.session.close()


async def test_vault_tools_never_echo_values(vclient: Client) -> None:
    text, _, error = await call(vclient, "vault_save", name="site-pw", value=SECRET)
    assert not error and SECRET not in text
    listing, _, _ = await call(vclient, "vault", action="list")
    assert "site-pw" in listing and SECRET not in listing


async def test_vault_add_opens_the_form(vclient: Client) -> None:
    tools = {t.name: t for t in (await vclient.list_tools()).tools}
    assert tools["vault"].meta["ui"]["resourceUri"] == "ui://zivo-browser/vault.html"
    assert tools["vault_save"].meta["ui"]["visibility"] == ["app"]
    text, _, error = await call(vclient, "vault", action="add", name="new-key")
    assert not error and "new-key" in text


@needs_firefox
async def test_fill_secret_types_without_revealing(vclient: Client, site: Site) -> None:
    await call(vclient, "vault_save", name="login-pw", value=SECRET)
    snap, _, _ = await call(vclient, "browse", url=f"{site.url}/login")
    await call(vclient, "fill", target=ref_of(snap, "User"), text="bob")
    text, _, error = await call(vclient, "fill_secret", target=ref_of(snap, "Password"), name="login-pw")
    assert not error, text
    assert SECRET not in text
    check, _, _ = await call(vclient, "evaluate", script=f"() => document.querySelector('[name=pw]').value === {SECRET!r}")
    assert "true" in check


async def test_vault_remove(vclient: Client) -> None:
    await call(vclient, "vault_save", name="temp", value="x")
    await call(vclient, "vault", action="remove", name="temp")
    listing, _, _ = await call(vclient, "vault", action="list")
    assert "temp" not in listing


async def test_vault_without_key_explains(client: Client) -> None:
    text, _, error = await call(client, "vault", action="list")
    assert error and "ZIVO_VAULT_KEY" in text


def test_env_not_polluted() -> None:
    assert "ZIVO_VAULT_KEY" not in os.environ

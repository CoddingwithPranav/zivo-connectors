"""The secrets vault: passwords, API keys and codes Claude can *use* without ever seeing them.

Values are encrypted at rest with AES-256-GCM (key `ZIVO_VAULT_KEY`, base64 of
32 bytes; the secret's name is bound in as associated data). They enter through
an in-chat form (`vault` with action=add opens it) and leave only into a page
field (`fill_secret`). No tool reply contains a value.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import re
import secrets
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .session import Session
from .tools import Tab, Target, friendly, locate, settle

RESOURCE = "ui://zivo-browser/vault.html"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
LOCAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
LOCAL_RISKY = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
TYPES = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)
NO_KEY = "The vault is off: set ZIVO_VAULT_KEY (make one with `zivo-browser secret --vault-key`) and restart Zivo Browser."


class VaultError(ValueError):
    pass


class Vault:
    def __init__(self, path: Path, key_b64: str) -> None:
        try:
            key = base64.b64decode(key_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise VaultError("ZIVO_VAULT_KEY is not valid base64") from exc
        if len(key) != 32:
            raise VaultError("ZIVO_VAULT_KEY must decode to 32 bytes")
        self._aead = AESGCM(key)
        self.path = path

    def _load(self) -> dict[str, dict[str, str]]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text())

    def _save(self, data: dict[str, dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
        tmp.replace(self.path)

    @staticmethod
    def check_name(name: str) -> str:
        if not NAME.match(name or ""):
            raise VaultError(f"invalid secret name {name!r}: letters, digits, '.', '_' or '-', up to 64 characters")
        return name

    def set(self, name: str, value: str) -> None:
        self.check_name(name)
        if not value:
            raise VaultError("the secret's value is empty")
        nonce = secrets.token_bytes(12)
        sealed = self._aead.encrypt(nonce, value.encode(), name.encode())
        data = self._load()
        data[name] = {"n": base64.b64encode(nonce).decode(), "c": base64.b64encode(sealed).decode()}
        self._save(data)

    def get(self, name: str) -> str:
        entry = self._load().get(name)
        if entry is None:
            known = ", ".join(self.names()) or "none yet"
            raise LookupError(f"no secret named {name!r} in the vault (saved: {known})")
        try:
            return self._aead.decrypt(base64.b64decode(entry["n"]), base64.b64decode(entry["c"]), name.encode()).decode()
        except InvalidTag as exc:
            raise VaultError("cannot decrypt the vault: the vault key (ZIVO_VAULT_KEY) changed since the secret was saved") from exc

    def names(self) -> list[str]:
        return sorted(self._load())

    def remove(self, name: str) -> bool:
        data = self._load()
        if data.pop(name, None) is None:
            return False
        self._save(data)
        return True


def register_app(apps: Apps, secrets_vault: Vault | None) -> None:
    """The `vault` tool (bound to the in-chat form) and the form's app-only `vault_save`."""
    apps.add_html_resource(
        RESOURCE,
        resources.files(__package__).joinpath("vault.html").read_text(encoding="utf-8"),
        name="Zivo vault",
        description="A masked form to save a secret into the Zivo vault without it entering the conversation.",
        prefers_border=True,
    )

    def need() -> Vault:
        if secrets_vault is None:
            raise ToolError(NO_KEY)
        return secrets_vault

    @apps.tool(resource_uri=RESOURCE, annotations=LOCAL_RISKY, structured_output=False, title="Manage saved secrets")
    @friendly
    async def vault(
        action: Annotated[Literal["list", "add", "remove"], Field(description="list names, add (opens a masked form for the person), remove.")],
        name: Annotated[str | None, Field(description="The secret's name, e.g. 'github-token' or 'bank-password'.")] = None,
    ) -> str:
        """Saved secrets (passwords, API keys) that Claude can type into pages with fill_secret without seeing them.

        action=add opens a masked form in the chat for the person to type the value; never ask for a secret in chat.
        """
        v = need()
        if action == "list":
            names = v.names()
            return "Saved secrets: " + ", ".join(names) if names else "The vault is empty. Use action=add to save one."
        if not name:
            raise ToolError("Give the secret's name.")
        Vault.check_name(name)
        if action == "remove":
            return f"Removed {name!r}." if v.remove(name) else f"No secret named {name!r}."
        return (
            f"A form for {name!r} is open in the chat. The person types the value there; it goes straight into the vault. "
            "Wait until they say it is saved, then use fill_secret."
        )

    @apps.tool(resource_uri=RESOURCE, visibility=["app"], annotations=LOCAL, structured_output=False, title="Save a secret (form)")
    @friendly
    async def vault_save(name: str, value: str) -> str:
        """Called by the vault form itself: stores a secret. The reply never contains the value."""
        need().set(name, value)
        return f"Saved {name!r} in the vault."


def register_tools(server: MCPServer[Any], session: Session, vault: Vault | None) -> None:
    @server.tool(annotations=TYPES, title="Type a saved secret")
    @friendly
    async def fill_secret(
        target: Target,
        name: Annotated[str, Field(description="The secret's name in the vault (see vault action=list).")],
        submit: Annotated[bool, Field(description="Press Enter afterwards.")] = False,
        tab: Tab = None,
    ) -> str:
        """Type a secret from the vault into a field (a password, API key or code). The value never appears in the conversation."""
        if vault is None:
            raise ToolError(NO_KEY)
        value = vault.get(name)
        tab_name, page = await session.page(tab)
        async with session.lock(tab_name):
            el = locate(page, target)
            await el.fill(value, timeout=10_000)
            if submit:
                await session.run_action(tab_name, el.press("Enter"))
                await settle(page)
        del value
        with contextlib.suppress(Exception):
            title = await page.title()
            return f"[{tab_name}] Typed secret {name!r} into {target}{' and submitted' if submit else ''}. Page: {title} - {page.url}"
        return f"[{tab_name}] Typed secret {name!r} into {target}."

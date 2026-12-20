"""ConnectorSettings refuses configurations that would expose a connector without protection."""

from __future__ import annotations

from pathlib import Path

import pytest
from zivo_core.server import ConnectorSettings

STRONG = "a-very-long-owner-password"


def make(tmp_path: Path, **overrides: object) -> ConnectorSettings:
    values: dict[str, object] = {
        "name": "zivo-test",
        "title": "Zivo Test",
        "scope": "test",
        "home": tmp_path,
        "host": "127.0.0.1",
        "port": 8766,
        "public_url": None,
        "password": None,
        "token": None,
        "internal_token": None,
    }
    values.update(overrides)
    return ConnectorSettings(**values)  # type: ignore[arg-type]


def test_from_env_reads_zivo_variables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZIVO_HOME", str(tmp_path))
    monkeypatch.setenv("ZIVO_PUBLIC_URL", "https://files.example.com/")
    monkeypatch.setenv("ZIVO_OWNER_PASSWORD", STRONG)
    monkeypatch.setenv("ZIVO_PORT", "9000")
    monkeypatch.setenv("ZIVO_INTERNAL_TOKEN", "i" * 32)
    s = ConnectorSettings.from_env(name="zivo-files", title="Zivo Files", scope="files", default_port=8766)
    assert s.home == tmp_path and s.public_url == "https://files.example.com" and s.port == 9000
    assert s.password == STRONG and s.internal_token == "i" * 32 and s.scope == "files"


def test_public_url_needs_https(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="https"):
        make(tmp_path, public_url="http://files.example.com", password=STRONG).check()


def test_public_url_needs_a_password(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="ZIVO_OWNER_PASSWORD"):
        make(tmp_path, public_url="https://files.example.com").check()


def test_password_at_least_16_characters(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="16"):
        make(tmp_path, public_url="https://files.example.com", password="short-password").check()


def test_token_at_least_24_characters(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="24"):
        make(tmp_path, token="short").check()


def test_refuses_open_network_bind_without_auth(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="Refusing"):
        make(tmp_path, host="0.0.0.0").check()


def test_loopback_without_auth_is_fine(tmp_path: Path) -> None:
    make(tmp_path).check()

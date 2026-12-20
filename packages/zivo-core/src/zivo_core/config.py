"""Reading settings from the environment (and an optional `.env`)."""

from __future__ import annotations

import os
from pathlib import Path


def env(name: str, default: str | None = None) -> str | None:
    """A variable's value, with blank treated as unset."""
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


def env_flag(name: str, default: bool) -> bool:
    raw = env(name)
    if raw is None:
        return default
    return raw.lower() not in ("0", "false", "no", "off")


def load_dotenv(path: Path = Path(".env")) -> None:
    """Read KEY=VALUE lines into the environment, without overriding what is already set."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))

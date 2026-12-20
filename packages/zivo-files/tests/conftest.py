from __future__ import annotations

from pathlib import Path

import pytest
from zivo_files.store import Shares, Store

PUBLIC = "https://files.example.com"


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "store")


@pytest.fixture
def shares(store: Store) -> Shares:
    return Shares(store, PUBLIC)

"""The deployment keeps the worker, which runs ffmpeg and models on files from the web, boxed in."""

from __future__ import annotations

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[3] / "deploy" / "compose.yaml"
SECRETS = {"ZIVO_OWNER_PASSWORD", "ZIVO_ACCESS_TOKEN", "ZIVO_INTERNAL_TOKEN", "ZIVO_VAULT_KEY"}


def services() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def env_names(service: dict) -> set[str]:
    assert "env_file" not in service, "a whole .env would hand every secret to this service"
    env = service.get("environment", {})
    return set(env) if isinstance(env, dict) else {e.split("=", 1)[0] for e in env}


def test_worker_has_no_route_out() -> None:
    compose = yaml.safe_load(COMPOSE.read_text())
    networks = services()["worker"]["networks"]
    assert networks and all(compose["networks"][n].get("internal") is True for n in networks)
    assert "ports" not in services()["worker"]


def test_each_service_gets_only_its_secrets() -> None:
    s = services()
    assert env_names(s["worker"]) & SECRETS == {"ZIVO_INTERNAL_TOKEN"}
    assert env_names(s["files"]) & SECRETS == {"ZIVO_OWNER_PASSWORD", "ZIVO_ACCESS_TOKEN", "ZIVO_INTERNAL_TOKEN"}
    assert env_names(s["browser"]) & SECRETS == SECRETS


def test_browser_and_files_reach_the_worker_network() -> None:
    s = services()
    private = set(s["worker"]["networks"])
    assert private <= set(s["browser"]["networks"]) and private <= set(s["files"]["networks"])

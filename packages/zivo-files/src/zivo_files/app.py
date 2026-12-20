"""Zivo Files: assemble and run the connector.

zivo-files serve     # MCP at /mcp, public links at /s/<id>, internal API at /internal/*
"""

from __future__ import annotations

import argparse
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.routing import BaseRoute
from zivo_core.config import load_dotenv
from zivo_core.server import ConnectorSettings, build_mcp, run_http

from . import __version__
from .internal_api import internal_routes
from .share import share_routes
from .store import Shares, Store
from .tools import register

INSTRUCTIONS = """\
Zivo Files is the owner's lasting file storage, with public links.

- Save anything worth keeping beyond this chat with file_save (text, base64, or a URL the server downloads).
- Hand a file to anyone with share: it returns a public URL (default 7 days; can be limited by downloads or a
  password). Revoke with unshare; see what is public with list_shares.
- Files made by Zivo Browser (downloads, saved pages, voice, transcripts, converted media) land here too, under
  /downloads, /pages, /audio, /transcripts, /media, /images.
- Name files by path or by id (f_...); ids survive renames and overwrites.
"""


@dataclass
class FilesApp:
    server: MCPServer[Any]
    store: Store
    shares: Shares
    routes: list[BaseRoute]


def build(settings: ConnectorSettings) -> FilesApp:
    store = Store(settings.home / "store")
    shares = Shares(store, settings.base_url)
    server = build_mcp(
        settings,
        instructions=INSTRUCTIONS,
        description="Lasting file storage for Claude, with public share links.",
        icons=Path(__file__).parent / "static",
    )
    register(server, store, shares)
    routes = share_routes(store, shares)
    if settings.internal_token:
        routes += internal_routes(store, settings.internal_token)
    return FilesApp(server, store, shares, routes)


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    logging.basicConfig(level=os.getenv("ZIVO_LOG", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="zivo-files", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="serve", choices=["serve"])
    parser.parse_args(argv)
    settings = ConnectorSettings.from_env(name="zivo-files", title="Zivo Files", scope="files", default_port=8766, version=__version__)
    app = build(settings)
    run_http(app.server, settings, app.routes)


if __name__ == "__main__":
    main()

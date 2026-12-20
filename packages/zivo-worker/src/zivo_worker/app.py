"""Zivo Worker: the private job runner. Never published to the internet; only Zivo Browser calls it.

    zivo-worker serve

Settings: ZIVO_INTERNAL_TOKEN (required), ZIVO_WORKER_FILES_URL (Zivo Files' internal address),
ZIVO_HOME (job database and scratch space), ZIVO_WORKER_MODELS, ZIVO_HOST / ZIVO_PORT (default 0.0.0.0:8767).
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from zivo_core.config import env, load_dotenv
from zivo_core.internal import FilesClient

from . import __version__
from .api import job_routes
from .jobs import JobStore, Op, Runner
from .ops.image import image_tools
from .ops.media import media_convert, media_info
from .ops.speech import list_voices, speak, transcribe

OPS: dict[str, Op] = {
    "speak": speak,
    "transcribe": transcribe,
    "media_convert": media_convert,
    "media_info": media_info,
    "image_tools": image_tools,
}


def build(home: Path, token: str, files: FilesClient) -> Starlette:
    runner = Runner(JobStore(home / "jobs.db"), files=files, ops=OPS, scratch=home / "scratch")

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        await runner.start()
        try:
            yield
        finally:
            await runner.stop()
            await files.aclose()

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "name": "zivo-worker", "version": __version__, "ops": sorted(OPS), "voices": list_voices()})

    return Starlette(routes=[Route("/health", health), *job_routes(runner, token)], lifespan=lifespan)


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    logging.basicConfig(level=os.getenv("ZIVO_LOG", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="zivo-worker", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="serve", choices=["serve"])
    parser.parse_args(argv)
    token = env("ZIVO_INTERNAL_TOKEN")
    files_url = env("ZIVO_WORKER_FILES_URL")
    if not token or len(token) < 24 or not files_url:
        raise SystemExit("zivo-worker needs ZIVO_INTERNAL_TOKEN (24+ characters) and ZIVO_WORKER_FILES_URL")
    home = Path(env("ZIVO_HOME") or Path.home() / ".local/share/zivo-worker")
    home.mkdir(parents=True, exist_ok=True)
    app = build(home, token, FilesClient(files_url, token))
    uvicorn.run(app, host=env("ZIVO_HOST", "0.0.0.0") or "0.0.0.0", port=int(env("ZIVO_PORT") or 8767), log_level="warning")


if __name__ == "__main__":
    main()

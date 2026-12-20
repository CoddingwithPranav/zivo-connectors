"""Helpers every operation shares: fetch inputs from Zivo Files, name outputs, store them back."""

from __future__ import annotations

import json
import mimetypes
import posixpath
import re
from pathlib import Path
from typing import Any

from zivo_core.internal import FileMeta

from ..jobs import JobContext

mimetypes.add_type("audio/ogg", ".opus")
mimetypes.add_type("text/vtt", ".vtt")
mimetypes.add_type("application/x-subrip", ".srt")


def stem_of(name: str) -> str:
    stem = posixpath.splitext(posixpath.basename(name))[0]
    return re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")[:80] or "file"


async def fetch_input(ctx: JobContext, file_id: str, index: int = 0) -> tuple[Path, FileMeta]:
    """Download a Zivo Files file into the job's folder; returns (local path, its metadata)."""
    if not isinstance(file_id, str) or not file_id.startswith("f_"):
        raise ValueError(f"file_id must be a Zivo Files id like 'f_ab12cd34ef56', not {file_id!r}")
    meta = await ctx.files.meta(file_id)
    ext = posixpath.splitext(meta.name)[1].lower()[:10]
    dest = ctx.workdir / f"in{index}{ext}"
    await ctx.files.download(file_id, dest)
    return dest, meta


async def store_output(ctx: JobContext, local: Path, path: str, tags: list[str]) -> FileMeta:
    """Save a job's output. Never replaces an earlier file (or what its share links serve): a taken name gets -2, -3..."""
    mime = mimetypes.guess_type(local.name)[0]
    return await ctx.files.put_file(path, local, mime=mime, tags=tags, unique=True)


async def probe(ctx: JobContext, path: Path) -> dict[str, Any]:
    try:
        out = await ctx.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    except ValueError as exc:
        raise ValueError(f"{path.name} is not a media file ffmpeg can read ({exc})") from exc
    data = json.loads(out or "{}")
    if not data.get("streams"):
        raise ValueError(f"{path.name} is not a media file (no audio or video streams)")
    return data


def kinds(info: dict[str, Any]) -> set[str]:
    return {s.get("codec_type", "") for s in info.get("streams", []) if s.get("disposition", {}).get("attached_pic") != 1}


def number(params: dict[str, Any], key: str, default: float | None = None, *, low: float = 0, high: float = 1e9) -> float | None:
    value = params.get(key, default)
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a number") from exc
    if not low <= value <= high:
        raise ValueError(f"{key} must be between {low:g} and {high:g}")
    return value

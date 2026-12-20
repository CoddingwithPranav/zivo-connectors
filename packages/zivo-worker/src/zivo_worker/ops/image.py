"""Images: remove a background (rembg u2netp), read text (tesseract), trace to SVG (vtracer)."""

from __future__ import annotations

import json
import sys
from typing import Any

from zivo_core.jobs import JobResult

from ..jobs import JobContext
from .common import fetch_input, stem_of, store_output

OPERATIONS = ("remove_background", "ocr", "vectorize")


async def image_tools(params: dict[str, Any], ctx: JobContext) -> JobResult:
    operation = params.get("operation")
    if operation not in OPERATIONS:
        raise ValueError(f"unknown operation {operation!r}; use one of: {', '.join(OPERATIONS)}")
    src, meta = await fetch_input(ctx, str(params.get("file_id", "")))
    stem = stem_of(meta.name)
    if operation == "ocr":
        langs = str(params.get("languages") or "eng")
        text = (await ctx.run(["tesseract", str(src), "stdout", "-l", langs])).strip()
        out = ctx.workdir / "text.txt"
        out.write_text(text)
        stored = await store_output(ctx, out, f"/images/{stem}.txt", ["ocr"])
        return JobResult(files=[stored], text=text or "(no text found)")
    if operation == "remove_background":
        out = ctx.workdir / "cutout.png"
        await ctx.run([sys.executable, "-m", "zivo_worker.models", "remove_background", json.dumps({"image": str(src), "out": str(out)})])
        stored = await store_output(ctx, out, f"/images/{stem}-cutout.png", ["image", "cutout"])
        return JobResult(files=[stored], text="Background removed (transparent PNG)")
    out = ctx.workdir / "traced.svg"
    await ctx.run([sys.executable, "-m", "zivo_worker.models", "vectorize", json.dumps({"image": str(src), "out": str(out)})])
    stored = await store_output(ctx, out, f"/images/{stem}.svg", ["image", "svg"])
    return JobResult(files=[stored], text="Traced to SVG")

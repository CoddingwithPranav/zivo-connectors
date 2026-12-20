"""Audio and video with ffmpeg: a fixed set of operations, never raw ffmpeg arguments from the caller."""

from __future__ import annotations

from typing import Any

from zivo_core.jobs import JobResult

from ..jobs import JobContext
from .common import fetch_input, kinds, number, probe, stem_of, store_output

FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
VIDEO_FORMATS = {"mp4", "webm", "mov", "mkv"}
AUDIO_FORMATS = {"mp3", "wav", "ogg", "m4a", "flac", "opus"}
OPERATIONS = ("convert", "trim", "concat", "compress", "extract_audio", "gif", "resize", "mute")
QUALITY = {"small": 32, "medium": 28, "high": 23}


def video_codec(fmt: str) -> list[str]:
    if fmt == "webm":
        return ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "34", "-deadline", "realtime", "-cpu-used", "8"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]


def audio_codec(fmt: str) -> list[str]:
    return {
        "mp3": ["-c:a", "libmp3lame", "-q:a", "3"],
        "wav": ["-c:a", "pcm_s16le"],
        "ogg": ["-c:a", "libvorbis", "-q:a", "4"],
        "opus": ["-c:a", "libopus", "-b:a", "96k"],
        "flac": ["-c:a", "flac"],
        "webm": ["-c:a", "libopus", "-b:a", "96k"],
    }.get(fmt, ["-c:a", "aac", "-b:a", "128k"])


def gif_filter(fps: float, width: float) -> str:
    return f"fps={fps:g},scale={int(width)}:-1:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer"


async def media_convert(params: dict[str, Any], ctx: JobContext) -> JobResult:
    operation = params.get("operation")
    if operation not in OPERATIONS:
        raise ValueError(f"unknown operation {operation!r}; use one of: {', '.join(OPERATIONS)}")
    ids = params.get("file_ids") or ([params["file_id"]] if params.get("file_id") else [])
    if not ids:
        raise ValueError("give file_ids: the Zivo Files ids of the media to work on")
    if operation != "concat" and len(ids) != 1:
        raise ValueError(f"{operation} works on one file; only concat takes several")
    inputs = [await fetch_input(ctx, fid, i) for i, fid in enumerate(ids)]
    infos = [await probe(ctx, path) for path, _ in inputs]
    src, meta = inputs[0]
    has = kinds(infos[0])
    is_video = "video" in has
    ext = meta.name.rsplit(".", 1)[-1].lower() if "." in meta.name else ("mp4" if is_video else "mp3")
    stem = stem_of(meta.name)
    args: list[str]

    if operation == "convert":
        to = str(params.get("to", "")).lower().lstrip(".")
        if to not in VIDEO_FORMATS | AUDIO_FORMATS | {"gif"}:
            raise ValueError(f"to must be one of: {', '.join(sorted(VIDEO_FORMATS | AUDIO_FORMATS | {'gif'}))}")
        if to in VIDEO_FORMATS and not is_video:
            raise ValueError(f"{meta.name} has no video; convert it to an audio format instead")
        out_ext, suffix = to, ""
        if to == "gif":
            args = ["-i", str(src), "-filter_complex", gif_filter(12, 480)]
        elif to in AUDIO_FORMATS:
            args = ["-i", str(src), "-vn", *audio_codec(to)]
        else:
            args = ["-i", str(src), *video_codec(to), *audio_codec(to)]
    elif operation == "trim":
        start = number(params, "start", 0.0) or 0.0
        end = number(params, "end")
        if end is not None and end <= start:
            raise ValueError("end must be after start")
        out_ext, suffix = ext, "-trim"
        window = ["-ss", f"{start:g}"] + (["-to", f"{end:g}"] if end is not None else [])
        codecs = [*video_codec(ext), *audio_codec(ext)] if is_video else audio_codec(ext)
        args = ["-i", str(src), *window, *codecs]
    elif operation == "concat":
        if len(inputs) < 2:
            raise ValueError("concat needs two or more file_ids")
        out_ext, suffix = ("mp4" if is_video else "mp3"), "-joined"
        args = []
        for path, _ in inputs:
            args += ["-i", str(path)]
        audio = all("audio" in kinds(i) for i in infos)
        if is_video:
            first = next(s for s in infos[0]["streams"] if s.get("codec_type") == "video")
            w, h = first["width"], first["height"]
            prep = "".join(
                f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1[v{i}];"
                for i in range(len(inputs))
            )
            pairs = "".join(f"[v{i}]" + (f"[{i}:a]" if audio else "") for i in range(len(inputs)))
            graph = f"{prep}{pairs}concat=n={len(inputs)}:v=1:a={1 if audio else 0}[v]" + ("[a]" if audio else "")
            args += ["-filter_complex", graph, "-map", "[v]", *(["-map", "[a]"] if audio else []), *video_codec("mp4"), *audio_codec("mp4")]
        else:
            graph = "".join(f"[{i}:a]" for i in range(len(inputs))) + f"concat=n={len(inputs)}:v=0:a=1[a]"
            args += ["-filter_complex", graph, "-map", "[a]", *audio_codec("mp3")]
    elif operation == "compress":
        quality = params.get("quality", "medium")
        if quality not in QUALITY:
            raise ValueError("quality must be small, medium or high")
        out_ext, suffix = ("mp4" if is_video else "mp3"), "-compressed"
        if is_video:
            args = ["-i", str(src), "-c:v", "libx264", "-preset", "veryfast", "-crf", str(QUALITY[quality]), "-pix_fmt", "yuv420p",
                    "-vf", "scale='min(1920,iw)':-2", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart"]  # fmt: skip
        else:
            args = ["-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", {"small": "64k", "medium": "96k", "high": "160k"}[quality]]
    elif operation == "extract_audio":
        if "audio" not in has:
            raise ValueError(f"{meta.name} has no audio")
        fmt = str(params.get("format", "mp3")).lower()
        if fmt not in AUDIO_FORMATS:
            raise ValueError(f"format must be one of: {', '.join(sorted(AUDIO_FORMATS))}")
        out_ext, suffix = fmt, ""
        args = ["-i", str(src), "-vn", *audio_codec(fmt)]
    elif operation == "gif":
        if not is_video:
            raise ValueError(f"{meta.name} has no video to turn into a GIF")
        fps = number(params, "fps", 12, low=1, high=30) or 12
        width = number(params, "width", 480, low=32, high=1920) or 480
        start = number(params, "start", 0.0) or 0.0
        length = number(params, "duration", None, low=0.1, high=60)
        out_ext, suffix = "gif", ""
        window = ["-ss", f"{start:g}"] + (["-t", f"{length:g}"] if length else [])
        args = [*window, "-i", str(src), "-filter_complex", gif_filter(fps, width)]
    elif operation == "resize":
        if not is_video:
            raise ValueError(f"{meta.name} has no video to resize")
        width, height = number(params, "width", None, low=16, high=7680), number(params, "height", None, low=16, high=4320)
        if width is None and height is None:
            raise ValueError("give width, height, or both")
        scale = f"scale={int(width) if width else -2}:{int(height) if height else -2}"
        out_ext, suffix = ext, "-resized"
        args = ["-i", str(src), "-vf", scale, *video_codec(ext), "-c:a", "copy"]
    else:  # mute
        if not is_video:
            raise ValueError(f"{meta.name} has no video; muting would leave nothing")
        out_ext, suffix = ext, "-muted"
        args = ["-i", str(src), "-an", "-c:v", "copy"]

    out = ctx.workdir / f"out.{out_ext}"
    ctx.progress(f"{operation}: running ffmpeg")
    await ctx.run([*FFMPEG, *args, str(out)])
    stored = await store_output(ctx, out, f"/media/{stem}{suffix}.{out_ext}", ["media", operation])
    return JobResult(files=[stored], text=f"{operation} done", data={"operation": operation})


def summarise(info: dict[str, Any]) -> str:
    fmt = info.get("format", {})
    lines = [
        f"container {fmt.get('format_name', '?')}, duration {float(fmt.get('duration', 0)):.1f} s, size {int(fmt.get('size', 0)):,} bytes"
    ]
    for s in info.get("streams", []):
        kind = s.get("codec_type")
        if kind == "video":
            rate = s.get("avg_frame_rate", "0/1")
            num, _, den = rate.partition("/")
            fps = float(num) / float(den or 1) if float(den or 1) else 0
            lines.append(f"video {s.get('codec_name')} {s.get('width')}x{s.get('height')} {fps:.2f} fps")
        elif kind == "audio":
            lines.append(f"audio {s.get('codec_name')} {s.get('sample_rate')} Hz {s.get('channels')} ch")
        elif kind == "subtitle":
            lines.append(f"subtitles {s.get('codec_name')} ({s.get('tags', {}).get('language', '?')})")
    return "\n".join(lines)


async def media_info(params: dict[str, Any], ctx: JobContext) -> JobResult:
    src, meta = await fetch_input(ctx, str(params.get("file_id", "")))
    info = await probe(ctx, src)
    text = f"{meta.name}\n{summarise(info)}"
    files = []
    if params.get("contact_sheet") and "video" in kinds(info):
        duration = max(float(info.get("format", {}).get("duration", 1)), 0.1)
        out = ctx.workdir / "sheet.jpg"
        await ctx.run([*FFMPEG, "-i", str(src), "-vf", f"fps=12/{duration:.3f},scale=320:-1,tile=4x3", "-frames:v", "1", str(out)])
        files.append(await store_output(ctx, out, f"/media/{stem_of(meta.name)}-sheet.jpg", ["media", "contact-sheet"]))
    return JobResult(files=files, text=text, data={"probe": {"format": info.get("format", {}), "streams": len(info.get("streams", []))}})

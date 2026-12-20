"""Voice: text to speech (Piper) and speech to text (faster-whisper), both on the CPU."""

from __future__ import annotations

import json
import sys
from typing import Any

from zivo_core.jobs import JobResult

from ..jobs import JobContext
from ..models import models_dir
from .common import fetch_input, number, probe, stem_of, store_output

FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
DEFAULT_VOICE = "en_US-lessac-medium"
MAX_TEXT = 20_000
FORMATS = ("text", "srt", "vtt", "json")


def list_voices() -> list[str]:
    folder = models_dir() / "piper"
    return sorted(p.name.removesuffix(".onnx") for p in folder.glob("*.onnx")) if folder.exists() else []


async def speak(params: dict[str, Any], ctx: JobContext) -> JobResult:
    text = str(params.get("text") or "").strip()
    if not text:
        raise ValueError("give text to speak")
    if len(text) > MAX_TEXT:
        raise ValueError(f"text is {len(text)} characters; the limit is {MAX_TEXT} per job (split it)")
    voices = list_voices()
    voice = str(params.get("voice") or DEFAULT_VOICE)
    if voice not in voices:
        raise ValueError(f"no voice {voice!r}; voices: {', '.join(voices) or 'none installed'}")
    speed = number(params, "speed", 1.0, low=0.5, high=2.0) or 1.0
    fmt = str(params.get("format", "mp3")).lower()
    if fmt not in ("mp3", "wav", "ogg"):
        raise ValueError("format must be mp3, wav or ogg")
    wav = ctx.workdir / "speech.wav"
    ctx.progress(f"speaking {len(text)} characters with {voice}")
    args = {"model": str(models_dir() / "piper" / f"{voice}.onnx"), "text": text, "speed": speed, "out": str(wav)}
    await ctx.run([sys.executable, "-m", "zivo_worker.models", "speak", json.dumps(args)])
    out = wav
    if fmt != "wav":
        out = ctx.workdir / f"speech.{fmt}"
        codec = ["-c:a", "libmp3lame", "-q:a", "3"] if fmt == "mp3" else ["-c:a", "libvorbis", "-q:a", "4"]
        await ctx.run([*FFMPEG, "-i", str(wav), *codec, str(out)])
    name = stem_of(str(params.get("name") or text[:40]))
    stored = await store_output(ctx, out, f"/audio/{name}.{fmt}", ["tts", voice])
    return JobResult(files=[stored], text=f"Spoke {len(text)} characters with {voice}", data={"voice": voice})


def clock(seconds: float, sep: str) -> str:
    ms = round(seconds * 1000)
    h, rest = divmod(ms, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, ms = divmod(rest, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def render_transcript(data: dict[str, Any], fmt: str) -> str:
    segments = data["segments"]
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=1)
    if fmt == "srt":
        return "\n".join(f"{i}\n{clock(s['start'], ',')} --> {clock(s['end'], ',')}\n{s['text']}\n" for i, s in enumerate(segments, 1))
    if fmt == "vtt":
        return "WEBVTT\n\n" + "\n".join(f"{clock(s['start'], '.')} --> {clock(s['end'], '.')}\n{s['text']}\n" for s in segments)
    return "\n".join(s["text"] for s in segments)


async def transcribe(params: dict[str, Any], ctx: JobContext) -> JobResult:
    fmt = str(params.get("format", "text")).lower()
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of: {', '.join(FORMATS)}")
    src, meta = await fetch_input(ctx, str(params.get("file_id", "")))
    await probe(ctx, src)
    audio = ctx.workdir / "audio.wav"
    await ctx.run([*FFMPEG, "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", str(audio)])
    result = ctx.workdir / "transcript.json"
    ctx.progress("transcribing")
    args = {"audio": str(audio), "out": str(result), "language": params.get("language"), "model": params.get("model", "base")}
    await ctx.run([sys.executable, "-m", "zivo_worker.models", "transcribe", json.dumps(args)])
    data = json.loads(result.read_text())
    body = render_transcript(data, fmt)
    ext = {"text": "txt"}.get(fmt, fmt)
    out = ctx.workdir / f"transcript.{ext}"
    out.write_text(body)
    stored = await store_output(ctx, out, f"/transcripts/{stem_of(meta.name)}.{ext}", ["transcript", data.get("language") or "?"])
    plain = render_transcript(data, "text")
    preview = plain if len(plain) <= 4000 else plain[:4000] + f"... ({len(plain)} characters; read the file for the rest)"
    return JobResult(files=[stored], text=preview, data={"language": data.get("language"), "duration": data.get("duration")})

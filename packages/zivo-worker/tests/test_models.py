"""Model-backed operations. Each test runs only where its engine is installed (all of them in the worker image)."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest
from zivo_core.internal import FilesClient
from zivo_files.store import Store
from zivo_worker.jobs import JobContext
from zivo_worker.ops.image import image_tools
from zivo_worker.ops.speech import list_voices, speak, transcribe

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


has = lambda mod: importlib.util.find_spec(mod) is not None  # noqa: E731
needs_piper = pytest.mark.skipif(not (has("piper") and list_voices()), reason="piper voices are not installed")
needs_whisper = pytest.mark.skipif(not has("faster_whisper"), reason="faster-whisper is not installed")
needs_rembg = pytest.mark.skipif(not has("rembg"), reason="rembg is not installed")
needs_vtracer = pytest.mark.skipif(not has("vtracer"), reason="vtracer is not installed")
needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract is not installed")
FONT = next(
    (p for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf") if Path(p).exists()),
    None,
)


def ctx(tmp_path: Path, files: FilesClient) -> JobContext:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return JobContext(job_id="j_test", workdir=work, files=files)


@pytest.fixture
def text_image(tmp_path: Path, store: Store) -> str:
    if FONT is None:
        pytest.skip("no DejaVu font to draw test text")
    out = tmp_path / "text.png"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=white:size=900x200",
        "-frames:v",
        "1",
        "-vf",
        f"drawtext=fontfile={FONT}:text='ZIVO OCR WORKS':fontsize=72:fontcolor=black:x=40:y=60",
        str(out),
    )
    return store.save_path("/in/text.png", out).id


@needs_tesseract
@needs_ffmpeg
async def test_ocr(tmp_path: Path, files: FilesClient, store: Store, text_image: str) -> None:
    result = await image_tools({"file_id": text_image, "operation": "ocr"}, ctx(tmp_path, files))
    assert "ZIVO OCR WORKS" in (result.text or "").upper()
    assert result.files[0].path == "/images/text.txt"


async def test_image_tools_rejects_unknown_operation(tmp_path: Path, files: FilesClient, store: Store) -> None:
    file_id = store.save("/in/x.png", b"\x89PNG").id
    with pytest.raises(ValueError, match="operation"):
        await image_tools({"file_id": file_id, "operation": "melt"}, ctx(tmp_path, files))


@needs_rembg
@needs_ffmpeg
async def test_remove_background(tmp_path: Path, files: FilesClient, store: Store, text_image: str) -> None:
    out = (await image_tools({"file_id": text_image, "operation": "remove_background"}, ctx(tmp_path, files))).files[0]
    assert out.path == "/images/text-cutout.png" and out.mime == "image/png"


@needs_vtracer
@needs_ffmpeg
async def test_vectorize(tmp_path: Path, files: FilesClient, store: Store, text_image: str) -> None:
    out = (await image_tools({"file_id": text_image, "operation": "vectorize"}, ctx(tmp_path, files))).files[0]
    assert out.mime == "image/svg+xml"
    assert b"<svg" in store.blob_path(out.id).read_bytes()[:500]


@needs_piper
@needs_whisper
@needs_ffmpeg
async def test_speak_then_transcribe_round_trip(tmp_path: Path, files: FilesClient, store: Store) -> None:
    spoken = await speak({"text": "The quick brown fox jumps over the lazy dog.", "format": "mp3"}, ctx(tmp_path, files))
    audio = spoken.files[0]
    assert audio.path.startswith("/audio/") and audio.mime == "audio/mpeg" and audio.size > 5000
    heard = await transcribe({"file_id": audio.id, "format": "srt"}, ctx(tmp_path, files))
    assert "fox" in (heard.text or "").lower()
    assert heard.files[0].path.endswith(".srt")


@needs_piper
async def test_speak_unknown_voice_lists_voices(tmp_path: Path, files: FilesClient) -> None:
    with pytest.raises(ValueError, match="voices"):
        await speak({"text": "hi", "voice": "nobody"}, ctx(tmp_path, files))


def test_speak_requires_text() -> None:
    import asyncio

    with pytest.raises(ValueError, match="text"):
        asyncio.run(speak({"text": "  "}, JobContext(job_id="j", workdir=Path("/tmp"), files=None)))  # type: ignore[arg-type]


def test_transcript_formats() -> None:
    from zivo_worker.ops.speech import render_transcript

    data = {
        "language": "en",
        "segments": [{"start": 0.0, "end": 1.5, "text": "Hello there."}, {"start": 61.25, "end": 3725.004, "text": "Bye."}],
    }
    assert render_transcript(data, "text") == "Hello there.\nBye."
    srt = render_transcript(data, "srt")
    assert "1\n00:00:00,000 --> 00:00:01,500\nHello there." in srt and "2\n00:01:01,250 --> 01:02:05,004\nBye." in srt
    assert render_transcript(data, "vtt").startswith("WEBVTT\n\n00:00:00.000 --> 00:00:01.500")

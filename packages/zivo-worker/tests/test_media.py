"""Media operations on real files with real ffmpeg, through the real Files internal API."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from zivo_core.internal import FilesClient
from zivo_files.store import Store
from zivo_worker.jobs import JobContext
from zivo_worker.ops.media import media_convert, media_info

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")

pytestmark = needs_ffmpeg


def ctx(tmp_path: Path, files: FilesClient) -> JobContext:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return JobContext(job_id="j_test", workdir=work, files=files)


def probe(store: Store, file_id: str) -> dict:
    path = store.blob_path(file_id)
    return json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )


def duration(store: Store, file_id: str) -> float:
    return float(probe(store, file_id)["format"]["duration"])


async def test_trim(tmp_path: Path, files: FilesClient, store: Store, clip: str) -> None:
    result = await media_convert({"file_ids": [clip], "operation": "trim", "start": 0.5, "end": 2.0}, ctx(tmp_path, files))
    out = result.files[0]
    assert out.path == "/media/clip-trim.mp4"
    assert 1.3 < duration(store, out.id) < 1.8


async def test_outputs_never_replace_an_earlier_file(tmp_path: Path, files: FilesClient, store: Store, clip: str) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = (await media_convert({"file_ids": [clip], "operation": "trim", "end": 1.0}, ctx(tmp_path / "a", files))).files[0]
    second = (await media_convert({"file_ids": [clip], "operation": "trim", "end": 2.0}, ctx(tmp_path / "b", files))).files[0]
    assert first.id != second.id
    assert second.path == first.path.replace(".mp4", "-2.mp4")
    assert store.get(first.id).sha256 == first.sha256  # the earlier output (and any link to it) is untouched


async def test_convert_to_webm_and_mp3(tmp_path: Path, files: FilesClient, store: Store, clip: str, tone: str) -> None:
    webm = (await media_convert({"file_ids": [clip], "operation": "convert", "to": "webm"}, ctx(tmp_path, files))).files[0]
    assert webm.path == "/media/clip.webm" and probe(store, webm.id)["format"]["format_name"].startswith("matroska")
    mp3 = (await media_convert({"file_ids": [tone], "operation": "convert", "to": "mp3"}, ctx(tmp_path, files))).files[0]
    assert mp3.mime == "audio/mpeg"


async def test_extract_audio(tmp_path: Path, files: FilesClient, store: Store, clip: str) -> None:
    out = (await media_convert({"file_ids": [clip], "operation": "extract_audio"}, ctx(tmp_path, files))).files[0]
    assert out.path == "/media/clip.mp3"
    assert [s["codec_type"] for s in probe(store, out.id)["streams"]] == ["audio"]


async def test_gif(tmp_path: Path, files: FilesClient, store: Store, clip: str) -> None:
    out = (await media_convert({"file_ids": [clip], "operation": "gif", "width": 160, "fps": 8}, ctx(tmp_path, files))).files[0]
    assert out.mime == "image/gif" and probe(store, out.id)["streams"][0]["width"] == 160


async def test_concat(tmp_path: Path, files: FilesClient, store: Store, clip: str) -> None:
    out = (await media_convert({"file_ids": [clip, clip], "operation": "concat"}, ctx(tmp_path, files))).files[0]
    assert 5.5 < duration(store, out.id) < 6.5


async def test_compress_resize_mute(tmp_path: Path, files: FilesClient, store: Store, clip: str) -> None:
    small = (await media_convert({"file_ids": [clip], "operation": "compress", "quality": "small"}, ctx(tmp_path, files))).files[0]
    assert small.path == "/media/clip-compressed.mp4"
    resized = (await media_convert({"file_ids": [clip], "operation": "resize", "width": 160}, ctx(tmp_path, files))).files[0]
    video = next(s for s in probe(store, resized.id)["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (160, 120)
    muted = (await media_convert({"file_ids": [clip], "operation": "mute"}, ctx(tmp_path, files))).files[0]
    assert [s["codec_type"] for s in probe(store, muted.id)["streams"]] == ["video"]


async def test_media_convert_rejects_unknown_operation(tmp_path: Path, files: FilesClient, clip: str) -> None:
    with pytest.raises(ValueError, match="operation"):
        await media_convert({"file_ids": [clip], "operation": "explode"}, ctx(tmp_path, files))


async def test_media_convert_rejects_bad_target_format(tmp_path: Path, files: FilesClient, clip: str) -> None:
    with pytest.raises(ValueError, match="to"):
        await media_convert({"file_ids": [clip], "operation": "convert", "to": "exe"}, ctx(tmp_path, files))


async def test_not_media_gives_clear_error(tmp_path: Path, files: FilesClient, store: Store) -> None:
    text = store.save("/in/notes.txt", b"just text").id
    with pytest.raises(ValueError, match=r"not a media file|ffmpeg"):
        await media_convert({"file_ids": [text], "operation": "convert", "to": "mp3"}, ctx(tmp_path, files))


async def test_media_info_and_contact_sheet(tmp_path: Path, files: FilesClient, store: Store, clip: str) -> None:
    result = await media_info({"file_id": clip, "contact_sheet": True}, ctx(tmp_path, files))
    assert "3.0" in (result.text or "") and "320x240" in (result.text or "") and "h264" in (result.text or "")
    sheet = result.files[0]
    assert sheet.mime == "image/jpeg" and sheet.path == "/media/clip-sheet.jpg"

"""Heavy work Claude cannot do in its own sandbox, run by Zivo Worker: voice, transcription, media, images.

Each tool starts a job and waits for it up to `wait` seconds (default 25). A
quick job comes back finished; a longer one returns its id, to follow with
`job` (action=wait). Outputs are files in Zivo Files.
"""

from __future__ import annotations

import time
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from zivo_core.jobs import Job, JobsClient
from zivo_core.tooling import LOCAL, LOCAL_RISKY, READ_ONLY, friendly_errors, human_size

NO_WORKER = "The job worker is not connected to this browser: set ZIVO_BROWSER_WORKER_URL and ZIVO_INTERNAL_TOKEN (the docker deployment does)."
Wait = Annotated[int, Field(ge=0, le=85, description="Seconds to wait for the result before returning the job id instead.")]
FileId = Annotated[str, Field(description="A Zivo Files id, 'f_...' (file_save a URL first if the media is online).")]


def report(job: Job) -> str:
    if job.status in ("queued", "running"):
        doing = f" ({job.progress})" if job.progress else ""
        return f"Job {job.id} ({job.op}) is {job.status}{doing}. Follow it with job(action='wait', id='{job.id}')."
    took = f" in {job.finished - job.started:.1f} s" if job.finished and job.started else ""
    if job.status != "succeeded":
        raise ToolError(f"Job {job.id} ({job.op}) {job.status}{took}: {job.error or 'no reason given'}")
    lines = [f"Job {job.id} ({job.op}) succeeded{took}."]
    if job.result and job.result.text:
        lines.append(job.result.text)
    if job.result and job.result.files:
        lines.append("Files:")
        lines += [f"  {f.path}  {f.id}  {human_size(f.size)}  {f.mime}" for f in job.result.files]
        lines.append("Share a file with Zivo Files `share`.")
    return "\n".join(lines)


def register(server: MCPServer[Any], jobs: JobsClient | None) -> None:
    def need() -> JobsClient:
        if jobs is None:
            raise ToolError(NO_WORKER)
        return jobs

    async def run_job(op: str, params: dict[str, Any], wait: int) -> str:
        client = need()
        clean = {k: v for k, v in params.items() if v is not None}
        job = await client.submit(op, clean)
        if wait > 0:
            job = await client.wait(job.id, timeout=wait)
        return report(job)

    @server.tool(annotations=LOCAL, title="Text to speech")
    @friendly_errors
    async def speak(
        text: Annotated[str, Field(description="What to say (up to 20,000 characters).")],
        voice: Annotated[str | None, Field(description="A voice name; omit for the default. A wrong name lists the installed voices.")] = None,
        speed: Annotated[float, Field(ge=0.5, le=2.0)] = 1.0,
        format: Annotated[Literal["mp3", "wav", "ogg"], Field(description="Audio format.")] = "mp3",  # noqa: A002
        name: Annotated[str | None, Field(description="File name without extension.")] = None,
        wait: Wait = 25,
    ) -> str:
        """Turn text into a natural-sounding audio file (voice-overs, narration, audio versions of notes), saved in Zivo Files /audio."""
        return await run_job("speak", {"text": text, "voice": voice, "speed": speed, "format": format, "name": name}, wait)

    @server.tool(annotations=LOCAL, title="Speech to text")
    @friendly_errors
    async def transcribe(
        file_id: FileId,
        language: Annotated[str | None, Field(description="Language code like 'en' or 'hi'; omit to detect it.")] = None,
        format: Annotated[Literal["text", "srt", "vtt", "json"], Field(description="text, subtitles (srt/vtt), or json with timestamps.")] = "text",  # noqa: A002
        wait: Wait = 25,
    ) -> str:
        """Transcribe speech in an audio or video file (meetings, voice notes, videos), with timestamps for subtitles. Saved in /transcripts."""
        return await run_job("transcribe", {"file_id": file_id, "language": language, "format": format}, wait)

    @server.tool(annotations=LOCAL, title="Edit audio or video")
    @friendly_errors
    async def media_convert(
        file_ids: Annotated[list[str], Field(description="The input file ids (several only for concat, in order).")],
        operation: Annotated[
            Literal["convert", "trim", "concat", "compress", "extract_audio", "gif", "resize", "mute"],
            Field(description="What to do."),
        ],
        to: Annotated[str | None, Field(description="convert: mp4, webm, mov, mkv, mp3, wav, ogg, m4a, flac, opus or gif.")] = None,
        start: Annotated[float | None, Field(ge=0, description="trim/gif: start second.")] = None,
        end: Annotated[float | None, Field(gt=0, description="trim: end second.")] = None,
        duration: Annotated[float | None, Field(gt=0, le=60, description="gif: length in seconds.")] = None,
        quality: Annotated[Literal["small", "medium", "high"] | None, Field(description="compress: how small.")] = None,
        format: Annotated[str | None, Field(description="extract_audio: mp3 (default), wav, ogg, m4a, flac or opus.")] = None,  # noqa: A002
        width: Annotated[int | None, Field(ge=16, le=7680, description="resize/gif: width in pixels.")] = None,
        height: Annotated[int | None, Field(ge=16, le=4320, description="resize: height in pixels.")] = None,
        fps: Annotated[float | None, Field(ge=1, le=30, description="gif: frames per second.")] = None,
        wait: Wait = 25,
    ) -> str:
        """Edit audio and video with ffmpeg on the server: convert formats, trim, join clips, compress, pull out audio, make GIFs,
        resize, mute. Works on big files Claude's own sandbox cannot handle. Output goes to Zivo Files /media."""
        params = {"file_ids": file_ids, "operation": operation, "to": to, "start": start, "end": end, "duration": duration, "quality": quality,
                  "format": format, "width": width, "height": height, "fps": fps}  # fmt: skip
        return await run_job("media_convert", params, wait)

    @server.tool(annotations=READ_ONLY, title="Inspect audio or video")
    @friendly_errors
    async def media_info(
        file_id: FileId,
        contact_sheet: Annotated[bool, Field(description="Also save a 4x3 grid of frames from across the video.")] = False,
        wait: Wait = 25,
    ) -> str:
        """Length, size, codecs, resolution and frame rate of a media file; optionally a contact sheet of frames to see what is in it."""
        return await run_job("media_info", {"file_id": file_id, "contact_sheet": contact_sheet}, wait)

    @server.tool(annotations=LOCAL, title="Image tools")
    @friendly_errors
    async def image_tools(
        file_id: FileId,
        operation: Annotated[
            Literal["remove_background", "ocr", "vectorize"],
            Field(description="remove_background (transparent PNG), ocr (read text, also scans), vectorize (trace to SVG)."),
        ],
        languages: Annotated[str | None, Field(description="ocr: tesseract languages, e.g. 'eng' or 'eng+hin'.")] = None,
        wait: Wait = 25,
    ) -> str:
        """Cut an image's subject out of its background, read the text in an image or scan, or trace a logo/drawing into an SVG."""
        return await run_job("image_tools", {"file_id": file_id, "operation": operation, "languages": languages}, wait)

    @server.tool(annotations=LOCAL_RISKY, title="Follow jobs")
    @friendly_errors
    async def job(
        action: Annotated[Literal["status", "wait", "cancel", "list"], Field(description="status, wait (up to timeout), cancel, or list recent jobs.")],
        id: Annotated[str | None, Field(description="The job id, 'j_...'.")] = None,  # noqa: A002
        timeout: Annotated[int, Field(ge=1, le=85)] = 60,
    ) -> str:
        """Check on, wait for, or cancel a voice/transcription/media/image job, or list recent ones."""
        client = need()
        if action == "list":
            recent = await client.list(20)
            if not recent:
                return "No jobs yet."
            return "\n".join(
                f"{j.id}  {j.op:<13} {j.status:<9} {time.strftime('%Y-%m-%d %H:%M', time.gmtime(j.created))}Z"
                + (f"  {j.error[:80]}" if j.error else "")
                for j in recent
            )
        if not id:
            raise ToolError("Give the job id.")
        if action == "status":
            return report(await client.get(id))
        if action == "wait":
            return report(await client.wait(id, timeout))
        cancelled = await client.cancel(id)
        return f"Job {id}: {cancelled.status}."

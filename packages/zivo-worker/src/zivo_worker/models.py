"""Model work in a child process: `python -m zivo_worker.models <op> '<json>'`.

The parent job runs this as its own process group, so cancelling kills it and a
model's memory is returned to the system when it finishes. Models live in
ZIVO_WORKER_MODELS (baked into the worker image).
"""

from __future__ import annotations

import json
import os
import sys
import wave
from pathlib import Path
from typing import Any


def models_dir() -> Path:
    return Path(os.getenv("ZIVO_WORKER_MODELS") or Path.home() / ".cache" / "zivo-models")


def speak(args: dict[str, Any]) -> None:
    from piper import PiperVoice, SynthesisConfig  # pyright: ignore[reportMissingImports]

    voice = PiperVoice.load(args["model"])
    config = SynthesisConfig(length_scale=1.0 / float(args.get("speed", 1.0)))
    with wave.open(args["out"], "wb") as wav:
        voice.synthesize_wav(args["text"], wav, syn_config=config)


def transcribe(args: dict[str, Any]) -> None:
    import numpy as np  # pyright: ignore[reportMissingImports]
    from faster_whisper import WhisperModel  # pyright: ignore[reportMissingImports]

    model = WhisperModel(
        args.get("model", "base"), device="cpu", compute_type="int8", download_root=str(models_dir() / "whisper"), cpu_threads=2
    )
    # The parent already made 16 kHz mono 16-bit WAV with ffmpeg; hand Whisper the samples, not a path (no PyAV decode).
    with wave.open(args["audio"], "rb") as wav:
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    segments, info = model.transcribe(samples, language=args.get("language") or None, vad_filter=True, beam_size=1)
    out = {
        "language": info.language,
        "duration": info.duration,
        "segments": [{"start": s.start, "end": s.end, "text": s.text.strip()} for s in segments],
    }
    Path(args["out"]).write_text(json.dumps(out))


def remove_background(args: dict[str, Any]) -> None:
    os.environ.setdefault("U2NET_HOME", str(models_dir() / "u2net"))
    from rembg import new_session, remove  # pyright: ignore[reportMissingImports]

    data = Path(args["image"]).read_bytes()
    Path(args["out"]).write_bytes(remove(data, session=new_session("u2netp")))


def vectorize(args: dict[str, Any]) -> None:
    import vtracer  # pyright: ignore[reportMissingImports]

    vtracer.convert_file(args["image"], args["out"], vtracer.Config(clustering="color-cluster", mode="spline", filter_speckle=4))


OPS = {"speak": speak, "transcribe": transcribe, "remove_background": remove_background, "vectorize": vectorize}


def main() -> None:
    op, raw = sys.argv[1], sys.argv[2]
    if op not in OPS:
        raise SystemExit(f"unknown model op {op!r}")
    OPS[op](json.loads(raw))


if __name__ == "__main__":
    main()

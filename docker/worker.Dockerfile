# Zivo Worker: ffmpeg, tesseract and the CPU models (Piper voices, faster-whisper base, rembg u2netp, vtracer).
# Never published; only Zivo Browser reaches it on the private network.
FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin fonts-dejavu-core \
      ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock LICENSE README.md ./
COPY packages ./packages
RUN uv sync --frozen --no-dev --no-editable --package zivo-worker --extra models

# Models are baked in, so a job never waits on a download and the worker needs no internet for them.
ENV ZIVO_WORKER_MODELS=/models U2NET_HOME=/models/u2net HF_HUB_DISABLE_TELEMETRY=1
ARG PIPER=https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0
RUN mkdir -p /models/piper && cd /models/piper \
 && for v in en/en_US/lessac/medium/en_US-lessac-medium en/en_US/amy/medium/en_US-amy-medium en/en_GB/alan/medium/en_GB-alan-medium \
             hi/hi_IN/pratham/medium/hi_IN-pratham-medium hi/hi_IN/priyamvada/medium/hi_IN-priyamvada-medium; do \
      curl -fsSL -o "$(basename $v).onnx" "$PIPER/$v.onnx" && curl -fsSL -o "$(basename $v).onnx.json" "$PIPER/$v.onnx.json"; \
    done \
 && /app/.venv/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('base', device='cpu', compute_type='int8', download_root='/models/whisper')" \
 && /app/.venv/bin/python -c "from rembg import new_session; new_session('u2netp')" \
 && chmod -R a+rX /models

RUN useradd --create-home --uid 1000 zivo && mkdir -p /data && chown zivo /data
USER zivo
ENV PATH="/app/.venv/bin:$PATH" ZIVO_HOME=/data ZIVO_HOST=0.0.0.0 ZIVO_PORT=8767 NUMBA_CACHE_DIR=/tmp/numba
VOLUME /data
EXPOSE 8767
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8767/health')"
CMD ["zivo-worker", "serve"]

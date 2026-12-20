# Zivo Browser: the connector + stock Firefox ESR on a virtual display (Xvfb) served over VNC to the live view.
FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends firefox-esr xvfb x11vnc libavcodec59 fonts-dejavu-core fonts-noto-color-emoji \
      fonts-noto-core ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock LICENSE README.md ./
COPY packages ./packages
RUN uv sync --frozen --no-dev --no-editable --package zivo-browser \
 && useradd --create-home --uid 1000 zivo && mkdir -p /data && chown zivo /data

USER zivo
ENV PATH="/app/.venv/bin:$PATH" \
    ZIVO_HOME=/data ZIVO_HOST=0.0.0.0 ZIVO_PORT=8765 \
    ZIVO_BROWSER_ENGINE_BINARY=/usr/bin/firefox-esr \
    ZIVO_BROWSER_DISPLAY=xvfb
VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health')"
CMD ["zivo-browser", "serve"]

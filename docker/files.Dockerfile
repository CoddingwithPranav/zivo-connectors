# Zivo Files: storage, public share links, and the internal API the other services use.
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock LICENSE README.md ./
COPY packages ./packages
RUN uv sync --frozen --no-dev --no-editable --package zivo-files \
 && useradd --create-home --uid 1000 zivo && mkdir -p /data && chown zivo /data

USER zivo
ENV PATH="/app/.venv/bin:$PATH" ZIVO_HOME=/data ZIVO_HOST=0.0.0.0 ZIVO_PORT=8766
VOLUME /data
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8766/health')"
CMD ["zivo-files", "serve"]

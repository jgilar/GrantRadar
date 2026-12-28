# syntax=docker/dockerfile:1.7
# Multi-stage build. Cross-arch friendly: BUILDPLATFORM evita compilar en QEMU
# si construyes desde x86 hacia arm64.

FROM --platform=$BUILDPLATFORM python:3.12-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never

# uv binario oficial — versión pineada, evita drift.
COPY --from=ghcr.io/astral-sh/uv:0.5.7 /uv /uvx /usr/local/bin/

WORKDIR /app

# Layer cacheable: solo deps. uv.lock + pyproject.toml son el contrato.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Copia código. Todo lo demás está en .dockerignore.
COPY src/ ./src/
COPY AGENTS.md README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev


FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    GRANT_DB_PATH=/data/store.db \
    GRANT_CORPUS_DIR=/data/corpus \
    GRANT_STARTER_DIR=/data/starter_docs \
    GRANT_LOG_FILE=/data/grant-radar.log \
    GRANT_API_HOST=0.0.0.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tini \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 app

WORKDIR /app
COPY --from=builder --chown=app:app /app /app

# /data es donde montamos el volumen persistente. Lo creamos vacío con el
# usuario app para que la primera escritura no falle por permisos cuando
# alguien hace `docker run` sin volumen explícito.
RUN mkdir -p /data && chown -R app:app /data

USER app

EXPOSE 8000

# Healthcheck con curl — más portable que httpx.get inline.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "grant_radar.cli", "serve"]

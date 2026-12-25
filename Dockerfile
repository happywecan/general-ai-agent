# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /bin/uv
WORKDIR /srv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 PATH=/srv/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# Dependencies first: this layer is reused until pyproject.toml or uv.lock changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY app ./app

FROM base AS runner
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/docker
CMD ["uvicorn", "app.runner_service:app", "--host", "0.0.0.0", "--port", "9000"]

FROM base AS web
COPY static ./static
RUN useradd --uid 10001 --no-create-home agent && mkdir /data && chown agent /data
USER agent
ENV DATA_DIR=/data
# Open streams would otherwise hold up a stop until Docker kills the process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "3"]

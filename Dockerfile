# syntax=docker/dockerfile:1
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base
COPY --from=ghcr.io/astral-sh/uv:0.9@sha256:538e0b39736e7feae937a65983e49d2ab75e1559d35041f9878b7b7e51de91e4 /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH
WORKDIR /app
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app

# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra mailsink --no-install-project
COPY src ./src
COPY mail_sink ./mail_sink
COPY migrations ./migrations
COPY alembic.ini ./
COPY data ./data
COPY eval ./eval
RUN uv sync --frozen --no-dev --extra mailsink

# --- production image: no compilers, no test tools, non-root ---
FROM base AS runtime
USER app
CMD ["hitl", "--help"]

# --- dev/test image: adds pytest, mypy, ruff, pip-audit ---
FROM base AS dev
RUN uv sync --frozen --extra mailsink
COPY tests ./tests
RUN chown -R app /app
USER app
CMD ["pytest"]

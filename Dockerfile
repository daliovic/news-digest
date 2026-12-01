# syntax=docker/dockerfile:1
# The server install of News Digest (docs/docker.md). Two stages: uv builds the virtual environment from uv.lock,
# then the runtime image gets only that environment, ffmpeg and a non-root user. No key or config is in the image.

ARG PYTHON_IMAGE=python:3.12-slim-trixie

FROM ghcr.io/astral-sh/uv:0.11.8 AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Dependencies first, so a code change does not download them again.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --extra radio --no-install-project
# Then the app itself, as a wheel (not editable): the bundled examples and music go inside the package.
COPY README.md LICENSE MUSIC.md ./
COPY examples ./examples
COPY music ./music
COPY news_digest ./news_digest
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --extra radio --no-editable

FROM ${PYTHON_IMAGE}
ARG UID=10001
ARG GID=10001
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${GID}" app \
    && useradd --no-log-init --uid "${UID}" --gid app --home-dir /data --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -m 700 /data /keys \
    && chown app:app /data /keys
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    NEWS_DIGEST_CONFIG=/data/config.toml \
    NEWS_DIGEST_CONTAINER=1 \
    NEWS_DIGEST_MASTER_KEY_DIR=/keys \
    HOME=/data
USER app
WORKDIR /data
# /keys holds only the master key of the saved provider keys, apart from /data so a backup of /data never has it.
VOLUME ["/data", "/keys"]
EXPOSE 8765
# /healthz needs no login. The port is [server] port (8765 unless you change it in the config).
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4).status != 200)"]
# First start: writes /data/config.toml (login mode) and the example profile and sources, then runs the command.
ENTRYPOINT ["python", "-m", "news_digest.container"]
CMD ["serve"]

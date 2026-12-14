# syntax=docker/dockerfile:1
FROM python:3.13-slim

# ffmpeg: download post-processing + playback. libopus0: Discord voice encoding.
# fonts-dejavu-core: Wrapped images. deno: yt-dlp needs a JS runtime for YouTube.
RUN rm -f /etc/apt/apt.conf.d/docker-clean \
 && echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libopus0 fonts-dejavu-core ca-certificates
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv
COPY pyproject.toml uv.lock ./
# The uv cache mount keeps downloaded packages between builds, so a dependency change
# only fetches what is new.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# YouTube breaks yt-dlp regularly, so the image carries the newest yt-dlp rather than the
# locked one. CI passes the exact version (and the label lets it see what's published);
# a local build with no YTDLP_VERSION just takes the latest.
ARG YTDLP_VERSION=
LABEL org.jarp.yt-dlp=$YTDLP_VERSION
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /app/.venv/bin/python --upgrade \
      "yt-dlp[default]${YTDLP_VERSION:+==$YTDLP_VERSION}"

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY bot ./bot

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data
RUN useradd --create-home --uid 1000 bot && mkdir -p /data
VOLUME /data

# Starts as root only to fix ownership of the mounted data folder, then runs the bot as "bot".
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "bot"]

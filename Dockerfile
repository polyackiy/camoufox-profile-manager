# FastAPI serves the REST API and the built web UI on a single port. Node stays
# in the build stage. The optional browser target adds Camoufox's Linux runtime.

FROM --platform=$BUILDPLATFORM node:20-slim AS webui
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
ENV NEXT_EXPORT=1
RUN npm run build

FROM python:3.12-slim AS python-base

# uv for fast, reproducible installs.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

FROM python-base AS python-deps

# indexed-zstd has no Linux ARM64 wheel. Keep its build tools out of the images.
RUN apt-get update && apt-get install -y --no-install-recommends build-essential libzstd-dev
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --no-dev --frozen

FROM python-base AS manager
COPY --from=python-deps /app /app

# The static export, where the package looks for it when no CPM_WEBUI_DIR is set.
COPY --from=webui /web/out ./src/camoufox_pm/webui

ENV CPM_HOST=0.0.0.0 \
    CPM_PORT=8000 \
    CPM_DB_PATH=/data/profiles.db

VOLUME ["/data"]
EXPOSE 8000

# The console script, so the container runs the same entry point as a local
# install rather than a second, drifting invocation of uvicorn.
CMD ["uv", "run", "camoufox-pm", "--host", "0.0.0.0", "--port", "8000", "--no-browser"]

FROM manager AS browser

# Install Firefox libraries using the locked Playwright, as in browser CI.
# The manager installs the paired Camoufox binary and its resources at runtime.
RUN /app/.venv/bin/playwright install-deps firefox \
    && apt-get install -y --no-install-recommends libdbus-glib-1-2 libegl1 libgl1-mesa-dri tini xvfb \
    && rm -rf /var/lib/apt/lists/*

# Keep the browser and GeoIP data on the volume. fpgen uses a package-local data
# directory, so link it to the volume as well.
ENV XDG_CACHE_HOME=/data/.cache
RUN /app/.venv/bin/python -c 'from camoucore.fpgen_model import fpgen_data_dir; fpgen_data_dir().symlink_to("/data/.cache/fpgen", target_is_directory=True)'

COPY --chmod=755 scripts/docker-browser-entrypoint.sh /usr/local/bin/
ENTRYPOINT ["tini", "--", "/usr/local/bin/docker-browser-entrypoint.sh"]
CMD ["/app/.venv/bin/camoufox-pm", "--no-browser"]

FROM manager AS app

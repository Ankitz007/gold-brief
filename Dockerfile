# syntax=docker/dockerfile:1

# --- MJML toolchain (pinned via package.json / package-lock.json) ---
FROM node:22-slim AS mjml
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --omit=dev

# --- Python dependencies ---
FROM python:3.12-slim AS deps
COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# --- Runtime ---
FROM python:3.12-slim
# Node runtime for the MJML CLI only; no browser needed (charts use matplotlib).
COPY --from=mjml /usr/local/bin/node /usr/local/bin/node
COPY --from=mjml /build/node_modules /app/node_modules
COPY --from=deps /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Kolkata \
    HOME=/tmp \
    MPLCONFIGDIR=/tmp/mpl \
    MJML_BIN=/app/node_modules/.bin/mjml \
    GOLD_DB_PATH=/data/gold_prices.db

WORKDIR /app
COPY app ./app
RUN useradd --system --uid 10001 gold && mkdir /data && chown gold /data
USER gold
VOLUME /data

# One-shot: `docker run ... scrape` | `report --dry-run` | `report --slot morning`
ENTRYPOINT ["python", "-m", "app"]
CMD ["--help"]

# --- Build the Astryx web UI (web/) into static files ---
FROM node:22-slim AS web
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
# vite.config.ts writes to ../src/stingray/static, i.e. /build/src/stingray/static
RUN npm run build

# --- The bot ---
FROM python:3.13-slim

RUN pip install --no-cache-dir "uv>=0.11,<0.12"

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

# Dependencies first so code changes don't reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY --from=web /build/src/stingray/static ./src/stingray/static
RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH" \
    STINGRAY_DB=/data/stingray.db

EXPOSE 8080
CMD ["stingray", "run"]

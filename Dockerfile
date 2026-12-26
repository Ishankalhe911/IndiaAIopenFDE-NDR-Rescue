# Stage 1: Build React + Vite + Tailwind v4 frontend (glibc image for Rollup native binaries)
FROM node:22-slim AS frontend-builder
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# Stage 2: Python 3.12 runtime managed by uv
FROM python:3.12-slim
WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app/ ./app/
COPY config/ ./config/
COPY docs/ ./docs/
COPY eval/ ./eval/
COPY scripts/ ./scripts/
COPY --from=frontend-builder /frontend/dist ./frontend/dist

ENV PYTHONUNBUFFERED=1
EXPOSE 8000

# Strictly single worker so in-memory TMS rate-limiter & per-conversation locks stay authoritative.
CMD ["sh", "-c", "uv run --no-sync --no-dev uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]

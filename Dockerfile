# ============================================
# TraceCase app image
# ============================================
# Stage 1 builds the Vite frontend; stage 2 is the runtime — it FROM's the base
# image (which already has every Python dep + Chromium) and only layers app code
# and the built frontend on top. Installs NOTHING, so builds are fast.
#
# Build args:
#   BASE_IMAGE : base with all deps + Chromium (build it first from Dockerfile.base)
#   NODE_IMAGE : node image for the web build
#   APP_VERSION: release tag, surfaced later if needed
# ============================================

ARG BASE_IMAGE=tracecase-base:b16
ARG NODE_IMAGE=node:22-bookworm-slim@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d
ARG PI_NODE_IMAGE=node:22.23.4-bookworm-slim
ARG APP_VERSION=dev
# Optional npm registry mirror (e.g. https://registry.npmmirror.com) for networks
# where npmjs.org is slow/unreachable. Empty => npm default.
ARG NPM_REGISTRY=""

# Pi dependencies are local, lock-pinned, and never installed at runtime.
FROM ${PI_NODE_IMAGE} AS pi
WORKDIR /agent-runtime
COPY agent-runtime/package.json agent-runtime/package-lock.json ./
RUN test "$(node --version)" = "v22.23.4" && test "$(npm --version)" = "10.9.9" \
    && npm ci --ignore-scripts --no-audit --no-fund
COPY agent-runtime/ ./
RUN npm run build && npm prune --omit=dev --ignore-scripts --no-audit --no-fund

# ---- stage 1: build the SPA ----
FROM ${NODE_IMAGE} AS web
ARG NPM_REGISTRY
WORKDIR /web
RUN if [ -n "$NPM_REGISTRY" ]; then npm config -g set registry "$NPM_REGISTRY"; fi \
    && npm install -g pnpm@10.34.9
COPY web/package.json web/pnpm-lock.yaml* ./
RUN pnpm install --frozen-lockfile
COPY web/ ./
RUN pnpm build   # -> /web/dist

# ---- stage 2: runtime ----
FROM ${BASE_IMAGE}
ARG APP_VERSION=dev

WORKDIR /app

COPY requirements.lock /tmp/requirements.lock
RUN cmp /tmp/requirements.lock /opt/tracecase/requirements.lock
COPY pyproject.toml ./
COPY app/ ./app/
COPY scripts/offline_reranker_worker.py ./scripts/offline_reranker_worker.py
COPY --from=pi /usr/local/bin/node /usr/local/bin/node
COPY --from=pi /agent-runtime/package.json /agent-runtime/package-lock.json ./agent-runtime/
COPY --from=pi /agent-runtime/node_modules ./agent-runtime/node_modules
COPY --from=pi /agent-runtime/dist ./agent-runtime/dist
COPY --from=pi /agent-runtime/protocol ./agent-runtime/protocol
COPY alembic/ ./alembic/
COPY alembic.ini ./alembic.ini
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Built frontend, served by FastAPI (WEB_DIST).
COPY --from=web /web/dist ./web_dist

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_VERSION=${APP_VERSION} \
    WEB_DIST=/app/web_dist \
    ARTIFACT_DIR=/app/artifacts \
    KNOWLEDGE_MODEL_CACHE=/app/knowledge-cache \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Non-root; owns the app + a writable artifacts dir.
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/artifacts /app/knowledge-cache \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Migrations require explicit RUN_MIGRATIONS=1.
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

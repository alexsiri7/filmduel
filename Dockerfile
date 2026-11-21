# Stage 1: Build frontend
# Node major must match node-version in .github/workflows/ci.yml (guarded by backend/tests/test_runtime_versions.py).
FROM node:26-alpine@sha256:dbaa92e5758cbbcf85d65d5403fdb530fe3442cbe8c6dbfb7ef23365450d5070 AS frontend-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm ci
COPY frontend/ ./
# Railway passes the service variable of the same name at build time; empty disables frontend Sentry (#648).
ARG VITE_SENTRY_DSN=
RUN npm run build && test -f dist/index.html

# Stage 2: Python backend + built frontend
# Python major.minor must match python-version in .github/workflows/ci.yml and --python-version in backend/requirements*.txt (guarded by backend/tests/test_runtime_versions.py).
FROM python:3.14-slim@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
WORKDIR /app
# The backend scopes CSP connect-src to this DSN's host, so it must see the value baked into the bundle (#992).
ARG VITE_SENTRY_DSN=
ENV VITE_SENTRY_DSN=${VITE_SENTRY_DSN}

# Debian security fixes land before the upstream image is rebuilt with them; CI's image scan fails on them.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

RUN useradd --create-home --shell /usr/sbin/nologin appuser  # Debian path; Alpine uses /sbin/nologin

COPY alembic.ini ./
COPY backend/ ./backend/
COPY --from=frontend-build /app/frontend/dist ./frontend/dist
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

USER appuser

EXPOSE ${PORT:-8080}
ENTRYPOINT ["/entrypoint.sh"]

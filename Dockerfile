FROM node:24-bookworm-slim AS ui
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim-bookworm AS app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/backend \
    NEXUS_DB=/data/nexus.sqlite
WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN python -m pip install --no-cache-dir -r backend/requirements.txt \
    && groupadd --gid 10001 nexus \
    && useradd --uid 10001 --gid 10001 --no-create-home --no-log-init --shell /usr/sbin/nologin nexus \
    && install -d -m 0700 -o nexus -g nexus /data /data/backups
COPY backend/nexus/ backend/nexus/
COPY --from=ui /build/dist/ frontend/dist/
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "nexus.api:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]

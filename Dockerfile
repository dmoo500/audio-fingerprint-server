FROM node:24-slim AS recognition-frontend
WORKDIR /frontend/recognition
RUN corepack enable
COPY music-assistant-fingerprint-server/frontend/recognition/package.json music-assistant-fingerprint-server/frontend/recognition/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY music-assistant-fingerprint-server/frontend/recognition ./
COPY music-assistant-fingerprint-server/frontend/shared /frontend/shared
COPY music-assistant-fingerprint-server/fingerprint_server/recognition/static/recording.js /fingerprint_server/recognition/static/recording.js
RUN pnpm build

FROM node:24-slim AS admin-frontend
WORKDIR /frontend/admin
RUN corepack enable
COPY music-assistant-fingerprint-server/frontend/admin/package.json music-assistant-fingerprint-server/frontend/admin/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY music-assistant-fingerprint-server/frontend/admin ./
COPY music-assistant-fingerprint-server/frontend/shared /frontend/shared
RUN pnpm build

FROM python:3.14-slim
WORKDIR /opt/fingerprint
COPY music-assistant-fingerprint-server/pyproject.toml ./
COPY music-assistant-fingerprint-server/fingerprint_server ./fingerprint_server
COPY --from=recognition-frontend /fingerprint_server/recognition/dist ./fingerprint_server/recognition/dist
COPY --from=admin-frontend /fingerprint_server/admin/dist ./fingerprint_server/admin/dist
ARG FP_INSTALL_EXTRAS=postgres
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir ".[${FP_INSTALL_EXTRAS}]"
RUN groupadd --gid 10001 fingerprint \
    && useradd --uid 10001 --gid fingerprint --create-home fingerprint \
    && mkdir /data /recognition-data && chown fingerprint /data /recognition-data
RUN install -d -o fingerprint -g 10001 -m 2770 /artwork-cache \
    && install -o fingerprint -g 10001 -m 0660 /dev/null /artwork-cache/images.sqlite
USER fingerprint
ENV FP_DATABASE=/data/fingerprints.db
EXPOSE 8097
CMD ["python", "-m", "fingerprint_server.shared.aiohttp.runner", "fingerprint_server.core.app", "--host", "0.0.0.0", "--port", "8097"]

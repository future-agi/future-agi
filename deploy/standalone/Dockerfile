# ============================================================================
# Future AGI — standalone install application image (futureagi/standalone).
#
# One container runs every stateless process of the standalone install under
# supervisord (see supervisord.conf): the API with the Temporal worker in the
# same process, a Temporal dev server (SQLite on /data), fi-collector,
# agentcc-gateway, the UI (nginx), Redis (no persistence) and S3-compatible
# object storage. Code evals run in the dedicated `code-executor` container.
# Postgres and ClickHouse keep
# their official images (docker-compose.yml). docker-compose.distributed.yml runs the
# same components as separate services.
#
# The image is assembled from the published component images, so the build
# context is just this directory and nothing is compiled. bin/bootstrap.py
# runs the backend's `manage.py bootstrap_install`, so BACKEND_IMAGE must
# come from the same version as this directory: check out the tag you pass,
# or use ./bin/install --from-source. Pass the other three of that version too:
# their defaults are v1.68 (below).
#   docker build --build-arg BACKEND_IMAGE=futureagi/future-agi:vX.Y.Z-slim \
#     --build-arg FRONTEND_IMAGE=futureagi/frontend:vX.Y.Z \
#     --build-arg FI_COLLECTOR_IMAGE=futureagi/fi-collector:vX.Y.Z \
#     --build-arg AGENTCC_GATEWAY_IMAGE=futureagi/agentcc-gateway:vX.Y.Z \
#     -t futureagi/standalone:vX.Y.Z deploy/standalone
# A from-source install (./bin/install --from-source) and the release build
# pass their own component tags instead. The backend they pass is the slim
# variant (futureagi/Dockerfile.oss --build-arg IMAGE_VARIANT=slim):
#   docker build --build-arg BACKEND_IMAGE=futureagi/future-agi:local \
#     --build-arg FRONTEND_IMAGE=futureagi/frontend:local \
#     --build-arg FI_COLLECTOR_IMAGE=futureagi/fi-collector:local \
#     --build-arg AGENTCC_GATEWAY_IMAGE=futureagi/agentcc-gateway:local \
#     -t futureagi/standalone:local deploy/standalone
#
# Runs as uid 10001 (`futureagi`; https://docs.futureagi.com/docs/self-hosting/images#users):
# supervisord and every program it starts (API, Temporal, Redis, nginx,
# collector, gateway) run as that uid; the bundled object storage (VersityGW)
# runs as its own unprivileged uid 18061 (`objects`). The container starts as root
# (the image's USER, and docker-compose.yml's) only so bin/start can hand
# /data over to it (an install upgraded from an image that ran as root);
# bin/start then drops to it with no capabilities left. Code evals run in the dedicated `code-executor`
# container. FI_STANDALONE_RUN_AS_ROOT=true keeps the legacy root mode
# (docker-compose.dev.yml) for bind-mounted hot reload.
# The component image defaults are :latest, which stays on v1.68, so a build of
# this checkout must pass all four build arguments; a release pins them to the
# digests it just published (release-images.yml).
# ============================================================================
ARG BACKEND_IMAGE=futureagi/future-agi:latest
ARG FRONTEND_IMAGE=futureagi/frontend:latest
ARG FI_COLLECTOR_IMAGE=futureagi/fi-collector:latest
ARG AGENTCC_GATEWAY_IMAGE=futureagi/agentcc-gateway:latest
# Temporal CLI; `temporal server start-dev` is a single-binary server. It runs
# as root, so it is built here from a pinned source archive with a patched Go
# toolchain: the upstream temporalio/temporal:1.10.2 binary is built with
# go1.26.11 and x/net 0.62.0, which govulncheck -mode=binary reports as 5
# fixable findings. The Go image is pinned by digest (multi-arch index), like
# the object storage image; the source archive by sha256.
ARG TEMPORAL_GO_IMAGE=golang:1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
ARG TEMPORAL_CLI_VERSION=1.10.2
ARG TEMPORAL_CLI_COMMIT=1740694e64d7c667e880a0c48c78178c3acce386
ARG TEMPORAL_CLI_SHA256=faf13c8ca4a158a3f25915d4959ee750f4d912e02ba7b6c67b4582d4aaa14be4
ARG TEMPORAL_XNET_VERSION=v0.64.0
# S3-compatible object storage: VersityGW (Apache-2.0, maintained), pinned by
# multi-arch digest. It replaces the MinIO community build that earlier
# releases bundled: upstream archived it, and its last release has write
# advisories with no fixed community build. In standalone it runs as the
# unprivileged `objects` uid (18061, HOME=/nonexistent, no capabilities) on
# loopback 127.0.0.1:9007, behind nginx on :9005 with the advisory header
# mitigations, and serves /data/objects as plain files (posix backend, object
# metadata in /data/objects-meta). An install whose /data/objects still holds
# the earlier MinIO's files runs deploy/standalone/migrate-object-store once
# (INSTALLATION.md › Upgrading). Production deployments should use external
# managed S3/GCS/Azure object storage via STORAGE_BACKEND=s3.
ARG OBJECT_STORAGE_IMAGE=versity/versitygw:v1.12.0@sha256:6c597c8e9f7aa4ea25ebc1c414349949d1b385a08eac84705e1ec2a876bb8158

FROM ${FRONTEND_IMAGE} AS frontend
FROM ${FI_COLLECTOR_IMAGE} AS collector
FROM ${AGENTCC_GATEWAY_IMAGE} AS gateway
FROM ${TEMPORAL_GO_IMAGE} AS temporal
ARG TEMPORAL_CLI_VERSION
ARG TEMPORAL_CLI_COMMIT
ARG TEMPORAL_CLI_SHA256
ARG TEMPORAL_XNET_VERSION
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
WORKDIR /src
RUN wget -qO /tmp/cli.tgz "https://github.com/temporalio/cli/archive/${TEMPORAL_CLI_COMMIT}.tar.gz" \
    && echo "${TEMPORAL_CLI_SHA256}  /tmp/cli.tgz" | sha256sum -c - \
    && tar -xzf /tmp/cli.tgz --strip-components=1 \
    && go get "golang.org/x/net@${TEMPORAL_XNET_VERSION}" \
    && go build -trimpath \
        -ldflags "-s -w -X github.com/temporalio/cli/internal/temporalcli.Version=${TEMPORAL_CLI_VERSION}" \
        -o /usr/local/bin/temporal ./cmd/temporal \
    && /usr/local/bin/temporal --version | grep -F "temporal version ${TEMPORAL_CLI_VERSION} " \
    && rm -rf /tmp/cli.tgz /src /root/.cache /go/pkg
FROM ${OBJECT_STORAGE_IMAGE} AS object_storage

FROM ${BACKEND_IMAGE}
ARG BACKEND_IMAGE
# The backend image ends as appuser; the steps below install packages.
# hadolint ignore=DL3002
USER root

# Identifies this backend build. bin/bootstrap.py re-runs migrations and seeds
# whenever it changes; this layer is rebuilt only when the base image changes.
RUN mkdir -p /etc/futureagi \
    && python -c "import uuid; print(uuid.uuid4())" > /etc/futureagi/build-id \
    && echo "${BACKEND_IMAGE}" >> /etc/futureagi/build-id

# nginx-light serves the UI; redis-server backs cache, locks and the channel
# layer. supervisor comes from PyPI so Debian's python3 is not pulled in.
# falcon + gunicorn run the code-executor HTTP server (the backend image has
# its source but not its dependencies). channels-redis is installed only when
# the base image predates it; --no-deps keeps the base image's pins.
#
# `futureagi` (uid 10001) runs every program. It owns what they write: /data
# (a fresh app-data volume copies this ownership; bin/start hands an older,
# root-owned one over), the runtime dir /run/futureagi, nginx's state dirs
# and /etc/futureagi/secrets (mode 0700), which holds the Redis config
# (bin/start) and the bind-mounted gateway config and GCP key
# (docker-compose.yml).
# In the legacy root mode, code evals run as `sandbox`, a uid of their own:
# RLIMIT_NPROC counts every process of a uid on the Docker host, so it must
# not be shared with another container's user (postgres is 999). Bind mounts
# keep the host's file mode, so the 0700 secrets directory is what keeps eval
# code out.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends nginx-light redis-server \
    && rm -rf /var/lib/apt/lists/* /var/log/nginx/* /etc/nginx/sites-enabled/default \
    && pip install --no-cache-dir supervisor==4.3.0 falcon==4.3.1 gunicorn==23.0.0 \
    && (python -c "import channels_redis" 2>/dev/null \
        || pip install --no-cache-dir --no-deps channels-redis==4.3.0) \
    && useradd --system --uid 18060 --user-group --no-create-home \
        --home-dir /nonexistent --shell /usr/sbin/nologin sandbox \
    && groupadd --system --gid 18061 objects \
    && useradd --system --uid 18061 --gid objects --no-create-home \
        --home-dir /nonexistent --shell /usr/sbin/nologin objects \
    && groupadd --system --gid 10001 futureagi \
    && useradd --system --uid 10001 --gid futureagi --create-home \
        --home-dir /home/futureagi --shell /usr/sbin/nologin futureagi \
    && install -d -m 0700 -o futureagi -g futureagi /etc/futureagi/secrets \
    && install -d -m 0755 -o futureagi -g futureagi /run/futureagi \
    && mkdir -p /var/lib/nginx /var/log/nginx \
    && chown -R futureagi:futureagi /var/lib/nginx /var/log/nginx \
    && install -d -m 0710 -o futureagi -g objects /data \
    && install -d -m 0700 -o futureagi -g futureagi \
        /data/temporal /data/collector /data/telemetry /data/gateway \
    && install -d -m 0700 -o objects -g objects /data/objects /data/objects-meta /data/objects-versions

COPY --from=collector /usr/local/bin/fi-collector /usr/local/bin/fi-collector
# Indexes the attributes of spans stored while nothing collected them
# (INSTALLATION.md, "Filters suggest no attributes or values for older traces").
COPY --from=collector /usr/local/bin/fi-observed-catalog-backfill /usr/local/bin/fi-observed-catalog-backfill
COPY --from=collector /etc/fi-collector/config.yaml /etc/fi-collector/config.yaml
COPY --from=gateway /app/agentcc-gateway /usr/local/bin/agentcc-gateway
COPY --from=gateway /app/catalog.json.gz /app/backend/agentcc/connector_catalog/catalog.json.gz
COPY --from=temporal /usr/local/bin/temporal /usr/local/bin/temporal
COPY --from=object_storage /usr/local/bin/versitygw /usr/local/bin/versitygw
RUN chmod 0755 /usr/local/bin/versitygw && chmod u-s,g-s /usr/local/bin/versitygw
COPY --from=frontend /usr/share/nginx/html /srv/frontend
COPY --from=frontend /docker-entrypoint.sh /opt/futureagi/bin/frontend-config
COPY --from=frontend /etc/nginx/security-headers.conf /etc/nginx/security-headers.conf

# Static files for /admin and /docs with DEBUG off. Build-time settings need no
# services; if this fails, bin/bootstrap.py collects them on first boot (the
# marker file tells it this step succeeded).
# Then the directories the backend writes to (futureagi/Dockerfile.oss gives
# them to appuser) and the SPA's config.js (bin/start rewrites it) go to
# `futureagi`; the source stays root-owned.
RUN if ENV_TYPE=local timeout 600 python manage.py collectstatic --noinput --clear -v 0; then \
        touch /etc/futureagi/static-collected; \
    else \
        echo "collectstatic deferred to first boot"; \
    fi \
    && mkdir -p logs media static tfc/logs tfc/saml_logs tfc/metadata tfc/compare \
    && find tfc/logs logs -mindepth 1 -delete \
    && chown -R futureagi:futureagi static media \
    && chown futureagi:futureagi . logs tfc/logs tfc/saml_logs tfc/metadata tfc/compare \
    && touch /srv/frontend/config.js \
    && chown futureagi:futureagi /srv/frontend/config.js

COPY nginx.conf /etc/nginx/nginx.conf
COPY nginx-objects.conf /etc/nginx/nginx-objects.conf
COPY starting.html /etc/nginx/starting.html
COPY supervisord.conf /etc/futureagi/supervisord.conf
COPY bin/ /opt/futureagi/bin/
# A Windows checkout (core.autocrlf) turns `#!/usr/bin/env bash` into
# `bash\r`, and the entrypoint then fails to start.
RUN sed -i 's/\r$//' /opt/futureagi/bin/start /opt/futureagi/bin/after-bootstrap \
        /opt/futureagi/bin/run-bootstrap /opt/futureagi/bin/objects-store \
        /opt/futureagi/bin/bootstrap.py /opt/futureagi/bin/verify-binaries \
        /opt/futureagi/bin/migrate_objects.py \
        /etc/futureagi/supervisord.conf \
        /etc/nginx/nginx.conf /etc/nginx/nginx-objects.conf \
        /etc/nginx/security-headers.conf \
        /etc/nginx/starting.html \
    && chmod 0755 /opt/futureagi/bin/start /opt/futureagi/bin/after-bootstrap \
        /opt/futureagi/bin/run-bootstrap /opt/futureagi/bin/objects-store \
        /opt/futureagi/bin/bootstrap.py /opt/futureagi/bin/verify-binaries

# glibc: fewer malloc arenas keeps the threaded Python processes smaller.
ENV MALLOC_ARENA_MAX=2
# The bundled object storage is VersityGW, not MinIO: with STORAGE_BUNDLED the
# app writes its upload bucket's policy in the form VersityGW accepts
# (tfc/utils/storage_client.py, BUNDLED_VERSITYGW).
ENV STORAGE_BUNDLED_SERVER=versitygw
# Postgres -> ClickHouse change data capture without PeerDB: capture triggers
# drained by the embedded Temporal worker. The backend's default is peerdb.
ENV FI_CDC_MODE=outbox

VOLUME ["/data"]
EXPOSE 3000 8000 4317 4318 8080 9005
# Starts as root, on purpose (TESTING.md, "A documented user"): bin/start
# hands /data to uid 10001 and drops to it before any program runs. An install
# upgraded from a release whose image ran as root keeps a root-owned /data, and
# an automatic update runs this image with the installed release's compose
# file, which sets no `user:`. Started as 10001, it could not take /data over
# and would exit on every start.
# hadolint ignore=DL3002
USER root
# supervisord stops every program on SIGTERM, one after the other (stopwaitsecs:
# the API drains its Temporal worker for up to 50 s, then the gateway ends its open
# requests, for up to STANDALONE_GATEWAY_STOP_SECONDS); give `docker stop` -t 60 or
# more, and 260 with that variable at 75, as docker-compose.yml does.
STOPSIGNAL SIGTERM
# The API plus the collector, gateway, UI and object storage it runs next to,
# with proxies off (HTTP_PROXY from .env must not see loopback probes). The
# app service in docker-compose.yml uses this command and repeats only the
# timings. Replaces the backend image's own HEALTHCHECK, which probes :80.
# setpriv runs the probe as uid 10001 even when the container starts as root
# (docker-compose.yml), within a millisecond, and is a no-op when it already
# runs as 10001 (--keep-groups and no bounding-set change need no capability).
HEALTHCHECK --interval=15s --timeout=10s --start-period=3600s --retries=5 \
    CMD ["/usr/bin/setpriv", "--reuid=10001", "--regid=10001", "--keep-groups", "--inh-caps=-all", "--", "python", "-I", "-S", "-c", "import urllib.request as u; o = u.build_opener(u.ProxyHandler({})); [o.open(url, timeout=5).close() for url in ('http://127.0.0.1:8000/health/', 'http://127.0.0.1:9464/healthz', 'http://127.0.0.1:8080/healthz', 'http://127.0.0.1:3000/', 'http://127.0.0.1:9005/minio/health/live')]"]
ENTRYPOINT ["/opt/futureagi/bin/start"]

# Image metadata (TESTING.md › Image conventions). Declared last: a new version, commit or
# build time changes the image config only, never a cached layer.
ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=""
ARG FRONTEND_IMAGE
ARG FI_COLLECTOR_IMAGE
ARG AGENTCC_GATEWAY_IMAGE
ARG TEMPORAL_GO_IMAGE
ARG TEMPORAL_CLI_VERSION
ARG TEMPORAL_CLI_COMMIT
ARG OBJECT_STORAGE_IMAGE
# Deployment telemetry reports it when FUTURE_AGI_VERSION names no release
# (tfc/deployment_telemetry/config.py).
ENV SERVICE_VERSION=${VERSION}
LABEL org.opencontainers.image.title="Future AGI standalone" \
      org.opencontainers.image.description="The Standalone install's application container: API with an embedded Temporal worker, Temporal dev server, fi-collector, agentcc-gateway, UI, Redis and object storage under supervisord, as uid 10001." \
      org.opencontainers.image.source="https://github.com/future-agi/future-agi" \
      org.opencontainers.image.url="https://futureagi.com" \
      org.opencontainers.image.documentation="https://docs.futureagi.com/docs/self-hosting/images" \
      org.opencontainers.image.vendor="Future AGI" \
      org.opencontainers.image.licenses="Apache-2.0 AND LicenseRef-FutureAGI-Enterprise-1.0" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}" \
      ai.futureagi.backend.image="${BACKEND_IMAGE}" \
      ai.futureagi.frontend.image="${FRONTEND_IMAGE}" \
      ai.futureagi.fi-collector.image="${FI_COLLECTOR_IMAGE}" \
      ai.futureagi.agentcc-gateway.image="${AGENTCC_GATEWAY_IMAGE}" \
      ai.futureagi.temporal.version="${TEMPORAL_CLI_VERSION}" \
      ai.futureagi.temporal.source="https://github.com/temporalio/cli/archive/${TEMPORAL_CLI_COMMIT}.tar.gz" \
      ai.futureagi.temporal.builder="${TEMPORAL_GO_IMAGE}" \
      ai.futureagi.object-storage.image="${OBJECT_STORAGE_IMAGE}"

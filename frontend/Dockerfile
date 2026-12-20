# Future AGI frontend (futureagi/frontend): the React SPA served by nginx.
# Conventions shared by every futureagi/* image: TESTING.md › Image conventions.

# Base images, pinned by digest (multi-arch indexes) so a rebuild of the same
# source gives the same layers. Bump both the tag and the digest together.
#   frontend-base -> build and dev stages only, never shipped: node with
#     `yarn install` already baked in (see Dockerfile.base). Republish it
#     (base-image-publish.yml) when package.json/yarn.lock change.
#   nginx:1.31.11-alpine-slim -> the served image: 5.8 MB gzip, vs 26.3 MB for
#     nginx:alpine (amd64, Docker Hub, 2026-11-14). nginx.conf uses only core
#     http directives (gzip, expires, add_header, try_files) and
#     docker-entrypoint.sh and the healthcheck use busybox sh/printenv/sed/
#     cat/md5sum/sleep/kill/wget/stat, and awk/tr/base64/od/date to read a
#     certificate's expiry (plus the base image's ssl_client for HTTPS), so
#     none of the modules alpine-slim leaves out (njs, geoip, image-filter,
#     xslt, acme) nor nginx:alpine's curl are used.
ARG NODE_IMAGE=futureagi/frontend-base:v1.1.0-dev@sha256:bc90d2229b7155ed6ba69c47f3e5a634a0cd85fafab1e8f6c6609f0c1762e2ad
ARG NGINX_IMAGE=nginx:1.31.11-alpine-slim@sha256:16e1ee2677b0d3bd86f318c5d92e53e77fd84ee60a51313f712b805367059865

# Stage 1: Build the React app.
# dist/ is architecture-independent, so build it once on the build host
# ($BUILDPLATFORM) instead of running Vite under QEMU for linux/arm64.
FROM --platform=$BUILDPLATFORM ${NODE_IMAGE} AS build

WORKDIR /app
# Refresh the pinned base's dependency snapshot if the lockfile changed.
# Bundle inputs (including Vite flags) must not invalidate the install.
# Clean yarn's tarball cache in the same RUN layer (as Dockerfile.base does)
# so it is never committed into the build stage or registry layer cache.
COPY package.json yarn.lock ./
RUN yarn install --frozen-lockfile --non-interactive && yarn cache clean

# Build args forwarded from docker-compose. Vite reads env vars prefixed
# VITE_ at build time and bakes them into the bundle; docker-entrypoint.sh
# also lets container env override runtime-enabled flags (VITE_HOST_API,
# VITE_INSIGHTS_HUB, VITE_SKILL_TRACES, etc.) via /config.js at start.
ARG VITE_HOST_API=http://localhost:8000
ARG VITE_ENVIRONMENT=production
ARG VITE_SKILL_TRACES=off
ARG VITE_INSIGHTS_HUB=off
ARG VITE_TOPICS_TAB=off
ARG VITE_TOPICS_EXPLORE=off
ARG VITE_TOPICS_LIVE=off
ARG VITE_TOPICS_CLOSE_LOOP=off
ARG VITE_WHY_EXPLAINER=off
# Skills UI flags, each off unless an image build or the container env turns it on.
ARG VITE_SKILL_CONFLICT_COMPARE=off
ARG VITE_SKILL_LINK_TOOLS=off
ARG VITE_SKILL_INSTALL_DECISIONS=off
ARG VITE_SKILL_ROTATION=off
ARG VITE_SKILLS_IMPORT_REVIEW=off
ARG VITE_PROMPT_SKILL_NAV=off
ARG VITE_SKILL_LIBRARY_ORDERING=off
ENV VITE_HOST_API=${VITE_HOST_API} \
    VITE_ENVIRONMENT=${VITE_ENVIRONMENT}

COPY . ./

# public/ directories nothing in the app references (checked with `git grep`
# over src/, index.html, vite.config.js and public/*.js(on), by directory and
# by file name). Vite copies public/ verbatim into dist/, so they would
# otherwise ship: 32.0 MB of images, 31.2 MB of the 62.7 MB gzip dist layer.
#   assets/readme          16.9 MB  README.md images (self-host.gif 15.3 MB)
#   assets/login_signup     7.0 MB
#   assets/images/home      7.2 MB, about 0.5, contact 0.2, faqs 0.1
#   assets/background       0.1 MB
# The files stay in git (README.md links to assets/readme). The build fails if
# the bundle ever references one of these paths; pass an empty value to keep
# them all: --build-arg PRUNE_PUBLIC_ASSETS=
ARG PRUNE_PUBLIC_ASSETS="assets/readme assets/login_signup assets/images/home assets/images/about assets/images/contact assets/images/faqs assets/images/evals assets/images/get-started assets/images/conversation assets/background mock/multimodal prototype-mock-sw.js"

# vite.config.js already sets build.sourcemap=false; deleting *.map is a guard
# so a config change cannot ship source maps.
RUN yarn build \
    && find dist -name '*.map' -delete \
    && for dir in $PRUNE_PUBLIC_ASSETS; do rm -rf "dist/$dir"; done \
    && if [ -n "$PRUNE_PUBLIC_ASSETS" ]; then \
        pruned="$(printf '%s|' $PRUNE_PUBLIC_ASSETS)"; \
        if grep -rlE "(${pruned%|})/" dist --include='*.html' --include='*.js' --include='*.css' --include='*.json'; then \
            echo "dist/ references a pruned public/ directory above; drop it from PRUNE_PUBLIC_ASSETS" >&2; \
            exit 1; \
        fi; \
    fi \
    && node scripts/prototype-leak-scan.mjs dist \
    && rm -f dist/offline-icon-coverage.json dist/.public-bundle-modules.json

# Stage 1b (dev only): live Vite dev server for hot reload. Selected via
# `target: dev` in docker-compose.dev.yml. Source is bind-mounted at runtime;
# this stage just provides node + a baked-in node_modules so HMR works without
# a host-side `yarn install`.
FROM ${NODE_IMAGE} AS dev
WORKDIR /app
# Refresh the dependency snapshot for fresh dev node_modules volumes as well.
# Keep this target native to its requested platform; only dist builds are portable.
COPY package.json yarn.lock ./
RUN yarn install --frozen-lockfile --non-interactive && yarn cache clean
EXPOSE 3000
CMD ["yarn", "dev", "--host", "--port", "3000"]

# Stage 2: Serve the React app with Nginx
FROM ${NGINX_IMAGE}

RUN apk upgrade --no-cache

COPY --from=build /app/dist /usr/share/nginx/html

COPY nginx.conf /etc/nginx/conf.d/default.conf
# Also included by futureagi/standalone's nginx.conf, which copies it from here.
COPY security-headers.conf /etc/nginx/security-headers.conf

COPY --chmod=755 docker-entrypoint.sh /docker-entrypoint.sh
COPY --chmod=755 frontend-healthcheck.sh /usr/local/bin/frontend-healthcheck

# nginx, master and workers, runs as the unprivileged `nginx` user (uid 101):
# it listens on 8080 (and 8443 for HTTPS), the pid file goes to /tmp (which
# the entrypoint needs writable anyway), and the entrypoint rewrites
# config.js, so that file and nginx's cache directory are its own. Group 0
# may write them too, for a runtime that assigns an arbitrary uid with gid 0
# (OpenShift).
RUN sed -i -e '/^user /d' -e 's|^pid .*|pid /tmp/nginx.pid;|' /etc/nginx/nginx.conf \
    && chown nginx:0 /usr/share/nginx/html/config.js \
    && chmod 0664 /usr/share/nginx/html/config.js \
    && chown -R nginx:0 /var/cache/nginx \
    && chmod -R g+rwX /var/cache/nginx

EXPOSE 8080
EXPOSE 8443

# Numeric, so a runtime can tell it is not root (Kubernetes runAsNonRoot).
USER 101:101
# nginx: SIGQUIT finishes the requests in flight, SIGTERM drops them.
STOPSIGNAL SIGQUIT
# Probes the HTTP listener, or the HTTPS one when HTTP is off
# (FRONTEND_HTTP_ENABLED=false); see frontend-healthcheck.sh.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["/usr/local/bin/frontend-healthcheck"]
ENTRYPOINT ["/docker-entrypoint.sh"]
CMD ["nginx", "-g", "daemon off;"]

# Image metadata (TESTING.md › Image conventions). Declared last: a new version, commit or
# build time changes the image config only, never a cached layer.
ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=""
LABEL org.opencontainers.image.title="Future AGI frontend" \
      org.opencontainers.image.description="Future AGI web UI: the React single-page app served by nginx on :8080." \
      org.opencontainers.image.source="https://github.com/future-agi/future-agi" \
      org.opencontainers.image.url="https://futureagi.com" \
      org.opencontainers.image.documentation="https://docs.futureagi.com/docs/self-hosting/images" \
      org.opencontainers.image.vendor="Future AGI" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

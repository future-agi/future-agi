# Production-grade sandboxed code executor using nsjail
# Provides an HTTP API for executing untrusted Python/JS code safely
#
# Security layers (nsjail's defaults and the flags server.py passes per run):
#   1. PID, mount, user, IPC, UTS and cgroup namespaces
#   2. Read-only root (-R /) with a 16 MB tmpfs at /tmp, and at /sandbox only
#      the run's own script directory (read-only), so the scripts and input
#      rows of other runs in this container are not visible
#   3. rlimits: address space, CPU time, open files, and file size for Python
#   4. A wall-clock time limit
# There is no seccomp filter. With CODE_EXECUTOR_ALLOW_NETWORK off (the
# default) each run gets a new, empty network namespace. On, a run shares the
# container's network (-N), and server.py first loads the nftables table
# inet codeexec, without which it does not start: the jail's uid then reaches
# public IPv4 addresses on CODE_EXECUTOR_EGRESS_PORTS and DNS on one resolver
# only, never loopback or IPv6.
#
# System packages, the nsjail build and the sandbox Python libs live in
# Dockerfile.base, published as futureagi/code-executor-base by
# .github/workflows/base-image-publish.yml.
#
# v1.1.3 refreshes the Debian Bookworm Python 3.11 base and OS security updates
# on top of the multi-stage base with sandbox libs pinned to futureagi/uv.lock.
# It must be published before a release builds this file; pin it by digest once it is:
#   CODE_EXECUTOR_BASE=futureagi/code-executor-base:v1.1.3@sha256:<index digest>
# To build without publishing, build the base locally under that tag first:
#   docker build -f Dockerfile.base -t futureagi/code-executor-base:v1.1.3 .
ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:v1.1.3
FROM ${CODE_EXECUTOR_BASE}

# config/python.cfg is not read: server.py passes nsjail flags (see above).
COPY config/ /sandbox/config/
COPY server.py /sandbox/server.py

WORKDIR /sandbox

EXPOSE 8060

# Runs as root (https://docs.futureagi.com/docs/self-hosting/images#users):
# nsjail needs it, with `privileged: true`, to
# create the namespaces and cgroups of each jail, and to load the nftables
# table when CODE_EXECUTOR_ALLOW_NETWORK is on. server.py runs nsjail with
# command-line flags, not config/python.cfg, so evaluated code runs inside
# the jail as uid 65534 (CODE_EXECUTOR_JAIL_UID) with every capability
# dropped and without a seccomp filter, with no network unless
# CODE_EXECUTOR_ALLOW_NETWORK is on (see above).
# hadolint ignore=DL3002
USER root
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD ["python", "-I", "-S", "-c", "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8060/health', timeout=5).close()"]
# Run the HTTP API server
CMD ["gunicorn", "--bind", "0.0.0.0:8060", "--workers", "4", "--timeout", "60", "server:app"]

# Image metadata (TESTING.md › Image conventions). Declared last: a new version, commit or
# build time changes the image config only, never a cached layer.
ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=""
LABEL org.opencontainers.image.title="Future AGI code executor" \
      org.opencontainers.image.description="nsjail sandbox that runs untrusted Python and JavaScript code evals behind an HTTP API on :8060." \
      org.opencontainers.image.source="https://github.com/future-agi/future-agi" \
      org.opencontainers.image.url="https://futureagi.com" \
      org.opencontainers.image.documentation="https://docs.futureagi.com/docs/self-hosting/images" \
      org.opencontainers.image.vendor="Future AGI" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

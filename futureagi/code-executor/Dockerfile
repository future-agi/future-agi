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
# default) each run gets a new, empty network namespace. On, each run gets a
# network namespace of its own, joined to the container's by a veth pair and
# routed through the forward filter of the nftables table inet codeexec that
# server.py loads at start (it does not start without the table and working
# per-run namespaces): public IPv4 addresses on CODE_EXECUTOR_EGRESS_PORTS and
# DNS to one resolver only, never the container itself, another run or IPv6.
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

# Network access for runs (CODE_EXECUTOR_ALLOW_NETWORK): nft loads the table,
# ip and conntrack set up and clear each run's network namespace, and nsenter
# and setpriv (util-linux) start nsjail inside it. Installed here rather than
# in Dockerfile.base, so the published base needs no new version. The build
# fails, not the server's start, when one of them is missing.
RUN apt-get update \
    && apt-get install -y --no-install-recommends nftables iproute2 conntrack \
    && rm -rf /var/lib/apt/lists/* \
    && nft --version >/dev/null \
    && ip -V >/dev/null \
    && conntrack --version >/dev/null \
    && nsenter --version >/dev/null \
    && setpriv --version >/dev/null

# config/python.cfg is not read: server.py passes nsjail flags (see above).
COPY config/ /sandbox/config/
COPY server.py /sandbox/server.py

WORKDIR /sandbox

EXPOSE 8060

# Runs as root (https://docs.futureagi.com/docs/self-hosting/images#users):
# nsjail needs it, with `privileged: true`, to
# create the namespaces and cgroups of each jail, and, when
# CODE_EXECUTOR_ALLOW_NETWORK is on, to load the nftables table, switch on
# IPv4 forwarding and create each run's network namespace and veth pair.
# server.py runs nsjail with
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
# --timeout 90: a run may take 60 s (MAX_TIMEOUT), nsjail is given 5 s more,
# and a network-on run's namespace is set up and removed around it.
CMD ["gunicorn", "--bind", "0.0.0.0:8060", "--workers", "4", "--preload", "--timeout", "90", "server:app"]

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

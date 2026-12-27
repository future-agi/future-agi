# Production-grade sandboxed code executor using nsjail
# Provides an HTTP API for executing untrusted Python/JS code safely
#
# Security layers (nsjail's defaults and the flags server.py passes per run):
#   1. PID, mount, user, IPC, UTS and cgroup namespaces
#   2. Read-only root (-R /); each run gets its own empty /tmp (16 MB), /dev/shm
#      and /proc, and a scripts directory holding only its own script
#   3. rlimits: address space, CPU time, open files, and file size (the output limit)
#   4. A wall-clock time limit
#   5. Shared uid-scoped nftables egress policy and a child seccomp filter (IP
#      sockets only, no io_uring, no new user namespaces, no prctl(PR_SET_PDEATHSIG))
#      on every run, network "none" included; the policy gives that uid no TCP
#      path to the executor's own API
#   6. POST /execute requires the deployment's CODE_EXECUTOR_API_TOKEN; without
#      one the server refuses every request
#
# System packages, the nsjail build and the sandbox Python libs live in
# Dockerfile.base, published as futureagi/code-executor-base by
# .github/workflows/base-image-publish.yml.
#
# v1.1.4 refreshes the Debian Bookworm Python 3.11 base and OS security updates
# on top of the multi-stage base with sandbox libs pinned to futureagi/uv.lock.
# It must be published before a release builds this file; pin it by digest once it is:
#   CODE_EXECUTOR_BASE=futureagi/code-executor-base:v1.1.4@sha256:<index digest>
# To build without publishing, build the base locally under that tag first:
#   docker build -f Dockerfile.base -t futureagi/code-executor-base:v1.1.4 .
ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:v1.1.4
FROM ${CODE_EXECUTOR_BASE} AS init-build
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY executor_init.c /tmp/executor_init.c
RUN gcc -O2 -Wall -Wextra -Werror /tmp/executor_init.c -o /executor-init

FROM ${CODE_EXECUTOR_BASE}
# Only this fixed launcher receives a file capability, never Python or nft.
# The container bounding set should contain NET_ADMIN and nothing else. Init runs
# as uid 65534 already, so SETUID/SETGID are neither needed nor granted. Not
# effective ("p"): with "ep" the kernel would refuse to run the launcher where the
# bounding set leaves setpcap out, which is only used where the set is wider
# (executor_init.c).
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends nftables libcap2-bin \
    && rm -rf /var/lib/apt/lists/*
COPY --from=init-build /executor-init /usr/local/bin/executor-init
RUN chown root:root /usr/local/bin/executor-init \
    && chmod 0755 /usr/local/bin/executor-init \
    && setcap cap_net_admin,cap_setpcap=p /usr/local/bin/executor-init \
    && mkdir -p /sandbox/scripts && chown 65534:65534 /sandbox/scripts

# config/python.cfg is not read: server.py passes nsjail flags (see above).
COPY config/ /sandbox/config/
COPY server.py egress_guard.py egress_runtime.py executor_init.py executor_health.py /sandbox/
# Compiled here, because neither the server nor a run can write: without it Python
# compiles whatever a run imports again each time, which takes most of a short run.
# The executor's own files are compared with their source: one that is put over the
# image's, for a repair, is used.
RUN python -m compileall -q -j 0 --invalidation-mode unchecked-hash -x '/(tests?|lib2to3)/' \
    "$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')" \
    && python -m compileall -q --invalidation-mode checked-hash /sandbox

WORKDIR /sandbox

EXPOSE 8060

# No root process at startup or runtime. The fixed entrypoint enables only
# NET_ADMIN, installs and verifies the policy, then drops every capability and
# sets no_new_privs before exec. User namespaces give nsjail its mount isolation;
# their capabilities cannot administer the outer, shared network namespace.
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/executor-init"]
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD ["python", "-I", "-S", "/sandbox/executor_health.py"]
# Run the HTTP API server (init execs its own copy of this command line).
CMD ["gunicorn", "--bind", "0.0.0.0:8060", "--bind", "unix:/tmp/fa-code-executor.sock", "--workers", "4", "--timeout", "60", "--no-control-socket", "server:app"]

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

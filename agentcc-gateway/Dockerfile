# Future AGI agentcc-gateway (futureagi/agentcc-gateway): the LLM gateway, one
# static binary on an empty (scratch) base.
# Conventions shared by every futureagi/* image: TESTING.md › Image conventions.
#
# Every Go stage compiles with one toolchain: GO_IMAGE, pinned by tag and
# digest. Dockerfile.base and fi-collector's two Dockerfiles use the same pin,
# go.mod's `go` line names the same release, and GOTOOLCHAIN=local keeps it,
# so a build never switches to another Go release. To move to a new Go patch
# release, change all of them in one pull request
# (deploy/tests/test_image_standards.py checks that they agree).
# BUILDER_IMAGE may instead name a published agentcc-gateway-base (modules
# already downloaded, see Dockerfile.base) built from this pin; a base with an
# older Go stops at go.mod's `go` line. The runtime is `scratch`, which has no
# tag or digest to pin; its CA bundle comes from GO_IMAGE whatever the builder.
ARG GO_IMAGE=golang:1.26.12-alpine@sha256:d8fb4fff81351d1107e8cf6e1e542e556dcb78bb55e70631c65813e4a4e685dd
ARG BUILDER_IMAGE=${GO_IMAGE}

# Cross-compile on the build host ($BUILDPLATFORM) instead of running the Go
# toolchain under QEMU for linux/arm64: the binary is static, so only CI time
# changes. -trimpath drops host paths from the binary.
FROM --platform=$BUILDPLATFORM ${BUILDER_IMAGE} AS builder
ARG TARGETOS
ARG TARGETARCH
ENV GOTOOLCHAIN=local

WORKDIR /build

# Modules in their own layer, so a source edit reuses it (a no-op on a base
# that has them already).
COPY go.mod go.sum ./
RUN go mod download

COPY . .

# go.mod's toolchain (go1.26.12) compiles the gateway, not the builder image's
# own Go (go1.26.8 in the pinned base, which sets GOTOOLCHAIN=local): the
# release binaries (scripts/release/build-reproducible.sh) and the release's
# tests use go.mod's, so the image ships the toolchain they were tested with.
# The go command downloads it from the module proxy and checks it against
# sum.golang.org, as the release workflow's binaries job does, so this step
# needs both. Move it with go.mod (cmd/agentcc
# TestImageBuildsTheGatewayWithGoModToolchain fails until it matches).
# Both container binaries read the single /app/catalog.json.gz copy in the image
# (-tags external_connector_catalog) instead of embedding duplicate copies of
# dist/catalog.json.gz into each binary.
RUN CGO_ENABLED=0 GOTOOLCHAIN=go1.26.12 GOOS=$TARGETOS GOARCH=$TARGETARCH \
    go build -tags external_connector_catalog -trimpath -ldflags="-s -w" -o agentcc-gateway ./cmd/agentcc/

# The connectors runtime (hosted REST connectors, :8790 inside the cluster) ships in the same image, built by the same
# toolchain; the chart runs it as /app/agentcc-connectors with its own --addr.
RUN CGO_ENABLED=0 GOTOOLCHAIN=go1.26.12 GOOS=$TARGETOS GOARCH=$TARGETARCH \
    go build -tags external_connector_catalog -trimpath -ldflags="-s -w" -o agentcc-connectors ./cmd/agentcc-connectors/

# HEALTHCHECK probe: scratch has no shell, curl or wget. Standard library
# only (~0.8 MB gzip); the same source is in fi-collector/Dockerfile.
FROM --platform=$BUILDPLATFORM ${GO_IMAGE} AS healthcheck
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src/healthcheck
RUN printf '%s\n' \
        '// healthcheck: HEALTHCHECK probe for images with no shell (docs.futureagi.com/docs/self-hosting/images#health-checks).' \
        '// usage: healthcheck [-pid1 NAME] http[s]://HOST:PORT/PATH' \
        '// Exits 0 when the URL answers HTTP 2xx, else 1. HEALTHCHECK_URL replaces' \
        '// the URL. -pid1 NAME: exit 0 without probing unless PID 1 runs NAME, so a' \
        '// container started with another command of the image is not unhealthy.' \
        'package main' \
        '' \
        'import (' \
        '    "bufio"' \
        '    "crypto/tls"' \
        '    "net"' \
        '    "os"' \
        '    "strings"' \
        '    "time"' \
        ')' \
        '' \
        'func main() {' \
        '    args := os.Args[1:]' \
        '    if len(args) >= 2 && args[0] == "-pid1" {' \
        '        cmdline, err := os.ReadFile("/proc/1/cmdline")' \
        '        if err == nil && !runs(string(cmdline), args[1]) {' \
        '            return' \
        '        }' \
        '        args = args[2:]' \
        '    }' \
        '    target := os.Getenv("HEALTHCHECK_URL")' \
        '    if target == "" && len(args) == 1 {' \
        '        target = args[0]' \
        '    }' \
        '    scheme, rest, ok := strings.Cut(target, "://")' \
        '    if !ok || rest == "" || (scheme != "http" && scheme != "https") {' \
        '        fail("usage: healthcheck [-pid1 NAME] http[s]://HOST:PORT/PATH")' \
        '    }' \
        '    host, path, _ := strings.Cut(rest, "/")' \
        '    if _, _, err := net.SplitHostPort(host); err != nil {' \
        '        port := "80"' \
        '        if scheme == "https" {' \
        '            port = "443"' \
        '        }' \
        '        host = net.JoinHostPort(host, port)' \
        '    }' \
        '    conn, err := net.DialTimeout("tcp", host, 3*time.Second)' \
        '    if err != nil {' \
        '        fail(err.Error())' \
        '    }' \
        '    defer conn.Close()' \
        '    _ = conn.SetDeadline(time.Now().Add(5 * time.Second))' \
        '    if scheme == "https" {' \
        '        // A loopback liveness probe of this container, not an identity check:' \
        '        // the certificate names the service, not 127.0.0.1.' \
        '        secure := tls.Client(conn, &tls.Config{InsecureSkipVerify: true})' \
        '        if err := secure.Handshake(); err != nil {' \
        '            fail(err.Error())' \
        '        }' \
        '        conn = secure' \
        '    }' \
        '    request := "GET /" + path + " HTTP/1.0\r\nHost: " + host + "\r\nUser-Agent: healthcheck\r\n\r\n"' \
        '    if _, err := conn.Write([]byte(request)); err != nil {' \
        '        fail(err.Error())' \
        '    }' \
        '    status, err := bufio.NewReader(conn).ReadString(10)' \
        '    if err != nil {' \
        '        fail(err.Error())' \
        '    }' \
        '    if fields := strings.Fields(status); len(fields) < 2 || !strings.HasPrefix(fields[1], "2") {' \
        '        fail(strings.TrimSpace(status))' \
        '    }' \
        '}' \
        '' \
        '// runs: does the NUL-separated command line hold NAME (argv0 or after --)?' \
        'func runs(cmdline, name string) bool {' \
        '    for _, arg := range strings.Split(cmdline, "\x00") {' \
        '        if arg == name || strings.HasSuffix(arg, "/"+name) {' \
        '            return true' \
        '        }' \
        '    }' \
        '    return false' \
        '}' \
        '' \
        'func fail(message string) {' \
        '    os.Stderr.WriteString("healthcheck: " + message + "\n")' \
        '    os.Exit(1)' \
        '}' \
        > main.go \
    && CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH \
        go build -trimpath -ldflags="-s -w" -o /out/healthcheck main.go

FROM scratch

COPY --from=healthcheck /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=builder /build/agentcc-gateway /app/agentcc-gateway
COPY --from=builder /build/agentcc-connectors /app/agentcc-connectors
COPY --from=builder /build/catalog/connectors/dist/catalog.json.gz /app/catalog.json.gz
COPY --from=healthcheck /out/healthcheck /usr/local/bin/healthcheck

EXPOSE 8080
# HTTPS, when server.tls is on (AGENTCC_TLS_ENABLED, AGENTCC_TLS_PORT).
EXPOSE 8443

# Unprivileged, numeric so Kubernetes runAsNonRoot can verify it: the same
# uid as distroless `nonroot` (fi-collector). The gateway only reads its
# config (/app/config.yaml) and credentials: mount them readable by 65532
# (0644, or a Kubernetes Secret's default mode). Writable local state it can
# be configured with (a `disk` cache backend, a file audit log,
# `AGENTCC_STATE_DIR`, or the `AGENTCC_SETTLEMENT_SPOOL_DIR` settlement spool)
# needs a mounted directory that uid 65532:65532 can write (the scratch image
# has no `/tmp`).
USER 65532:65532
STOPSIGNAL SIGTERM
# /healthz on the listener (config.yaml server.port, 8080 by default). Set
# HEALTHCHECK_URL when the gateway listens elsewhere, e.g.
# https://127.0.0.1:8443/healthz with plain HTTP off (AGENTCC_HTTP_ENABLED=false).
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD ["/usr/local/bin/healthcheck", "http://127.0.0.1:8080/healthz"]
ENTRYPOINT ["/app/agentcc-gateway"]
CMD ["--config", "/app/config.yaml"]

# Image metadata (TESTING.md › Image conventions). Declared last: a new version, commit or
# build time changes the image config only, never a cached layer.
ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=""
LABEL org.opencontainers.image.title="Future AGI agentcc-gateway" \
      org.opencontainers.image.description="Future AGI LLM gateway (Agent Command Center): one OpenAI-compatible endpoint in front of every model provider, on :8080." \
      org.opencontainers.image.source="https://github.com/future-agi/future-agi" \
      org.opencontainers.image.url="https://futureagi.com" \
      org.opencontainers.image.documentation="https://docs.futureagi.com/docs/self-hosting/images" \
      org.opencontainers.image.vendor="Future AGI" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

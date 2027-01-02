#!/usr/bin/env bash
# temporalio==1.36.1 currently selects SDK Java 1.40.0, as 1.21.1 did. Pin the
# upstream asset rather than letting each test hit temporal.download's
# rate-limited proxy.
# SHA256 is the release asset digest from temporalio/sdk-java v1.40.0.
set -euo pipefail
mode=${1:?usage: temporal-test-server.sh fetch|fetch-cli|install|install-cli ARCHIVE_DIRECTORY [BIN_DIRECTORY]}
archives=${2:?archive directory required}
name=temporal-test-server_1.40.0_linux_amd64
sha256=524465a96274831e004326f6e2f2a5f3ef9aaed72c2069cf16c1d64b8b1ec3ca
release=temporalio/sdk-java/releases/download/v1.40.0
member=$name/temporal-test-server
binary=temporal-test-server
if [[ $mode == fetch-cli || $mode == install-cli ]]; then
  # https://github.com/temporalio/cli/releases/download/v1.5.1/checksums.txt
  release=temporalio/cli/releases/download/v1.5.1
  name=temporal_cli_1.5.1_linux_amd64
  sha256=ddc95e08b0b076efd4ea9733a3f488eb7d2be875f8834e616cd2a37358b4852d
  member=temporal
  binary=temporal
fi
archive="$archives/$name.tar.gz"
verify() { echo "$sha256  $1" | sha256sum -c -; }
case "$mode" in
  fetch|fetch-cli)
    mkdir -p "$archives"
    if [[ -f "$archive" ]]; then
      echo "Temporal archive cache hit: $name"
    else
      echo "Temporal archive cache miss: fetching $name from upstream GitHub"
      # At most four attempts, exponential backoff (curl default), and a hard
      # wall-clock cap even if Retry-After asks for a longer wait.
      trap 'rm -f "$archive.partial"' EXIT
      timeout 180s curl --fail --location --show-error \
        --connect-timeout 10 --max-time 30 --retry 3 --retry-all-errors \
        --retry-max-time 120 \
        "https://github.com/$release/$name.tar.gz" \
        --output "$archive.partial"
      verify "$archive.partial"
      mv "$archive.partial" "$archive"
    fi
    verify "$archive"
    ;;
  install|install-cli)
    bin=${3:?binary directory required}
    # Also verify artifacts/cache restores on every consumer. Never download
    # here: a missing/corrupt artifact fails setup, not a later workflow test.
    verify "$archive"
    mkdir -p "$bin"
    # Extract only the expected file, without trusting archive paths/modes.
    tar -xOzf "$archive" "$member" > "$bin/$binary"
    chmod 755 "$bin/$binary"
    echo "Temporal $name installed from verified archive; SDK download disabled"
    # The pinned GCE reusable workflow calls this same install entry point.
    # Keep standalone SDK installs independent of the Actions service.
    if [[ $mode == install && -n ${GITHUB_ENV:-} ]]; then
      bash "$0" install-cli "$archives" "$bin"
      python3 -I "$(dirname "$0")/temporal_service.py" start "$bin/temporal"
      # A missing export would silently skip the Schedule integration test.
      grep -Eq '^TEMPORAL_TEST_ADDRESS=127[.]0[.]0[.]1:[0-9]+$' "$GITHUB_ENV" || {
        echo "Temporal setup did not export TEMPORAL_TEST_ADDRESS" >&2
        exit 1
      }
    fi
    ;;
  *) echo "Unknown mode: $mode" >&2; exit 1 ;;
esac

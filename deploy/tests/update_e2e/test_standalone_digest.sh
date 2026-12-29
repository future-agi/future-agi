#!/usr/bin/env bash
# Offline checks for rehearsal manifest digest lookups.
set -euo pipefail

source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/standalone_digest.sh"
RUN_DIR=$(mktemp -d "${TMPDIR:-/tmp}/standalone-digest.XXXXXXXX")
host_path=$PATH
trap 'PATH=$host_path rm -rf -- "$RUN_DIR"' EXIT
mkdir "$RUN_DIR/bin"
PATH=$RUN_DIR/bin  # Only shell stubs are available, regardless of host tools.

TO_VERSION=v1.2.3
COMPONENTS=standalone=example.invalid/image
PROJECT=rehearsal
CRANE_IMAGE=example.invalid/crane
DOCKER_OK=1
args=()
image_ref="example.invalid/image:$TO_VERSION"
chart_ref="ghcr.io/future-agi/charts/futureagi:${TO_VERSION#v}"
valid=$(printf 'sha256:%064d' 0)
marker='Authorization: Bearer example-token https://example.invalid/?key=example-key'
primary_output=$valid
primary_rc=0
failing_ref=''

primary() {
  printf '%s\n' "$1" >>"$RUN_DIR/attempts"
  printf '%s\n' "$primary_output"
  printf 'HTTP Error 503: %s\n' "$marker" >&2
  return "$primary_rc"
}
crane() { primary crane; }
docker() { primary docker; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
die() { printf 'ABORT: %s\n' "$*" >&2; exit 2; }

# Exercise the registry helper with a local transport error and with HTTP
# errors whose URL and headers carry example credentials. The token request
# succeeds and the manifest request raises the selected error.
for lookup_error in URLError 429 401 404; do
  expected=URLError
  [[ $lookup_error == URLError ]] || expected="HTTP $lookup_error"
  (
    unset -f crane
    DOCKER_OK=0
    python3() {
      PATH=$host_path command python3 -I -c '
import io
import json
import sys
from unittest.mock import patch
from urllib.error import HTTPError, URLError

selected_error = sys.argv.pop()
if selected_error == "URLError":
    failure = URLError(PermissionError(13, "Permission denied"))
else:
    failure = HTTPError(
        "https://example.invalid/v2/x/manifests/t?key=example-key",
        int(selected_error),
        "registry response",
        {"Authorization": "Bearer example-token"},
        io.BytesIO(),
    )
token_body = io.BytesIO(json.dumps({"token": "example-token"}).encode())
with patch("urllib.request.urlopen", side_effect=[token_body, failure]):
    exec(sys.stdin.read())
' "$2" "$lookup_error"
    }
    rc=0
    detail=$(registry_digest "$image_ref" 2>&1) || rc=$?
    [[ $rc != 0 && $detail == "$expected" ]] || fail "registry helper: expected $expected"
    rc=0
    (append_manifest_digests) >"$RUN_DIR/out" 2>"$RUN_DIR/err" || rc=$?
    [[ $rc == 2 && ! -s "$RUN_DIR/out" ]] || fail 'expected a registry lookup to abort'
    [[ $(<"$RUN_DIR/err") == "ABORT: cannot resolve the digest of $image_ref: $expected" ]] ||
      fail "registry lookup: expected $expected"
  )
done

test_registry_fallback_pins() (
  local chart_digest
  chart_digest=$(printf 'sha256:%064d' 1)
  primary_output=partial
  python3() {
    PATH=$host_path command python3 -I -c '
import io
import sys
from unittest.mock import patch
from urllib.response import addinfourl


def urlopen(request, timeout):
    if isinstance(request, str):
        return io.BytesIO(b"{\"token\":\"example-token\"}")
    if request.get_method() != "HEAD":
        raise AssertionError("expected a manifest HEAD request")
    digest = {"registry-1.docker.io": sys.argv[2], "ghcr.io": sys.argv[3]}[request.host]
    return addinfourl(io.BytesIO(), {"Docker-Content-Digest": digest}, request.full_url)


with patch("urllib.request.urlopen", urlopen):
    exec(sys.stdin.read())
' "$2" "$valid" "$chart_digest"
  }
  append_manifest_digests
  [[ ${#args[@]} == 4 && ${args[0]} == --component && ${args[1]} == "standalone=docker.io/$image_ref@$valid" &&
     ${args[2]} == --helm-digest && ${args[3]} == "$chart_digest" && $SIGNED_DIGEST == "$valid" ]] || fail 'registry manifest pins'
)
test_registry_fallback_pins

registry_digest() {
  echo registry >>"$RUN_DIR/attempts"
  if [[ $1 == "$failing_ref" ]]; then
    printf '%s\n' "$registry_output"
    printf '%s %s\n' "$registry_detail" "$marker" >&2
    return "$registry_rc"
  fi
  printf '%s\n' "$valid"
  printf '%s\n' "$marker" >&2
}

expect_digest() {
  : >"$RUN_DIR/attempts"
  resolve_digest "$image_ref" >"$RUN_DIR/out" 2>"$RUN_DIR/err" || fail 'expected a digest'
  [[ $(<"$RUN_DIR/out") == "$valid" && ! -s "$RUN_DIR/err" ]] || fail 'digest output'
  [[ $(<"$RUN_DIR/attempts") == "$1" ]] || fail 'digest method selection'
}

expect_abort() {
  local expected prefix rc=0 scan_rc=0
  failing_ref=$1 registry_detail=$2 expected=$3
  registry_rc=${4:-1} registry_output=${5:-$valid}
  if [[ $failing_ref == "$image_ref" ]]; then
    prefix="cannot resolve the digest of $image_ref"
  else
    prefix='cannot resolve the Helm chart digest'
  fi
  (append_manifest_digests) >"$RUN_DIR/out" 2>"$RUN_DIR/err" || rc=$?
  [[ $rc == 2 && ! -s "$RUN_DIR/out" ]] || fail 'expected a manifest lookup to abort'
  [[ $(<"$RUN_DIR/err") == "ABORT: $prefix: $expected" ]] || fail "$prefix: expected $expected"
  [[ $(<"$RUN_DIR/30-digests.txt") != *"$failing_ref"* ]] || fail 'expected only resolved pins'
  PATH=$host_path grep -rFq -e 'example-token' -e 'example-key' -- "$RUN_DIR" || scan_rc=$?
  [[ $scan_rc == 1 ]] || fail 'expected rehearsal artifacts without diagnostic markers'
  failing_ref=''
}

expect_digest crane
primary_rc=1  # Only a successful method may supply the pin, even with valid stdout.
expect_digest $'crane\nregistry'
expect_abort "$image_ref" 'urllib.error.HTTPError: HTTP Error 429: Too Many Requests' 'HTTP 429'
expect_abort "$chart_ref" 'UNAUTHORIZED: authentication required' 'authorization error'

unset -f crane
primary_rc=0
expect_digest docker
primary_output=partial
expect_digest $'docker\nregistry'
primary_rc=1
expect_abort "$image_ref" 'MANIFEST_UNKNOWN: manifest unknown' 'manifest unknown'
expect_abort "$chart_ref" 'urllib.error.URLError: connection unavailable' 'URLError'
expect_abort "$image_ref" 'urllib.error.URLError: <urlopen error [Errno 13] Permission denied>' 'URLError'
expect_abort "$chart_ref" 'request to https://example.invalid/?status=200' 'lookup failed'

DOCKER_OK=0
expect_digest registry
append_manifest_digests
[[ ${#args[@]} == 4 && ${args[0]} == --component && ${args[1]} == "standalone=docker.io/$image_ref@$valid" &&
   ${args[2]} == --helm-digest && ${args[3]} == "$valid" && $SIGNED_DIGEST == "$valid" ]] || fail 'manifest pins'
expect_abort "$chart_ref" 'OtherError: HTTP 999' 'lookup failed'
expect_abort "$image_ref" '' 'lookup failed' 0 'HTTP Error 403: not a digest'

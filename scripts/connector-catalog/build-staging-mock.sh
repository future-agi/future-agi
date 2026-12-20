#!/usr/bin/env bash
# Builds the staging catalog: every real connector app plus two test-only mock
# apps that a person can connect, use, fail and disconnect without reaching a
# real vendor. Run at deploy time; the output is never committed.
#
#   MOCK_BASE_URL=https://<staging-host>/_mock-connectors \
#   OUT_DIR=/path/to/out \
#     scripts/connector-catalog/build-staging-mock.sh
#
# Input:
#   MOCK_BASE_URL  required. The public URL of the staging connector-mock
#                  service: https, a lowercase host with a dot, and a path of
#                  its own, no query. The ingress maps that path (and the two
#                  path-inserted well-known documents at the host root) to the
#                  service. The host is the staging host; no new hostname.
#   OUT_DIR        required, and its parent must exist. Where to write; its
#                  catalog/, django/ and build.log are replaced, only after the
#                  build succeeded. It is refused when it is, holds or sits
#                  inside the repository's catalog or the templates.
#   SOURCE_COMMIT  optional. 40-hex commit the bundle names (default git HEAD).
#   BUILD_DATE     optional. YYYY-MM-DD for the bundle version (default today UTC).
#   AGENTCC_CATALOG_BIN  optional. A built agentcc-catalog (default: go run).
#
# Output (under OUT_DIR):
#   catalog/            a gateway catalog directory (apps/, platforms/ and the
#                       generated dist/): the repository's apps and platforms
#                       plus staging-mock-key ("Mock key app (staging)", API key
#                       sent as the bearer the mock accepts) and
#                       staging-mock-oauth ("Mock sign-in app (staging)", MCP
#                       OAuth). Both have lifecycle status test.
#                       Set connectors.catalog_dir to it.
#   django/catalog.json the matching bundle, byte for byte dist/catalog.json:
#                       mount it at /app/backend/agentcc/connector_catalog/catalog.json
#                       in the Django container (futureagi/agentcc/connector_catalog/
#                       catalog.json in a checkout; the container copies futureagi/
#                       to /app/backend).
#
# The records are the templates under scripts/connector-catalog/staging-mock/,
# with the base URL and its host filled in. The test key is the mock's fixed
# synthetic bearer (mcpmock.StagingKeyToken); any other key is refused 401.
#
# A gateway loads the catalog directory, and Django lists the mock apps, only
# where the operator sets the staging flag (the variable named in
# internal/config/test_connectors.go, value 1). Without it the gateway refuses
# the directory at start-up and Django hides the apps. No deploy file in the
# repository sets that flag: set it on the staging gateway and Django only,
# from the staging operator's own configuration. Notes:
# agentcc-gateway/docs/staging-mock-connectors.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
TEMPLATES="$ROOT/scripts/connector-catalog/staging-mock"
REAL="$ROOT/agentcc-gateway/catalog/connectors"

fail() { echo "build-staging-mock: $*" >&2; exit 1; }

base="${MOCK_BASE_URL:-}"
[ -n "$base" ] || fail "MOCK_BASE_URL is required, e.g. https://staging.example.com/_mock-connectors"
base="${base%/}"
host_re='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+'
if ! [[ "$base" =~ ^https://($host_re)(:[0-9]{1,5})?(/[A-Za-z0-9._~-]+)+$ ]]; then
  fail "MOCK_BASE_URL '$base' must be https://<lowercase host with a dot>[:port]/<path>, with a path of its own, no query"
fi
host="${BASH_REMATCH[1]}"
path="/${base#https://*/}"
case "/$path/" in */./*|*/../*) fail "MOCK_BASE_URL '$base': the path must not hold . or .. segments" ;; esac
case "$path" in /__*) fail "MOCK_BASE_URL '$base': the path must not start with __" ;; esac

out="${OUT_DIR:-}"
[ -n "$out" ] || fail "OUT_DIR is required"
parent="$(dirname "$out")"
[ -d "$parent" ] || fail "the parent of OUT_DIR ($parent) must exist"
out="$(cd "$parent" && pwd -P)/$(basename "$out")"
for guarded in "$REAL" "$TEMPLATES" "$ROOT/agentcc-gateway" "$ROOT"; do
  case "$out/" in "$guarded"/*) [ "$guarded" = "$ROOT" ] || fail "OUT_DIR $out is inside $guarded" ;; esac
  case "$guarded/" in "$out"/*) fail "OUT_DIR $out holds $guarded" ;; esac
done
commit="${SOURCE_COMMIT:-$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || true)}"
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "SOURCE_COMMIT must be a 40-character git commit (git HEAD is not available)"
for app in staging-mock-key staging-mock-oauth; do
  [ -f "$TEMPLATES/apps/$app/app.yaml" ] || fail "the template for $app is missing under $TEMPLATES"
  [ ! -e "$REAL/apps/$app" ] || fail "the repository's catalog already has an app $app"
done

# Build in a fresh directory beside the output and publish only a finished build.
mkdir -p "$out"
work="$(mktemp -d "$out/.build.XXXXXX")"
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/catalog" "$work/django"
cp -R "$REAL/apps" "$REAL/platforms" "$work/catalog/"
for app in staging-mock-key staging-mock-oauth; do
  files="$(find "$TEMPLATES/apps/$app" -type f)" || fail "cannot read the template for $app"
  while IFS= read -r file; do
    rel="${file#"$TEMPLATES"/}"
    mkdir -p "$work/catalog/$(dirname "$rel")"
    sed -e "s|@MOCK_BASE_URL@|$base|g" -e "s|@MOCK_HOST@|$host|g" "$file" > "$work/catalog/$rel"
  done <<<"$files"
  [ -f "$work/catalog/apps/$app/app.yaml" ] || fail "the app $app was not rendered"
done

args=(build --catalog "$work/catalog" --django-copy "$work/django/catalog.json" --allow-test-apps --source-commit "$commit")
[ -z "${BUILD_DATE:-}" ] || args+=(--date "$BUILD_DATE")
if [ -n "${AGENTCC_CATALOG_BIN:-}" ]; then
  "$AGENTCC_CATALOG_BIN" "${args[@]}" > "$work/build.log" || { cat "$work/build.log" >&2; fail "agentcc-catalog build failed"; }
else
  (cd "$ROOT/agentcc-gateway" && go run ./cmd/agentcc-catalog "${args[@]}") > "$work/build.log" || { cat "$work/build.log" >&2; fail "agentcc-catalog build failed"; }
fi
cmp -s "$work/catalog/dist/catalog.json" "$work/django/catalog.json" || fail "the Django bundle differs from the gateway bundle"
for app in staging-mock-key staging-mock-oauth; do
  grep -q "\"id\": \"$app\"" "$work/django/catalog.json" || fail "the bundle does not hold $app"
done

rm -rf "$out/catalog" "$out/django" "$out/build.log"
mv "$work/catalog" "$work/django" "$work/build.log" "$out/"

echo "staging catalog for $base"
echo "  gateway catalog directory (connectors.catalog_dir): $out/catalog"
echo "  Django bundle (mount at /app/backend/agentcc/connector_catalog/catalog.json): $out/django/catalog.json"

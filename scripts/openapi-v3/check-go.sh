#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
go version
go tool oapi-codegen -version
# Formatting failures can otherwise dump the entire generated client into CI.
if ! go tool oapi-codegen -config config.yaml -o "$tmp/client.go" \
  ../../api_contracts/openapi/openapi.json 2>"$tmp/codegen.log"; then
  echo "OpenAPI client generation failed" >&2
  tail -n 12 "$tmp/codegen.log" >&2
  exit 1
fi
echo "Generated $(wc -l < "$tmp/client.go") lines of Go client code"
go build -mod=readonly "$tmp/client.go"
echo "Go client compiled successfully"

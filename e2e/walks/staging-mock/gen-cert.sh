#!/usr/bin/env bash
# Throwaway TLS material for the walk's proxy, outside the repository:
#   e2e/walks/staging-mock/gen-cert.sh [DIR]   (default ~/.cache/staging-mock-walk/tls)
# Writes DIR/cert.pem and DIR/key.pem (self-signed, host mcp.e2e-public.test, 7 days)
# and copies the public certificate to e2e/.mcp/ca.pem, which the app container
# and the browser trust (the key never leaves DIR). Prints DIR.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
DIR="${1:-$HOME/.cache/staging-mock-walk/tls}"
mkdir -p "$DIR" "$ROOT/e2e/.mcp"
openssl req -x509 -newkey rsa:2048 -nodes -days 7 -keyout "$DIR/key.pem" -out "$DIR/cert.pem" \
  -subj "/CN=mcp.e2e-public.test" -addext "subjectAltName=DNS:mcp.e2e-public.test" \
  -addext "basicConstraints=critical,CA:TRUE" 2>/dev/null
chmod 0644 "$DIR/cert.pem" "$DIR/key.pem"
cp "$DIR/cert.pem" "$ROOT/e2e/.mcp/ca.pem"
echo "$DIR"

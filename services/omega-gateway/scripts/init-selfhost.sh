#!/usr/bin/env bash
# Generate a shared omega-host-events-secrets/v1 JSON file (mode 0600) for a
# self-hosted Omega Gateway + Omega EE deployment. Preserves any existing file
# untouched and never prints secret material.
#
# Usage: ./services/omega-gateway/scripts/init-selfhost.sh [output-path] [key-id]
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
GATEWAY_DIR="$(cd -- "${SCRIPT_DIR}/.." &>/dev/null && pwd)"
OUT_FILE="${1:-${HOME}/omega-host-events-secrets.json}"
KEY_ID="${2:-selfhost-1}"
POLICY_FILE="${GATEWAY_DIR}/config/selfhost-route-policy.json"

case "$OUT_FILE" in
  /*) ;;
  *) OUT_FILE="$(pwd)/${OUT_FILE}" ;;
esac

if [[ ! "$KEY_ID" =~ ^[A-Za-z0-9._-]{1,64}$ ]]; then
  printf 'Error: key-id must match [A-Za-z0-9._-]{1,64}\n' >&2
  exit 2
fi

if [[ -e "$OUT_FILE" ]]; then
  chmod 600 "$OUT_FILE" 2>/dev/null || true
  printf 'Preserved existing host-events secrets file: %s\n' "$OUT_FILE"
else
  mkdir -p "$(dirname "$OUT_FILE")"
  SECRET="$(openssl rand -hex 32)"
  umask 077
  set -o noclobber
  cat > "$OUT_FILE" <<EOF
{
  "schemaVersion": "omega-host-events-secrets/v1",
  "keys": [
    {
      "keyId": "${KEY_ID}",
      "secret": "${SECRET}"
    }
  ]
}
EOF
  set +o noclobber
  chmod 600 "$OUT_FILE"
  unset SECRET
  printf 'Generated host-events secrets file (mode 0600): %s\n' "$OUT_FILE"
fi

cat <<EOF

Share this file (mode 0600, read-only) with both Omega Gateway and Omega EE:
  OMEGA_HOST_EVENTS_SECRETS_FILE=${OUT_FILE}
  OMEGA_GATEWAY_HOST_EVENTS_KEY_ID=${KEY_ID}
  OMEGA_GATEWAY_ROUTE_POLICY_FILE=${POLICY_FILE}
  # When running behind local Caddy or nginx on loopback (so real client IPs
  # are extracted from X-Forwarded-For instead of sharing one proxy bucket):
  OMEGA_GATEWAY_TRUSTED_PROXIES=127.0.0.1/32,::1/128
EOF

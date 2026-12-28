#!/usr/bin/env bash
# Create the key files a self-hosted Omega needs, in one private folder:
#
#   host-events-secrets.json   shared by Future AGI, the Omega gateway and Omega EE
#   issuer.pem                 the private key Future AGI signs people's sessions with
#   issuer.jwks.json           its public half, which the gateway and Omega EE check
#
# Keeps every file that is already there, prints the .env lines that name them,
# and never prints a secret. The Compose overlays copy each file only into the
# containers that need it (deploy/README.md, "Omega gateway").
#
# Usage: ./services/omega-gateway/scripts/init-keys.sh [folder] [key-id]
#   folder  default: .futureagi-omega in this checkout (ignored by git and by image builds)
#   key-id  default: selfhost-1, the name the overlays look for; two more lines set another.
#           Keys that are already there keep their name, and the lines give that one
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
REPO_DIR="$(cd -- "${SCRIPT_DIR}/../../.." &>/dev/null && pwd)"
KEYS_DIR="${1:-${REPO_DIR}/.futureagi-omega}"
KEY_ID="${2:-selfhost-1}"

fail() { printf 'Error: %s\n' "$1" >&2; exit "${2:-1}"; }

case "$KEYS_DIR" in
  /*) ;;
  *) KEYS_DIR="$(pwd)/${KEYS_DIR}" ;;
esac
[[ "$KEY_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || fail 'key-id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}' 2
command -v openssl >/dev/null 2>&1 || fail 'openssl is required to make the keys'

umask 077
mkdir -p "$KEYS_DIR"
chmod 700 "$KEYS_DIR"

# One run at a time: two at once could leave a private key and public keys that
# do not belong together. Bash itself makes the lock file, because not every
# machine has `flock`, and `mkdir` lets two win at once on Ubuntu 26.04.
LOCK="${KEYS_DIR}/.lock"
# Whether the run that made the lock was killed: it wrote its process number and
# this machine's name into it. Only a process of the same user can be asked for.
is_left_behind() {
  local pid host
  { read -r pid host < "$LOCK"; } 2>/dev/null || return 1
  [[ "$pid" =~ ^[0-9]+$ && "$host" == "${HOSTNAME:-}" && ( -O "$LOCK" || "$EUID" == 0 ) ]] || return 1
  ! kill -0 "$pid" 2>/dev/null
}
waited=0
until (set -C; printf '%s %s\n' "$$" "${HOSTNAME:-}" > "$LOCK") 2>/dev/null; do
  # One at a time here too: the second would take away the lock of the first.
  if is_left_behind && (set -C; : > "${LOCK}.old") 2>/dev/null; then
    if is_left_behind; then rm -f "$LOCK"; fi
    rm -f "${LOCK}.old"
    continue
  fi
  (( waited < 60 )) || fail "another run has been making keys in ${KEYS_DIR} for a minute. If none is running, remove ${LOCK} and try again"
  waited=$((waited + 1))
  sleep 1
done
NEW=""
trap 'rm -f "$LOCK" ${NEW:+"$NEW"}' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

HOST_EVENTS="${KEYS_DIR}/host-events-secrets.json"
ISSUER_KEY="${KEYS_DIR}/issuer.pem"
ISSUER_JWKS="${KEYS_DIR}/issuer.jwks.json"

# An interrupted run can leave this file empty; nothing can use it.
if [[ -f "$HOST_EVENTS" && ! -s "$HOST_EVENTS" ]]; then rm -f "$HOST_EVENTS"; fi
"${SCRIPT_DIR}/init-selfhost.sh" "$HOST_EVENTS" "$KEY_ID" >/dev/null

# Puts the file this run wrote in place, unless another run did so first. Each
# run writes under a name of its own: of one whose shell alone was killed,
# openssl may still be writing, and a half key never gets the final name.
put_in_place() { # file
  if [[ -e "$1" && ! -s "$1" ]]; then rm -f "$1"; fi
  # A folder on a system without hard links gets the file itself.
  ln "$NEW" "$1" 2>/dev/null || [[ -s "$1" ]] || mv -f "$NEW" "$1"
  rm -f "$NEW"
  NEW=""
}
if [[ ! -s "$ISSUER_KEY" ]]; then
  [[ ! -s "$ISSUER_JWKS" ]] || fail "${ISSUER_JWKS} exists without ${ISSUER_KEY}: put the private key back, or remove the JWKS file to make a new pair"
  NEW="$(mktemp "${ISSUER_KEY}.new.XXXXXX")"
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$NEW" 2>/dev/null \
    || fail 'openssl could not make an RSA key'
  put_in_place "$ISSUER_KEY"
fi

# Made from the private key that is in place, whichever run made it.
if [[ ! -s "$ISSUER_JWKS" ]]; then
  NEW="$(mktemp "${ISSUER_JWKS}.new.XXXXXX")"
  modulus="$(openssl rsa -in "$ISSUER_KEY" -noout -modulus 2>/dev/null)" || fail "${ISSUER_KEY} is not an RSA private key"
  modulus="${modulus#Modulus=}"
  [[ "$modulus" =~ ^([0-9A-Fa-f]{2})+$ ]] || fail "could not read the public half of ${ISSUER_KEY}"
  # The modulus as base64url: hex to bytes, then base64 with the URL alphabet.
  # shellcheck disable=SC2059
  n="$(printf "$(printf '%s' "$modulus" | sed 's/../\\x&/g')" | openssl base64 -A | tr '+/' '-_' | tr -d '=')"
  printf '{"keys":[{"kty":"RSA","kid":"%s","alg":"RS256","use":"sig","e":"AQAB","n":"%s"}]}\n' "$KEY_ID" "$n" > "$NEW"
  put_in_place "$ISSUER_JWKS"
fi
# What a killed run left: a private key that nobody uses.
rm -f "$ISSUER_KEY".new* "$ISSUER_JWKS".new*

# The name of the key in a file: the one asked for when it is there, else the first. Shows names
# only: a file somebody edited can hold the name and the secret in each other's place.
name_in() { # file, field, [the length from which it may be no name]
  local LC_ALL=C key name="" secret="" part
  local field="\"$2\" *: *\"([^\"]*)\"" value='"secret" *: *"(([^"\]|\\.)*)"'
  local uuid='^[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$'
  while IFS= read -r key; do
    if [[ ! "$key" =~ $field ]]; then continue; fi
    part="${BASH_REMATCH[1]}"
    if [[ -n "$name" && "$part" != "$KEY_ID" ]]; then continue; fi
    name="$part" secret=""
    if [[ "$key" =~ $value ]]; then secret="${BASH_REMATCH[1]:-none}"; fi
  done <<<"$(tr '\n\r\t}' '   \n' < "$1")"
  [[ -n "$name" ]] || fail "$1 has no \"$2\""
  [[ "$name" =~ ^[A-Za-z0-9._-]{1,64}$ ]] || fail "the \"$2\" in $1 is not a name of 1 to 64 letters, digits, dots, underscores or dashes"
  # A shared secret has 32 characters or more.
  if [[ -n "$secret" ]] && (( ${#secret} < 32 )); then
    fail "the \"secret\" in $1 has fewer than 32 characters. If it is the name of the key, it and the \"$2\" are in each other's place"
  fi
  # A long name is one when its key has a secret, unless that one looks like the name.
  if (( ${#name} >= ${3:-65} )) && [[ "$name" != "$KEY_ID" ]] \
     && [[ -z "$secret" || "$secret" == "$name" || ( "$secret" =~ $uuid && ! "$name" =~ $uuid ) ]]; then
    fail "the \"$2\" in $1 is as long as a secret, so it is not shown. If it is a name, run this script again with it as the key-id, and put the lines it prints in .env"
  fi
  printf '%s' "$name"
}
EVENTS_KEY="$(name_in "$HOST_EVENTS" keyId 32)"
# This file is public, and other tools give a key there a long name.
SIGNING_KEY="$(name_in "$ISSUER_JWKS" kid)"
if [[ -n "${2:-}" && ( "$EVENTS_KEY" != "$2" || "$SIGNING_KEY" != "$2" ) ]]; then
  printf 'Note: there were keys in %s already. They keep their name, not the one you gave.\n' "$KEYS_DIR" >&2
fi

cat <<LINES
OMEGA_HOST_EVENTS_SECRETS_FILE=${HOST_EVENTS}
OMEGA_ASSERTION_JWKS_FILE=${ISSUER_JWKS}
OMEGA_ISSUER_PRIVATE_KEY_PATH=${ISSUER_KEY}
OMEGA_GATEWAY_ROUTE_POLICY_FILE=${REPO_DIR}/services/omega-gateway/config/selfhost-route-policy.json
LINES
# The overlays look for keys named selfhost-1 unless .env names another.
if [[ "$EVENTS_KEY" != selfhost-1 ]]; then printf 'OMEGA_GATEWAY_HOST_EVENTS_KEY_ID=%s\n' "$EVENTS_KEY"; fi
if [[ "$SIGNING_KEY" != selfhost-1 ]]; then printf 'OMEGA_SQUAD_DELEGATION_KEY_ID=%s\n' "$SIGNING_KEY"; fi

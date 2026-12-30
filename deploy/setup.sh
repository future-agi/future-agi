#!/usr/bin/env bash
# Interactive production setup for self-hosted Future AGI.
# Preserves existing configuration; adds only the keys a newer release needs.
# Boot checks previously initialized schemas; it never initializes them.
#
# Usage: ./deploy/setup.sh [--skip-up] [--non-interactive] [--confirm-initialized]
# Optional status: --host-status-help or --prepare-host-status (alone; never boots).

set -euo pipefail
unset CDPATH

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." &>/dev/null && pwd)"
# Deliberately separate from production setup/initialization and before all
# configuration writes or Docker calls. Existing installs remain untouched.
if [[ "${1:-}" == --host-status-help || "${1:-}" == --prepare-host-status ]]; then
  exec bash "${REPO_ROOT}/bin/install" "$@"
fi
ENV_FILE="${SCRIPT_DIR}/.env.production"
INITIAL_SECRET_NAMES=(SECRET_KEY FI_API_SECRET_PEPPER AGENTCC_INTERNAL_API_KEY AGENTCC_ADMIN_TOKEN
  AGENTCC_WEBHOOK_SECRET PG_PASSWORD REDIS_PASSWORD MINIO_ROOT_PASSWORD
  TRAJECTDB_API_KEY TRAJECTDB_OIDC_HS256_SECRET TRAJECTDB_ADMIN_API_KEY
  TRAJECTDB_READER_API_KEY TRAJECTDB_TLS_DIR
  OPENAI_API_KEY ANTHROPIC_API_KEY GOOGLE_API_KEY
  INTEGRATION_ENCRYPTION_KEY GATEWAY_POOL_MASTER_KEY EE_LICENSE_KEY RECAPTCHA_SECRET_KEY MAILGUN_API_KEY
  AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY FUTURE_AGI_CLOUD_API_KEY
  GOOGLE_APPLICATION_CREDENTIALS CODE_EXECUTOR_API_TOKEN FI_COLLECTOR_ADMIN_TOKEN)

SKIP_UP=0
NON_INTERACTIVE=0
CONFIRM_INITIALIZED=0
for arg in "$@"; do
  case "$arg" in
    --skip-up) SKIP_UP=1 ;;
    --non-interactive) NON_INTERACTIVE=1 ;;
    --confirm-initialized) CONFIRM_INITIALIZED=1 ;;
    -h|--help)
      sed -n '2,7p' "$0" | sed 's/^# \?//'
      exit 0
      ;;
    *) echo "unknown flag: $arg" >&2; exit 2 ;;
  esac
done

BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GREEN=$'\033[32m'
YELLOW=$'\033[33m'; RESET=$'\033[0m'
say()  { printf '%s\n' "$*"; }
ok()   { printf '%s✓%s %s\n' "$GREEN" "$RESET" "$*"; }
warn() { printf '%s⚠%s %s\n' "$YELLOW" "$RESET" "$*"; }
err()  { printf '%s✗%s %s\n' "$RED" "$RESET" "$*" >&2; }

require() {
  command -v "$1" >/dev/null 2>&1 || { err "missing dependency: $1"; exit 1; }
}

require docker
require openssl
require python3
docker compose version >/dev/null 2>&1 || { err "docker compose v2 required"; exit 1; }

prompt() {
  # prompt "Question" "default" → echoes user input or default.
  local question="$1" default="${2:-}" secret="${3:-0}" answer terminal_state
  if (( NON_INTERACTIVE )); then
    printf '%s\n' "$default"
    return
  fi
  if (( secret )); then
    # Disable echo BEFORE publishing the prompt (read -s -p has a prompt race).
    # Callers capture this function in a subshell; restore on success/EOF/signal.
    if [[ -t 0 ]]; then
      terminal_state=$(stty -g) || return 1
      # Capture stty's encoded state now; function locals expire before EXIT.
      trap "stty '$terminal_state' 2>/dev/null || true" EXIT
      stty -echo || return 1
    fi
    read -r -s -p "${question}: " answer || return 1
    if [[ -n "${terminal_state:-}" ]]; then
      stty "$terminal_state" || return 1
      trap - EXIT
    fi
    printf '\n' >&2
  elif [[ -n "$default" ]]; then
    read -r -p "${BOLD}${question}${RESET} ${DIM}[${default}]${RESET}: " answer || return 1
  else
    read -r -p "${BOLD}${question}${RESET}: " answer || return 1
  fi
  printf '%s\n' "${answer:-$default}"
}

prompt_required() {
  local name="$1" question="$2" secret="${3:-0}" answer
  answer="${!name:-}"
  if [[ -z "$answer" ]] && (( ! NON_INTERACTIVE )); then
    if (( secret )); then
      answer=$(prompt "$question" "" 1) || { err "$name is required (input closed)"; return 1; }
    else
      answer=$(prompt "$question" "") || { err "$name is required (input closed)"; return 1; }
    fi
  fi
  if [[ -z "$answer" || "$answer" == *$'\n'* || "$answer" == *$'\r'* ]]; then
    err "$name requires an explicit single-line value; set it or edit deploy/.env.production"
    return 1
  fi
  printf '%s\n' "$answer"
}

# Double-quoted dotenv values escape backslashes/quotes and disable interpolation.
# Single quoting alone is ambiguous for trailing backslashes and \\' sequences.
dotenv_literal() {
  printf '"'
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\$/$$/g'
  printf '"'
}

# Raw value text of the last NAME=... line in ENV_FILE (empty if absent).
setting_text() { # NAME
  local name="$1" line raw=""
  local pattern="^[[:space:]]*(export[[:space:]]+)?${name}[[:space:]]*=[[:space:]]*(.*)$"
  while IFS= read -r line || [[ -n "$line" ]]; do
    line=${line%$'\r'}
    if [[ "$line" =~ $pattern ]]; then
      raw=${BASH_REMATCH[2]}
    fi
  done < "$ENV_FILE"
  printf '%s' "$raw"
}

setting_missing() { # NAME
  local raw
  raw=$(setting_text "$1")
  [[ -z "$raw" || "$raw" == '""' || "$raw" == "''" ]]
}

# Whether ENV_FILE has a NAME=... line at all, even an empty one.
setting_assigned() { # NAME
  local line pattern="^[[:space:]]*(export[[:space:]]+)?${1}[[:space:]]*="
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" =~ $pattern ]]; then return 0; fi
  done < "$ENV_FILE"
  return 1
}

setting_literal() { # NAME
  local raw value
  local single="^'([^'\\\\]*)'[[:space:]]*(#.*)?$" double='^"([^"\\$]*)"[[:space:]]*(#.*)?$'
  raw=$(setting_text "$1")
  if [[ "$raw" =~ $single || "$raw" =~ $double ]]; then
    value=${BASH_REMATCH[1]}
  elif [[ "$raw" != [\"\']* && "$raw" != *'$'* ]]; then
    value=${raw%%[[:space:]]#*}
    value="${value%"${value##*[![:space:]]}"}"
  else
    return 1
  fi
  printf '%s' "$value"
}

PUBLISHED_PEPPER=local-dev-only-api-secret-pepper-replace-me

pepper_replaced() { # VALUE
  [[ -z "$1" || "$1" == "$PUBLISHED_PEPPER" || "$1" == CHANGEME-* ]]
}

retired_with() { # RETIRED VALUE
  local part list=""
  local -a entries=()
  IFS=, read -r -a entries <<< "$1,$2"
  for part in "${entries[@]}"; do
    part="${part#"${part%%[![:space:]]*}"}"
    part="${part%"${part##*[![:space:]]}"}"
    [[ -n "$part" && ",$list," != *,"$part",* ]] || continue
    if [[ "$part" == *\'* || "$part" == *\\\\* || "$part" == *\\ ]]; then return 1; fi
    list+="${list:+,}$part"
  done
  printf '%s' "$list"
}

# 32 random bytes, URL-safe base64, as bin/install makes it (bin/lib/secrets.sh, gen_fernet_key).
new_pool_key() { python3 -I -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'; }

# The bundled TrajectDB serves TLS in production, for the name `trajectdb` on the
# Compose network. Makes a CA and a server certificate in DIR, valid ten years;
# the CA's key is not kept. A directory that has the three files is left alone.
# tls.key is readable by every user, which the server needs (uid 10001 in its
# container), but DIR is closed to all but its owner; Compose mounts the files one
# by one. DIR ignores itself in git.
TRAJECTDB_TLS_DEFAULT_DIR="${SCRIPT_DIR}/trajectdb-tls"
make_trajectdb_tls() { # DIR
  local dir="$1" work name present=0
  for name in ca.crt tls.crt tls.key; do
    if [[ -s "$dir/$name" ]]; then present=$((present + 1)); fi
  done
  if (( present == 3 )); then return 0; fi
  if (( present > 0 )); then
    err "$dir has some but not all of ca.crt, tls.crt and tls.key; add the missing ones, or move the directory away and run setup again."
    return 1
  fi
  # Joined with &&: `set -e` has no effect on the left of the || below.
  (
    umask 077 &&
    mkdir -p "$dir" &&
    chmod 700 "$dir" &&
    printf '*\n' > "$dir/.gitignore" &&
    work=$(mktemp -d "$dir/.new.XXXXXX") &&
    trap 'rm -rf "$work"' EXIT &&
    printf '%s\n' '[req]' 'distinguished_name = dn' '[dn]' '[ca]' \
      'basicConstraints = critical,CA:TRUE' 'keyUsage = critical,keyCertSign,cRLSign' \
      'subjectKeyIdentifier = hash' '[server]' 'basicConstraints = critical,CA:FALSE' \
      'keyUsage = critical,digitalSignature,keyEncipherment' 'extendedKeyUsage = serverAuth' \
      'subjectKeyIdentifier = hash' 'authorityKeyIdentifier = keyid' \
      'subjectAltName = DNS:trajectdb,DNS:localhost,IP:127.0.0.1' > "$work/openssl.cnf" &&
    openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 3650 -config "$work/openssl.cnf" \
      -extensions ca -subj "/CN=Future AGI TrajectDB CA" -keyout "$work/ca.key" -out "$work/ca.crt" 2>/dev/null &&
    openssl req -new -newkey rsa:3072 -nodes -sha256 -config "$work/openssl.cnf" \
      -subj "/CN=trajectdb" -keyout "$work/tls.key" -out "$work/tls.csr" 2>/dev/null &&
    openssl x509 -req -sha256 -days 3650 -in "$work/tls.csr" -CA "$work/ca.crt" -CAkey "$work/ca.key" \
      -set_serial 1 -extfile "$work/openssl.cnf" -extensions server -out "$work/tls.crt" 2>/dev/null &&
    chmod 644 "$work/ca.crt" "$work/tls.crt" "$work/tls.key" &&
    mv "$work/ca.crt" "$work/tls.crt" "$work/tls.key" "$dir/"
  ) || { err "Could not make the TrajectDB certificate in $dir (see: openssl version)."; return 1; }
}

append_setting() { # NAME VALUE
  if [[ -s "$ENV_FILE" && -n "$(tail -c 1 "$ENV_FILE")" ]]; then printf '\n' >> "$ENV_FILE"; fi
  { printf '%s=' "$1"; dotenv_literal "$2"; printf '\n'; } >> "$ENV_FILE"
}

if [[ -f "$ENV_FILE" ]]; then
  # The file holds the installation's credentials: only its owner may open it.
  # Exit 0 when its group or other users have any access.
  if python3 -I -c 'import os, sys; sys.exit(not os.stat(sys.argv[1]).st_mode & 0o077)' "$ENV_FILE"; then
    err "$ENV_FILE is open to other users and holds the installation's credentials: run chmod 600 $ENV_FILE"
    exit 1
  fi
  added=0
  if pepper=$(setting_literal FI_API_SECRET_PEPPER) && pepper_replaced "$pepper"; then
    if ! retired=$(setting_literal FI_API_SECRET_PEPPERS_RETIRED) \
      || ! retired=$(retired_with "$retired" "${pepper:-$PUBLISHED_PEPPER}"); then
      err "Cannot safely read FI_API_SECRET_PEPPERS_RETIRED in $ENV_FILE to add the previous FI_API_SECRET_PEPPER to it: write it as one literal value (entries without \$, quotes or escapes), then run setup again. Nothing was changed."
      exit 1
    fi
    new_pepper=""
    if [[ -z "$pepper" ]] && ! pepper_replaced "${FI_API_SECRET_PEPPER:-}" && (( ${#FI_API_SECRET_PEPPER} >= 32 )); then
      new_pepper=$FI_API_SECRET_PEPPER
    fi
    new_pepper=${new_pepper:-$(openssl rand -hex 32)}
    append_setting FI_API_SECRET_PEPPERS_RETIRED "$retired"
    append_setting FI_API_SECRET_PEPPER "$new_pepper"
    ok "Set a new FI_API_SECRET_PEPPER in $ENV_FILE and kept the previous value in FI_API_SECRET_PEPPERS_RETIRED; every other setting is unchanged."
    added=1
  fi
  if setting_missing CODE_EXECUTOR_API_TOKEN; then
    CODE_EXECUTOR_API_TOKEN=${CODE_EXECUTOR_API_TOKEN:-$(openssl rand -hex 32)}
    append_setting CODE_EXECUTOR_API_TOKEN "$CODE_EXECUTOR_API_TOKEN"
    ok "Added the missing CODE_EXECUTOR_API_TOKEN to $ENV_FILE; every other setting is unchanged."
    added=1
  fi
  if setting_missing GATEWAY_POOL_MASTER_KEY; then
    append_setting GATEWAY_POOL_MASTER_KEY "${GATEWAY_POOL_MASTER_KEY:-$(new_pool_key)}"
    ok "Added the missing GATEWAY_POOL_MASTER_KEY to $ENV_FILE, so accounts connected in the LLM gateway can be read after a restart; every other setting is unchanged."
    added=1
  fi
  # Files from releases before TrajectDB have none of these. Nothing is stored
  # under them, so new values are safe on any install.
  if setting_missing TRAJECTDB_API_KEY; then
    TRAJECTDB_API_KEY=${TRAJECTDB_API_KEY:-$(openssl rand -hex 32)}
    append_setting TRAJECTDB_API_KEY "$TRAJECTDB_API_KEY"
    ok "Added the missing TRAJECTDB_API_KEY to $ENV_FILE; every other setting is unchanged."
    added=1
  fi
  if setting_missing TRAJECTDB_OIDC_HS256_SECRET; then
    TRAJECTDB_OIDC_HS256_SECRET=${TRAJECTDB_OIDC_HS256_SECRET:-$(openssl rand -hex 32)}
    append_setting TRAJECTDB_OIDC_HS256_SECRET "$TRAJECTDB_OIDC_HS256_SECRET"
    ok "Added the missing TRAJECTDB_OIDC_HS256_SECRET to $ENV_FILE; every other setting is unchanged."
    added=1
  fi
  if setting_missing TRAJECTDB_TLS_DIR; then
    TRAJECTDB_TLS_DIR=${TRAJECTDB_TLS_DIR:-$TRAJECTDB_TLS_DEFAULT_DIR}
    make_trajectdb_tls "$TRAJECTDB_TLS_DIR" || exit 1
    append_setting TRAJECTDB_TLS_DIR "$TRAJECTDB_TLS_DIR"
    ok "Added the missing TRAJECTDB_TLS_DIR to $ENV_FILE, with a certificate for the bundled TrajectDB; every other setting is unchanged."
    added=1
  fi
  if (( ! added )); then
    say "Keeping existing $ENV_FILE unchanged; reuse its installed credentials."
  fi
  say "Other missing settings must be added explicitly; apart from a published API secret pepper, setup never rotates retained credentials."
  # Releases up to v1.68.0 published the UI and gateway on every interface; the
  # compose files now default both binds to 127.0.0.1. Say so; never write them.
  # That default is for an unset bind only: set to empty, in the file or the
  # shell, it is every interface.
  unset_binds="" unset_ports=""
  for name in FI_UI_BIND FI_GATEWAY_BIND; do
    if ! setting_assigned "$name" && [[ -z "${!name+x}" ]]; then
      unset_binds+="${unset_binds:+ and }$name"
      if [[ "$name" == FI_UI_BIND ]]; then port="the UI (3000)"; else port="the LLM gateway (8090)"; fi
      unset_ports+="${unset_ports:+ and }$port"
    fi
  done
  if [[ -n "$unset_binds" ]]; then
    warn "$ENV_FILE does not set $unset_binds, so this release publishes $unset_ports on 127.0.0.1 only; releases up to v1.68.0 used every interface. If a proxy, load balancer or client on another machine reaches it, set ${unset_binds// and /=0.0.0.0 and }=0.0.0.0 in $ENV_FILE, firewall the port to it, and run setup again. A proxy on this host forwarding to 127.0.0.1 needs nothing. See deploy/README.md, Upgrading a production install."
  fi
else
  warn "New configuration only: for retained data, restore the original environment file instead."
  say ""
  say "${BOLD}== Public URLs ==${RESET}"
  FRONTEND_URL=$(prompt_required FRONTEND_URL "Frontend URL (e.g. https://app.example.com)")
  BASE_URL=$(prompt_required BASE_URL "Public HTTPS address of the API (e.g. https://api.example.com)")
  VITE_HOST_API=$(prompt_required VITE_HOST_API "API address used by the browser (e.g. https://api.example.com or /api)")

  say ""
  say "${BOLD}== Release pins (one per image) ==${RESET}"
  FUTURE_AGI_VERSION=$(prompt_required FUTURE_AGI_VERSION "Backend release (futureagi/future-agi)")
  FRONTEND_VERSION=$(prompt_required FRONTEND_VERSION "Frontend release (futureagi/frontend)")
  FI_COLLECTOR_VERSION=$(prompt_required FI_COLLECTOR_VERSION "Reviewed collector release (futureagi/fi-collector; no local/latest)")
  case "$FI_COLLECTOR_VERSION" in
    local|latest|local@*|latest@*) err "FI_COLLECTOR_VERSION must select a reviewed release, not local/latest"; exit 1 ;;
  esac
  AGENTCC_GATEWAY_VERSION=$(prompt_required AGENTCC_GATEWAY_VERSION "Gateway release (futureagi/agentcc-gateway)")
  if ! gw_order_err=$(python3 -I "${REPO_ROOT}/deploy/update/gateway_order.py" --backend "$FUTURE_AGI_VERSION" --gateway "$AGENTCC_GATEWAY_VERSION" 2>&1); then
    err "$gw_order_err"
    exit 1
  fi
  SERVING_VERSION=$(prompt_required SERVING_VERSION "Serving release (futureagi/serving)")
  CODE_EXECUTOR_VERSION=$(prompt_required CODE_EXECUTOR_VERSION "Code-executor release (futureagi/code-executor)")
  SIMULATION_RUNNER_VERSION=$(prompt_required SIMULATION_RUNNER_VERSION "Simulation SDK runner release (futureagi/future-agi-simulation-runner)")

  say ""
  say "${BOLD}== Preparing new application secrets ==${RESET}"
  SECRET_KEY=${SECRET_KEY:-$(openssl rand -hex 32)}
  if pepper_replaced "${FI_API_SECRET_PEPPER:-}" || (( ${#FI_API_SECRET_PEPPER} < 32 )); then
    FI_API_SECRET_PEPPER=$(openssl rand -hex 32)
  fi
  AGENTCC_INTERNAL_API_KEY=${AGENTCC_INTERNAL_API_KEY:-$(openssl rand -hex 32)}
  AGENTCC_ADMIN_TOKEN=${AGENTCC_ADMIN_TOKEN:-$(openssl rand -hex 32)}
  # Shared by the gateway and the backend for request-log delivery.
  AGENTCC_WEBHOOK_SECRET=${AGENTCC_WEBHOOK_SECRET:-$(openssl rand -hex 32)}
  # Shared by code-executor and the backends; code-executor runs nothing without it.
  CODE_EXECUTOR_API_TOKEN=${CODE_EXECUTOR_API_TOKEN:-$(openssl rand -hex 32)}
  # Encrypts the accounts people connect in the LLM gateway; without it they are lost at every start.
  GATEWAY_POOL_MASTER_KEY=${GATEWAY_POOL_MASTER_KEY:-$(new_pool_key)}
  # Required for fi-collector /metrics and detailed /healthz endpoints.
  FI_COLLECTOR_ADMIN_TOKEN=${FI_COLLECTOR_ADMIN_TOKEN:-$(openssl rand -hex 32)}
  PG_PASSWORD=${PG_PASSWORD:-$(openssl rand -hex 24)}
  REDIS_PASSWORD=${REDIS_PASSWORD:-$(openssl rand -hex 24)}
  MINIO_ROOT_PASSWORD=${MINIO_ROOT_PASSWORD:-$(openssl rand -hex 24)}
  # TrajectDB and everything that reads or writes it; signs SQL Workbench's tokens.
  TRAJECTDB_API_KEY=${TRAJECTDB_API_KEY:-$(openssl rand -hex 32)}
  TRAJECTDB_OIDC_HS256_SECRET=${TRAJECTDB_OIDC_HS256_SECRET:-$(openssl rand -hex 32)}
  TRAJECTDB_TLS_DIR=${TRAJECTDB_TLS_DIR:-$TRAJECTDB_TLS_DEFAULT_DIR}
  make_trajectdb_tls "$TRAJECTDB_TLS_DIR" || exit 1
  ok "Prepared application secrets (explicit values preserved; missing values generated)"

  say ""
  say "${BOLD}== Optional LLM provider keys ==${RESET}"
  say "${DIM}Press Enter to skip any.${RESET}"
  OPENAI_API_KEY=${OPENAI_API_KEY:-$(prompt "OPENAI_API_KEY" "" 1)}
  ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY:-$(prompt "ANTHROPIC_API_KEY" "" 1)}
  GOOGLE_API_KEY=${GOOGLE_API_KEY:-$(prompt "GOOGLE_API_KEY" "" 1)}

  umask 077
  # Refuse a concurrent file creation rather than overwrite operator configuration.
  set -o noclobber
  {
  cat <<EOF
# Generated by deploy/setup.sh on $(date -u +"%Y-%m-%dT%H:%M:%SZ").
# Edit explicitly; re-running setup preserves this file and its credentials.

FUTURE_AGI_VERSION=${FUTURE_AGI_VERSION}
FRONTEND_VERSION=${FRONTEND_VERSION}
FI_COLLECTOR_VERSION=${FI_COLLECTOR_VERSION}
AGENTCC_GATEWAY_VERSION=${AGENTCC_GATEWAY_VERSION}
SERVING_VERSION=${SERVING_VERSION}
CODE_EXECUTOR_VERSION=${CODE_EXECUTOR_VERSION}
SIMULATION_RUNNER_VERSION=${SIMULATION_RUNNER_VERSION}

FRONTEND_URL=${FRONTEND_URL}
BASE_URL=${BASE_URL}
VITE_HOST_API=${VITE_HOST_API}
APP_URL=${APP_URL:-${FRONTEND_URL}}
FUTURE_AGI_TELEMETRY_DISABLED=true

# Host binds of the UI (3000) and LLM gateway (8090): this machine only, for a
# TLS proxy on this host. Set 0.0.0.0 only when a proxy or clients on another
# machine reach them, and firewall the ports to it (plain HTTP).
FI_UI_BIND=127.0.0.1
FI_GATEWAY_BIND=127.0.0.1

EOF
  for name in "${INITIAL_SECRET_NAMES[@]}"; do
    printf '%s=' "$name"
    dotenv_literal "${!name:-}"
    printf '\n'
  done
  } > "$ENV_FILE"
  set +o noclobber
  ok "Wrote $ENV_FILE (mode 600)"
fi

cd "$REPO_ROOT"
# The file is authoritative for installed credentials. Ambient exports
# must not shadow retained passwords or hide missing entries during validation.
unset "${INITIAL_SECRET_NAMES[@]}" AGENTCC_ADMIN_TOKEN_PREVIOUS
COMPOSE=(python3 -I deploy/update/production_compose.py docker compose --env-file "$ENV_FILE" -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml)
# Do not print rendered environment/secrets, or execute/shell-source the env file.
if ! "${COMPOSE[@]}" config --quiet >/dev/null 2>&1; then
  err "Invalid production configuration: check required public URLs (including BASE_URL), credentials and every production image version. Existing credentials must be reused; see deploy/README.md."
  exit 1
fi
images=$("${COMPOSE[@]}" config --images 2>/dev/null) || { err "Cannot validate production image selection"; exit 1; }
collector_found=0
while IFS= read -r image; do
  case "$image" in
    futureagi/fi-collector:local|futureagi/fi-collector:latest|futureagi/fi-collector:local@*|futureagi/fi-collector:latest@*)
      err "FI_COLLECTOR_VERSION must select a reviewed release, not local/latest"; exit 1 ;;
    futureagi/fi-collector:*) collector_found=1 ;;
  esac
done <<< "$images"
(( collector_found )) || { err "Missing production collector image"; exit 1; }
if ! gw_order_err=$(python3 -I "${REPO_ROOT}/deploy/update/gateway_order.py" --env-file "$ENV_FILE" 2>&1); then
  err "$gw_order_err"
  exit 1
fi

if (( SKIP_UP )); then
  say ""
  ok "Setup complete. Skipping boot per --skip-up."
  exit 0
fi

if (( ! CONFIRM_INITIALIZED )); then
  err "Boot requires --confirm-initialized: separately approved PG migrations and the TrajectDB schema must already exist. See deploy/README.md; setup never applies initialization."
  exit 1
fi

# Docker starts code-executor only under the AppArmor profile its security_opt
# names (default fa-code-executor), and only ./bin/install loads that profile:
# stop before anything restarts while this Linux host visibly has not loaded it.
# Only the profile name leaves the resolved configuration.
executor_profile=$("${COMPOSE[@]}" config --format json 2>/dev/null | python3 -I -c '
import json, re, sys
service = (json.load(sys.stdin).get("services") or {}).get("code-executor") or {}
names = [m.group(1).strip() for m in (re.match(r"apparmor[:=](.+)$", str(o).strip()) for o in service.get("security_opt") or []) if m]
print(names[-1] if names else "")
' 2>/dev/null) || executor_profile=""
if [[ -n "$executor_profile" && "$executor_profile" != unconfined && "$(uname -s 2>/dev/null || true)" == Linux ]]; then
  # shellcheck source=../bin/lib/sandbox-host.sh
  . "${REPO_ROOT}/bin/lib/sandbox-host.sh"
  executor_loaded=0
  sandbox_apparmor_loaded "$executor_profile" || executor_loaded=$?
  if (( executor_loaded == 1 )); then
    if [[ "$executor_profile" == fa-code-executor ]]; then
      printf -v executor_load 'cd %q && sudo bash bin/lib/sandbox-profile.sh --no-recreate' "$REPO_ROOT"
    else
      executor_load="load it on this host with apparmor_parser"
    fi
    err "code-executor runs under the AppArmor profile ${executor_profile}, which this host has not loaded, so Docker cannot start it and code evals would not run. Load it first (${executor_load}), or set CODE_EXECUTOR_APPARMOR_PROFILE in $ENV_FILE to fa-code-executor-relaxed (once loaded) or unconfined; see INSTALLATION.md › Code evals and the sandbox. Nothing was started."
    exit 1
  fi
fi

say ""
say "${BOLD}== Pulling images ==${RESET}"
"${COMPOSE[@]}" pull

say ""
say "${BOLD}== Starting stack ==${RESET}"
if ! "${COMPOSE[@]}" up -d --no-build --wait --wait-timeout 1200; then
  err "Startup/check-only validation failed; partial state retained. Inspect before explicitly resuming; no automatic retry or initialization."
  exit 1
fi

say ""
printf -v checkout 'cd %q && ' "$REPO_ROOT"
printf -v compose_words '%q ' "${COMPOSE[@]}"
ok "Stack is up. Check status with:"
say "  ${checkout}${compose_words}ps"
say ""
say "Create your first user (interactive):"
say "  ${checkout}${compose_words}exec backend python manage.py create_user"

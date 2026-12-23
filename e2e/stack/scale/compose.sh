#!/usr/bin/env bash
# Clean-environment Docker Compose wrapper for the isolated $0 scale stack.
#
# Runs `docker compose -p futureagi-scale` under `env -i` so ambient shell
# variables (provider keys, proxies, COMPOSE_PROFILES, etc.) cannot leak into
# any container, and generates ephemeral per-run admin/pepper tokens outside
# git instead of committing high-entropy literals.
#
# Usage:
#   ./e2e/stack/scale/compose.sh [--project-name <name>] [--license-env <file>] [--tokens-file <file>] <compose args...>
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"

PROJECT="futureagi-scale"
LICENSE_ENV=""
TOKENS_FILE=""
DEFAULT_TOKENS_DIR=""
INIT_TOKENS_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--project-name)
      [[ $# -ge 2 ]] || { echo "error: $1 requires a value" >&2; exit 2; }
      PROJECT="$2"
      shift 2
      ;;
    --license-env)
      [[ $# -ge 2 ]] || { echo "error: --license-env requires a file path" >&2; exit 2; }
      LICENSE_ENV="$2"
      shift 2
      ;;
    --tokens-file)
      [[ $# -ge 2 ]] || { echo "error: --tokens-file requires a file path" >&2; exit 2; }
      TOKENS_FILE="$2"
      shift 2
      ;;
    --init-tokens-only)
      INIT_TOKENS_ONLY=1
      shift
      ;;
    --)
      shift
      break
      ;;
    *)
      break
      ;;
  esac
done

if [[ -z "${PROJECT}" || "${PROJECT}" == "futureagi" ]]; then
  echo "error: refusing compose project '${PROJECT}' (must not target default 'futureagi' stack)" >&2
  exit 2
fi

if [[ -n "${DOCKER_HOST:-}" && "${DOCKER_HOST}" != unix://* ]]; then
  echo "error: refusing remote DOCKER_HOST '${DOCKER_HOST}'; scale stack must run on a local daemon" >&2
  exit 2
fi

if [[ -n "${LICENSE_ENV}" ]]; then
  if [[ ! -f "${LICENSE_ENV}" ]]; then
    echo "error: license env file not found: ${LICENSE_ENV}" >&2
    exit 2
  fi
  while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
    line="${raw_line#"${raw_line%%[![:space:]]*}"}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    case "${line}" in
      EE_LICENSE_KEY=*|EE_LICENSE_PUBLIC_KEY=*)
        ;;
      *)
        echo "error: --license-env may only define EE_LICENSE_KEY and EE_LICENSE_PUBLIC_KEY" >&2
        exit 2
        ;;
    esac
  done < "${LICENSE_ENV}"
fi

if [[ -z "${TOKENS_FILE}" ]]; then
  BASE_TMP="${TMPDIR:-/tmp}"
  DEFAULT_TOKENS_DIR="${BASE_TMP%/}/futureagi-scale-${PROJECT}"
  TOKENS_FILE="${DEFAULT_TOKENS_DIR}/tokens.env"
fi

generate_hex32() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(16))'
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 16
  else
    od -An -tx1 -N16 /dev/urandom | tr -d ' \n'
  fi
}

ensure_tokens_file() {
  if [[ -f "${TOKENS_FILE}" ]]; then
    return 0
  fi
  mkdir -p "$(dirname "${TOKENS_FILE}")"
  local tmp_file
  tmp_file="${TOKENS_FILE}.tmp.$$"
  (
    umask 077
    local gw_token pepper col_token
    gw_token="scale-gw-$(generate_hex32)"
    pepper="scale-pep-$(generate_hex32)"
    col_token="scale-col-$(generate_hex32)"
    cat > "${tmp_file}" <<EOF
AGENTCC_ADMIN_TOKEN=${gw_token}
AGENTCC_CONTROL_PLANE_TOKEN=${gw_token}
FI_API_SECRET_PEPPER=${pepper}
FI_COLLECTOR_ADMIN_TOKEN=${col_token}
EOF
  )
  chmod 600 "${tmp_file}"
  mv -n "${tmp_file}" "${TOKENS_FILE}" 2>/dev/null || rm -f "${tmp_file}"
}

ensure_tokens_file

if [[ "${INIT_TOKENS_ONLY}" -eq 1 ]]; then
  exit 0
fi

# Forward only non-secret host OS / local Docker runtime variables into `env -i`.
CLEAN_ENV=()
for var in PATH HOME USER LOGNAME TMPDIR LANG LC_ALL TERM XDG_RUNTIME_DIR DOCKER_CONFIG; do
  if [[ -n "${!var+x}" ]]; then
    CLEAN_ENV+=("${var}=${!var}")
  fi
done
if [[ -n "${DOCKER_HOST:-}" && "${DOCKER_HOST}" == unix://* ]]; then
  CLEAN_ENV+=("DOCKER_HOST=${DOCKER_HOST}")
fi

COMPOSE_ARGS=(
  -p "${PROJECT}"
  --env-file "${REPO_ROOT}/e2e/stack/scale.env"
  --env-file "${TOKENS_FILE}"
)
if [[ -n "${LICENSE_ENV}" ]]; then
  COMPOSE_ARGS+=(--env-file "${LICENSE_ENV}")
fi
COMPOSE_ARGS+=(
  -f "${REPO_ROOT}/docker-compose.distributed.yml"
  -f "${REPO_ROOT}/e2e/stack/docker-compose.e2e.yml"
  -f "${REPO_ROOT}/e2e/stack/docker-compose.scale.yml"
)

IS_DOWN=0
for arg in "$@"; do
  case "${arg}" in
    -*) continue ;;
    down) IS_DOWN=1; break ;;
    *) break ;;
  esac
done

env -i "${CLEAN_ENV[@]}" docker compose "${COMPOSE_ARGS[@]}" "$@"

if [[ "${IS_DOWN}" -eq 1 ]]; then
  rm -f "${TOKENS_FILE}"
  if [[ -n "${DEFAULT_TOKENS_DIR}" ]]; then
    rmdir "${DEFAULT_TOKENS_DIR}" 2>/dev/null || true
  fi
fi

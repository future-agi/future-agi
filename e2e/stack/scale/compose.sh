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
USER_TOKENS_FILE=0
DEFAULT_TOKENS_DIR=""
INIT_TOKENS_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--project-name)
      [[ $# -ge 2 ]] || { echo "error: $1 requires a value" >&2; exit 2; }
      PROJECT="$2"
      shift 2
      ;;
    --project-name=*)
      PROJECT="${1#*=}"
      shift
      ;;
    -p*)
      PROJECT="${1#-p}"
      shift
      ;;
    --license-env)
      [[ $# -ge 2 ]] || { echo "error: --license-env requires a file path" >&2; exit 2; }
      LICENSE_ENV="$2"
      shift 2
      ;;
    --license-env=*)
      LICENSE_ENV="${1#*=}"
      shift
      ;;
    --tokens-file)
      [[ $# -ge 2 ]] || { echo "error: --tokens-file requires a file path" >&2; exit 2; }
      TOKENS_FILE="$2"
      USER_TOKENS_FILE=1
      shift 2
      ;;
    --tokens-file=*)
      TOKENS_FILE="${1#*=}"
      USER_TOKENS_FILE=1
      shift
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

if [[ ! "${PROJECT}" =~ ^futureagi-scale([_-][a-z0-9][a-z0-9_-]*)?$ ]]; then
  echo "error: refusing compose project '${PROJECT}' (must be 'futureagi-scale' or start with 'futureagi-scale-'/'futureagi-scale_')" >&2
  exit 2
fi

if [[ -n "${DOCKER_HOST:-}" && "${DOCKER_HOST}" != unix://* ]]; then
  echo "error: refusing remote DOCKER_HOST '${DOCKER_HOST}'; scale stack must run on a local daemon" >&2
  exit 2
fi

# Block pass-through Compose flags that could retarget the project, load extra
# compose/env files, publish ports, or re-enable disabled-in-scale services,
# while leaving container command arguments after `exec`/`run` service names untouched.
SUBCMD=""
DRY_RUN=0
IN_CONTAINER_CMD=0
EXPECT_SUBCMD_OPT_VAL=0
for arg in "$@"; do
  if [[ "${IN_CONTAINER_CMD}" -eq 1 ]]; then
    break
  fi
  if [[ "${EXPECT_SUBCMD_OPT_VAL}" -eq 1 ]]; then
    EXPECT_SUBCMD_OPT_VAL=0
    continue
  fi
  if [[ -z "${SUBCMD}" ]]; then
    case "${arg}" in
      -p|-p*|--project-name|--project-name=*|--env-file|--env-file=*|--profile|--profile=*|-f|-f*|--file|--file=*|--project-directory|--project-directory=*)
        echo "error: refusing pass-through compose flag '${arg}'; use compose.sh options instead" >&2
        exit 2
        ;;
      --ansi|--parallel|--progress)
        EXPECT_SUBCMD_OPT_VAL=1
        ;;
      --dry-run|--dry-run=true)
        DRY_RUN=1
        ;;
      -*)
        continue
        ;;
      *)
        SUBCMD="${arg}"
        ;;
    esac
  else
    case "${arg}" in
      -p|-p*|--project-name|--project-name=*|--env-file|--env-file=*|--profile|--profile=*|--file|--file=*|--project-directory|--project-directory=*|--publish|--publish=*)
        echo "error: refusing pass-through compose flag '${arg}'; use compose.sh options instead" >&2
        exit 2
        ;;
      --dry-run|--dry-run=true)
        DRY_RUN=1
        ;;
      -f|-f*)
        if [[ "${SUBCMD}" != "logs" && "${SUBCMD}" != "rm" ]]; then
          echo "error: refusing pass-through compose flag '${arg}'; use compose.sh options instead" >&2
          exit 2
        fi
        ;;
      --)
        IN_CONTAINER_CMD=1
        ;;
      -*)
        if [[ "${SUBCMD}" == "exec" || "${SUBCMD}" == "run" ]]; then
          case "${arg}" in
            -e|--env|-u|--user|-w|--workdir|--index|-l|--label|--name|-v|--volume|--entrypoint)
              EXPECT_SUBCMD_OPT_VAL=1
              ;;
          esac
        fi
        ;;
      *)
        if [[ "${SUBCMD}" == "exec" || "${SUBCMD}" == "run" ]]; then
          IN_CONTAINER_CMD=1
        fi
        ;;
    esac
  fi
done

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

if [[ "${USER_TOKENS_FILE}" -eq 1 ]]; then
  if [[ -z "${TOKENS_FILE}" ]]; then
    echo "error: --tokens-file requires a non-empty file path" >&2
    exit 2
  fi
  if [[ -L "${TOKENS_FILE}" || ( -e "${TOKENS_FILE}" && ! -f "${TOKENS_FILE}" ) ]]; then
    echo "error: --tokens-file must point to a regular non-symlink file: ${TOKENS_FILE}" >&2
    exit 2
  fi
  if [[ -f "${TOKENS_FILE}" ]]; then
    TOKEN_LINE_RE='^(AGENTCC_ADMIN_TOKEN|AGENTCC_CONTROL_PLANE_TOKEN|FI_API_SECRET_PEPPER|FI_COLLECTOR_ADMIN_TOKEN)=[^[:space:]"'\'']+$'
    while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
      line="${raw_line%$'\r'}"
      line="${line#"${line%%[![:space:]]*}"}"
      line="${line%"${line##*[![:space:]]}"}"
      [[ -z "${line}" || "${line}" == \#* ]] && continue
      if [[ "${line}" == *\\* || ! "${line}" =~ ${TOKEN_LINE_RE} ]]; then
        echo "error: --tokens-file may only define non-empty unquoted AGENTCC_ADMIN_TOKEN, AGENTCC_CONTROL_PLANE_TOKEN, FI_API_SECRET_PEPPER, and FI_COLLECTOR_ADMIN_TOKEN values" >&2
        exit 2
      fi
    done < "${TOKENS_FILE}"
  fi
else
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
  if [[ -n "${DEFAULT_TOKENS_DIR}" && -L "${DEFAULT_TOKENS_DIR}" ]]; then
    echo "error: refusing symlink token directory: ${DEFAULT_TOKENS_DIR}" >&2
    exit 2
  fi
  if [[ -L "${TOKENS_FILE}" ]]; then
    echo "error: refusing symlink tokens file: ${TOKENS_FILE}" >&2
    exit 2
  fi
  if [[ -f "${TOKENS_FILE}" ]]; then
    return 0
  fi
  (
    umask 077
    mkdir -p "$(dirname "${TOKENS_FILE}")"
    if [[ -n "${DEFAULT_TOKENS_DIR}" ]]; then
      chmod 700 "${DEFAULT_TOKENS_DIR}" 2>/dev/null || true
    fi
    local tmp_file gw_token pepper col_token
    tmp_file="${TOKENS_FILE}.tmp.$$"
    gw_token="scale-gw-$(generate_hex32)"
    pepper="scale-pep-$(generate_hex32)"
    col_token="scale-col-$(generate_hex32)"
    cat > "${tmp_file}" <<EOF
AGENTCC_ADMIN_TOKEN=${gw_token}
AGENTCC_CONTROL_PLANE_TOKEN=${gw_token}
FI_API_SECRET_PEPPER=${pepper}
FI_COLLECTOR_ADMIN_TOKEN=${col_token}
EOF
    chmod 600 "${tmp_file}"
    ln "${tmp_file}" "${TOKENS_FILE}" 2>/dev/null || true
    rm -f "${tmp_file}"
    if [[ ! -f "${TOKENS_FILE}" || -L "${TOKENS_FILE}" ]]; then
      echo "error: failed to create tokens file: ${TOKENS_FILE}" >&2
      exit 2
    fi
  )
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

inspect_docker_context_local() {
  local ctx_name="${1:-}"
  local endpoint
  if [[ -n "${ctx_name}" ]]; then
    if ! endpoint="$(env -i "${CLEAN_ENV[@]}" docker context inspect --format '{{.Endpoints.docker.Host}}' -- "${ctx_name}")"; then
      echo "error: could not inspect Docker context '${ctx_name}'" >&2
      exit 2
    fi
  else
    if ! endpoint="$(env -i "${CLEAN_ENV[@]}" docker context inspect --format '{{.Endpoints.docker.Host}}')"; then
      echo "error: could not inspect active Docker context" >&2
      exit 2
    fi
  fi
  endpoint="${endpoint#"${endpoint%%[![:space:]]*}"}"
  endpoint="${endpoint%"${endpoint##*[![:space:]]}"}"
  if [[ "${endpoint}" != unix://* ]]; then
    echo "error: refusing non-local Docker context endpoint '${endpoint}'; scale stack must run on a local daemon" >&2
    exit 2
  fi
}

check_local_docker_context() {
  if [[ -n "${DOCKER_CONTEXT:-}" ]]; then
    inspect_docker_context_local "${DOCKER_CONTEXT}"
    if [[ -z "${DOCKER_HOST:-}" ]]; then
      CLEAN_ENV+=("DOCKER_CONTEXT=${DOCKER_CONTEXT}")
    fi
  elif [[ -z "${DOCKER_HOST:-}" ]]; then
    inspect_docker_context_local ""
  fi
}

detect_host_cpus() {
  local val=""
  if command -v nproc >/dev/null 2>&1; then
    val="$(nproc 2>/dev/null || true)"
  fi
  if [[ ! "${val}" =~ ^[0-9]+$ ]] && command -v getconf >/dev/null 2>&1; then
    val="$(getconf _NPROCESSORS_ONLN 2>/dev/null || true)"
  fi
  if [[ ! "${val}" =~ ^[0-9]+$ ]] && command -v sysctl >/dev/null 2>&1; then
    val="$(sysctl -n hw.ncpu 2>/dev/null || true)"
  fi
  printf '%s' "${val}"
}

check_host_cpus_for_up() {
  local host_cpus daemon_cpus
  host_cpus="$(detect_host_cpus)"
  host_cpus="${host_cpus#"${host_cpus%%[![:space:]]*}"}"
  host_cpus="${host_cpus%"${host_cpus##*[![:space:]]}"}"
  if [[ "${host_cpus}" =~ ^[0-9]+$ && "${host_cpus}" -lt 6 ]]; then
    echo "error: scale stack requires at least 6 CPUs (cpuset 0-5), found ${host_cpus} host CPUs" >&2
    exit 2
  fi
  daemon_cpus="$(env -i "${CLEAN_ENV[@]}" docker info --format '{{.NCPU}}' 2>/dev/null || true)"
  daemon_cpus="${daemon_cpus#"${daemon_cpus%%[![:space:]]*}"}"
  daemon_cpus="${daemon_cpus%"${daemon_cpus##*[![:space:]]}"}"
  if [[ "${daemon_cpus}" =~ ^[0-9]+$ && "${daemon_cpus}" -lt 6 ]]; then
    echo "error: scale stack requires at least 6 CPUs (cpuset 0-5), Docker daemon reports ${daemon_cpus} CPUs" >&2
    exit 2
  fi
}

apparmor_profile_loaded() {
  local dir="$1"
  local profile="$2"
  local entry
  for entry in "${dir}"/*/name; do
    if [[ -r "${entry}" && "$(cat -- "${entry}" 2>/dev/null)" == "${profile}" ]]; then
      return 0
    fi
  done
  return 1
}

ensure_code_executor_apparmor() {
  [[ "$(uname -s 2>/dev/null || true)" == Linux ]] || return 0
  local apparmor_dir="${SANDBOX_APPARMOR_POLICY:-/sys/kernel/security/apparmor/policy/profiles}"
  [[ -d "${apparmor_dir}" && -r "${apparmor_dir}" && -x "${apparmor_dir}" ]] || return 0
  if apparmor_profile_loaded "${apparmor_dir}" "fa-code-executor"; then
    return 0
  fi
  if [[ "${DRY_RUN}" -eq 0 ]] && sudo -n true >/dev/null 2>&1; then
    (cd "${REPO_ROOT}" && sudo -n env CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor bash "${REPO_ROOT}/bin/lib/sandbox-profile.sh" -y --no-recreate >/dev/null 2>&1) || true
  fi
  if ! apparmor_profile_loaded "${apparmor_dir}" "fa-code-executor"; then
    echo "error: AppArmor profile 'fa-code-executor' is not loaded on this host; run 'sudo env CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor bash bin/lib/sandbox-profile.sh -y --no-recreate' before starting the scale stack" >&2
    exit 2
  fi
}

check_local_docker_context

if [[ "${SUBCMD}" == "up" ]]; then
  check_host_cpus_for_up
  ensure_code_executor_apparmor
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

DOWN_REMOVES_VOLUMES=0
if [[ "${SUBCMD}" == "down" ]]; then
  SEEN_DOWN=0
  EXPECT_DOWN_VAL=0
  for arg in "$@"; do
    if [[ "${EXPECT_DOWN_VAL}" -eq 1 ]]; then
      EXPECT_DOWN_VAL=0
      continue
    fi
    if [[ "${SEEN_DOWN}" -eq 0 ]]; then
      case "${arg}" in
        --ansi|--parallel|--progress)
          EXPECT_DOWN_VAL=1
          ;;
        down)
          SEEN_DOWN=1
          ;;
      esac
      continue
    fi
    case "${arg}" in
      --) break ;;
      -t|--timeout|--rmi) EXPECT_DOWN_VAL=1 ;;
      -v|--volumes|--volumes=true|-v=true) DOWN_REMOVES_VOLUMES=1 ;;
      -[!-]*)
        if [[ "${arg}" != *=* && "${arg}" == *v* ]]; then
          DOWN_REMOVES_VOLUMES=1
        fi
        ;;
    esac
  done
fi

env -i "${CLEAN_ENV[@]}" docker compose "${COMPOSE_ARGS[@]}" "$@"

if [[ "${USER_TOKENS_FILE}" -eq 0 && "${DOWN_REMOVES_VOLUMES}" -eq 1 && "${DRY_RUN}" -eq 0 ]]; then
  rm -f "${TOKENS_FILE}"
  if [[ -n "${DEFAULT_TOKENS_DIR}" ]]; then
    rmdir "${DEFAULT_TOKENS_DIR}" 2>/dev/null || true
  fi
fi

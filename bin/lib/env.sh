# shellcheck shell=bash
# .env access for bin/install, bin/uninstall and bin/dev. Sourced, with the
# repository root as the working directory.

# Value of VAR in .env (its last line), or DEFAULT when that is unset or empty.
env_value() { # VAR [DEFAULT]
  local value=""
  if [[ -f .env ]]; then
    value=$(grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true)
  fi
  printf '%s' "${value:-${2:-}}"
}

# VAR as Compose resolves it: exported in the shell, else from .env, else
# DEFAULT.
compose_env_value() { # VAR [DEFAULT]
  local value="${!1:-}"
  printf '%s' "${value:-$(env_value "$1" "${2:-}")}"
}

# The Compose project: the environment, then .env, then the compose files'
# `name:`. bin/install --new-instance writes futureagi-2, -3, ... to .env.
compose_project_name() {
  compose_env_value COMPOSE_PROJECT_NAME futureagi
}

# Set VAR=VALUE in .env: every VAR= line is replaced, or one is appended when
# there is none. The new content is built with shell builtins only, so VALUE
# never reaches another program's arguments, then written to a private (0600)
# temporary file and moved over .env in one step. VALUE is written as is and
# must be a single line.
set_env_var() { # VAR VALUE
  local var="$1" val="$2" line="" out="" found=0
  if [[ ! "$var" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    printf 'set_env_var: invalid variable name: %s\n' "$var" >&2
    return 1
  fi
  case "$val" in
    *$'\n'*)
      printf 'set_env_var: the value for %s must be a single line\n' "$var" >&2
      return 1
      ;;
  esac
  if [[ -f .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      if [[ "$line" == "$var="* ]]; then
        out+="$var=$val"$'\n'
        found=1
      else
        out+="$line"$'\n'
      fi
    done < .env || return 1
  fi
  if (( found == 0 )); then
    out+="$var=$val"$'\n'
  fi
  # Write and rename in a subshell with its own trap, so an interrupt between
  # mktemp and mv removes the temporary file (it holds every value) without
  # replacing the caller's traps.
  (
    tmp=""
    trap '[ -n "$tmp" ] && rm -f -- "$tmp"; exit 130' INT TERM HUP
    tmp=$(mktemp .env.tmp.XXXXXX) || exit 1
    if ! printf '%s' "$out" > "$tmp"; then
      rm -f -- "$tmp"
      exit 1
    fi
    if ! mv -- "$tmp" .env; then
      rm -f -- "$tmp"
      exit 1
    fi
  ) || return 1
}

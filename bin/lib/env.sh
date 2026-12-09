# shellcheck shell=bash
# .env access for bin/install, bin/uninstall and bin/dev. Sourced, with the
# repository root as the working directory.

# The value of a .env line, from the text after its "=", as Compose reads it:
# leading whitespace goes; a value in matching double or single quotes is what
# lies between them, when only whitespace or a # comment follows the closing
# quote; an unquoted value ends before " #" (a space, then #) and loses
# trailing whitespace. Text Compose reads no other way, an unclosed quote, is
# kept as written. Escapes and ${VAR} in values are left as they are.
env_parse_value() { # TEXT
  local text="$1" value quote inner rest comment=' #'
  value="${text#"${text%%[![:space:]]*}"}"
  quote="${value:0:1}"
  if [[ "$quote" == '"' || "$quote" == "'" ]]; then
    inner="${value:1}"
    if [[ "$inner" == *"$quote"* ]]; then
      rest="${inner#*"$quote"}"
      rest="${rest#"${rest%%[![:space:]]*}"}"
      if [[ -z "$rest" || "$rest" == '#'* ]]; then
        printf '%s' "${inner%%"$quote"*}"
        return 0
      fi
    fi
    printf '%s' "$text"
    return 0
  fi
  value="${value%%"$comment"*}"
  printf '%s' "${value%"${value##*[![:space:]]}"}"
}

# The text after the "=" of VAR's last line in .env, as written, or nothing.
# Copy this, not env_value, from one key to another: Compose then reads the
# same value from both lines, quotes, " #" and surrounding spaces included.
env_text() { # VAR
  if [[ -f .env ]]; then
    grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true
  fi
}

# Value of VAR in .env (its last line) as Compose reads it, or DEFAULT when
# that is unset or empty.
env_value() { # VAR [DEFAULT]
  local value
  value=$(env_parse_value "$(env_text "$1")")
  printf '%s' "${value:-${2:-}}"
}

# VAR as Compose resolves it: exported in the shell, else from .env, else
# DEFAULT.
compose_env_value() { # VAR [DEFAULT]
  local value="${!1:-}"
  printf '%s' "${value:-$(env_value "$1" "${2:-}")}"
}

# The Compose project, as Compose resolves it: an exported
# COMPOSE_PROJECT_NAME, else .env's, else the compose files' `name:`. An
# exported empty one hides .env's, as Compose's own environment wins over .env
# even when empty, and falls back to `name:`. bin/install --new-instance writes
# futureagi-2, -3, ... to .env.
compose_project_name() {
  if [[ ${COMPOSE_PROJECT_NAME+x} ]]; then
    printf '%s' "${COMPOSE_PROJECT_NAME:-futureagi}"
  else
    env_value COMPOSE_PROJECT_NAME futureagi
  fi
}

# Set VAR=VALUE in .env: every VAR= line is replaced, or one is appended when
# there is none. The new content is built with shell builtins only, so VALUE
# never reaches another program's arguments, then written to a private (0600)
# temporary file and moved over .env in one step. VALUE is written as is and
# must be a single line.
set_env_var() { # VAR VALUE
  local var="$1" val="$2"
  if grep -Eq "^${var}=" .env; then
    # Existing values (e.g. retired peppers) are literal, not sed replacements.
    val=${val//\\/\\\\}
    val=${val//&/\\&}
    val=${val//|/\\|}
    sed_inplace -E "s|^${var}=.*|${var}=${val}|" .env
  else
    printf "%s=%s\n" "$var" "$val" >> .env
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

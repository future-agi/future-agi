# shellcheck shell=bash
# The secrets bin/install writes to .env. Sourced; needs env.sh and
# bin/install's output helpers (ok, warn) and preflight_fail.

gen_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  else
    LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c 64
    echo
  fi
}

# Fernet key (32 random bytes, URL-safe base64) for INTEGRATION_ENCRYPTION_KEY
# and GATEWAY_POOL_MASTER_KEY.
gen_fernet_key() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 32 | tr '+/' '-_'
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'
  else
    head -c 32 /dev/urandom | base64 | tr '+/' '-_'
  fi
}

secret_is_unset() {
  local value
  value=$(env_value "$1" "")
  [[ -z "$value" || "$value" == CHANGEME-* ]]
}
fill_secret() { # var, generator
  if secret_is_unset "$1"; then
    set_env_var "$1" "$($2)"
    ok "Generated $1"
  fi
}

# Read VAR from .env via env.sh's Compose dotenv parser, refusing only when
# VAR's own definition cannot be decoded safely without Compose (interpolation
# outside single quotes, escapes inside double quotes, doubled backslashes in
# single quotes, embedded CR/LF, or an unclosed quote). Unrelated lines follow
# Compose's full dotenv grammar and are never rejected here.
pepper_env_value() { # VAR; returns nonzero rather than guessing on unsafe syntax
  local var="$1" _ENV_RAW="" _ENV_VALUE="" _ENV_QUOTE=""
  [[ -f .env ]] || return 0
  [[ -r .env ]] || return 1
  _env_raw "$var" || return 0
  _env_parse_value "$_ENV_RAW"
  if [[ "$_ENV_QUOTE" != "'" && "$_ENV_VALUE" == *'$'* ]] ||
     [[ "$_ENV_QUOTE" == '"' && "$_ENV_RAW" == *\\* ]] ||
     [[ "$_ENV_QUOTE" == "'" && "$_ENV_VALUE" == *\\\\* ]] ||
     [[ "$_ENV_VALUE" == *$'\r'* || "$_ENV_VALUE" == *$'\n'* ]] ||
     [[ -z "$_ENV_QUOTE" && ( "${_ENV_VALUE:0:1}" == "'" || "${_ENV_VALUE:0:1}" == '"' ) ]]; then
    return 1
  fi
  printf '%s' "$_ENV_VALUE"
}

# MCP state keys are raw UTF-8 entries, not encoded secrets to rotate. Return
# only a new value (empty output means preserve every configured byte).
prepare_mcp_state_keys() {
  local current part space before generated count=0
  local -a entries=()
  # Go strings.TrimSpace's exact Unicode whitespace as UTF-8 bytes, independent of the locale.
  local -a spaces=($' ' $'\t' $'\n' $'\v' $'\f' $'\r' $'\xc2\x85' $'\xc2\xa0' $'\xe1\x9a\x80' $'\xe2\x80\x80' $'\xe2\x80\x81' $'\xe2\x80\x82' $'\xe2\x80\x83' $'\xe2\x80\x84' $'\xe2\x80\x85' $'\xe2\x80\x86' $'\xe2\x80\x87' $'\xe2\x80\x88' $'\xe2\x80\x89' $'\xe2\x80\x8a' $'\xe2\x80\xa8' $'\xe2\x80\xa9' $'\xe2\x80\xaf' $'\xe2\x81\x9f' $'\xe3\x80\x80')
  if [[ ${AGENTCC_MCP_STATE_KEYS+x} ]]; then
    warn "Unset AGENTCC_MCP_STATE_KEYS in the shell; it overrides .env. Credentials unchanged"
    return 1
  fi
  if [[ -f .env ]]; then
    # Refuse invalid UTF-8 or NUL rather than letting a shell silently discard bytes.
    if ! iconv -f UTF-8 -t UTF-8 .env >/dev/null 2>&1 ||
       ! LC_ALL=C tr -d '\000' < .env | cmp -s .env -; then
      warn "Cannot safely read AGENTCC_MCP_STATE_KEYS; credentials unchanged"
      return 1
    fi
  fi
  current=$(pepper_env_value AGENTCC_MCP_STATE_KEYS) || {
    warn "Cannot safely read AGENTCC_MCP_STATE_KEYS; credentials unchanged"; return 1;
  }
  if [[ -n "$current" ]]; then
    IFS=, read -r -a entries < <(printf '%s\n' "$current")
    for part in "${entries[@]}"; do
      while :; do
        before=$part
        for space in "${spaces[@]}"; do
          part=${part#"$space"}
          part=${part%"$space"}
        done
        [[ "$part" != "$before" ]] || break
      done
      [[ -n "$part" ]] || continue
      if (( $(printf '%s' "$part" | LC_ALL=C wc -c) < 32 )); then
        warn "Invalid AGENTCC_MCP_STATE_KEYS; credentials unchanged"; return 1
      fi
      count=$((count + 1))
    done
    if (( count == 0 )); then
      warn "Invalid AGENTCC_MCP_STATE_KEYS; credentials unchanged"; return 1
    fi
    return 0
  fi
  generated=$(gen_secret) || {
    warn "Could not generate AGENTCC_MCP_STATE_KEYS; credentials unchanged"; return 1;
  }
  if [[ ! "$generated" =~ ^[0-9a-f]{64}$ ]]; then
    warn "Could not generate AGENTCC_MCP_STATE_KEYS; credentials unchanged"; return 1
  fi
  printf '%s' "$generated"
}

pepper_dotenv_error() {
  warn "Cannot safely decode FI_API_SECRET_PEPPER / FI_API_SECRET_PEPPERS_RETIRED from .env; use single-line literal assignments before rotation (no interpolation or escaped quotes). Peppers unchanged"
}

# Fresh install: generate a 64-hex FI_API_SECRET_PEPPER when unset, empty,
# published-default, CHANGEME-*, or shorter than 32 characters (Django and
# fi-collector both reject peppers under 32 chars), without retiring it.
fill_fresh_api_secret_pepper() {
  local published=local-dev-only-api-secret-pepper-replace-me
  local current new_pepper
  if [[ ${FI_API_SECRET_PEPPER+x} ]]; then
    if [[ -n "$FI_API_SECRET_PEPPER" && "$FI_API_SECRET_PEPPER" != "$published" \
      && "$FI_API_SECRET_PEPPER" != CHANGEME-* && ${#FI_API_SECRET_PEPPER} -ge 32 ]]; then return 0; fi
    warn "Unset FI_API_SECRET_PEPPER in the shell (or set a value of at least 32 characters) before generating one; it overrides .env. Peppers unchanged"
    return 1
  fi
  current=$(pepper_env_value FI_API_SECRET_PEPPER) || { pepper_dotenv_error; return 1; }
  if [[ -n "$current" && "$current" != "$published" && "$current" != CHANGEME-* && ${#current} -ge 32 ]]; then return 0; fi
  new_pepper=$(gen_secret) || return $?
  if [[ ! "$new_pepper" =~ ^[0-9a-f]{64}$ ]]; then
    warn "Could not generate FI_API_SECRET_PEPPER; .env unchanged"
    return 1
  fi
  env_can_set_var FI_API_SECRET_PEPPER || return 1
  set_env_var FI_API_SECRET_PEPPER "$new_pepper"
  ok "Generated FI_API_SECRET_PEPPER"
}

# Existing install / upgrade: any install may already have API keys sealed under
# the pepper Compose used (the compose default when .env has none, else .env's
# value). An unset, empty, published or CHANGEME-* pepper is replaced, with that
# value kept in FI_API_SECRET_PEPPERS_RETIRED first; any other nonempty value
# belongs to the operator and is preserved untouched.
rotate_published_api_secret_pepper() {
  local published=local-dev-only-api-secret-pepper-replace-me
  local current previous new_pepper part retired=""
  local -a entries=()
  if [[ ${FI_API_SECRET_PEPPER+x} ]]; then
    if [[ -n "$FI_API_SECRET_PEPPER" && "$FI_API_SECRET_PEPPER" != "$published" \
      && "$FI_API_SECRET_PEPPER" != CHANGEME-* ]]; then return 0; fi
    warn "Unset FI_API_SECRET_PEPPER in the shell before rotation; it overrides .env. Peppers unchanged"
    return 1
  fi
  current=$(pepper_env_value FI_API_SECRET_PEPPER) || { pepper_dotenv_error; return 1; }
  if [[ -n "$current" && "$current" != "$published" && "$current" != CHANGEME-* ]]; then return 0; fi
  if [[ ${FI_API_SECRET_PEPPERS_RETIRED+x} ]]; then
    warn "Unset FI_API_SECRET_PEPPERS_RETIRED in the shell before rotating FI_API_SECRET_PEPPER; it overrides .env. Peppers unchanged"
    return 1
  fi
  previous=$(pepper_env_value FI_API_SECRET_PEPPERS_RETIRED) || { pepper_dotenv_error; return 1; }
  IFS=, read -r -a entries < <(printf '%s\n' "${previous},${current:-$published}")
  for part in "${entries[@]}"; do
    part="${part#"${part%%[![:space:]]*}"}"
    part="${part%"${part##*[![:space:]]}"}"
    if [[ -n "$part" && ",$retired," != *,"$part",* ]]; then
      if [[ "$part" == *"'"* || "$part" == *\\\\* || "$part" == *\\ ]]; then
        pepper_dotenv_error; return 1
      fi
      retired+="${retired:+,}${part}"
    fi
  done
  new_pepper=$(gen_secret) || return $?
  if [[ ! "$new_pepper" =~ ^[0-9a-f]{64}$ ]]; then
    warn "Could not generate FI_API_SECRET_PEPPER; .env unchanged"
    return 1
  fi
  # Retire first so an interrupted rotation is safe to finish. Single quotes
  # keep hashes, dollar signs and comments literal when Compose reads the result.
  env_can_set_var FI_API_SECRET_PEPPERS_RETIRED || return 1
  env_can_set_var FI_API_SECRET_PEPPER || return 1
  set_env_var FI_API_SECRET_PEPPERS_RETIRED "$retired"
  set_env_var FI_API_SECRET_PEPPER "$new_pepper"
  ok "Rotated FI_API_SECRET_PEPPER (the previous value moved to retired)"
}

# The defaults published in this repository that the LLM gateway refuses in
# AGENTCC_ADMIN_TOKEN and AGENTCC_INTERNAL_API_KEY, one per line, next to this
# file (a test keeps them equal to the gateway's list).
_PUBLISHED_GATEWAY_TOKENS="${BASH_SOURCE[0]%/*}/published-gateway-tokens.txt"

# Succeeds when the gateway would refuse VALUE as AGENTCC_ADMIN_TOKEN or
# AGENTCC_INTERNAL_API_KEY and the installer replaces it: a CHANGEME-
# placeholder, or a value that contains a published default in any case (the
# gateway's own comparison). Empty only on Distributed, where Compose then
# hands both services the published default; Standalone's start script makes
# per-start values for empty keys. Returns 2 when the list cannot be read.
gateway_token_replaceable() { # VALUE DISTRIBUTED (0|1)
  local value="$1" distributed="$2" lower entry
  if [[ -z "$value" ]]; then
    [[ "$distributed" == 1 ]] && return 0
    return 1
  fi
  [[ "$value" == CHANGEME-* ]] && return 0
  [[ -f "$_PUBLISHED_GATEWAY_TOKENS" && -r "$_PUBLISHED_GATEWAY_TOKENS" ]] || return 2
  lower=$(printf '%s' "$value" | LC_ALL=C tr '[:upper:]' '[:lower:]')
  while IFS= read -r entry || [[ -n "$entry" ]]; do
    entry=${entry%$'\r'}
    [[ -z "$entry" || "$entry" == '#'* ]] && continue
    [[ "$lower" == *"$entry"* ]] && return 0
  done < "$_PUBLISHED_GATEWAY_TOKENS"
  return 1
}

# Any install: the gateway (v1.68.0 and later) refuses to start on an
# AGENTCC_ADMIN_TOKEN or AGENTCC_INTERNAL_API_KEY anyone could know, and
# installs made before the installer generated them run on the published
# defaults. Nothing but .env keeps either value (the app and the gateway read
# both at every start, and AGENTCC_CONTROL_PLANE_TOKEN follows
# AGENTCC_ADMIN_TOKEN), so one gateway_token_replaceable accepts gets a new
# 64-hex value. Any other value is the operator's and is kept. Values are
# never printed.
replace_published_gateway_tokens() { # distributed (0|1)
  local distributed="$1" var current status new_token i
  local -a pending_vars=() pending_tokens=()
  # Check every credential (exports, .env values, writability and token
  # generation) before changing .env, so a refusal on the second credential
  # never leaves the first one rewritten.
  for var in AGENTCC_ADMIN_TOKEN AGENTCC_INTERNAL_API_KEY; do
    if _env_exported "$var"; then
      status=0
      gateway_token_replaceable "${!var}" "$distributed" || status=$?
      if (( status == 2 )); then
        warn "Cannot read bin/lib/published-gateway-tokens.txt; gateway credentials unchanged"
        return 1
      fi
      if (( status == 0 )); then
        warn "$var is set in your shell to a value the LLM gateway refuses (empty, a CHANGEME- placeholder or a default published in this repository), and Docker Compose prefers it to .env. Run \`unset $var\` and re-run the installer: it writes a new one to .env. .env unchanged"
        return 1
      fi
      continue
    fi
    if ! _env_interpolated "$var"; then
      warn "$var in .env holds a \$ the installer does not resolve, so it was not checked against the defaults the LLM gateway refuses."
      continue
    fi
    current="$_ENV_RESOLVED"
    status=0
    gateway_token_replaceable "$current" "$distributed" || status=$?
    if (( status == 2 )); then
      warn "Cannot read bin/lib/published-gateway-tokens.txt; gateway credentials unchanged"
      return 1
    fi
    (( status == 0 )) || continue
    env_can_set_var "$var" || return 1
    new_token=$(gen_secret) || return $?
    if [[ ! "$new_token" =~ ^[0-9a-f]{64}$ ]]; then
      warn "Could not generate $var; .env unchanged"
      return 1
    fi
    pending_vars+=("$var")
    pending_tokens+=("$new_token")
  done
  for (( i = 0; i < ${#pending_vars[@]}; i++ )); do
    var="${pending_vars[$i]}"
    set_env_var "$var" "${pending_tokens[$i]}"
    ok "Generated a new $var: the previous one was empty, a CHANGEME- placeholder or a default published in this repository, which the LLM gateway refuses. The app and the gateway use it from their next start; anything outside this install that used the old value needs the new one from .env"
  done
}

# What bin/install generates comes from deploy/secrets-manifest.toml, through
# the generated bin/lib/secrets-manifest.sh (scripts/secrets_manifest.py).
# FI_API_SECRET_PEPPER is handled separately below (generated fresh on new
# installs; rotated with the previous value retired on upgrades).
. "${BASH_SOURCE[0]%/*}/secrets-manifest.sh"
INSTALL_SECRETS=("${MANIFEST_FRESH_SECRETS[@]}")

# Sets _CLICKHOUSE_RUNNING_PASSWORD to the container's value, or empty on
# installs whose release ignored CH_PASSWORD. Fails if it cannot inspect one.
clickhouse_running_password() { # project
  local id entry
  id=$(docker ps -aq --filter "label=com.docker.compose.project=$1" \
    --filter "label=com.docker.compose.service=clickhouse" 2>/dev/null | head -1)
  [[ -n "$id" ]] || return 1
  # Environment entries cannot contain NUL, but can contain any number of LFs.
  # The final empty record distinguishes a complete result from a failed probe.
  local format='{{range .Config.Env}}{{printf "%s\x00" .}}{{end}}{{printf "\x00"}}'
  _CLICKHOUSE_RUNNING_PASSWORD=''
  while LC_ALL=C IFS= read -r -d '' entry; do
    case "$entry" in
      '') return 0 ;;
      CLICKHOUSE_PASSWORD=*) _CLICKHOUSE_RUNNING_PASSWORD="${entry#*=}" ;;
    esac
  done < <(docker inspect --format "$format" "$id" 2>/dev/null || :)
  return 1
}

# A fresh install (no volumes of this project) gets its own secrets instead
# of the defaults published in the compose files. An existing install keeps
# every value it has: Postgres stores its password in its volume, and a new
# SECRET_KEY would sign everyone out. Only empty or CHANGEME-* keys are
# filled, and only on a fresh install. The exceptions are the two gateway
# credentials the gateway refuses (replace_published_gateway_tokens), which
# nothing but .env keeps, and the API secret pepper. Five keys hold no state and
# are filled on any install: without GATEWAY_POOL_MASTER_KEY the LLM gateway
# starts with a random key of its own, so nothing encrypted before survives a
# restart anyway, the standalone install's Redis keeps nothing across restarts
# (the distributed stack's Redis takes no password), and the gateway and the app
# read AGENTCC_WEBHOOK_SECRET, code-executor and the app
# CODE_EXECUTOR_API_TOKEN, and the collector FI_COLLECTOR_ADMIN_TOKEN, afresh on
# every start. INTEGRATION_ENCRYPTION_KEY is filled on an existing Distributed
# install too: without one every process there starts with a random key of its
# own. An existing Standalone install without one in .env encrypts with the key
# deploy/standalone/bin/start keeps on its data volume, and a key in .env wins
# over that one: a new key would leave every saved credential unreadable, so
# none is written there.
write_secrets() { # fresh (0|1), distributed (0|1), project
  local fresh="$1" distributed="$2" project="$3" var minio_pwd mcp_state_key
  local _CLICKHOUSE_RUNNING_PASSWORD _ENV_RESOLVED
  local -a published_defaults=()
  mcp_state_key=$(prepare_mcp_state_keys) || return 1
  if (( fresh == 1 )); then
    for var in "${INSTALL_SECRETS[@]}"; do
      fill_secret "$var" gen_secret
    done
    # S3_SECRET_KEY must match MINIO_ROOT_PASSWORD (S3 client speaks to MinIO).
    # It gets the value Compose resolves the password to, `$$` read as `$`,
    # which set_env_var writes so Compose reads it literally. A password that
    # names a variable is not copied.
    if [[ "$(env_value S3_SECRET_KEY "")" == CHANGEME-* ]]; then
      if ! _env_interpolated MINIO_ROOT_PASSWORD; then
        warn "MINIO_ROOT_PASSWORD in .env holds a \$ the installer does not resolve, so S3_SECRET_KEY was left as it is. Set S3_SECRET_KEY to the same value by hand."
      else
        minio_pwd="$_ENV_RESOLVED"
        set_env_var S3_SECRET_KEY "$minio_pwd"
        if _env_interpolated S3_SECRET_KEY && [[ "$_ENV_RESOLVED" == "$minio_pwd" ]]; then
          ok "Aligned S3_SECRET_KEY with MINIO_ROOT_PASSWORD"
        else
          warn "S3_SECRET_KEY in .env does not read back as MINIO_ROOT_PASSWORD. Set it to the same value by hand."
        fi
      fi
    fi
    # After the loop above: it already filled empty and CHANGEME- values.
    replace_published_gateway_tokens "$distributed"
  else
    # Before the warning below, which then names only what is left.
    replace_published_gateway_tokens "$distributed"
    for var in "${INSTALL_SECRETS[@]}"; do
      if secret_is_unset "$var"; then published_defaults+=("$var"); fi
    done
    if (( ${#published_defaults[@]} > 0 )); then
      warn "Existing install: ${published_defaults[*]} still use the defaults published in this repository."
      warn "  The installer does not change these on an existing install. See https://docs.futureagi.com/docs/self-hosting/configuration/reference#1-generated-by-the-installer"
    fi
    # ClickHouse takes CH_PASSWORD at every start, while Distributed's PeerDB
    # peer keeps the password it was set up with, and the bootstrap re-creates
    # the dictionaries with a new password but not without one. Neither value
    # is printed. CH_PASSWORD is compared as Compose hands it to the container,
    # `$$` read as `$`; one that names a variable is not checked.
    if clickhouse_running_password "$project"; then
      if ! compose_env_interpolated CH_PASSWORD; then
        warn "CH_PASSWORD in .env holds a \$ the installer does not resolve, so it was not checked against the password this install's ClickHouse runs with."
      elif [ "$_CLICKHOUSE_RUNNING_PASSWORD" != "$_ENV_RESOLVED" ]; then
        preflight_fail "CH_PASSWORD differs from the password this install's ClickHouse runs with. Starting now would change that password, while what was set up with the old one keeps it: on Distributed the Postgres → ClickHouse sync, and, when CH_PASSWORD is now empty, the dictionaries every span insert reads. Set CH_PASSWORD back to the password ClickHouse runs with (empty on installs made before the installer generated one), or see INSTALLATION.md › Secrets that must be changed"
      fi
    fi
  fi
  if (( fresh == 1 )); then
    fill_fresh_api_secret_pepper
  else
    rotate_published_api_secret_pepper
  fi
  if (( fresh == 1 || distributed == 1 )) || [[ -n "$(env_value INTEGRATION_ENCRYPTION_KEY "")" ]]; then
    fill_secret INTEGRATION_ENCRYPTION_KEY gen_fernet_key
  elif [[ -z "$(compose_env_value INTEGRATION_ENCRYPTION_KEY "")" ]]; then
    warn "INTEGRATION_ENCRYPTION_KEY is not set in .env, so this install keeps encrypting saved credentials with the key on its data volume (/data/.integration-encryption-key in the app container). Do not generate a new one: credentials saved so far could no longer be read. Back that file up with the database."
  fi
  fill_secret GATEWAY_POOL_MASTER_KEY gen_fernet_key
  fill_secret AGENTCC_WEBHOOK_SECRET gen_secret
  fill_secret CODE_EXECUTOR_API_TOKEN gen_secret
  fill_secret FI_COLLECTOR_ADMIN_TOKEN gen_secret
  if [[ -n "$mcp_state_key" ]]; then
    set_env_var AGENTCC_MCP_STATE_KEYS "$mcp_state_key"
    ok "Generated AGENTCC_MCP_STATE_KEYS"
  fi
  if (( distributed == 0 )); then fill_secret REDIS_PASSWORD gen_secret; fi
  # SQL Workbench service principal credentials (idempotent: keep existing values).
  if [[ -z "$(env_value SQL_WORKBENCH_CH_USER "")" ]]; then
    set_env_var SQL_WORKBENCH_CH_USER "futureagi_sql_service"
    ok "Set SQL_WORKBENCH_CH_USER=futureagi_sql_service"
  fi
  fill_secret SQL_WORKBENCH_CH_PASSWORD gen_secret
}

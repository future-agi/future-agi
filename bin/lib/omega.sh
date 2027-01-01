# shellcheck shell=bash
# bin/install --with-omega: checks what Omega needs before the installer
# changes anything, then makes the keys, records the settings, and waits for
# Omega to run. Sourced with the repository root as the working directory;
# needs env.sh, images.sh, secrets.sh, compose_state.sh, bin/install's output helpers,
# preflight_fail, install_retry_command and compose_service_snapshot, and the
# settings DC, NO_UP, FROM_SOURCE, DISTRIBUTED and WITH_OMEGA.

# The Omega EE server the overlays start (profile omega-ee).
OMEGA_BUNDLED_URL=http://omega-ee:8787
OMEGA_GUIDE='deploy/README.md, "Add Omega with the installer"'
OMEGA_TAKE_OUT="How to take it out: deploy/README.md, Take Omega out."
# The settings that name key files, in the order init-keys.sh prints them.
OMEGA_FILE_SETTINGS=(OMEGA_HOST_EVENTS_SECRETS_FILE OMEGA_ASSERTION_JWKS_FILE OMEGA_ISSUER_PRIVATE_KEY_PATH OMEGA_GATEWAY_ROUTE_POLICY_FILE)

OMEGA_MISSING=()
# NAME=VALUE lines omega_record_settings still has to write to .env.
OMEGA_NEW_SETTINGS=()
# After omega_wait_ready: ready, or down with the reason in OMEGA_PROBLEM.
OMEGA_STATE=""
OMEGA_PROBLEM=""
# The service whose log says why, when one of them stops.
OMEGA_SERVICE=""
# What to put right although Omega is ready.
OMEGA_NOTE=""
# The machines plain http may go to, from omega_check_local_hosts.
OMEGA_LISTED_HOSTS=""
# What omega_check_keys and omega_public_half found.
OMEGA_KEY_FAULTS=()
OMEGA_PUBLIC_HALF=()

# A line of the check names the setting, not what it holds, except an image that
# is here or the host of an address: this output is kept in the install log.
omega_lacks() { OMEGA_MISSING+=("$1"); }

# As omega_lacks when this run adds Omega. An install that has it may go on:
# Future AGI works without it, and such an update went through before.
omega_misses() { # ITEM
  if (( WITH_OMEGA == 1 )); then omega_lacks "$1"; else warn "  $1"; fi
}

# Sets OMEGA_VALUE to VAR as Compose reads it, or to DEFAULT when it is empty.
# Fails, after a line that says so, when VAR is made of another variable: the
# installer cannot tell what Compose makes of it.
omega_read() { # VAR [DEFAULT]
  OMEGA_VALUE=""
  if ! compose_env_interpolated "$1"; then
    warn "  $1 is made of another variable, so the installer cannot check it"
    return 1
  fi
  OMEGA_VALUE="${_ENV_RESOLVED:-${2:-}}"
}

# The same without that line, for a setting that is read more than once.
omega_read_again() { omega_read "$@" >/dev/null 2>&1; }

# Sets OMEGA_PATH to the host path Compose mounts for VALUE. Fails for a value
# Compose reads as the name of one of its volumes.
omega_path() { # VALUE
  case "$1" in
    /*|.*) OMEGA_PATH="$1" ;;
    "~/"*) OMEGA_PATH="$HOME/${1#"~/"}" ;;
    *) return 1 ;;
  esac
}

# Succeeds when PROFILE is in the comma-separated COMPOSE_PROFILES Compose uses.
# `*` is all of them.
omega_profile_is_on() { # PROFILE
  local profiles
  profiles=",$(compose_env_value COMPOSE_PROFILES ""),"
  [[ "$profiles" == *",$1,"* || "$profiles" == *",*,"* ]]
}

# Whether this run installs Omega: asked for with --with-omega, or recorded in
# .env by an earlier run (its overlay in COMPOSE_FILE and its profile).
omega_is_selected() {
  if (( WITH_OMEGA == 1 )); then return 0; fi
  [[ "$(compose_env_value COMPOSE_FILE "")" == *deploy/docker-compose.omega.* ]] && omega_profile_is_on omega
}

# Whether this install runs its own Omega EE. --with-omega adds it unless
# OMEGA_REMOTE_BASE_URL names another server.
omega_runs_own_server() {
  local url
  if omega_profile_is_on omega-ee; then return 0; fi
  url=$(compose_env_value OMEGA_REMOTE_BASE_URL "")
  (( WITH_OMEGA == 1 )) && [[ -z "$url" || "${url%/}" == "$OMEGA_BUNDLED_URL" ]]
}

# Whether the Console files come from the bundle image. --with-omega adds it
# unless OMEGA_CONSOLE_STATIC_DIR names a folder that has them.
omega_runs_console_bundle() {
  if omega_profile_is_on omega-console-bundle; then return 0; fi
  (( WITH_OMEGA == 1 )) && [[ -z "$(compose_env_value OMEGA_CONSOLE_STATIC_DIR "")" ]]
}

# The profiles --with-omega turns on, one a line.
omega_profiles() {
  printf 'omega\n'
  if omega_runs_console_bundle; then printf 'omega-console-bundle\n'; fi
  if omega_runs_own_server; then printf 'omega-ee\n'; fi
}

# Whether the gateway's image is built from this checkout.
omega_builds_gateway() {
  omega_is_selected && [[ -z "$(compose_env_value OMEGA_GATEWAY_IMAGE "")" ]]
}

# TEXT without IMAGE. Docker also names a part of it alone, such as the registry
# or the name without the tag, so every long part goes too.
omega_hide_image() { # TEXT IMAGE
  local text=${1//"$2"/the image} part
  local -a parts=()
  IFS='/:@' read -ra parts <<<"$2"
  for part in ${parts[@]+"${parts[@]}"}; do
    if (( ${#part} >= 12 )); then text=${text//"$part"/...}; fi
  done
  printf '%s' "$text"
}

# An image has to be on this machine or in a registry it can pull from. No
# option of the installer builds these two: they come from Omega EE.
omega_check_image() { # VAR DEFAULT WHAT BUILD_COMMAND
  local image named error
  if ! omega_read "$1" "$2"; then return 0; fi
  image=$OMEGA_VALUE
  named="the image in $1"
  if [[ "$image" == "$2" ]]; then named="image $image"; fi
  if docker image inspect "$image" >/dev/null 2>&1; then
    ok "  $3: $image"
  elif [[ "$image" == *:local ]]; then
    omega_lacks "$3: $named is not on this machine. Build it in your Omega EE checkout with \`$4\`, or set $1 in .env to an image this machine can pull"
  elif image_ref_floats "$image" && ! floating_images_allowed; then
    omega_lacks "$3: $1 names an image that is latest or untagged. Pin it to a release tag or digest"
  elif (( NO_UP == 1 )); then
    ok "  $3: $named (pulled when the stack starts)"
  else
    say "  Pulling $named"
    if error=$(docker pull --quiet "$image" 2>&1 >/dev/null); then
      ok "  $3: $image"
    else
      warn "  $(omega_hide_image "$error" "$image")"
      omega_lacks "$3: this machine cannot pull $named (the line above says why). Check $1 in .env and \`docker login\`"
    fi
  fi
}

# The image Future AGI itself runs from, as the compose file names it.
omega_app_image() {
  local file=docker-compose.yml line
  local named='image: (futureagi/[a-z-]+):[$][{]FUTURE_AGI_VERSION:-([^}]+)[}]'
  if (( DISTRIBUTED == 1 )) || [[ "$(compose_env_value COMPOSE_FILE "")" == *docker-compose.distributed.yml* ]]; then
    file=docker-compose.distributed.yml
  fi
  while IFS= read -r line; do
    if [[ "$line" =~ $named ]]; then
      printf '%s:%s' "${BASH_REMATCH[1]}" "$(compose_env_value FUTURE_AGI_VERSION "${BASH_REMATCH[2]}")"
      return 0
    fi
  done <"$file"
}

# People get into Omega through Future AGI. A release from before that runs
# fine, and nobody could ever open the Console.
omega_check_app() {
  local image item code=0
  # Built from this checkout, which has it.
  if (( FROM_SOURCE == 1 )); then return 0; fi
  # An image of your own: only the wait at the end can tell.
  if [[ -f docker-compose.override.yml ]] && grep -q 'image:' docker-compose.override.yml; then return 0; fi
  image=$(omega_app_image)
  if [[ -z "$image" ]]; then return 0; fi
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    if [[ "$image" == *:local ]]; then
      omega_lacks "Future AGI: image $image is not on this machine. Add --from-source to build it from this checkout"
      return 0
    elif (( NO_UP == 1 )); then
      warn "  Future AGI: $image is not on this machine yet, so the installer cannot see whether that release works with Omega"
      return 0
    fi
    say "  Pulling $image"
    # The installer's own pull step says why it cannot.
    if ! docker pull --quiet "$image" >/dev/null 2>&1; then return 0; fi
  fi
  docker run --rm --network none --entrypoint sh "$image" -c \
    'test -f /app/backend/accounts/views/omega_session.py' >/dev/null 2>&1 </dev/null || code=$?
  if (( code != 1 )); then
    ok "  Future AGI: $image"
    return 0
  fi
  item="Future AGI: $image has no sign-in for Omega. Add --from-source to build Future AGI from this checkout, or set FUTURE_AGI_VERSION in .env to a release that has one"
  # An install that ran like this may go on: Future AGI works without it.
  if (( WITH_OMEGA == 1 )); then omega_lacks "$item"; else warn "  $item"; fi
}

# A setting that names a file has to name one. An empty setting is fine: the
# installer makes that file.
omega_check_file() { # VAR
  local file folder
  if ! omega_read "$1" || [[ -z "$OMEGA_VALUE" ]]; then return 0; fi
  if ! omega_path "$OMEGA_VALUE"; then
    omega_lacks "$1 has to be an absolute path, or one that starts with ./"
    return 0
  fi
  file=$OMEGA_PATH
  if [[ -d "$file" ]]; then
    omega_lacks "$1 names a folder. Docker makes an empty one when a file it mounts is missing: remove it, then put the file there"
  elif [[ ! -s "$file" ]]; then
    # Docker can read in a folder that is closed to you.
    folder=${file%/*}
    while [[ "$folder" == */* && ! -d "$folder" ]]; do folder=${folder%/*}; done
    if [[ -d "$folder" && ! -x "$folder" ]]; then
      warn "  $1 names a file in a folder you cannot look into, so the installer cannot check it"
      return 0
    fi
    omega_lacks "$1 names a file that is missing or empty"
  fi
}

# The names in OMEGA_GATEWAY_LOCAL_HOSTS as the gateway reads them, in small
# letters with a space on each side. The gateway takes no address there.
omega_check_local_hosts() {
  local host pattern='^[a-z0-9][a-z0-9.-]*$'
  local -a hosts=()
  OMEGA_LISTED_HOSTS=" localhost 127.0.0.1 host.docker.internal omega-ee "
  if ! omega_read OMEGA_GATEWAY_LOCAL_HOSTS; then return 0; fi
  # Between two names: a comma, or any blank, the one that does not break a line too.
  read -ra hosts <<<"$(printf '%s' "${OMEGA_VALUE//$'\xc2\xa0'/ }" | tr '[:upper:]' '[:lower:]' | tr ',\t\n\v\f\r' '      ')"
  for host in ${hosts[@]+"${hosts[@]}"}; do
    OMEGA_LISTED_HOSTS+="$host "
    if [[ ! "$host" =~ $pattern ]]; then
      omega_lacks "OMEGA_GATEWAY_LOCAL_HOSTS has to be names or IPv4 addresses, separated by commas, without http:// or a port"
      return 0
    fi
  done
}

# Addresses the gateway does not start with: one without http(s)://, one with
# more than an origin where an origin belongs, or plain http to another machine
# nobody listed. Several allowed addresses are separated by commas.
omega_check_address() { # VAR
  local address host rest port listed=$OMEGA_LISTED_HOSTS
  local pattern='^https?://([^/?#[:space:]]+)([/?#][^[:space:]]*)?$'
  # An IPv4 address, and a number in one that is too high.
  local ipv4='^([0-9]+\.){3}[0-9]+$' above_255='\.(25[6-9]|2[6-9][0-9]|[3-9][0-9][0-9]|[1-9][0-9]{3,})\.'
  local -a addresses=()
  if ! omega_read "$1"; then return 0; fi
  IFS=',' read -ra addresses <<<"$(printf '%s' "$OMEGA_VALUE" | tr '[:upper:]' '[:lower:]' | tr '\n' ' ')"
  for address in ${addresses[@]+"${addresses[@]}"}; do
    read -r address <<<"$address"
    if [[ -z "$address" ]]; then continue; fi
    if [[ ! "$address" =~ $pattern ]]; then
      if [[ "$1" == OMEGA_ALLOWED_ORIGINS && "$address" == *[[:space:]]* ]]; then
        omega_lacks "$1 has to have a comma between two addresses"
      else
        omega_lacks "$1 has to be an address such as https://futureagi.example.com"
      fi
      continue
    fi
    host=${BASH_REMATCH[1]}
    rest=${BASH_REMATCH[2]:-}
    if [[ "$1" == OMEGA_ALLOWED_ORIGINS && -n "$rest" && "$rest" != / ]]; then
      omega_lacks "$1 has to be an address without a path, such as https://futureagi.example.com"
    elif [[ "$1" != OMEGA_ALLOWED_ORIGINS ]] && [[ "$host" == *@* || "$rest" =~ [?#]. ]]; then
      omega_lacks "$1 has to be an address without a user name, \`?\` or \`#\`"
    fi
    host=${host##*@}
    if [[ -z "$host" || "$host" == :* || "$host" == *[\<\>^\|]* || "$host" == *%20* ]] \
       || [[ "${host%%:*}" =~ $ipv4 && ".${host%%:*}." =~ $above_255 ]]; then
      omega_misses "$1 has to be an address such as https://futureagi.example.com"
      continue
    fi
    port=${host##*]}
    if [[ "$port" == *:* ]]; then port=${port##*:}; else port=""; fi
    # Without the zeros in front.
    port=${port#"${port%%[!0]*}"}
    if [[ "$port" == *[!0-9]* ]]; then
      omega_misses "$1 has a port that is not a number"
    elif [[ -n "$port" ]] && (( ${#port} > 5 || port > 65535 )); then
      omega_lacks "$1 has a port above 65535"
    fi
    if [[ "$address" == http://* && "$host" != \[::1\]* && "$listed" != *" ${host%%:*} "* ]]; then
      omega_lacks "$1 has plain http to another machine. Use https, or add ${host%%:*} to OMEGA_GATEWAY_LOCAL_HOSTS in .env"
    fi
  done
}

# JSON text without what may differ between two spellings of one key: spaces,
# `\/` for `/`, and the two alphabets of base64.
omega_squeeze() { tr -d '[:space:]\\' | tr '+/' '-_'; }

# Sets OMEGA_PATH to the key file VAR names. Fails for one nobody can read here:
# Docker may read it, and the key copy looks again.
omega_key_file() { # VAR
  omega_read_again "$1" && omega_path "$OMEGA_VALUE" && [[ -s "$OMEGA_PATH" && -r "$OMEGA_PATH" ]]
}

# Whether the key file VAR names has a key with FIELD (its name, or a public
# half) equal to one of the VALUEs. A file nobody can read here passes, and so
# does one that writes signs as \uXXXX: the text in it cannot be compared.
omega_file_has_key() { # VAR FIELD VALUE...
  local field=$2 value wanted=""
  if ! omega_key_file "$1"; then return 0; fi
  shift 2
  for value in "$@"; do
    value=$(printf '%s' "$value" | omega_squeeze)
    # Some tools leave the `=` at the end of base64.
    wanted+="\"$field\":\"$value\""$'\n'"\"$field\":\"$value="
    wanted+=$'\n'
  done
  if omega_squeeze <"$OMEGA_PATH" | grep -cF -e "${wanted%$'\n'}" >/dev/null; then return 0; fi
  grep -c '\\u[0-9A-Fa-f]' "$OMEGA_PATH" >/dev/null || return 1
  warn "  A key file writes signs as \\uXXXX, so the installer cannot check the \"$field\" in it"
}

# The public half of the private key in FILE, as a JWKS writes it, in
# OMEGA_PUBLIC_HALF: a few tools put a zero in front of it. Fails for a file
# that openssl cannot read as an RSA key without a password.
omega_public_half() { # FILE
  local modulus lead
  OMEGA_PUBLIC_HALF=()
  modulus=$(openssl rsa -in "$1" -passin pass: -noout -modulus 2>/dev/null </dev/null) || return 1
  modulus=${modulus#Modulus=}
  [[ "$modulus" =~ ^([0-9A-Fa-f]{2})+$ ]] || return 1
  for lead in "" 00; do
    # shellcheck disable=SC2059
    OMEGA_PUBLIC_HALF+=("$(printf "$(printf '%s' "$lead$modulus" | sed 's/../\\x&/g')" | openssl base64 -A | tr '+/' '-_' | tr -d '=')")
  done
}

# Whether FILE is known to be another kind of key, or one with a password. An
# openssl that does not start, or an old one that stumbles over the first signs of
# the file, knows nothing: Omega reads the key without it, so that is only said.
omega_is_no_plain_rsa_key() { # FILE
  local other
  if grep -c ENCRYPTED "$1" >/dev/null; then return 0; fi
  # The text of an RSA key has a modulus, that of every other kind this line.
  other=$(openssl pkey -in "$1" -passin pass: -noout -text 2>/dev/null </dev/null | grep -c '^pub:' || true)
  if [[ "$other" == 1 ]]; then return 0; fi
  warn "  openssl on this machine cannot read the file of OMEGA_ISSUER_PRIVATE_KEY_PATH, so the installer cannot check the key"
  return 1
}

# Sets OMEGA_KEY_FAULTS to what does not fit in the key files .env names. The
# key copy finds the same at the start, but .env is changed by then.
omega_check_keys() {
  local private
  OMEGA_KEY_FAULTS=()
  if omega_read_again OMEGA_GATEWAY_HOST_EVENTS_KEY_ID selfhost-1 \
     && ! omega_file_has_key OMEGA_HOST_EVENTS_SECRETS_FILE keyId "$OMEGA_VALUE"; then
    OMEGA_KEY_FAULTS+=("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID (default: selfhost-1) names no key in the file of OMEGA_HOST_EVENTS_SECRETS_FILE. Set it to the \"keyId\" of a key there")
  fi
  # The fields only a private or a shared key has.
  if omega_key_file OMEGA_ASSERTION_JWKS_FILE \
     && omega_squeeze <"$OMEGA_PATH" | grep -cE '"(d|p|q|dp|dq|qi|k)":"[^"]' >/dev/null; then
    OMEGA_KEY_FAULTS+=("the file of OMEGA_ASSERTION_JWKS_FILE holds a private key. Leave only the public half in it")
  fi
  # Without a private key here, Future AGI has none or gets it another way.
  if ! omega_read_again OMEGA_ISSUER_PRIVATE_KEY_PATH || ! omega_path "$OMEGA_VALUE"; then return 0; fi
  private=$OMEGA_PATH
  if ! omega_public_half "$private" && omega_key_file OMEGA_ISSUER_PRIVATE_KEY_PATH && omega_is_no_plain_rsa_key "$private"; then
    OMEGA_KEY_FAULTS+=("the file of OMEGA_ISSUER_PRIVATE_KEY_PATH is not an RSA private key without a password")
  elif (( ${#OMEGA_PUBLIC_HALF[@]} > 0 )) && ! omega_file_has_key OMEGA_ASSERTION_JWKS_FILE n "${OMEGA_PUBLIC_HALF[@]}"; then
    OMEGA_KEY_FAULTS+=("the files of OMEGA_ISSUER_PRIVATE_KEY_PATH and OMEGA_ASSERTION_JWKS_FILE are not the two halves of one key")
  elif omega_read_again OMEGA_SQUAD_DELEGATION_KEY_ID selfhost-1 \
     && ! omega_file_has_key OMEGA_ASSERTION_JWKS_FILE kid "$OMEGA_VALUE"; then
    OMEGA_KEY_FAULTS+=("OMEGA_SQUAD_DELEGATION_KEY_ID (default: selfhost-1) names no key in the file of OMEGA_ASSERTION_JWKS_FILE. Set it to the \"kid\" of the key there")
  fi
}

# Whether Future AGI may get its signing key in a way the installer does not
# look into: a setting for it, or an override file in the stack that has one.
omega_signs_with_own_key() {
  local files override
  if [[ -n "$(compose_env_value OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE "")" ]]; then return 0; fi
  files=$(compose_env_value COMPOSE_FILE "")
  if [[ ! -f docker-compose.override.yml ]] || [[ -n "$files" && "$files" != *docker-compose.override.yml* ]]; then return 1; fi
  override=$(sed -E 's/(^|[[:space:]])#.*//' docker-compose.override.yml)
  if grep -q OMEGA_SQUAD_DELEGATION_PRIVATE_KEY <<<"$override"; then return 0; fi
  grep -q env_file <<<"$override" || return 1
  warn "  OMEGA_ISSUER_PRIVATE_KEY_PATH is empty. If no env_file of docker-compose.override.yml gives Future AGI a signing key, nobody can open Omega"
}

# Compose takes COMPOSE_FILE and COMPOSE_PROFILES from the shell before the ones
# in .env, where --with-omega writes: Omega, or a part of it, would not be in the
# stack it starts. A run without that option only says so.
omega_check_shell() {
  local item profile profiles recorded missing=""
  local -a found=()
  recorded=$(env_value COMPOSE_FILE "")
  if (( WITH_OMEGA == 1 )); then
    profiles=$(omega_profiles)
  else
    if [[ "$recorded" != *deploy/docker-compose.omega.* ]]; then return 0; fi
    profiles=$(env_value COMPOSE_PROFILES "" | tr ',' '\n' | grep '^omega' || true)
    if [[ -z "$profiles" ]]; then return 0; fi
  fi
  if [[ -n "${COMPOSE_FILE+set}" && "$COMPOSE_FILE" != *deploy/docker-compose.omega.* ]]; then
    found+=("COMPOSE_FILE is set in your shell, without Omega's overlay, and wins over the one in .env. $(omega_own_files "$recorded")Run: unset COMPOSE_FILE")
  fi
  if [[ -n "${COMPOSE_PROFILES+set}" ]]; then
    while IFS= read -r profile; do
      if ! omega_profile_is_on "$profile"; then missing+="${missing:+, }$profile"; fi
    done <<<"$profiles"
    if [[ -n "$missing" ]]; then
      found+=("COMPOSE_PROFILES is set in your shell, without $missing, and wins over the one in .env. Run: unset COMPOSE_PROFILES")
    fi
  fi
  for item in ${found[@]+"${found[@]}"}; do
    if (( WITH_OMEGA == 1 )); then omega_lacks "$item"; else warn "Omega, or a part of it, is not in the stack of this run: $item"; fi
  done
}

# What to do first when the shell's COMPOSE_FILE names files that .env, whose
# COMPOSE_FILE is RECORDED, does not: without the shell's they would be left out.
omega_own_files() { # RECORDED
  local file separator own=""
  local -a listed=()
  separator=$(compose_env_value COMPOSE_PATH_SEPARATOR ":")
  IFS="$separator" read -ra listed <<<"$COMPOSE_FILE"
  for file in ${listed[@]+"${listed[@]}"}; do
    case "${file##*/}" in
      docker-compose.yml | docker-compose.distributed.yml) continue ;;
      # The installer takes it along itself while .env names no files.
      docker-compose.override.yml) if [[ -z "$1" ]]; then continue; fi ;;
    esac
    if [[ "$separator$1$separator" != *"$separator$file$separator"* ]]; then own+="$separator$file"; fi
  done
  if [[ -z "$own" ]]; then return 0; fi
  if [[ -n "$1" ]]; then own="$1$own"; else own="$COMPOSE_FILE"; fi
  printf '%s' "It names files .env does not: to keep them, first set COMPOSE_FILE=$own in .env. "
}

# The private key and the public keys belong together: the installer makes
# both or neither.
omega_keys_have_to_be_made() {
  [[ -z "$(compose_env_value OMEGA_HOST_EVENTS_SECRETS_FILE "")" \
     || -z "$(compose_env_value OMEGA_GATEWAY_ROUTE_POLICY_FILE "")" \
     || -z "$(compose_env_value OMEGA_ASSERTION_JWKS_FILE "")" ]]
}

# Everything Omega needs, checked in one go and before .env changes.
omega_check() {
  local var item public private issuer='^https://[^/@?#[:space:]]+(/[^?#[:space:]]*)?$'
  step "Checking what Omega needs"
  OMEGA_MISSING=()

  if omega_runs_own_server; then
    omega_check_image OMEGA_EE_IMAGE futureagi/omega-ee:local "Omega EE server" \
      "docker build -f deploy/Dockerfile -t futureagi/omega-ee:local ."
  else
    ok "  Omega EE server: your own (OMEGA_REMOTE_BASE_URL)"
  fi
  if omega_runs_console_bundle; then
    omega_check_image OMEGA_CONSOLE_STATIC_IMAGE futureagi/omega-console-static:local "Omega Console files" \
      "docker build --target console-static -f deploy/Dockerfile -t futureagi/omega-console-static:local ."
  elif omega_read OMEGA_CONSOLE_STATIC_DIR; then
    if [[ -z "$OMEGA_VALUE" ]]; then
      warn "  Omega Console files: neither the omega-console-bundle profile nor OMEGA_CONSOLE_STATIC_DIR is set, so the Console page stays empty"
    elif ! omega_path "$OMEGA_VALUE"; then
      omega_lacks "OMEGA_CONSOLE_STATIC_DIR has to be an absolute path, or one that starts with ./"
    elif [[ -s "$OMEGA_PATH/console.html" || -s "$OMEGA_PATH/index.html" ]]; then
      ok "  Omega Console files: $OMEGA_PATH"
    else
      omega_lacks "OMEGA_CONSOLE_STATIC_DIR does not name a folder with the Console's console.html"
    fi
  fi

  omega_check_app
  omega_check_shell
  for var in "${OMEGA_FILE_SETTINGS[@]}"; do omega_check_file "$var"; done
  # Half a pair of your own: nobody could open Omega.
  public=$(compose_env_value OMEGA_ASSERTION_JWKS_FILE "")
  private=$(compose_env_value OMEGA_ISSUER_PRIVATE_KEY_PATH "")
  if [[ -n "$public" && -z "$private" ]] && ! omega_signs_with_own_key; then
    item="OMEGA_ISSUER_PRIVATE_KEY_PATH is empty. Set it to the private key of the public keys in OMEGA_ASSERTION_JWKS_FILE"
    # An Omega EE elsewhere trusts the public keys it was given.
    if omega_runs_own_server; then item+=", or empty both and the installer makes a pair"; fi
    # An install that ran like this may go on: Future AGI works without it.
    omega_misses "$item"
  elif [[ -z "$public" && -n "$private" ]]; then
    omega_lacks "OMEGA_ASSERTION_JWKS_FILE is empty. Set it to the public keys (JWKS) of the key in OMEGA_ISSUER_PRIVATE_KEY_PATH, or empty both and the installer makes a pair"
  fi
  omega_check_keys
  for item in ${OMEGA_KEY_FAULTS[@]+"${OMEGA_KEY_FAULTS[@]}"}; do
    omega_misses "$item"
  done
  omega_check_local_hosts
  omega_check_address OMEGA_ALLOWED_ORIGINS
  omega_check_address OMEGA_REMOTE_BASE_URL
  if omega_read OMEGA_ASSERTION_ISSUER https://localhost/omega; then
    if [[ "$OMEGA_VALUE" != https://?* ]]; then
      omega_lacks "OMEGA_ASSERTION_ISSUER has to start with https://"
    elif [[ ! "$OMEGA_VALUE" =~ $issuer ]]; then
      omega_misses "OMEGA_ASSERTION_ISSUER has to be an address without spaces, a user name, \`?\` or \`#\`"
    fi
  fi
  if omega_keys_have_to_be_made && ! command -v openssl >/dev/null 2>&1; then
    omega_lacks "openssl, which makes the key files, is not installed"
  fi

  if (( ${#OMEGA_MISSING[@]} == 0 )); then
    ok "Omega can be added"
    return 0
  fi
  warn "Omega cannot be added yet. What is missing:"
  for item in "${OMEGA_MISSING[@]}"; do say "    • $item"; done
  say "  Where each one comes from: $OMEGA_GUIDE."
  if (( FORCE == 1 )); then
    warn "Going on without the ${#OMEGA_MISSING[@]} item(s) above, because of --force. Omega may not start."
    return 0
  fi
  preflight_fail "Nothing was changed: .env is as it was, and Future AGI runs as before. Put the ${#OMEGA_MISSING[@]} item(s) above in place, then re-run $(install_retry_command)"
}

# Makes the key files .env does not name yet. The new settings are exported,
# so Compose can read the stack at once, and written by omega_record_settings.
omega_prepare_keys() {
  local lines line public secrets fault known file
  if ! omega_keys_have_to_be_made; then return 0; fi
  public=$(compose_env_value OMEGA_ASSERTION_JWKS_FILE "")
  secrets=$(compose_env_value OMEGA_HOST_EVENTS_SECRETS_FILE "")
  for file in host-events-secrets.json issuer.pem issuer.jwks.json; do
    file=".futureagi-omega/$file"
    if [[ ! -e "$file" ]]; then OMEGA_KEY_FILES_MADE+=("$file"); fi
  done
  lines=$(./services/omega-gateway/scripts/init-keys.sh) \
    || omega_refuse "Could not make Omega's key files (the line above says why)."
  while IFS= read -r line; do
    if [[ -n "$(compose_env_value "${line%%=*}" "")" ]]; then continue; fi
    # Not the new private key next to public keys of your own, nor the name of
    # a new key for a file of yours.
    case "$line" in
      OMEGA_ISSUER_PRIVATE_KEY_PATH=* | OMEGA_SQUAD_DELEGATION_KEY_ID=*) if [[ -n "$public" ]]; then continue; fi ;;
      OMEGA_GATEWAY_HOST_EVENTS_KEY_ID=*) if [[ -n "$secrets" ]]; then continue; fi ;;
    esac
    OMEGA_NEW_SETTINGS+=("$line")
    export "${line%%=*}=${line#*=}"
  done <<<"$lines"
  ok "Omega's key files are in .futureagi-omega (keep them private and in your backups)"
  # A name .env already had may be the name of another key.
  known="${OMEGA_KEY_FAULTS[*]-}"
  omega_check_keys
  for fault in ${OMEGA_KEY_FAULTS[@]+"${OMEGA_KEY_FAULTS[@]}"}; do
    if [[ "$known" == *"$fault"* ]]; then continue; fi
    if [[ "$fault" == OMEGA_* ]]; then
      fault="${fault%% *} names another key than the one in Omega's new key files. Take it out of .env"
    fi
    omega_stop "$fault."
  done
}

# What a run that adds Omega goes back to when it cannot: .env as it was, and
# none of the key files it made. Kept in memory: a copy on disk would hold every
# secret of .env, and a killed run would leave it there. OMEGA_ENV_WRITTEN is
# .env as this run wrote it last: a build takes minutes, and what somebody else
# changes in .env meanwhile is not taken away.
OMEGA_CAN_GO_BACK=0
OMEGA_ENV_BEFORE=""
OMEGA_ENV_WRITTEN=""
OMEGA_ENV_LINK=""
OMEGA_KEY_FILES_MADE=()
omega_remember_env() {
  if (( WITH_OMEGA == 0 )); then return 0; fi
  if [[ -L .env ]]; then OMEGA_ENV_LINK=$(readlink .env); fi
  # The x keeps the empty lines at the end.
  if [[ -f .env ]]; then OMEGA_ENV_BEFORE=$(cat .env; printf x); fi
  OMEGA_CAN_GO_BACK=1
}
omega_put_back() {
  local file
  if (( OMEGA_CAN_GO_BACK == 0 )); then return 0; fi
  OMEGA_CAN_GO_BACK=0
  if [[ -n "$OMEGA_ENV_LINK" ]]; then
    # The first write of the installer puts a file where the link was.
    rm -f -- .env
    ln -s -- "$OMEGA_ENV_LINK" .env
  elif [[ -n "$OMEGA_ENV_BEFORE" ]]; then
    file=$(mktemp .env.tmp.XXXXXX)
    if ! { printf '%s' "${OMEGA_ENV_BEFORE%x}" > "$file" && mv -- "$file" .env; }; then
      rm -f -- "$file"
      die "Could not put .env back (is the disk full?). It lists Omega now: take the Omega overlay out of COMPOSE_FILE."
    fi
  else
    # This run made it.
    rm -f -- .env
  fi
  for file in ${OMEGA_KEY_FILES_MADE[@]+"${OMEGA_KEY_FILES_MADE[@]}"}; do rm -f -- "$file"; done
  # Only when nothing else is in it.
  rmdir .futureagi-omega 2>/dev/null || true
}

# Stops a run that cannot add Omega. With --force, and in a run without
# --with-omega, it goes on: Future AGI may work without Omega.
omega_stop() { # REASON [WHAT IS LEFT]
  if (( WITH_OMEGA == 0 || FORCE == 1 )); then
    warn "$1 Omega may not start."
  else
    omega_refuse "$@"
  fi
}

omega_refuse() { # REASON [WHAT IS LEFT]
  omega_put_back
  die "$1 ${2:-.env and what runs are as they were.} Then re-run $(install_retry_command)"
}

# Between the first write of Omega's settings and the start of the stack a run
# that ends for any reason goes back too: Ctrl-C, a failed build or pull.
# omega_keep ends this.
omega_go_back_on_exit() {
  local signal
  if (( WITH_OMEGA == 0 )); then return 0; fi
  trap omega_undo_run EXIT
  for signal in INT TERM HUP; do
    # shellcheck disable=SC2064
    trap "omega_undo_run; omega_show_typing; trap - EXIT INT TERM HUP; kill -s $signal \$\$" "$signal"
  done
}

# Bash turns the terminal's echo back on when a signal ends a hidden question
# (the password), but not when that signal has a trap.
omega_show_typing() {
  if [[ -t 0 ]]; then (trap '' TTOU; stty echo) 2>/dev/null || true; fi
}

omega_undo_run() {
  if (( OMEGA_CAN_GO_BACK == 0 )); then return 0; fi
  if [[ -n "$OMEGA_ENV_WRITTEN" ]] && ! omega_env_is_as_written; then
    OMEGA_CAN_GO_BACK=0
    warn "Nothing was started. .env was changed while the installer ran, so it stays as it is now and lists Omega. $OMEGA_TAKE_OUT"
    return 0
  fi
  omega_put_back
  warn "Nothing was started, and .env is as it was before this run."
}

omega_env_is_as_written() {
  [[ "$(cat .env 2>/dev/null; printf x)" == "$OMEGA_ENV_WRITTEN" ]]
}

# Runs COMMAND, which writes .env, after the check of the stack.
omega_writes_env() { # COMMAND...
  local ours=1
  if (( OMEGA_CAN_GO_BACK == 1 )) && ! omega_env_is_as_written; then ours=0; fi
  "$@"
  # One that somebody else changed stays unlike what is remembered.
  if (( OMEGA_CAN_GO_BACK == 1 && ours == 1 )); then OMEGA_ENV_WRITTEN=$(cat .env; printf x); fi
}

# Puts the name of a setting where TEXT has its VALUE. Between two signs no
# message holds, so omega_said can tell the name from what Compose wrote.
omega_hide_value() { # TEXT NAME VALUE
  local value=$3
  while [[ "$value" == *[[:space:]][[:space:]]* ]]; do value=${value/[[:space:]][[:space:]]/ }; done
  if (( ${#value} < 6 )); then printf '%s' "$1"; return 0; fi
  printf '%s' "${1//"$value"/$'\001'$2$'\002'}"
}

# What Compose said, in one line, without the values of .env and of the shell in
# it: one can be a password in the wrong place.
omega_said() { # TEXT
  local text line name value rest
  local entry='^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*[=:][[:space:]]*(.*)$'
  local secret='KEY|SECRET|PASS|TOKEN|CREDENTIAL|AUTH|DSN' named='^(COMPOSE_.*|.*_(FILE|PATH|DIR))$'
  text=$(grep -v 'level=warning' <<<"$1" | tr -s '[:space:]' ' ' || true)
  text=${text# }
  text=${text% }
  # Of a line it cannot read, Compose repeats a part.
  if [[ "$text" =~ ^(.*\.env:\ line\ [0-9]+): ]]; then text="${BASH_REMATCH[1]} cannot be read"; fi
  while IFS= read -r line; do
    if [[ ! "$line" =~ $entry ]]; then continue; fi
    name=${BASH_REMATCH[2]} value=${BASH_REMATCH[3]}
    # Names of files are what the message is about.
    if [[ "$name" =~ $named ]]; then continue; fi
    if [[ ! "$name" =~ $secret ]] && (( ${#value} < 16 )); then continue; fi
    if [[ "$value" == *\\* ]]; then
      value=$(env_value "$name")
    elif [[ "$value" == [\"\']* ]]; then
      # In quotes a # is a part of it.
      rest=${value:0:1}
      value=${value:1}
      value=${value%%"$rest"*}
    else
      value=${value%% #*}
    fi
    text=$(omega_hide_value "$text" "$name" "$value")
  done < .env
  while IFS= read -r name; do
    value=${!name}
    if [[ "$name" =~ $named ]]; then continue; fi
    # PATH, PWD and the like are what a message is about, too.
    if [[ ! "$name" =~ $secret ]] && { (( ${#value} < 16 )) || [[ "$value" == */* ]]; }; then continue; fi
    text=$(omega_hide_value "$text" "$name" "$value")
  done < <(compgen -e)
  # After these words Compose repeats the value itself, or only a part of it.
  if [[ "$text" =~ (invalid\ [^\":]+):\ (.*)$ ]]; then
    rest=${BASH_REMATCH[0]} name=${BASH_REMATCH[1]} value=${BASH_REMATCH[2]}
    # A whole value has its name there by now.
    if [[ "$value" != $'\001'*$'\002' || "$value" == *$'\002'?* ]]; then text="${text%"$rest"}$name (its value is not shown here, \`$DC config --quiet\` shows it)"; fi
  fi
  text=$(sed -E '/invalid project name/!s/(parsing|invalid [a-z ]+) "([^"\\]|\\.)*"/\1 (a value that is not shown here)/g' <<<"$text")
  text=${text//$'\001'/(the value of }
  text=${text//$'\002'/)}
  printf '%s' "${text:0:600}"
}

# Compose reads the whole stack with .env as this run leaves it, before anything
# starts. When it cannot, every later command of the customer would fail too, so
# --force does not help then. With --no-up the customer may still fill in .env:
# a value or an env_file that is missing is only named then.
omega_check_stack() {
  local said shell="" left="" open='(required variable [A-Za-z0-9_]+ is missing a value|env file .* not found)'
  if (( WITH_OMEGA == 0 )); then return 0; fi
  if (( WIPE_VOLS == 1 )); then left=".env is as it was. The old volumes are wiped, as you asked."; fi
  if [[ -n "${COMPOSE_FILE+set}" ]]; then shell=" COMPOSE_FILE is set in your shell and wins over the one in .env."; fi
  if ! said=$($DC config --quiet 2>&1 >/dev/null); then
    said=$(omega_said "$said")
    if (( NO_UP == 1 )) && [[ "$said" =~ $open ]]; then
      warn "Before you start the stack: ${said}."
      return 0
    fi
    # With Omega in the list the setting is written as plain text.
    if [[ -z "$shell" ]] && omega_read_again COMPOSE_FILE && [[ "$OMEGA_VALUE" == *\$* ]]; then
      shell=" COMPOSE_FILE in .env has a variable: write the full path instead, then Omega can be added to it."
    fi
    omega_refuse "Docker Compose cannot read the stack with Omega in it. It says: ${said:-nothing}.$shell Put that right." "$left"
  fi
  # Compose v1 cannot print it, and one the installer cannot read is no fault.
  if compose_state_render && [[ "$COMPOSE_RENDER" != *$'\n'"S omega-gateway "* ]]; then
    omega_stop "The stack Docker Compose reads has no omega-gateway service, although Omega's overlay and profile are on. Look for omega-gateway in your own Compose files.$shell" "$left"
  fi
  OMEGA_ENV_WRITTEN=$(cat .env; printf x)
}

# From here on what this run wrote stays: containers and volumes are made with
# the passwords in it.
omega_keep() {
  if (( WITH_OMEGA == 0 )); then return 0; fi
  if [[ "$OMEGA_ENV_BEFORE" != *docker-compose.omega.* ]]; then
    say "  ${DIM}.env lists Omega from here on. $OMEGA_TAKE_OUT${RESET}"
  fi
  OMEGA_CAN_GO_BACK=0
  OMEGA_ENV_BEFORE=""
  OMEGA_ENV_WRITTEN=""
  trap - EXIT INT TERM HUP
}

omega_record_settings() {
  local line
  for line in ${OMEGA_NEW_SETTINGS[@]+"${OMEGA_NEW_SETTINGS[@]}"}; do
    set_env_var "${line%%=*}" "${line#*=}"
    # Compose reads it from .env now, in this run as in every later one.
    unset "${line%%=*}"
  done
  OMEGA_NEW_SETTINGS=()
  # The bundled server's own keys. A server of yours brings its own.
  if omega_runs_own_server; then
    fill_secret OMEGA_OS_API_KEY gen_secret
    fill_secret OMEGA_EE_INTERNAL_TOKEN gen_secret
  fi
}

# The reason SERVICE gave last: the last line of its log that says what is
# wrong, else the last line that is not a part of a stack trace.
omega_last_reason() { # SERVICE
  $DC logs --no-color --no-log-prefix --tail 60 "$1" 2>/dev/null </dev/null \
    | awk '
        { gsub(/\033\[[0-9;]*[A-Za-z]/, ""); gsub(/[[:cntrl:]]/, " "); sub(/^ +/, "") }
        /^$/ || /^at / || /^[{}^]+,?$/ || /^Node\.js v/ || /^(path|code|errno|syscall): / { next }
        { last = $0 }
        /rror: |[Rr]efus|[Rr]equired| has to | has no | does not / { reason = $0 }
        END { print substr(reason != "" ? reason : last, 1, 400) }' || true
}

# One look at Omega's containers. Sets OMEGA_STATE to ready, waiting or down.
omega_look() {
  local service status code restarts health answer
  local -a wanted=(omega-keys-init)
  OMEGA_STATE=waiting
  OMEGA_SERVICE=""
  if omega_profile_is_on omega-ee; then wanted+=(omega-ee); fi
  wanted+=(omega-gateway)
  for service in "${wanted[@]}"; do
    IFS='|' read -r _ status code restarts health _ <<<"$(compose_service_snapshot "$service")"
    if [[ "$service" == omega-keys-init ]]; then
      if [[ "$status" == exited && "$code" == 0 ]]; then continue; fi
      OMEGA_PROBLEM="omega-keys-init did not finish (it is $status, exit code $code)"
      if [[ "$status" == exited ]]; then
        OMEGA_STATE=down
        OMEGA_SERVICE=$service
      fi
      return 0
    fi
    if [[ "$status" == running && "$health" == healthy ]]; then continue; fi
    OMEGA_PROBLEM="$service is $status"
    if [[ "$status" == running ]]; then OMEGA_PROBLEM="$service is $health"; fi
    if [[ "$restarts" =~ ^[0-9]+$ ]] && (( restarts > 0 )); then
      OMEGA_PROBLEM="$service keeps stopping ($restarts restarts"
      # Docker says 0 while the container is up between two stops.
      if [[ "$code" != 0 ]]; then OMEGA_PROBLEM+=", exit code $code"; fi
      OMEGA_PROBLEM+=")"
      OMEGA_SERVICE=$service
      if (( restarts >= 3 )); then OMEGA_STATE=down; fi
    fi
    return 0
  done
  # The gateway's own check of Omega EE and of Future AGI's sign-in.
  answer=$($DC exec -T omega-gateway node -e \
    "fetch('http://127.0.0.1:8088/readyz').then(r=>r.text()).then(t=>console.log(t)).catch(()=>{})" \
    2>/dev/null </dev/null || true)
  if [[ "$answer" == *'"ready":true'* ]]; then
    OMEGA_STATE=ready
    OMEGA_PROBLEM=""
  else
    OMEGA_PROBLEM="omega-gateway does not reach everything it needs: ${answer:-no answer}"
    if [[ "$answer" == *'"exchange":"fail"'* ]]; then
      OMEGA_PROBLEM+=" (exchange is Future AGI's sign-in for Omega; a release older than this checkout may not have it)"
    fi
  fi
}

# Whether Future AGI itself runs after a Distributed `up` that failed: Compose
# waits there for every service, Omega's included. Gives it SECONDS.
omega_is_all_that_failed() { # SECONDS
  local deadline service status health
  if ! omega_is_selected; then return 1; fi
  deadline=$(( $(date +%s) + $1 ))
  for service in backend worker frontend; do
    while :; do
      IFS='|' read -r _ status _ _ health _ <<<"$(compose_service_snapshot "$service")"
      if [[ "$status" == running && ( "$health" == healthy || "$health" == none ) ]]; then break; fi
      if [[ "$status" != running || "$health" == unhealthy ]] || (( $(date +%s) >= deadline )); then return 1; fi
      sleep 5
    done
  done
  omega_look
  [[ "$OMEGA_STATE" != ready ]]
}

# Future AGI is up; now the same for Omega. Never stops the install: the
# summary says what is wrong and the installer then exits 1.
omega_wait_ready() { # TIMEOUT_SECONDS
  local deadline reason=""
  step "Waiting for Omega to become ready"
  deadline=$(( $(date +%s) + $1 ))
  while :; do
    omega_look
    if [[ "$OMEGA_STATE" == ready ]]; then
      ok "Omega is ready"
      omega_read_note
      if [[ -n "$OMEGA_NOTE" ]]; then warn "$OMEGA_NOTE"; fi
      return 0
    fi
    if [[ "$OMEGA_STATE" == down ]] || (( $(date +%s) >= deadline )); then break; fi
    sleep 5
  done
  OMEGA_STATE=down
  if [[ -n "$OMEGA_SERVICE" ]]; then
    reason=$(omega_last_reason "$OMEGA_SERVICE")
    if [[ -n "$reason" ]]; then OMEGA_PROBLEM+=". It says: $reason"; fi
  else
    # Both sides run and do not fit together: the key copy may know why.
    omega_read_note
    if [[ -n "$OMEGA_NOTE" ]]; then OMEGA_PROBLEM+=". omega-keys-init says: $OMEGA_NOTE"; fi
  fi
  warn "Omega is not running: $OMEGA_PROBLEM"
}

# Sets OMEGA_NOTE to what the key copy said when it could give out the keys and
# yet something does not work. Its last line is of this start: it always ends
# with one.
omega_read_note() {
  OMEGA_NOTE=$($DC logs --no-color --no-log-prefix --tail 1 omega-keys-init 2>/dev/null </dev/null || true)
  # The second one is for an Omega nobody can open: when it is ready, they can.
  if [[ "$OMEGA_NOTE" == "The key files are in place." ]] \
     || [[ "$OMEGA_STATE" == ready && "$OMEGA_NOTE" == "If you give Future AGI a signing key"* ]]; then
    OMEGA_NOTE=""
  fi
}

# Omega's part of the closing summary.
omega_summary() { # UI_URL
  say ""
  if [[ "$OMEGA_STATE" != ready ]]; then
    say "  ${BOLD}${YELLOW}Omega is not running (ACTION REQUIRED)${RESET}"
    say "     ${OMEGA_PROBLEM}"
    say "     See why:  ${BOLD}$DC logs --tail 50 omega-keys-init omega-ee omega-gateway${RESET}"
    say "     Then re-run ${BOLD}$(install_retry_command)${RESET}. Future AGI itself runs without it."
    return 0
  fi
  say "  ${BOLD}Omega${RESET}"
  say "     Console:  $1/dashboard/console"
  if [[ -n "$OMEGA_NOTE" ]]; then say "     ${YELLOW}${OMEGA_NOTE}${RESET}"; fi
  if omega_profile_is_on omega-ee && [[ -z "$(compose_env_value OMEGA_EE_ARGS "")" ]]; then
    say "     Chats need a model: set OMEGA_EE_ARGS in .env ($OMEGA_GUIDE)."
  fi
}

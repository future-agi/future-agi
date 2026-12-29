# shellcheck shell=bash
# Loads the code sandbox security profile (the AppArmor profile Docker starts
# the code-executor under) on a Linux host with AppArmor enabled. Sourced by
# bin/install after sandbox-host.sh; uses its say/ok/warn and
# sandbox_apparmor_profile. Also runs on its own, from the repo root, as the
# command to load the profile by hand:
#
#   sudo bash bin/lib/sandbox-profile.sh [-y] [--no-recreate]
#
# --no-recreate (before ./bin/update apply or deploy/setup.sh) loads the
# profile and leaves a running code-executor as it is: the update starts the
# release's code-executor under the profile, and recreating the running one
# from the release's compose files before that would pair them with the old
# image.
#
# The step checks that deploy/apparmor/fa-code-executor and
# deploy/seccomp/fa-code-executor.json are regular files whose raw bytes are
# the ones this checkout ships (each release SHA256SUMS, and in a git checkout
# also each blob at HEAD), installs the AppArmor profile as
# /etc/apparmor.d/fa-code-executor.dpkg-new from the file this (invoking) shell
# opened (install reads /dev/stdin: no privileged command is given the source
# path), checks that copy against the same sha256, renames it over
# /etc/apparmor.d/fa-code-executor (a copy that fails the check, a partial copy
# a failed install left and a stale copy an earlier run left are removed, and
# the profile already there stays), loads that copy
# (so the apparmor service loads it again at boot) and confirms the kernel
# lists it. A code-executor of this install that was already running under
# another profile is then recreated (only that service), since Docker applies
# a profile only when a container starts. It reads kernel.apparmor_restrict_unprivileged_userns and reports
# it; it never writes it, never loads any other profile and never changes
# anything else on the host.

# Relative to the repo root: bin/install has already cd'd there.
SANDBOX_PROFILE_FILE=deploy/apparmor/fa-code-executor
SANDBOX_PROFILE_FILE_ABI3=deploy/apparmor/fa-code-executor-abi3
# The checksums a release ships for deploy/apparmor; required in a git checkout
# too.
SANDBOX_PROFILE_SUMS=deploy/apparmor/SHA256SUMS
SANDBOX_SECCOMP_FILE=deploy/seccomp/fa-code-executor.json
# The checksums a release ships for deploy/seccomp; required in a git checkout
# too.
SANDBOX_SECCOMP_SUMS=deploy/seccomp/SHA256SUMS
# 1 only from --no-recreate when run on its own (never from the environment):
# a running code-executor is left as it is after the load.
SANDBOX_PROFILE_NO_RECREATE=0

# Where AppArmor keeps the profiles it loads at boot.
sandbox_profile_target() {
  printf '%s\n' "${SANDBOX_APPARMOR_D:-/etc/apparmor.d}/fa-code-executor"
}

# The command that loads the profile by hand, as an operator would type it.
sandbox_profile_command() {
  printf '%s\n' "sudo bash bin/lib/sandbox-profile.sh"
}

# Picks deploy/apparmor/fa-code-executor-abi3 when apparmor_parser is 3.x
# (or older), and deploy/apparmor/fa-code-executor on 4.x+.
sandbox_profile_source_for_parser() { # [PARSER]
  local parser="${1:-}" version major
  if [[ -n "$parser" ]]; then
    version="$("$parser" --version 2>/dev/null || true)"
    if [[ "$version" =~ ([0-9]+)\.[0-9]+ ]]; then
      major="${BASH_REMATCH[1]}"
      if (( major < 4 )); then
        printf '%s\n' "$SANDBOX_PROFILE_FILE_ABI3"
        return 0
      fi
    fi
  fi
  printf '%s\n' "$SANDBOX_PROFILE_FILE"
}

# The privileged commands the step runs, in order, each as typed by hand.
sandbox_profile_steps() { # [SOURCE_FILE]
  local source_file="${1:-$SANDBOX_PROFILE_FILE}" target
  target="$(sandbox_profile_target)"
  printf '%s\n' \
    "install -m0644 -o root -g root /dev/stdin $target.dpkg-new < $source_file" \
    "mv -f $target.dpkg-new $target" \
    "apparmor_parser -r -W $target"
}

# The path of apparmor_parser: PATH first, then the sbin directories a non-root
# PATH often leaves out. Prints nothing when it is not installed.
sandbox_profile_parser() {
  local found dir
  found="$(type -P apparmor_parser 2>/dev/null || true)"
  if [[ -n "$found" ]]; then
    printf '%s\n' "$found"
    return 0
  fi
  local IFS=:
  for dir in ${SANDBOX_APPARMOR_SBIN:-/usr/sbin:/sbin}; do
    if [[ -n "$dir" && -f "$dir/apparmor_parser" && -x "$dir/apparmor_parser" ]]; then
      printf '%s\n' "$dir/apparmor_parser"
      return 0
    fi
  done
  return 0
}

# The SHA-256 of FILE, or nothing when it cannot be read.
sandbox_profile_sha256() { # FILE
  local sum
  sum="$(sha256sum -- "$1" 2>/dev/null || true)"
  printf '%s' "${sum%% *}"
}

# The sha256 SUMS gives NAME (default: deploy/apparmor/SHA256SUMS and
# fa-code-executor), or nothing when the file or the line is missing.
sandbox_profile_sums_sha256() { # [SUMS] [NAME]
  local sums="${1:-$SANDBOX_PROFILE_SUMS}" name="${2:-fa-code-executor}" line want=""
  if [[ -f "$sums" && ! -L "$sums" && -r "$sums" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%$'\r'}"
      if [[ "$line" =~ ^([0-9a-f]{64})\ [\ *](.+)$ ]] && [[ "${BASH_REMATCH[2]}" == "$name" ]]; then
        want="${BASH_REMATCH[1]}"
      fi
    done < "$sums"
  fi
  printf '%s' "$want"
}

# Whether FILE is the file this checkout ships. The raw bytes of the file are
# hashed (sha256sum; no git filter or attribute applies) and must equal the
# line for its basename in SUMS, and in a git checkout also the raw bytes of
# its blob at HEAD (git cat-file blob: never hash-object, which would run a
# clean filter the repository configures, as root under sudo; safe.directory
# names this checkout, so it also works under sudo in a checkout another user
# owns). Prints one line saying which and returns 0 when it matches; prints why
# and returns 1 when it does not or cannot be checked. A symbolic link or
# anything but a regular file is refused.
sandbox_profile_verify_file() { # FILE SUMS
  local file="$1" sums="$2" name here blob want actual head_sum
  name="${file##*/}"
  if [[ -L "$file" ]]; then
    printf '%s\n' "${file} is a symbolic link; only the regular file this checkout ships is loaded"
    return 1
  fi
  if [[ ! -f "$file" ]]; then
    printf '%s\n' "${file} is not a regular file; only the regular file this checkout ships is loaded"
    return 1
  fi
  actual="$(sandbox_profile_sha256 "$file")"
  if [[ -z "$actual" ]]; then
    printf '%s\n' "${file} cannot be read"
    return 1
  fi
  here="$(pwd -P)"
  if blob="$(git -c "safe.directory=$here" rev-parse --verify --quiet "HEAD:$file" 2>/dev/null)" \
    && [[ -n "$blob" ]]; then
    head_sum="$(git -c "safe.directory=$here" cat-file blob "$blob" 2>/dev/null | sha256sum 2>/dev/null || true)"
    head_sum="${head_sum%% *}"
    if [[ -z "$head_sum" || "$actual" != "$head_sum" ]]; then
      printf '%s\n' "${file} differs from its git blob at HEAD (${blob}); restore it with: git checkout -- ${file}"
      return 1
    fi
    if [[ ! -f "$sums" || -L "$sums" || ! -r "$sums" ]]; then
      printf '%s\n' "${file} cannot be checked: ${sums} is missing; restore it with: git checkout -- ${sums}"
      return 1
    fi
    want="$(sandbox_profile_sums_sha256 "$sums" "$name")"
    if [[ -z "$want" || "$actual" != "$want" ]]; then
      printf '%s\n' "${file} does not match the release's sha256 in ${sums}; restore both with: git checkout -- ${file} ${sums}"
      return 1
    fi
    printf '%s\n' "${file} matches its git blob at HEAD (${blob}) and the release's sha256 in ${sums} (${want})"
    return 0
  fi
  if [[ -f "$sums" && ! -L "$sums" && -r "$sums" ]]; then
    want="$(sandbox_profile_sums_sha256 "$sums" "$name")"
    if [[ -n "$want" && "$actual" == "$want" ]]; then
      printf '%s\n' "${file} matches the release's sha256 in ${sums} (${want})"
      return 0
    fi
    printf '%s\n' "${file} does not match the release's sha256 in ${sums}; use the file from the release"
    return 1
  fi
  printf '%s\n' "${file} cannot be checked: this is not a git checkout and ${sums} is missing"
  return 1
}

sandbox_profile_verify_source() { # [SOURCE_FILE]
  sandbox_profile_verify_file "${1:-$SANDBOX_PROFILE_FILE}" "$SANDBOX_PROFILE_SUMS"
}

sandbox_profile_verify_seccomp() {
  sandbox_profile_verify_file "$SANDBOX_SECCOMP_FILE" "$SANDBOX_SECCOMP_SUMS"
}

# Reports kernel.apparmor_restrict_unprivileged_userns as read; never writes it.
sandbox_profile_report_userns() {
  local file="${SANDBOX_USERNS_RESTRICT:-/proc/sys/kernel/apparmor_restrict_unprivileged_userns}" value=""
  if [[ -f "$file" && -r "$file" ]]; then
    value="$(cat -- "$file" 2>/dev/null || true)"
  fi
  if [[ -n "$value" ]]; then
    say "  kernel.apparmor_restrict_unprivileged_userns=${value} (read only; this step never changes it)"
  else
    say "  kernel.apparmor_restrict_unprivileged_userns: not present on this kernel (read only; this step never changes it)"
  fi
}

# The compose command this install uses: bin/install's $DC (docker compose or
# docker-compose), else docker compose (the plugin), else docker-compose (v1).
# Prints nothing when neither is available.
sandbox_profile_compose() {
  case "${DC:-}" in
    "docker compose" | docker-compose)
      printf '%s\n' "$DC"
      return 0
      ;;
  esac
  if docker compose version > /dev/null 2>&1; then
    printf '%s\n' "docker compose"
  elif [[ -n "$(type -P docker-compose 2>/dev/null || true)" ]]; then
    printf '%s\n' docker-compose
  fi
  return 0
}

# The command that recreates only the code-executor service, as typed by hand
# from the checkout with COMPOSE (default docker compose). Compose reads this
# install's project and files from .env, as for every command bin/install runs.
sandbox_profile_recreate_command() { # [COMPOSE]
  printf '%s\n' "${1:-docker compose} up -d --force-recreate --no-deps code-executor"
}

# The running code-executor containers of this install, one id per line: the
# containers Compose labels with this install's project (as bin/install finds
# its own, the name normalized as Compose writes it) and the code-executor
# service. Returns 1 when docker cannot list.
sandbox_profile_running_executors() {
  local project
  if declare -F compose_project_name > /dev/null; then
    project="$(compose_project_name)"
  else
    project="${COMPOSE_PROJECT_NAME:-futureagi}"
  fi
  # As Compose labels it: lower case, without characters outside a-z 0-9 _ -.
  project="$(printf '%s' "$project" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')"
  docker ps -q --filter "label=com.docker.compose.project=${project}" \
    --filter "label=com.docker.compose.service=code-executor" 2>/dev/null
}

# The AppArmor profile Docker started container ID under (empty: none).
sandbox_profile_container_profile() { # ID
  docker inspect -f '{{.AppArmorProfile}}' "$1" 2>/dev/null < /dev/null || true
}

# Run after fa-code-executor is confirmed loaded in enforce mode. Docker applies
# an AppArmor profile only when a container starts, so a code-executor of this
# install that was already running keeps what it started under. When one runs
# under anything but fa-code-executor, recreate only that service
# (--force-recreate --no-deps code-executor; never down, never -v, no other
# service), then report what it runs under now. Says what it found otherwise.
# Never fails the step: a failed recreate warns and prints the command to run
# by hand.
sandbox_profile_recreate_executor() {
  local ids id current="" profile unconfined=0 compose command rc=0 after="" seccomp_verified
  local -a compose_cmd=()
  if [[ "$SANDBOX_PROFILE_NO_RECREATE" == 1 ]]; then
    say "  Left any running code-executor as it is (--no-recreate): the next start of the stack, such as ./bin/update apply, starts it under fa-code-executor"
    return 0
  fi
  if [[ -z "$(type -P docker 2>/dev/null || true)" ]]; then
    say "  Docker is not available here, so no running code-executor was checked"
    return 0
  fi
  if ! ids="$(sandbox_profile_running_executors)"; then
    say "  Docker could not list containers here, so no running code-executor was checked"
    return 0
  fi
  if [[ -z "$ids" ]]; then
    say "  No code-executor of this install is running, so there is nothing to recreate"
    return 0
  fi
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    profile="$(sandbox_profile_container_profile "$id")"
    if [[ "$profile" != fa-code-executor ]]; then
      unconfined=1
      current="$profile"
    fi
  done <<<"$ids"
  if (( unconfined == 0 )); then
    ok "The running code-executor already runs under fa-code-executor; left as it is"
    return 0
  fi
  current="${current:-no AppArmor profile}"
  if ! seccomp_verified="$(sandbox_profile_verify_seccomp)"; then
    warn "Not recreating code-executor: ${seccomp_verified}"
    return 0
  fi
  compose="$(sandbox_profile_compose)"
  command="$(sandbox_profile_recreate_command "${compose:-docker compose}")"
  if [[ -z "$compose" ]]; then
    warn "The running code-executor runs under ${current}, not fa-code-executor, and neither docker compose nor docker-compose is available to recreate it. Recreate it by hand, from $(pwd -P):"
    warn "    ${command}"
    return 0
  fi
  say "  The running code-executor runs under ${current}, not fa-code-executor: Docker applies a profile only when a container starts. Recreating only code-executor."
  say "  Running: ${command}"
  read -r -a compose_cmd <<<"$compose"
  if "${compose_cmd[@]}" up -d --force-recreate --no-deps code-executor; then rc=0; else rc=$?; fi
  if (( rc != 0 )); then
    warn "Could not recreate code-executor (exit ${rc}); it still runs under ${current}, not fa-code-executor. Recreate it by hand, from $(pwd -P):"
    warn "    ${command}"
    return 0
  fi
  ids="$(sandbox_profile_running_executors || true)"
  after=""
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    profile="$(sandbox_profile_container_profile "$id")"
    if [[ "$profile" != fa-code-executor ]]; then
      after="${profile:-no AppArmor profile}"
      break
    fi
    after=fa-code-executor
  done <<<"$ids"
  if [[ "$after" == fa-code-executor ]]; then
    ok "code-executor recreated; it now runs under fa-code-executor"
  else
    warn "code-executor was recreated but runs under ${after:-nothing (it is not running)}, not fa-code-executor; see INSTALLATION.md › Code evals and the sandbox"
  fi
  return 0
}

# Run with the source open on stdin (the shell that runs the step opened it).
# Returns 0 when what is open is the regular file now at
# deploy/apparmor/fa-code-executor itself: the same device and inode as that
# path's lstat (stat without -L follows no final symbolic link). An open that
# followed a link swapped in after the check has another inode than the path's
# lstat (the link's own, or the file renamed back over it), so it is refused
# before anything reads it as root.
sandbox_profile_opened_is_source() { # [SOURCE_FILE]
  local source_file="${1:-$SANDBOX_PROFILE_FILE}" opened named
  [[ -f /dev/stdin ]] || return 1
  opened="$(stat -L -c '%d:%i' /dev/stdin 2>/dev/null || true)"
  named="$(stat -c '%d:%i:%F' -- "$source_file" 2>/dev/null || true)"
  [[ -n "$opened" && "$named" == "${opened}:regular file" ]]
}

# Removes STAGED as root (through the sudo command given, if any). Returns 0
# when it is gone; otherwise prints why (rm's own error) and returns 1.
sandbox_profile_remove_staged() { # STAGED [SUDO...]
  local staged="$1" err="" rc=0
  shift
  err="$("$@" rm -f -- "$staged" 2>&1)" || rc=$?
  if (( rc == 0 )) && [[ ! -e "$staged" && ! -L "$staged" ]]; then
    return 0
  fi
  err="${err//$'\n'/; }"
  if (( rc == 0 )); then
    printf '%s' "rm exited 0 but ${staged} is still there"
  else
    printf '%s' "${err:-rm exited ${rc}}"
  fi
  return 1
}

# While a copy is staged: INT, TERM or HUP removes ${SANDBOX_PROFILE_STAGING}
# (through the sudo command in SANDBOX_PROFILE_STAGING_SUDO, if any) before the
# signal stops the step as it would have, so an interrupted install leaves no
# partial copy in apparmor.d. sandbox_profile_end_staging puts back the traps
# that were there before.
sandbox_profile_on_signal() { # SIGNAL
  if [[ -n "${SANDBOX_PROFILE_STAGING:-}" ]]; then
    sandbox_profile_remove_staged "$SANDBOX_PROFILE_STAGING" ${SANDBOX_PROFILE_STAGING_SUDO[@]+"${SANDBOX_PROFILE_STAGING_SUDO[@]}"} > /dev/null || true
  fi
  SANDBOX_PROFILE_STAGING=""
  trap - "$1"
  kill -s "$1" "$$"
}
sandbox_profile_begin_staging() { # STAGED [SUDO...]
  SANDBOX_PROFILE_STAGING="$1"
  shift
  SANDBOX_PROFILE_STAGING_SUDO=("$@")
  SANDBOX_PROFILE_SAVED_TRAPS="$(trap -p INT TERM HUP)"
  trap 'sandbox_profile_on_signal INT' INT
  trap 'sandbox_profile_on_signal TERM' TERM
  trap 'sandbox_profile_on_signal HUP' HUP
}
sandbox_profile_end_staging() {
  SANDBOX_PROFILE_STAGING=""
  trap - INT TERM HUP
  eval "${SANDBOX_PROFILE_SAVED_TRAPS:-}"
  SANDBOX_PROFILE_SAVED_TRAPS=""
}

# Loads deploy/apparmor/fa-code-executor when this host needs it, and says why
# not otherwise. Never fails the install: a profile that is still not loaded is
# caught by the preflight check after this step.
#
# sudo asks for a password only where someone can answer it: stdin is a
# terminal and the install is interactive (no -y). Otherwise sudo -n, and on
# failure the step prints the command to run by hand and carries on.
install_sandbox_profile() { # SKIP NON_INTERACTIVE
  local skip="${1:-0}" non_interactive="${2:-0}" kernel enabled_file enabled profile parser source_file uid
  local command target staged verified seccomp_verified reference installed rc=0 runner="" step
  local opened="" removed=""
  local -a sudo_cmd=()
  command="$(sandbox_profile_command)"
  target="$(sandbox_profile_target)"
  # Installed and checked here first, in the same directory as the target, so
  # the rename that replaces the target is atomic and a copy that fails its
  # check never replaces the profile already there. The .dpkg-new suffix is on
  # apparmor_parser's boot skip list so an interrupted staging file is never
  # loaded at boot.
  staged="${target}.dpkg-new"

  kernel="$(uname -s 2>/dev/null || true)"
  if [[ "$kernel" != Linux ]]; then
    ok "Code sandbox security profile: not needed on ${kernel} (AppArmor is Linux-only; Docker runs the code sandbox in its own VM)"
    return 0
  fi

  enabled_file="${SANDBOX_APPARMOR_ENABLED:-/sys/module/apparmor/parameters/enabled}"
  enabled=""
  if [[ -f "$enabled_file" && -r "$enabled_file" ]]; then
    enabled="$(cat -- "$enabled_file" 2>/dev/null || true)"
  fi
  if [[ "$enabled" != Y ]]; then
    ok "Code sandbox security profile: not needed, AppArmor is not enabled on this host"
    return 0
  fi

  profile="$(sandbox_apparmor_profile)"
  if [[ "$profile" != fa-code-executor ]]; then
    say "  The code executor is set to run under ${profile} (CODE_EXECUTOR_APPARMOR_PROFILE), so this step loads nothing; see INSTALLATION.md › Code evals and the sandbox"
    return 0
  fi

  case "$skip" in
    1 | true | yes | TRUE | YES)
      warn "Skipped loading the code sandbox security profile fa-code-executor (--skip-sandbox-profile)."
      warn "  Until it is loaded on this host, Docker cannot start the code executor, so code evaluations will not run."
      warn "  Load it later with: ${command} (or re-run ./bin/install)"
      return 0
      ;;
  esac

  parser="$(sandbox_profile_parser)"
  source_file="$(sandbox_profile_source_for_parser "$parser")"

  if [[ ! -e "$source_file" && ! -L "$source_file" ]]; then
    warn "${source_file} is missing from this checkout, so the code sandbox security profile cannot be loaded; code evaluations will not run until it is."
    return 0
  fi

  if [[ -z "$parser" ]]; then
    warn "AppArmor is enabled but apparmor_parser is not installed, so the code sandbox security profile cannot be loaded. Install the apparmor package, then run: ${command} (or re-run ./bin/install)"
    return 0
  fi

  if ! verified="$(sandbox_profile_verify_source "$source_file")"; then
    warn "Not loading the code sandbox security profile: ${verified}. Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
    return 0
  fi
  say "  ${verified}"
  # The sha256 the source was checked against (the last field of that line):
  # the installed copy must have it, whatever the source holds by then.
  reference="${verified##*(}"
  reference="${reference%)}"
  if [[ ! "$reference" =~ ^[0-9a-f]{64}$ ]]; then
    warn "Not loading the code sandbox security profile: no sha256 to check the installed copy against. Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
    return 0
  fi
  if ! seccomp_verified="$(sandbox_profile_verify_seccomp)"; then
    warn "Not loading the code sandbox security profile: ${seccomp_verified}. Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
    return 0
  fi
  say "  ${seccomp_verified}"

  say "  Install the code sandbox security profile fa-code-executor as ${target} and load it into AppArmor so code evaluations can run. This needs sudo."
  uid="$(id -u 2>/dev/null || true)"
  if [[ "$uid" == 0 ]]; then
    runner=root
  elif [[ -z "$(type -P sudo 2>/dev/null || true)" ]]; then
    warn "sudo is not available here. As root, run: bash bin/lib/sandbox-profile.sh (or re-run ./bin/install as root)"
    return 0
  elif [[ "$non_interactive" != 1 && -t 0 ]]; then
    # Someone is at the terminal: sudo may ask for their password.
    runner=sudo
    sudo_cmd=(sudo)
  else
    # Nobody can answer a password prompt: sudo -n fails instead of waiting.
    runner="sudo -n"
    sudo_cmd=(sudo -n)
  fi

  # sudo gets bare names: its secure_path finds install, mv, rm and
  # apparmor_parser. No privileged command is given the source path: this
  # shell opens it (as the invoking user under sudo), checks that the open file
  # is the regular file at that path, and install reads that descriptor as
  # /dev/stdin (the open file itself, not a path to resolve again). install
  # writes ${staged}; the sha256 of the bytes it wrote must be the checked one
  # before ${target} is replaced (mv -f, a rename in the same directory). A
  # ${staged} left by an earlier run is removed first, never trusted, and a
  # failed install or rename removes what it left.
  if [[ -e "$staged" || -L "$staged" ]]; then
    if [[ "$runner" == root ]]; then
      say "  Running: rm -f -- ${staged} (left by an earlier run)"
    else
      say "  Running: sudo rm -f -- ${staged} (left by an earlier run)"
    fi
    if ! removed="$(sandbox_profile_remove_staged "$staged" ${sudo_cmd[@]+"${sudo_cmd[@]}"})"; then
      warn "Not loading the code sandbox security profile: ${staged} is left from an earlier run and could not be removed: ${removed}. Nothing was installed or loaded; ${target} is as it was. Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
      return 0
    fi
  fi
  if [[ "$runner" == root ]]; then
    say "  Running: install -m0644 -o root -g root /dev/stdin ${staged} < ${source_file}"
  else
    say "  Running: sudo install -m0644 -o root -g root /dev/stdin ${staged} < ${source_file}"
  fi
  opened=""
  sandbox_profile_begin_staging "$staged" ${sudo_cmd[@]+"${sudo_cmd[@]}"}
  if [[ ! -f "$source_file" || -L "$source_file" || -p "$source_file" ]]; then
    opened=0
    rc=1
  elif command -v python3 >/dev/null 2>&1; then
    # Open with O_NONBLOCK|O_NOFOLLOW so a FIFO or symlink swap after the
    # source check fails immediately instead of hanging root on open(O_RDONLY).
    # Exit code 66 signals the source failed verification before exec'ing install.
    if python3 -c '
import os, stat, sys
path = sys.argv[1]
cmd = sys.argv[2:]
flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
try:
    fd = os.open(path, flags)
except OSError:
    sys.exit(66)
try:
    fst = os.fstat(fd)
    lst = os.lstat(path)
    if not stat.S_ISREG(fst.st_mode) or not stat.S_ISREG(lst.st_mode):
        sys.exit(66)
    if (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
        sys.exit(66)
    os.dup2(fd, 0)
    if fd > 2:
        os.close(fd)
except OSError:
    sys.exit(66)
os.execvp(cmd[0], cmd)
' "$source_file" ${sudo_cmd[@]+"${sudo_cmd[@]}"} install -m0644 -o root -g root /dev/stdin "$staged"; then
      rc=0
    else
      rc=$?
    fi
    if (( rc == 66 )); then
      opened=0
    else
      opened=1
    fi
  else
    if {
      if sandbox_profile_opened_is_source; then
        opened=1
        ${sudo_cmd[@]+"${sudo_cmd[@]}"} install -m0644 -o root -g root /dev/stdin "$staged"
      else
        opened=0
      fi
    } < "$source_file"; then rc=0; else rc=$?; fi
  fi
  if [[ "$opened" != 1 ]]; then
    sandbox_profile_end_staging
    warn "Not loading the code sandbox security profile: ${source_file} is no longer the regular file that was checked (it was replaced or linked elsewhere after its check, or cannot be opened), so nothing was installed. Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
    return 0
  fi
  if (( rc != 0 )) && [[ -e "$staged" || -L "$staged" ]]; then
    if removed="$(sandbox_profile_remove_staged "$staged" ${sudo_cmd[@]+"${sudo_cmd[@]}"})"; then
      say "  Removed ${staged}, which the failed install left"
    else
      warn "The failed install left ${staged} and it could not be removed: ${removed}. It is not loaded; remove it by hand: sudo rm -f -- ${staged}"
    fi
  fi
  if (( rc == 0 )); then
    installed=""
    if [[ -f "$staged" && ! -L "$staged" ]]; then
      installed="$(sandbox_profile_sha256 "$staged")"
    fi
    if [[ "$installed" != "$reference" ]]; then
      if removed="$(sandbox_profile_remove_staged "$staged" ${sudo_cmd[@]+"${sudo_cmd[@]}"})"; then
        warn "The installed copy ${staged} does not match ${source_file} as checked (sha256 ${reference}), so it was removed and nothing was loaded; ${target} is as it was. Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
      else
        warn "The installed copy ${staged} does not match ${source_file} as checked (sha256 ${reference}), and could not remove ${staged}: ${removed}. Nothing was loaded; ${target} is as it was. Remove it by hand: sudo rm -f -- ${staged}. Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
      fi
      sandbox_profile_end_staging
      return 0
    fi
    say "  ${staged} matches ${source_file} (sha256 ${installed})"
    if [[ "$runner" == root ]]; then
      say "  Running: mv -f ${staged} ${target}"
      if mv -f -- "$staged" "$target"; then rc=0; else rc=$?; fi
    else
      say "  Running: sudo mv -f ${staged} ${target}"
      if ${sudo_cmd[@]+"${sudo_cmd[@]}"} mv -f -- "$staged" "$target"; then rc=0; else rc=$?; fi
    fi
    if (( rc != 0 )) && [[ -e "$staged" || -L "$staged" ]]; then
      if removed="$(sandbox_profile_remove_staged "$staged" ${sudo_cmd[@]+"${sudo_cmd[@]}"})"; then
        say "  Removed ${staged}, which the failed rename left"
      else
        warn "The failed rename left ${staged} and it could not be removed: ${removed}. It is not loaded; remove it by hand: sudo rm -f -- ${staged}"
      fi
    fi
  fi
  sandbox_profile_end_staging
  if (( rc == 0 )); then
    if [[ "$runner" == root ]]; then
      say "  Running: apparmor_parser -r -W ${target}"
      if "$parser" -r -W "$target"; then rc=0; else rc=$?; fi
    else
      say "  Running: sudo apparmor_parser -r -W ${target}"
      if ${sudo_cmd[@]+"${sudo_cmd[@]}"} apparmor_parser -r -W "$target"; then rc=0; else rc=$?; fi
    fi
  fi

  if (( rc != 0 )); then
    warn "Could not load the code sandbox security profile fa-code-executor (exit ${rc}). Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
    if [[ "$runner" == "sudo -n" ]]; then
      warn "  sudo could not run without a password here (-y, or no terminal). Run by hand, from $(pwd -P):"
      while IFS= read -r step; do
        warn "    sudo ${step}"
      done < <(sandbox_profile_steps "$source_file")
    fi
    sandbox_profile_report_userns
    return 0
  fi

  local loaded=0
  sandbox_apparmor_loaded fa-code-executor || loaded=$?
  case "$loaded" in
    0)
      if [[ -n "$(sandbox_unenforced_profile)" ]]; then
        warn "fa-code-executor is loaded but not in enforce mode: $(sandbox_unenforced_profile)"
      else
        ok "Code sandbox security profile fa-code-executor loaded from ${target}; the kernel lists it in enforce mode (it is loaded again at boot; a re-run reloads it)"
        sandbox_profile_recreate_executor
      fi
      ;;
    1)
      warn "apparmor_parser finished but the kernel does not list fa-code-executor. Code evaluations will not run until it is loaded: ${command} (or re-run ./bin/install)"
      ;;
    *)
      ok "Code sandbox security profile fa-code-executor loaded from ${target} (the kernel's profile list could not be read to confirm it; it is loaded again at boot; a re-run reloads it)"
      ;;
  esac
  sandbox_profile_report_userns
  return 0
}

# Run on its own (sudo bash bin/lib/sandbox-profile.sh [-y]
# [--skip-sandbox-profile] [--no-recreate]): the same step bin/install runs,
# from the repo root.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
  declare -F say > /dev/null || say() { printf '%s\n' "$*"; }
  declare -F ok > /dev/null || ok() { printf '  ✓ %s\n' "$*"; }
  declare -F warn > /dev/null || warn() { printf '  ! %s\n' "$*" >&2; }
  # shellcheck source=env.sh
  . bin/lib/env.sh
  # shellcheck source=sandbox-host.sh
  . bin/lib/sandbox-host.sh
  sandbox_profile_skip="${SKIP_SANDBOX_PROFILE:-0}"
  sandbox_profile_yes=0
  [[ -n "${CI:-}" || ! -t 0 ]] && sandbox_profile_yes=1
  for sandbox_profile_arg in "$@"; do
    case "$sandbox_profile_arg" in
      -y | --non-interactive) sandbox_profile_yes=1 ;;
      --skip-sandbox-profile) sandbox_profile_skip=1 ;;
      --no-recreate) SANDBOX_PROFILE_NO_RECREATE=1 ;;
      -h | --help)
        printf '%s\n' "Usage: sudo bash bin/lib/sandbox-profile.sh [-y] [--skip-sandbox-profile] [--no-recreate]"
        exit 0
        ;;
      *)
        printf 'Unknown option: %s\n' "$sandbox_profile_arg" >&2
        exit 2
        ;;
    esac
  done
  install_sandbox_profile "$sandbox_profile_skip" "$sandbox_profile_yes"
fi

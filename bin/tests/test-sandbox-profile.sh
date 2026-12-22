#!/usr/bin/env bash
# Run with bash bin/tests/test-sandbox-profile.sh. No Docker daemon, sudo or AppArmor.
# bin/lib/sandbox-profile.sh loads deploy/apparmor/fa-code-executor into AppArmor
# during bin/install, so Docker can start the code executor. Here uname, id, sudo, rm,
# install, apparmor_parser and docker are stubs that record their arguments; every path
# the step writes or reads (SANDBOX_APPARMOR_D, SANDBOX_APPARMOR_POLICY,
# SANDBOX_USERNS_RESTRICT, SANDBOX_APPARMOR_ENABLED) is a temp path, so nothing
# on the host changes.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
unset CODE_EXECUTOR_APPARMOR_PROFILE SKIP_SANDBOX_PROFILE COMPOSE_PROJECT_NAME DC
# The installer's output helpers, recorded as "say: TEXT", "ok: TEXT" and
# "warn: TEXT" on stdout and in the call log, so the order against the stubbed
# commands shows.
say() { printf 'say: %s\n' "$*"; printf 'out say: %s\n' "$*" >> "$STUB_LOG"; }
ok() { printf 'ok: %s\n' "$*"; printf 'out ok: %s\n' "$*" >> "$STUB_LOG"; }
warn() { printf 'warn: %s\n' "$*"; printf 'out warn: %s\n' "$*" >> "$STUB_LOG"; }
# shellcheck source=../lib/env.sh
source "$ROOT/bin/lib/env.sh"
# shellcheck source=../lib/sandbox-host.sh
source "$ROOT/bin/lib/sandbox-host.sh"
if [[ -f "$ROOT/bin/lib/sandbox-profile.sh" ]]; then
  # shellcheck source=../lib/sandbox-profile.sh
  source "$ROOT/bin/lib/sandbox-profile.sh"
else
  printf 'bin/lib/sandbox-profile.sh is missing; every case below fails until it exists.\n' >&2
fi
WORK="$(mktemp -d)"
trap 'cd /; rm -rf "$WORK"' EXIT

# The stubs. Each appends its name and arguments to $STUB_LOG. sudo drops a
# leading -n (recorded), then runs the rest with the parser directories on its
# PATH, as its secure_path does. apparmor_parser exits with $PARSER_RC and notes
# a profile path that does not resolve from the working directory.
mkdir -p "$WORK/stub-src"
cat > "$WORK/stub-src/uname" <<'EOF'
#!/bin/sh
printf 'uname %s\n' "$*" >> "$STUB_LOG"
printf '%s\n' "${UNAME:-Linux}"
EOF
cat > "$WORK/stub-src/id" <<'EOF'
#!/bin/sh
printf 'id %s\n' "$*" >> "$STUB_LOG"
if [ "$1" = -u ]; then printf '%s\n' "${ID_U:-1000}"; else printf 'uid=%s\n' "${ID_U:-1000}"; fi
EOF
cat > "$WORK/stub-src/sudo" <<'EOF'
#!/bin/sh
if [ "$1" = -n ]; then
  shift
  printf 'sudo -n %s\n' "$*" >> "$STUB_LOG"
  if [ -n "${SUDO_N_FAIL:-}" ]; then
    printf 'sudo: a password is required\n' >&2
    exit 1
  fi
else
  printf 'sudo %s\n' "$*" >> "$STUB_LOG"
fi
PATH="$PATH:${SANDBOX_APPARMOR_SBIN:-}"
exec "$@"
EOF
# install copies SRC to DEST honouring -m and ignoring -o/-g (nothing here is
# root); INSTALL_CORRUPT=1 writes other bytes, as a tampered target would hold;
# INSTALL_PARTIAL=1 writes part of SRC and fails, as an install cut off midway
# does; INSTALL_FAIL=1 fails and writes nothing. Whatever it wrote is appended
# to $STUB_LOG.written, so a case can tell which bytes ever reached apparmor.d.
cat > "$WORK/stub-src/install" <<'EOF'
#!/bin/sh
printf 'install %s\n' "$*" >> "$STUB_LOG"
[ -z "${INSTALL_FAIL:-}" ] || exit 1
# INSTALL_SIGNAL=SIG: the step is sent SIG once the copy is written, as a
# Ctrl-C or a kill between the install and the rename would.
if [ -n "${INSTALL_SIGNAL:-}" ]; then trap '' "$INSTALL_SIGNAL"; fi
mode=""
while [ $# -gt 0 ]; do
  case "$1" in
    -m) mode="$2"; shift 2 ;;
    -m*) mode="${1#-m}"; shift ;;
    -o | -g) shift 2 ;;
    *) break ;;
  esac
done
[ -r "$1" ] || exit 1
if [ -n "${INSTALL_PARTIAL:-}" ]; then
  head -c 20 "$1" > "$2"
  cat "$2" >> "$STUB_LOG.written"
  printf 'install: error writing %s: No space left on device\n' "$2" >&2
  exit 1
fi
if [ -n "${INSTALL_CORRUPT:-}" ]; then printf 'tampered\n' > "$2"; else cp "$1" "$2"; fi
cat "$2" >> "$STUB_LOG.written"
chmod "${mode:-0755}" "$2"
if [ -n "${INSTALL_SIGNAL:-}" ]; then kill -s "$INSTALL_SIGNAL" "$PPID"; fi
EOF
# rm: the real one; a call on a fa-code-executor path is recorded, and with
# RM_FAIL=1 it fails as rm does on a path it may not remove.
REAL_RM="$(type -P rm)"
cat > "$WORK/stub-src/rm" <<STUB
#!/bin/sh
case " \$* " in
  *fa-code-executor*)
    printf 'rm %s\\n' "\$*" >> "\$STUB_LOG"
    if [ -n "\${RM_FAIL:-}" ]; then
      for last in "\$@"; do :; done
      printf "rm: cannot remove '%s': Operation not permitted\\n" "\$last" >&2
      exit 1
    fi ;;
esac
exec "$REAL_RM" "\$@"
STUB
# A successful load lists the profile under $SANDBOX_APPARMOR_POLICY in enforce
# mode (PARSER_MODE overrides; PARSER_NOLIST=1 lists nothing), as the kernel does.
cat > "$WORK/stub-src/apparmor_parser" <<'EOF'
#!/bin/sh
case "${1:-}" in
  --version|-V)
    printf 'AppArmor parser version %s\n' "${PARSER_VERSION:-4.0.1}"
    exit 0
    ;;
esac
printf 'apparmor_parser %s\n' "$*" >> "$STUB_LOG"
for arg in "$@"; do
  case "$arg" in
    -*) ;;
    *) [ -r "$arg" ] || printf 'note profile-not-found %s\n' "$arg" >> "$STUB_LOG" ;;
  esac
done
[ "${PARSER_RC:-0}" = 0 ] || exit "$PARSER_RC"
profile="$(basename -- "$arg")"
if [ -z "${PARSER_NOLIST:-}" ]; then
  mkdir -p "$SANDBOX_APPARMOR_POLICY/$profile.1"
  printf '%s\n' "$profile" > "$SANDBOX_APPARMOR_POLICY/$profile.1/name"
  printf '%s\n' "${PARSER_MODE:-enforce}" > "$SANDBOX_APPARMOR_POLICY/$profile.1/mode"
fi
exit 0
EOF
# git: the real one, except that with SWAP_AFTER_CHECK=1 the profile is
# rewritten right after git reads or hashes it, as a local writer racing the
# step would, with SWAP_TO_LINK=FILE it is replaced right then by a symbolic
# link to FILE (the check has passed; the install has not run yet), and with NO_HASH_OBJECT=1 hash-object (which runs a repository's
# clean filters) fails and is noted.
REAL_GIT="$(type -P git)" REAL_LN="$(type -P ln)" REAL_MVX="$(type -P mv)"
cat > "$WORK/stub-src/git" <<STUB
#!/bin/sh
case " \$* " in
  *" hash-object "*)
    if [ "\${NO_HASH_OBJECT:-0}" = 1 ]; then printf 'note git-hash-object %s\\n' "\$*" >> "\$STUB_LOG"; exit 1; fi ;;
esac
"$REAL_GIT" "\$@"
rc=\$?
case " \$* " in
  *" hash-object "* | *" cat-file "*)
    if [ "\${SWAP_AFTER_CHECK:-0}" = 1 ]; then printf '  /tmp/swapped rw,\\n' >> deploy/apparmor/fa-code-executor; fi
    if [ -n "\${SWAP_TO_LINK:-}" ]; then "$REAL_LN" -sfn "\$SWAP_TO_LINK" deploy/apparmor/fa-code-executor.swap && "$REAL_MVX" -f deploy/apparmor/fa-code-executor.swap deploy/apparmor/fa-code-executor; fi ;;
esac
exit \$rc
STUB
# mv: the real one, recorded.
REAL_MV="$(type -P mv)"
cat > "$WORK/stub-src/mv" <<STUB
#!/bin/sh
printf 'mv %s\\n' "\$*" >> "\$STUB_LOG"
exec "$REAL_MV" "\$@"
STUB
# docker: the running code-executor of this install is $DOCKER_STATE/id (none
# when the file is missing), its AppArmor profile $DOCKER_STATE/profile. `ps`
# lists it only when filtered by this install's project ($STUB_PROJECT, default
# futureagi) and the code-executor service. `compose up` exits with
# $RECREATE_RC; on success the new container (new222) runs under $PROFILE_AFTER
# (default fa-code-executor), as a container started after the load does.
cat > "$WORK/stub-src/docker" <<'EOF'
#!/bin/sh
printf 'docker %s\n' "$*" >> "$STUB_LOG"
case "$1" in
  compose)
    case "$2" in
      version) exit 0 ;;
      up)
        if [ "${RECREATE_RC:-0}" != 0 ]; then
          printf 'Error response from daemon: recreate failed\n' >&2
          exit "$RECREATE_RC"
        fi
        printf 'new222\n' > "$DOCKER_STATE/id"
        printf '%s\n' "${PROFILE_AFTER-fa-code-executor}" > "$DOCKER_STATE/profile"
        exit 0
        ;;
    esac
    exit 0
    ;;
  ps)
    [ -n "${DOCKER_PS_RC:-}" ] && exit "$DOCKER_PS_RC"
    case " $* " in
      *" label=com.docker.compose.project=${STUB_PROJECT:-futureagi} "*) ;;
      *) exit 0 ;;
    esac
    case " $* " in
      *" label=com.docker.compose.service=code-executor "*) ;;
      *) exit 0 ;;
    esac
    [ -f "$DOCKER_STATE/id" ] && cat "$DOCKER_STATE/id"
    exit 0
    ;;
  inspect)
    # A per-container profile ($DOCKER_STATE/profile-ID) wins over the shared one.
    for id in "$@"; do :; done
    if [ -f "$DOCKER_STATE/profile-$id" ]; then cat "$DOCKER_STATE/profile-$id"; else cat "$DOCKER_STATE/profile" 2>/dev/null; fi
    exit 0
    ;;
esac
exit 0
EOF
chmod +x "$WORK/stub-src/"*

# Every command on this PATH except the stubbed ones, so neither the host's
# sudo nor its apparmor_parser can be reached from a case.
TOOLS="$WORK/tools"
mkdir -p "$TOOLS"
IFS=: read -r -a path_dirs <<<"$PATH"
for dir in "${path_dirs[@]}"; do
  [[ -n "$dir" && -d "$dir" ]] || continue
  links=()
  for file in "$dir"/*; do
    name="${file##*/}"
    case "$name" in sudo|doas|pkexec|apparmor_parser|install|uname|id|docker|docker-compose) continue ;; esac
    [[ -x "$file" && ! -d "$file" && ! -e "$TOOLS/$name" && ! -L "$TOOLS/$name" ]] || continue
    links+=("$file")
  done
  if (( ${#links[@]} )); then ln -s "${links[@]}" "$TOOLS/"; fi
done
if PATH="$TOOLS" command -v apparmor_parser > /dev/null 2>&1 || PATH="$TOOLS" command -v sudo > /dev/null 2>&1 \
  || PATH="$TOOLS" command -v docker > /dev/null 2>&1 || PATH="$TOOLS" command -v docker-compose > /dev/null 2>&1; then
  printf 'the test PATH still reaches the host sudo, apparmor_parser or docker; not running\n' >&2
  exit 1
fi

COMMAND='sudo bash bin/lib/sandbox-profile.sh'
F=deploy/apparmor/fa-code-executor
SECCOMP_F=deploy/seccomp/fa-code-executor.json
L_DARWIN='ok: Code sandbox security profile: not needed on Darwin (AppArmor is Linux-only; Docker runs the code sandbox in its own VM)'
L_DISABLED='ok: Code sandbox security profile: not needed, AppArmor is not enabled on this host'
l_other() { printf 'say:   The code executor is set to run under %s (CODE_EXECUTOR_APPARMOR_PROFILE), so this step loads nothing; see INSTALLATION.md › Code evals and the sandbox' "$1"; }
L_SKIP1='warn: Skipped loading the code sandbox security profile fa-code-executor (--skip-sandbox-profile).'
L_SKIP2='warn:   Until it is loaded on this host, Docker cannot start the code executor, so code evaluations will not run.'
L_SKIP3="warn:   Load it later with: $COMMAND (or re-run ./bin/install)"
L_MISSING='warn: deploy/apparmor/fa-code-executor is missing from this checkout, so the code sandbox security profile cannot be loaded; code evaluations will not run until it is.'
L_NO_PARSER="warn: AppArmor is enabled but apparmor_parser is not installed, so the code sandbox security profile cannot be loaded. Install the apparmor package, then run: $COMMAND (or re-run ./bin/install)"
L_NO_SUDO='warn: sudo is not available here. As root, run: bash bin/lib/sandbox-profile.sh (or re-run ./bin/install as root)'

# Expected lines that depend on the case's temp paths; run_test calls this
# after it has made them. SUM and SECCOMP_SUM are the sha256s of the shipped
# profiles.
set_expectations() {
  SUM="$(sha256sum "$ROOT/$F" | cut -d' ' -f1)"
  SECCOMP_SUM="$(sha256sum "$ROOT/$SECCOMP_F" | cut -d' ' -f1)"
  T="$SANDBOX_APPARMOR_D/fa-code-executor"
  # install reads the source this shell opened (/dev/stdin, never the source
  # path) and writes $T.dpkg-new; mv -f renames it over $T once it is checked.
  INSTALL_ARGS="-m0644 -o root -g root /dev/stdin $T.dpkg-new"
  MV_ARGS="-f -- $T.dpkg-new $T"
  PARSE_ARGS="-r -W $T"
  # The ordered sudo/install/mv/apparmor_parser calls of each way to run the step.
  CALLS_SUDO_N=("sudo -n install $INSTALL_ARGS" "install $INSTALL_ARGS" "sudo -n mv $MV_ARGS" "mv $MV_ARGS" "sudo -n apparmor_parser $PARSE_ARGS" "apparmor_parser $PARSE_ARGS")
  CALLS_SUDO=("sudo install $INSTALL_ARGS" "install $INSTALL_ARGS" "sudo mv $MV_ARGS" "mv $MV_ARGS" "sudo apparmor_parser $PARSE_ARGS" "apparmor_parser $PARSE_ARGS")
  CALLS_ROOT=("install $INSTALL_ARGS" "mv $MV_ARGS" "apparmor_parser $PARSE_ARGS")
  L_VERIFIED="say:   $F matches the release's sha256 in deploy/apparmor/SHA256SUMS ($SUM)"
  L_SECCOMP_VERIFIED="say:   $SECCOMP_F matches the release's sha256 in deploy/seccomp/SHA256SUMS ($SECCOMP_SUM)"
  L_EXPLAIN="say:   Install the code sandbox security profile fa-code-executor as $T and load it into AppArmor so code evaluations can run. This needs sudo."
  L_RUN_INSTALL_SUDO="say:   Running: sudo install $INSTALL_ARGS < $F"
  L_RUN_INSTALL_ROOT="say:   Running: install $INSTALL_ARGS < $F"
  L_MATCH="say:   $T.dpkg-new matches $F (sha256 $SUM)"
  L_RUN_MV_SUDO="say:   Running: sudo mv -f $T.dpkg-new $T"
  L_RUN_MV_ROOT="say:   Running: mv -f $T.dpkg-new $T"
  L_MISMATCH="warn: The installed copy $T.dpkg-new does not match $F as checked (sha256 $SUM), so it was removed and nothing was loaded; $T is as it was. Code evaluations will not run until it is loaded: $COMMAND (or re-run ./bin/install)"
  L_RUN_PARSER_SUDO="say:   Running: sudo apparmor_parser $PARSE_ARGS"
  L_RUN_PARSER_ROOT="say:   Running: apparmor_parser $PARSE_ARGS"
  L_LOADED="ok: Code sandbox security profile fa-code-executor loaded from $T; the kernel lists it in enforce mode (it is loaded again at boot; a re-run reloads it)"
  L_USERNS='say:   kernel.apparmor_restrict_unprivileged_userns=1 (read only; this step never changes it)'
  L_NO_EXEC='say:   No code-executor of this install is running, so there is nothing to recreate'
  L_HAND="warn:   sudo could not run without a password here (-y, or no terminal). Run by hand, from $(cd "$CASE/repo" && pwd -P):"
  L_HAND_INSTALL="warn:     sudo install $INSTALL_ARGS < $F"
  L_HAND_MV="warn:     sudo mv -f $T.dpkg-new $T"
  L_HAND_PARSER="warn:     sudo apparmor_parser $PARSE_ARGS"
}
# The whole output of a step that loads the profile, as non-root or as root.
expect_loaded_as_sudo() { expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_RUN_INSTALL_SUDO" "$L_MATCH" "$L_RUN_MV_SUDO" "$L_RUN_PARSER_SUDO" "$L_LOADED" "$L_NO_EXEC" "$L_USERNS"; }
expect_loaded_as_root() { expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_RUN_INSTALL_ROOT" "$L_MATCH" "$L_RUN_MV_ROOT" "$L_RUN_PARSER_ROOT" "$L_LOADED" "$L_NO_EXEC" "$L_USERNS"; }
l_failed() { printf 'warn: Could not load the code sandbox security profile fa-code-executor (exit %s). Code evaluations will not run until it is loaded: %s (or re-run ./bin/install)' "$1" "$COMMAND"; }

fail() { printf '%s' "$*" | tr '\n' '|' > "$WORK/reason"; exit 1; }
# install_sandbox_profile SKIP NON_INTERACTIVE, its output in OUT and status in RC.
# It runs in a new bash under bin/install's set -eEuo pipefail and an ERR trap:
# each case runs inside an if, where errexit is off for every subshell, so only
# a new process shows a command that would stop the install (a non-zero status
# and an "ERR trap" line). The script is $CASE/step.sh so it can also run on a
# pseudo-terminal. Its ROOT argument names the checkout whose lib it sources.
write_step() {
  declare -F install_sandbox_profile > /dev/null || fail 'install_sandbox_profile is not defined (bin/lib/sandbox-profile.sh is missing or does not define it)'
  {
    declare -f say ok warn
    cat <<'EOF'
set -eEuo pipefail
trap 'printf "ERR trap: %s\n" "$BASH_COMMAND"; exit 97' ERR
. "$1/bin/lib/env.sh"
. "$1/bin/lib/sandbox-host.sh"
. "$1/bin/lib/sandbox-profile.sh"
shift
install_sandbox_profile "$@"
EOF
  } > "$CASE/step.sh"
}
# stdin is /dev/null: not a terminal, whatever runs this test.
run_step() {
  write_step
  RC=0
  OUT="$("$BASH" "$CASE/step.sh" "$ROOT" "$@" 2>&1 < /dev/null)" || RC=$?
}
# The same on a real pseudo-terminal, so `-t 0` is true for the step.
run_step_tty() {
  command -v script > /dev/null 2>&1 || fail 'script(1) is needed to give the step a terminal'
  write_step
  RC=0
  OUT="$(script -qec "$(printf '%q ' "$BASH" "$CASE/step.sh" "$ROOT" "$@")" /dev/null < /dev/null 2>&1 | tr -d '\r')" || RC=$?
  # script returns the child's status only with -e and pipefail.
  RC="${PIPESTATUS[0]:-$RC}"
}
expect_rc0() { [[ "$RC" == 0 ]] || fail "returned $RC; output: $OUT"; }
expect_out() { # LINE...
  local want; want="$(printf '%s\n' "$@")"
  [[ "$OUT" == "$want" ]] || fail "output was: $OUT"
}
expect_out_has() { grep -Fq -- "$1" <<<"$OUT" || fail "output lacks: $1; output: $OUT"; }
# The sudo, install, mv -f and apparmor_parser calls, one per line, in order.
calls() { grep -E '^(sudo|install|apparmor_parser)( |$)|^mv -f ' "$STUB_LOG" || true; }
expect_no_calls() { [[ -z "$(calls)" ]] || fail "ran: $(calls)"; }
expect_calls() { # LINE...
  local want; want="$(printf '%s\n' "$@")"
  [[ "$(calls)" == "$want" ]] || fail "ran: $(calls)"
  ! grep -q '^note profile-not-found' "$STUB_LOG" || fail "the profile path did not resolve: $(grep '^note' "$STUB_LOG")"
}
# Nothing privileged ran and the step refused the profile for this reason.
expect_refused() { # REASON
  expect_rc0
  expect_no_calls
  expect_out_has "warn: Not loading the code sandbox security profile: $F"
  expect_out_has "$1"
  expect_out_has "$COMMAND (or re-run ./bin/install)"
  [[ ! -e "$T" ]] || fail "$T was written"
}
# Nothing privileged ran and the step refused the seccomp profile for this reason.
expect_seccomp_refused() { # REASON
  expect_rc0
  expect_no_calls
  expect_out_has "warn: Not loading the code sandbox security profile: $SECCOMP_F"
  expect_out_has "$1"
  expect_out_has "$COMMAND (or re-run ./bin/install)"
  [[ ! -e "$T" ]] || fail "$T was written"
  [[ -z "$(docker_calls)" ]] || fail "docker ran after seccomp refusal: $(docker_calls)"
}
# Makes the case's repo copy a git checkout with both profiles committed.
git_commit_copy() {
  export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
  git init -q .
  git add deploy/apparmor/fa-code-executor deploy/seccomp/fa-code-executor.json
  git -c user.name=t -c user.email=t@example.invalid commit -q -m profile
}

the_command_is_the_sudo_reload() {
  declare -F sandbox_profile_command > /dev/null || fail 'sandbox_profile_command is not defined'
  [[ "$(sandbox_profile_command)" == "$COMMAND" ]] || fail "printed: $(sandbox_profile_command)"
}
loads_the_profile_with_sudo() {
  # Not interactive and no terminal: sudo -n, install first, then the parser on the installed copy.
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  [[ "$(grep '^apparmor_parser ' "$STUB_LOG")" == "apparmor_parser $PARSE_ARGS" ]] || fail 'the parser argv is not -r -W <apparmor.d>/fa-code-executor'
  expect_loaded_as_sudo
  cmp -s "$F" "$T" || fail 'the installed copy differs from the shipped profile'
  [[ "$(stat -c %a "$T")" == 644 ]] || fail "the installed copy has mode $(stat -c %a "$T")"
}
non_root_dash_y_uses_sudo_n() {
  run_step 0 1
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  expect_loaded_as_sudo
}
interactive_on_a_terminal_uses_sudo_without_n() {
  run_step_tty 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO[@]}"
  expect_loaded_as_sudo
}
a_terminal_does_not_override_dash_y() {
  run_step_tty 0 1
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
}
interactive_without_a_terminal_uses_sudo_n() {
  # NON_INTERACTIVE=0 but stdin is not a terminal: nobody can type a password.
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  ! grep -qE '^sudo (install|apparmor_parser)' "$STUB_LOG" || fail "ran sudo without -n: $(calls)"
}
explains_before_running() {
  run_step 0 0
  local explain running call
  explain="$(grep -nF "out $L_EXPLAIN" "$STUB_LOG" | head -n 1 | cut -d: -f1)"
  running="$(grep -nF "out $L_RUN_INSTALL_SUDO" "$STUB_LOG" | head -n 1 | cut -d: -f1)"
  call="$(grep -nE '^(sudo|install|apparmor_parser) ' "$STUB_LOG" | head -n 1 | cut -d: -f1)"
  [[ -n "$explain" ]] || fail "no explanation sentence: $OUT"
  [[ -n "$running" ]] || fail "does not show the command it runs: $OUT"
  [[ -n "$call" ]] || fail 'ran nothing'
  (( explain < running && running < call )) || fail "explained or showed the command after running it: $(cat "$STUB_LOG")"
}
never_loads_the_relaxed_profile() {
  run_step 0 0
  ! grep -Eq '^(sudo|install|apparmor_parser) .*relaxed' "$STUB_LOG" || fail "loaded the relaxed profile: $(calls)"
  : > "$STUB_LOG"
  CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor-relaxed
  export CODE_EXECUTOR_APPARMOR_PROFILE
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$(l_other fa-code-executor-relaxed)"
  unset CODE_EXECUTOR_APPARMOR_PROFILE
  : > "$STUB_LOG"
  printf 'CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor-relaxed\n' > .env
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$(l_other fa-code-executor-relaxed)"
}
unconfined_loads_nothing() {
  CODE_EXECUTOR_APPARMOR_PROFILE=unconfined
  export CODE_EXECUTOR_APPARMOR_PROFILE
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$(l_other unconfined)"
}
skip_is_honoured() {
  local skip
  for skip in 1 true yes TRUE YES; do
    : > "$STUB_LOG"
    run_step "$skip" 0
    expect_rc0
    expect_no_calls
    expect_out "$L_SKIP1" "$L_SKIP2" "$L_SKIP3"
  done
  : > "$STUB_LOG"
  run_step 1 1
  expect_rc0
  expect_no_calls
  expect_out "$L_SKIP1" "$L_SKIP2" "$L_SKIP3"
  [[ ! -e "$T" ]] || fail 'the skip still installed the profile'
}
skip_without_apparmor_says_only_not_needed() {
  printf 'N\n' > "$SANDBOX_APPARMOR_ENABLED"
  run_step 1 0
  expect_rc0
  expect_no_calls
  expect_out "$L_DISABLED"
  UNAME=Darwin
  run_step 1 0
  expect_rc0
  expect_no_calls
  expect_out "$L_DARWIN"
}
apparmor_disabled_loads_nothing() {
  printf 'N\n' > "$SANDBOX_APPARMOR_ENABLED"
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$L_DISABLED"
  SANDBOX_APPARMOR_ENABLED="$CASE/no-such-file"
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$L_DISABLED"
  [[ ! -e "$T" ]] || fail 'installed a profile with AppArmor off'
}
darwin_loads_nothing() {
  UNAME=Darwin
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$L_DARWIN"
}
parser_not_installed() {
  rm -f "$CASE/stubs/apparmor_parser"
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$L_NO_PARSER"
}
parser_found_in_the_sbin_dirs() {
  mv "$CASE/stubs/apparmor_parser" "$CASE/sbin/apparmor_parser"
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  expect_loaded_as_sudo
  : > "$STUB_LOG"
  ID_U=0
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_ROOT[@]}"
  expect_loaded_as_root
}
a_rerun_reloads() {
  run_step 0 0
  expect_rc0
  local first="$OUT"
  run_step 0 0
  expect_rc0
  [[ "$OUT" == "$first" ]] || fail "the second run printed something else: $OUT"
  expect_calls "${CALLS_SUDO_N[@]}" "${CALLS_SUDO_N[@]}"
  expect_loaded_as_sudo
}
a_failed_load_warns_and_continues() {
  PARSER_RC=1
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_RUN_INSTALL_SUDO" "$L_MATCH" "$L_RUN_MV_SUDO" "$L_RUN_PARSER_SUDO" "$(l_failed 1)" "$L_HAND" "$L_HAND_INSTALL" "$L_HAND_MV" "$L_HAND_PARSER" "$L_USERNS"
  grep -Fq "$COMMAND" <<<"$OUT" || fail 'the warning does not name the command'
  grep -Fq 'or re-run ./bin/install' <<<"$OUT" || fail 'the warning does not offer a re-run'
  : > "$STUB_LOG"
  PARSER_RC=3
  run_step 0 0
  expect_rc0
  expect_out_has "$(l_failed 3)"
}
a_failed_load_on_a_terminal_has_no_by_hand_list() {
  # sudo had its chance to ask for a password: only the command is named.
  PARSER_RC=1
  run_step_tty 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO[@]}"
  expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_RUN_INSTALL_SUDO" "$L_MATCH" "$L_RUN_MV_SUDO" "$L_RUN_PARSER_SUDO" "$(l_failed 1)" "$L_USERNS"
}
sudo_n_failure_prints_the_hand_commands() {
  SUDO_N_FAIL=1
  export SUDO_N_FAIL
  run_step 0 1
  expect_rc0
  # Only the first sudo -n ran, so nothing was installed and the parser never ran.
  expect_calls "sudo -n install $INSTALL_ARGS"
  expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_RUN_INSTALL_SUDO" 'sudo: a password is required' "$(l_failed 1)" "$L_HAND" "$L_HAND_INSTALL" "$L_HAND_MV" "$L_HAND_PARSER" "$L_USERNS"
  ! grep -q '^apparmor_parser' "$STUB_LOG" || fail 'ran the parser after a failed install'
  [[ ! -e "$T" ]] || fail 'the target exists after a failed sudo'
}
root_runs_the_parser_without_sudo() {
  ID_U=0
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_ROOT[@]}"
  expect_loaded_as_root
  : > "$STUB_LOG"
  run_step 0 1
  expect_rc0
  expect_calls "${CALLS_ROOT[@]}"
  expect_loaded_as_root
  ! grep -q '^sudo' "$STUB_LOG" || fail 'root ran sudo'
}
root_on_a_terminal_runs_without_sudo() {
  ID_U=0
  run_step_tty 0 0
  expect_rc0
  expect_calls "${CALLS_ROOT[@]}"
}
no_sudo_and_not_root() {
  rm -f "$CASE/stubs/sudo"
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_NO_SUDO"
}
profile_missing_from_the_checkout() {
  rm -f deploy/apparmor/fa-code-executor
  run_step 0 0
  expect_rc0
  expect_no_calls
  expect_out "$L_MISSING"
}
an_installed_copy_that_differs_is_not_loaded() {
  INSTALL_CORRUPT=1
  export INSTALL_CORRUPT
  run_step 0 0
  expect_rc0
  expect_calls "sudo -n install $INSTALL_ARGS" "install $INSTALL_ARGS" "sudo -n rm -f -- $T.dpkg-new"
  ! grep -q '^apparmor_parser' "$STUB_LOG" || fail 'loaded a copy that is not the shipped profile'
  expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_RUN_INSTALL_SUDO" "$L_MISMATCH"
  [[ ! -e "$T" && ! -e "$T.dpkg-new" ]] || fail 'a copy that failed its check was left in apparmor.d' 
}
a_profile_that_matches_its_git_blob_loads() {
  git_commit_copy
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  # A git checkout is checked against its blob at HEAD and SHA256SUMS too.
  expect_out_has "say:   $F matches its git blob at HEAD ($(git rev-parse "HEAD:$F")) and the release's sha256 in deploy/apparmor/SHA256SUMS ($SUM)"
}
a_profile_swapped_after_its_check_is_not_loaded() {
  # The installed copy is checked against the git blob the source was checked
  # against, not against a later read of the source.
  git_commit_copy
  SWAP_AFTER_CHECK=1
  export SWAP_AFTER_CHECK
  run_step 0 0
  expect_rc0
  ! grep -q '^apparmor_parser' "$STUB_LOG" || fail 'loaded a profile that changed after its check'
  expect_out_has "warn: The installed copy $T.dpkg-new does not match $F as checked (sha256 $SUM), so it was removed and nothing was loaded"
  [[ ! -e "$T" && ! -e "$T.dpkg-new" ]] || fail 'a copy that failed its check was left in apparmor.d' 
}
a_profile_edited_after_the_commit_is_refused() {
  git_commit_copy
  printf '  /tmp/evil rw,\n' >> "$F"
  run_step 0 0
  expect_refused "differs from its git blob at HEAD ($(git rev-parse "HEAD:$F")); restore it with: git checkout -- $F"
  # The checksum file would have matched the shipped bytes; git wins.
  : > "$STUB_LOG"
  run_step 0 1
  expect_no_calls
}
git_blob_is_checked_when_the_checkout_is_another_users() {
  # safe.directory is passed on the command line, so a checkout git calls
  # "dubious ownership" (as under sudo, where root runs git in a checkout
  # another user owns) is still checked by its blob, not skipped.
  git_commit_copy
  printf '  /tmp/evil rw,\n' >> "$F"
  GIT_TEST_ASSUME_DIFFERENT_OWNER=1 git rev-parse HEAD > /dev/null 2>&1 && fail 'git does not simulate another owner here'
  GIT_TEST_ASSUME_DIFFERENT_OWNER=1 run_step 0 0
  expect_refused 'differs from its git blob at HEAD'
}
a_copy_without_git_is_checked_by_its_sha256sums() {
  [[ ! -e .git ]] || fail 'the case repo is a git checkout'
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  expect_out_has "$L_VERIFIED"
}
a_wrong_sha256sums_refuses_the_profile() {
  printf '%064d  fa-code-executor\n' 0 > deploy/apparmor/SHA256SUMS
  run_step 0 0
  expect_refused "does not match the release's sha256 in deploy/apparmor/SHA256SUMS; use the file from the release"
}
an_edited_profile_without_git_is_refused() {
  printf '  /tmp/evil rw,\n' >> "$F"
  run_step 0 1
  expect_refused "does not match the release's sha256 in deploy/apparmor/SHA256SUMS"
}
a_missing_sha256sums_without_git_is_refused() {
  rm -f deploy/apparmor/SHA256SUMS
  run_step 0 0
  expect_refused 'cannot be checked: this is not a git checkout and deploy/apparmor/SHA256SUMS is missing'
}
abi3_profile_loads_on_apparmor_3_parser() {
  PARSER_VERSION=3.0.8
  export PARSER_VERSION
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  cmp -s "deploy/apparmor/fa-code-executor-abi3" "$T" || fail 'apparmor 3.x parser did not install the -abi3 profile'
  expect_out_has "deploy/apparmor/fa-code-executor-abi3 matches the release's sha256"
  unset PARSER_VERSION
}
sha256sums_ships_the_profiles_hashes() {
  local dir="$ROOT/deploy/apparmor"
  [[ -f "$dir/SHA256SUMS" ]] || fail 'deploy/apparmor/SHA256SUMS is missing'
  (cd "$dir" && sha256sum -c --strict SHA256SUMS > "$WORK/sums.out" 2>&1) || fail "sha256sum -c: $(cat "$WORK/sums.out")"
  local name
  for name in fa-code-executor fa-code-executor-abi3 fa-code-executor-relaxed fa-code-executor-relaxed-abi3; do
    grep -Eq "^[0-9a-f]{64}  ${name}\$" "$dir/SHA256SUMS" || fail "SHA256SUMS has no line for $name"
  done
}
the_userns_setting_is_reported_and_never_written() {
  local before after
  printf '1\n' > "$SANDBOX_USERNS_RESTRICT"
  before="$(sha256sum "$SANDBOX_USERNS_RESTRICT") $(stat -c %Y "$SANDBOX_USERNS_RESTRICT")"
  run_step 0 0
  expect_rc0
  expect_out_has "$L_USERNS"
  after="$(sha256sum "$SANDBOX_USERNS_RESTRICT") $(stat -c %Y "$SANDBOX_USERNS_RESTRICT")"
  [[ "$before" == "$after" ]] || fail "the userns file changed: $before -> $after"
  printf '0\n' > "$SANDBOX_USERNS_RESTRICT"
  run_step 0 0
  expect_out_has 'say:   kernel.apparmor_restrict_unprivileged_userns=0 (read only; this step never changes it)'
  [[ "$(cat "$SANDBOX_USERNS_RESTRICT")" == 0 ]] || fail 'the userns file was rewritten'
  rm -f "$SANDBOX_USERNS_RESTRICT"
  run_step 0 0
  expect_out_has 'say:   kernel.apparmor_restrict_unprivileged_userns: not present on this kernel (read only; this step never changes it)'
  [[ ! -e "$SANDBOX_USERNS_RESTRICT" ]] || fail 'the step created the userns file'
}
a_profile_loaded_in_complain_mode_is_warned_about() {
  PARSER_MODE=complain
  export PARSER_MODE
  run_step 0 0
  expect_rc0
  expect_out_has 'warn: fa-code-executor is loaded but not in enforce mode: fa-code-executor complain'
}
a_parser_that_lists_nothing_is_warned_about() {
  PARSER_NOLIST=1
  export PARSER_NOLIST
  run_step 0 0
  expect_rc0
  expect_out_has "warn: apparmor_parser finished but the kernel does not list fa-code-executor. Code evaluations will not run until it is loaded: $COMMAND (or re-run ./bin/install)"
}
# bash bin/lib/sandbox-profile.sh from another directory, in a copy of the
# lib under $CASE/standalone so it cds there (not into this checkout).
standalone_setup() {
  mkdir -p "$CASE/standalone/bin/lib" "$CASE/standalone/deploy/apparmor" "$CASE/standalone/deploy/seccomp"
  cp "$ROOT/bin/lib/env.sh" "$ROOT/bin/lib/sandbox-host.sh" "$ROOT/bin/lib/sandbox-profile.sh" "$CASE/standalone/bin/lib/"
  cp "$ROOT/deploy/apparmor/"* "$CASE/standalone/deploy/apparmor/"
  cp "$ROOT/deploy/seccomp/fa-code-executor.json" "$CASE/standalone/deploy/seccomp/"
  cp "$ROOT/deploy/seccomp/SHA256SUMS" "$CASE/standalone/deploy/seccomp/" 2> /dev/null || true
  cd "$WORK"
}
run_standalone() {
  RC=0
  OUT="$("$BASH" "$CASE/standalone/bin/lib/sandbox-profile.sh" "$@" 2>&1 < /dev/null)" || RC=$?
}
standalone_runs_the_same_sequence() {
  standalone_setup
  run_standalone -y
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  # The standalone file prints with its own say/ok/warn ("  TEXT", "  ✓ TEXT", "  ! TEXT").
  expect_out_has "  ${L_VERIFIED#say:   }"
  expect_out_has "Code sandbox security profile fa-code-executor loaded from $T; the kernel lists it in enforce mode"
  expect_out_has 'kernel.apparmor_restrict_unprivileged_userns=1 (read only; this step never changes it)'
  cmp -s "$ROOT/$F" "$T" || fail 'the installed copy differs from the shipped profile'
  : > "$STUB_LOG"
  ID_U=0
  run_standalone -y
  expect_rc0
  expect_calls "${CALLS_ROOT[@]}"
}
standalone_without_a_terminal_uses_sudo_n_even_without_dash_y() {
  standalone_setup
  run_standalone
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
}
standalone_skip_and_options() {
  standalone_setup
  run_standalone --skip-sandbox-profile
  expect_rc0
  expect_no_calls
  expect_out_has "${L_SKIP1#warn: }"
  expect_out_has "Load it later with: $COMMAND"
  run_standalone --no-such-option
  [[ "$RC" == 2 ]] || fail "an unknown option returned $RC"
  expect_no_calls
  run_standalone --help
  expect_rc0
  expect_out_has 'Usage: sudo bash bin/lib/sandbox-profile.sh [-y] [--skip-sandbox-profile] [--no-recreate]'
}
# Before ./bin/update apply (or deploy/setup.sh) the running code-executor is
# the old release's: --no-recreate loads the profile and leaves it as it is, so
# the release's compose files never run it with the old image.
standalone_no_recreate_loads_and_leaves_the_running_executor() {
  standalone_setup
  run_executor old111 unconfined
  run_standalone -y --no-recreate
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  expect_out_has "Code sandbox security profile fa-code-executor loaded from $T; the kernel lists it in enforce mode"
  expect_out_has 'Left any running code-executor as it is (--no-recreate)'
  [[ -z "$(docker_calls)" ]] || fail "docker ran: $(docker_calls)"
  # Not from the environment: only the option leaves it.
  : > "$STUB_LOG"
  SANDBOX_PROFILE_NO_RECREATE=1 run_standalone -y
  expect_rc0
  [[ "$(compose_calls)" == "$RECREATE" ]] || fail "compose ran: $(compose_calls)"
}
the_helper_changes_nothing_else() {
  local lib="$ROOT/bin/lib/sandbox-profile.sh"
  [[ -f "$lib" ]] || fail 'bin/lib/sandbox-profile.sh is missing'
  # /proc/sys is only ever read; it is never the target of a write.
  ! grep -Eq 'sysctl +-w|sysctl .*=|tee |>+ *"?[^ ]*(/proc/sys|apparmor_restrict)|apparmor_parser.* -R( |$)' "$lib" || fail 'the helper changes the host beyond loading the profile'
  ! grep -Eq 'deploy/apparmor/fa-code-executor-relaxed' "$lib" || fail 'the helper names the relaxed profile file'
}
install_runs_the_step_before_the_profile_check() {
  local install="$ROOT/bin/install" host source step check
  grep -Fq -- '#   ./bin/install --skip-sandbox-profile' "$install" || fail 'the help does not list --skip-sandbox-profile'
  host="$(grep -nF '. "$ROOT/bin/lib/sandbox-host.sh"' "$install" | head -n 1 | cut -d: -f1)"
  source="$(grep -nF '. "$ROOT/bin/lib/sandbox-profile.sh"' "$install" | head -n 1 | cut -d: -f1)"
  [[ -n "$host" && -n "$source" && "$host" -lt "$source" ]] || fail 'bin/install does not source sandbox-profile.sh after sandbox-host.sh'
  grep -Fq 'SKIP_SANDBOX_PROFILE=${SKIP_SANDBOX_PROFILE:-0}' "$install" || fail 'SKIP_SANDBOX_PROFILE does not default from the environment'
  grep -Fq -- '--skip-sandbox-profile) SKIP_SANDBOX_PROFILE=1 ;;' "$install" || fail 'bin/install does not take --skip-sandbox-profile'
  step="$(grep -nF 'install_sandbox_profile "$SKIP_SANDBOX_PROFILE" "$NON_INTERACTIVE"' "$install" | head -n 1 | cut -d: -f1)"
  check="$(grep -nF '# An AppArmor profile this host has not loaded, whether CODE_EXECUTOR_APPARMOR_PROFILE' "$install" | head -n 1 | cut -d: -f1)"
  [[ -n "$step" && -n "$check" && "$step" -lt "$check" ]] || fail 'bin/install does not run the step before its loaded-profile check'
  grep -Fq 'step "Code sandbox security profile"' "$install" || fail 'the step has no heading'
}
install_ps1_names_windows() {
  grep -Fq 'Code sandbox security profile: not available on Windows (AppArmor is Linux-only); nothing to load here.' "$ROOT/bin/install.ps1" || fail 'bin/install.ps1 does not say the profile is not available on Windows'
}

# A code-executor of this install that was already running when the profile
# loaded: Docker applies an AppArmor profile only when a container starts, so
# the step recreates that one service and reports what it now runs under.
RECREATE='docker compose up -d --force-recreate --no-deps code-executor'
PS_ARGS='ps -q --filter label=com.docker.compose.project=futureagi --filter label=com.docker.compose.service=code-executor'
docker_calls() { grep -E '^docker( |$)' "$STUB_LOG" || true; }
# The compose calls that act on containers (not `docker compose version`).
compose_calls() { grep -E '^docker compose ' "$STUB_LOG" | grep -v '^docker compose version$' || true; }
log_line() { grep -nxF -- "$1" "$STUB_LOG" | head -n 1 | cut -d: -f1; }
run_executor() { # ID PROFILE: the running code-executor and its AppArmor profile
  printf '%s\n' "$1" > "$DOCKER_STATE/id"
  printf '%s\n' "$2" > "$DOCKER_STATE/profile"
}
a_running_unconfined_executor_is_recreated_after_the_load() {
  local profile parser up before after shown
  for profile in docker-default '' unconfined fa-code-executor-relaxed; do
    : > "$STUB_LOG"
    rm -f "$DOCKER_STATE/id" "$DOCKER_STATE/profile"
    run_executor old111 "$profile"
    run_step 0 0
    expect_rc0
    expect_calls "${CALLS_SUDO_N[@]}"
    [[ "$(compose_calls)" == "$RECREATE" ]] || fail "compose ran: $(compose_calls)"
    parser="$(log_line "apparmor_parser $PARSE_ARGS")"
    before="$(log_line 'docker inspect -f {{.AppArmorProfile}} old111')"
    up="$(log_line "$RECREATE")"
    after="$(log_line 'docker inspect -f {{.AppArmorProfile}} new222')"
    [[ -n "$parser" && -n "$before" && -n "$up" && -n "$after" ]] || fail "missing a call: $(cat "$STUB_LOG")"
    (( parser < before && before < up && up < after )) || fail "not load, inspect, recreate, re-inspect: $(cat "$STUB_LOG")"
    [[ "$(grep -cxF "docker $PS_ARGS" "$STUB_LOG")" == 2 ]] || fail "did not list this install's code-executor before and after: $(docker_calls)"
    shown="${profile:-no AppArmor profile}"
    expect_out_has "say:   The running code-executor runs under ${shown}, not fa-code-executor: Docker applies a profile only when a container starts. Recreating only code-executor."
    expect_out_has "say:   Running: $RECREATE"
    expect_out_has 'ok: code-executor recreated; it now runs under fa-code-executor'
  done
  # Recreated, but still not under the profile: said, and the step goes on.
  : > "$STUB_LOG"
  run_executor old111 docker-default
  PROFILE_AFTER=docker-default
  export PROFILE_AFTER
  run_step 0 0
  expect_rc0
  [[ "$(compose_calls)" == "$RECREATE" ]] || fail "compose ran: $(compose_calls)"
  expect_out_has 'warn: code-executor was recreated but runs under docker-default, not fa-code-executor; see INSTALLATION.md › Code evals and the sandbox'
}
a_confined_executor_is_left_alone() {
  run_executor old111 fa-code-executor
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  [[ -z "$(compose_calls)" ]] || fail "compose ran: $(compose_calls)"
  expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_RUN_INSTALL_SUDO" "$L_MATCH" "$L_RUN_MV_SUDO" "$L_RUN_PARSER_SUDO" "$L_LOADED" \
    'ok: The running code-executor already runs under fa-code-executor; left as it is' "$L_USERNS"
}
no_running_executor_recreates_nothing() {
  # Nothing running: listed once, nothing inspected or recreated.
  run_step 0 0
  expect_rc0
  expect_loaded_as_sudo
  [[ "$(docker_calls)" == "docker $PS_ARGS" ]] || fail "docker ran: $(docker_calls)"
  # docker cannot list containers: said, nothing else runs.
  : > "$STUB_LOG"
  DOCKER_PS_RC=1
  export DOCKER_PS_RC
  run_executor old111 docker-default
  run_step 0 0
  expect_rc0
  [[ "$(docker_calls)" == "docker $PS_ARGS" ]] || fail "docker ran: $(docker_calls)"
  expect_out_has 'say:   Docker could not list containers here, so no running code-executor was checked'
  unset DOCKER_PS_RC
  # No docker on this host: said, and the step still succeeds.
  : > "$STUB_LOG"
  rm -f "$CASE/stubs/docker"
  hash -r
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  expect_out_has 'say:   Docker is not available here, so no running code-executor was checked'
  [[ -z "$(docker_calls)" ]] || fail "docker ran: $(docker_calls)"
  cp "$WORK/stub-src/docker" "$CASE/stubs/"
  hash -r
  # The profile not confirmed in enforce mode, a failed load, a skip, another
  # profile: no docker call at all.
  local env
  for env in PARSER_RC=1 PARSER_MODE=complain PARSER_NOLIST=1 SKIP CODE_EXECUTOR_APPARMOR_PROFILE=unconfined UNAME=Darwin APPARMOR_OFF; do
    : > "$STUB_LOG"
    (
      case "$env" in
        SKIP) run_step 1 0 ;;
        APPARMOR_OFF) printf 'N\n' > "$SANDBOX_APPARMOR_ENABLED"; run_step 0 0 ;;
        *) export "${env?}"; run_step 0 0 ;;
      esac
      expect_rc0
      [[ -z "$(docker_calls)" ]] || fail "$env: docker ran: $(docker_calls)"
    ) || exit 1
  done
}
a_failed_recreate_prints_the_hand_command_and_the_step_still_succeeds() {
  run_executor old111 docker-default
  RECREATE_RC=1
  export RECREATE_RC
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  [[ "$(compose_calls)" == "$RECREATE" ]] || fail "compose ran: $(compose_calls)"
  expect_out_has "warn: Could not recreate code-executor (exit 1); it still runs under docker-default, not fa-code-executor. Recreate it by hand, from $(pwd -P):"
  expect_out_has "warn:     $RECREATE"
  ! grep -q 'ERR trap' <<<"$OUT" || fail "the failed recreate tripped the install's ERR trap: $OUT"
  # Run on its own, the step exits 0 as well.
  standalone_setup
  run_standalone -y
  expect_rc0
  expect_out_has "Could not recreate code-executor (exit 1)"
  expect_out_has "    $RECREATE"
}
the_recreate_touches_only_code_executor() {
  # Another install's project, from .env: only its code-executor is listed and
  # only that service is recreated, with no down, no -v, no other service.
  printf 'COMPOSE_PROJECT_NAME=futureagi-2\n' > .env
  STUB_PROJECT=futureagi-2
  export STUB_PROJECT
  run_executor old111 docker-default
  run_step 0 0
  expect_rc0
  [[ "$(compose_calls)" == "$RECREATE" ]] || fail "compose ran: $(compose_calls)"
  local line
  while IFS= read -r line; do
    case "$line" in
      'docker compose version' | "docker ${PS_ARGS/project=futureagi/project=futureagi-2}" \
        | 'docker inspect -f {{.AppArmorProfile}} old111' | 'docker inspect -f {{.AppArmorProfile}} new222' | "$RECREATE") ;;
      *) fail "unexpected docker call: $line" ;;
    esac
  done < <(docker_calls)
  ! grep -Eq '^docker .*( down| rm| stop| kill| restart| -v( |$)| --volumes| volume )' "$STUB_LOG" || fail "a destructive call ran: $(docker_calls)"
  # An executor of another project (futureagi) while this install is
  # futureagi-2: not listed, so not inspected and not recreated.
  : > "$STUB_LOG"
  STUB_PROJECT=futureagi
  run_executor other999 docker-default
  run_step 0 0
  expect_rc0
  [[ -z "$(compose_calls)" ]] || fail "recreated another project's executor: $(compose_calls)"
  ! grep -q '^docker inspect' "$STUB_LOG" || fail "inspected another project's executor: $(docker_calls)"
  expect_out_has "$L_NO_EXEC"
  # An exported COMPOSE_PROJECT_NAME wins over .env, as in Compose, and is
  # normalized as Compose labels it.
  : > "$STUB_LOG"
  STUB_PROJECT=futureagi-3
  COMPOSE_PROJECT_NAME=FutureAGI-3
  export COMPOSE_PROJECT_NAME
  run_executor old111 docker-default
  run_step 0 0
  expect_rc0
  grep -qxF "docker ${PS_ARGS/project=futureagi/project=futureagi-3}" "$STUB_LOG" || fail "did not list project futureagi-3: $(docker_calls)"
  [[ "$(compose_calls)" == "$RECREATE" ]] || fail "compose ran: $(compose_calls)"
  unset COMPOSE_PROJECT_NAME
  STUB_PROJECT=futureagi-2
  # Two executors, the first confined: the unconfined one still gets the
  # service recreated, once.
  : > "$STUB_LOG"
  printf 'conf111\nold222\n' > "$DOCKER_STATE/id"
  printf 'fa-code-executor\n' > "$DOCKER_STATE/profile-conf111"
  printf 'docker-default\n' > "$DOCKER_STATE/profile-old222"
  rm -f "$DOCKER_STATE/profile"
  run_step 0 0
  expect_rc0
  [[ "$(compose_calls)" == "$RECREATE" ]] || fail "compose ran: $(compose_calls)"
  expect_out_has 'The running code-executor runs under docker-default, not fa-code-executor'
  rm -f "$DOCKER_STATE"/profile-*
  # bin/install's compose flavour ($DC) is the one used for the recreate.
  : > "$STUB_LOG"
  printf '#!/bin/sh\nprintf "docker-compose %%s\\n" "$*" >> "$STUB_LOG"\nexec docker compose "$@"\n' > "$CASE/stubs/docker-compose"
  chmod +x "$CASE/stubs/docker-compose"
  run_executor old111 docker-default
  write_step
  sed -i 's/^install_sandbox_profile "\$@"$/DC=docker-compose install_sandbox_profile "$@"/' "$CASE/step.sh"
  RC=0
  OUT="$("$BASH" "$CASE/step.sh" "$ROOT" 0 0 2>&1 < /dev/null)" || RC=$?
  expect_rc0
  expect_out_has 'say:   Running: docker-compose up -d --force-recreate --no-deps code-executor'
  grep -qxF 'docker-compose up -d --force-recreate --no-deps code-executor' "$STUB_LOG" || fail "docker-compose did not recreate: $(cat "$STUB_LOG")"
}

a_copy_that_fails_verification_leaves_the_old_profile_in_place() {
  printf 'the profile loaded before\n' > "$T"
  INSTALL_CORRUPT=1
  export INSTALL_CORRUPT
  run_step 0 0
  expect_rc0
  [[ "$(cat "$T")" == 'the profile loaded before' ]] || fail "the old $T was overwritten: $(cat "$T")"
  [[ ! -e "$T.dpkg-new" ]] || fail "$T.dpkg-new was left behind"
  ! grep -q '^apparmor_parser' "$STUB_LOG" || fail 'loaded a copy that failed its check'
  ! grep -qE '^(sudo (-n )?)?mv ' "$STUB_LOG" || fail "renamed a copy that failed its check: $(calls)"
  expect_out_has "$L_MISMATCH"
}
the_install_goes_through_a_temp_file_and_a_rename() {
  printf 'the profile loaded before\n' > "$T"
  ID_U=0
  export ID_U
  run_step 0 0
  expect_rc0
  # install writes $T.dpkg-new, mv -f renames it over $T, the parser loads $T.
  expect_calls "install $INSTALL_ARGS" "mv $MV_ARGS" "apparmor_parser $PARSE_ARGS"
  cmp -s "$F" "$T" || fail "$T is not the shipped profile"
  [[ ! -e "$T.dpkg-new" ]] || fail "$T.dpkg-new was left behind"
  expect_out "$L_VERIFIED" "$L_SECCOMP_VERIFIED" "$L_EXPLAIN" "$L_RUN_INSTALL_ROOT" "$L_MATCH" "$L_RUN_MV_ROOT" "$L_RUN_PARSER_ROOT" "$L_LOADED" "$L_NO_EXEC" "$L_USERNS"
  # As non-root the same three run through sudo, in the same order.
  : > "$STUB_LOG"
  ID_U=1000 run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
}
a_symlinked_source_is_refused() {
  # A link to a file with the shipped bytes is still refused: the step installs
  # only the regular file the checkout ships.
  cp "$F" "$CASE/elsewhere"
  rm -f "$F"
  ln -s "$CASE/elsewhere" "$F"
  run_step 0 0
  expect_refused "$F is a symbolic link; only the regular file this checkout ships is loaded"
  ID_U=0 run_step 0 0
  expect_refused "$F is a symbolic link"
}
a_non_regular_source_is_refused() {
  rm -f "$F"
  mkfifo "$F"
  run_step 0 0
  expect_refused "$F is not a regular file; only the regular file this checkout ships is loaded"
  rm -f "$F"
  mkdir "$F"
  : > "$STUB_LOG"
  run_step 0 0
  expect_refused "$F is not a regular file"
}
a_git_checkout_also_checks_sha256sums() {
  git_commit_copy
  # The file matches its blob at HEAD; its SHA256SUMS line does not.
  printf '%064d  fa-code-executor\n' 0 > deploy/apparmor/SHA256SUMS
  run_step 0 0
  expect_refused "$F does not match the release's sha256 in deploy/apparmor/SHA256SUMS"
  rm -f deploy/apparmor/SHA256SUMS
  : > "$STUB_LOG"
  run_step 0 0
  expect_refused "$F cannot be checked: deploy/apparmor/SHA256SUMS is missing"
}
a_clean_filter_cannot_change_what_is_checked() {
  git_commit_copy
  cp "$F" "$CASE/shipped"
  # A clean filter the checkout configures that turns any content into the
  # committed bytes, and notes that it ran: hash-object would see the blob.
  printf '%s filter=launder\n' "$F" > .gitattributes
  git config filter.launder.clean "sh -c 'cat > /dev/null; : > \"$CASE/filter-ran\"; cat \"$CASE/shipped\"'"
  git config filter.launder.required true
  printf '  /tmp/evil rw,\n' >> "$F"
  [[ "$(git hash-object --path="$F" -- "$F")" == "$(git rev-parse "HEAD:$F")" ]] || fail 'the clean filter does not launder here'
  rm -f "$CASE/filter-ran"
  # The tampered bytes are refused, whatever the filter would make of them.
  run_step 0 0
  expect_refused "$F differs from its git blob at HEAD"
  [[ ! -e "$CASE/filter-ran" ]] || fail 'the check ran the clean filter'
  # The real bytes still load without hash-object (here it fails if run), and
  # the filter never runs.
  NO_HASH_OBJECT=1
  export NO_HASH_OBJECT
  cp "$CASE/shipped" "$F"
  : > "$STUB_LOG"
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  cmp -s "$CASE/shipped" "$T" || fail "$T is not the shipped profile"
  [[ ! -e "$CASE/filter-ran" ]] || fail 'the check ran the clean filter'
  ! grep -q '^note git-hash-object' "$STUB_LOG" || fail "the check ran git hash-object: $(grep '^note' "$STUB_LOG")"
}

# The privileged install never opens the source path: the shell that runs the
# step opens it, checks that what it opened is the regular file at that path,
# and install reads that descriptor as /dev/stdin.
a_source_swapped_to_a_symlink_after_the_check_is_not_copied() {
  git_commit_copy
  printf 'SECRET-sandbox-swap-%s\n' "$n" > "$CASE/secret"
  local runner
  for runner in 1000 0; do
    git checkout -q -- "$F"
    rm -f "$T" "$T.dpkg-new" "$STUB_LOG.written"
    : > "$STUB_LOG"
    SWAP_TO_LINK="$CASE/secret" ID_U="$runner" run_step 0 0
    expect_rc0
    [[ -L "$F" ]] || fail "the stub did not swap $F to a link (uid $runner)"
    ! grep -qF SECRET-sandbox-swap "$STUB_LOG.written" 2>/dev/null || fail "the linked file's bytes were copied into apparmor.d (uid $runner)"
    ! grep -rqF SECRET-sandbox-swap "$SANDBOX_APPARMOR_D" || fail "the linked file's bytes are in apparmor.d (uid $runner)"
    ! grep -q '^apparmor_parser' "$STUB_LOG" || fail "loaded after the source was swapped (uid $runner)"
    ! grep -qE '^(sudo (-n )?)?install ' "$STUB_LOG" || fail "ran install on a source that is no longer the checked file (uid $runner): $(calls)"
    expect_out_has "warn: Not loading the code sandbox security profile: $F is no longer the regular file that was checked"
    [[ ! -e "$T" && ! -e "$T.dpkg-new" ]] || fail "apparmor.d was written (uid $runner)"
  done
}
the_privileged_install_reads_stdin_not_the_source_path() {
  local runner line
  for runner in 1000 0; do
    rm -f "$T"
    : > "$STUB_LOG"
    ID_U="$runner" run_step 0 0
    expect_rc0
    # No privileged command gets the source path; install reads /dev/stdin.
    while IFS= read -r line; do
      [[ "$line" != *"$F"* && "$line" != *fa-code-executor-relaxed* ]] || fail "a privileged command got the source path (uid $runner): $line"
    done < <(calls)
    grep -qxF "install $INSTALL_ARGS" "$STUB_LOG" || fail "install did not read /dev/stdin (uid $runner): $(calls)"
    cmp -s "$F" "$T" || fail "the installed copy differs from the shipped profile (uid $runner)"
  done
  expect_out_has "$L_RUN_INSTALL_ROOT"
  # The commands printed to run by hand open the source in the operator's shell too.
  sandbox_profile_steps | grep -qxF "install -m0644 -o root -g root /dev/stdin $T.dpkg-new < $F" || fail "the hand list installs another way: $(sandbox_profile_steps)"
}
a_failed_remove_is_reported_honestly() {
  INSTALL_CORRUPT=1 RM_FAIL=1
  export INSTALL_CORRUPT RM_FAIL
  run_step 0 0
  expect_rc0
  ! grep -q '^apparmor_parser' "$STUB_LOG" || fail 'loaded a copy that failed its check'
  expect_out_has "could not remove $T.dpkg-new: rm: cannot remove '$T.dpkg-new': Operation not permitted"
  ! grep -qF 'so it was removed' <<<"$OUT" || fail "said the copy was removed when rm failed: $OUT"
  [[ ! -e "$T" ]] || fail "$T was written"
}
a_failed_install_leaves_no_partial_new() {
  local runner
  for runner in 1000 0; do
    rm -f "$T" "$T.dpkg-new"
    : > "$STUB_LOG"
    INSTALL_PARTIAL=1 ID_U="$runner" run_step 0 0
    expect_rc0
    [[ ! -e "$T.dpkg-new" ]] || fail "the failed install left a partial $T.dpkg-new (uid $runner)"
    [[ ! -e "$T" ]] || fail "$T was written (uid $runner)"
    ! grep -q '^apparmor_parser' "$STUB_LOG" || fail "loaded after a failed install (uid $runner)"
    ! grep -qE '^(sudo (-n )?)?mv ' "$STUB_LOG" || fail "renamed after a failed install (uid $runner)"
    grep -qxF -- "rm -f -- $T.dpkg-new" "$STUB_LOG" || fail "the partial copy was not removed (uid $runner): $(cat "$STUB_LOG")"
    expect_out_has "$(l_failed 1)"
  done
}
a_stale_new_from_an_earlier_run_is_replaced() {
  # A copy an earlier run left is removed before the install, never trusted:
  # it is not loaded when the install then fails, and a good install replaces it.
  printf 'stale copy from an earlier run\n' > "$T.dpkg-new"
  INSTALL_FAIL=1
  export INSTALL_FAIL
  run_step 0 0
  expect_rc0
  [[ ! -e "$T.dpkg-new" && ! -e "$T" ]] || fail "the stale $T.dpkg-new is still there or was renamed into place"
  ! grep -q '^apparmor_parser' "$STUB_LOG" || fail 'loaded after a failed install'
  ! grep -qE '^(sudo (-n )?)?mv ' "$STUB_LOG" || fail 'renamed the stale copy into place'
  local removed installed
  removed="$(log_line "sudo -n rm -f -- $T.dpkg-new")"
  installed="$(log_line "sudo -n install $INSTALL_ARGS")"
  [[ -n "$removed" && -n "$installed" && "$removed" -lt "$installed" ]] || fail "the stale copy was not removed before the install: $(cat "$STUB_LOG")"
  unset INSTALL_FAIL
  printf 'stale copy from an earlier run\n' > "$T.dpkg-new"
  : > "$STUB_LOG"
  run_step 0 0
  expect_rc0
  cmp -s "$F" "$T" || fail "$T is not the shipped profile: $(cat "$T")"
  [[ ! -e "$T.dpkg-new" ]] || fail "$T.dpkg-new was left behind"
  grep -q '^apparmor_parser' "$STUB_LOG" || fail 'the fresh copy was not loaded'
}

a_signal_while_staged_removes_the_copy() {
  local runner sig
  for runner in 0 1000; do
    for sig in INT TERM; do
      rm -f "$T" "$T.dpkg-new"
      : > "$STUB_LOG"
      INSTALL_SIGNAL="$sig" ID_U="$runner" run_step 0 0
      [[ "$RC" != 0 ]] || fail "the step went on after SIG$sig (uid $runner): $OUT"
      grep -q '^install ' "$STUB_LOG" || fail "install did not run (uid $runner)"
      [[ ! -e "$T.dpkg-new" ]] || fail "SIG$sig left $T.dpkg-new (uid $runner)"
      [[ ! -e "$T" ]] || fail "SIG$sig let the copy be renamed into place (uid $runner)"
      ! grep -q '^apparmor_parser' "$STUB_LOG" || fail "loaded after SIG$sig (uid $runner)"
    done
  done
}

seccomp_sha256sums_ships_the_profiles_hash() {
  local dir="$ROOT/deploy/seccomp"
  [[ -f "$dir/SHA256SUMS" ]] || fail 'deploy/seccomp/SHA256SUMS is missing'
  (cd "$dir" && sha256sum -c --strict SHA256SUMS > "$WORK/sums.out" 2>&1) || fail "sha256sum -c: $(cat "$WORK/sums.out")"
  (( $(wc -l < "$dir/SHA256SUMS") == 1 )) || fail 'deploy/seccomp/SHA256SUMS does not have exactly one line'
  grep -Eq '^[0-9a-f]{64}  fa-code-executor\.json$' "$dir/SHA256SUMS" || fail 'deploy/seccomp/SHA256SUMS has no line for fa-code-executor.json'
}
a_seccomp_profile_that_matches_its_git_blob_loads() {
  # Without git: checked against deploy/seccomp/SHA256SUMS.
  [[ ! -e .git ]] || fail 'the case repo is a git checkout'
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  expect_out_has "$L_SECCOMP_VERIFIED"
  # In a git checkout: checked against both its blob at HEAD and SHA256SUMS.
  : > "$STUB_LOG"
  git_commit_copy
  run_step 0 0
  expect_rc0
  expect_calls "${CALLS_SUDO_N[@]}"
  expect_out_has "say:   $SECCOMP_F matches its git blob at HEAD ($(git rev-parse "HEAD:$SECCOMP_F")) and the release's sha256 in deploy/seccomp/SHA256SUMS ($SECCOMP_SUM)"
}
a_seccomp_profile_edited_after_the_commit_is_refused() {
  run_executor old111 docker-default
  git_commit_copy
  printf '\n' >> "$SECCOMP_F"
  run_step 0 0
  expect_seccomp_refused "differs from its git blob at HEAD ($(git rev-parse "HEAD:$SECCOMP_F")); restore it with: git checkout -- $SECCOMP_F"
  # Also refuses in non-interactive mode and never touches a running executor.
  : > "$STUB_LOG"
  run_step 0 1
  expect_seccomp_refused "differs from its git blob at HEAD"
  # Without git, an edited seccomp profile is still refused against SHA256SUMS.
  rm -rf .git
  : > "$STUB_LOG"
  run_step 0 1
  expect_seccomp_refused "does not match the release's sha256 in deploy/seccomp/SHA256SUMS; use the file from the release"
}
a_wrong_seccomp_sha256sums_refuses_the_step() {
  run_executor old111 docker-default
  printf '%064d  fa-code-executor.json\n' 0 > deploy/seccomp/SHA256SUMS
  run_step 0 0
  expect_seccomp_refused "does not match the release's sha256 in deploy/seccomp/SHA256SUMS; use the file from the release"
  # In a git checkout, a matching HEAD blob still requires a matching SHA256SUMS line.
  git_commit_copy
  : > "$STUB_LOG"
  run_step 0 0
  expect_seccomp_refused "does not match the release's sha256 in deploy/seccomp/SHA256SUMS; restore both with: git checkout -- $SECCOMP_F deploy/seccomp/SHA256SUMS"
}
a_missing_seccomp_sha256sums_or_line_is_refused() {
  run_executor old111 docker-default
  # Missing line in deploy/seccomp/SHA256SUMS (without git).
  printf '%s  other-profile.json\n' "$SECCOMP_SUM" > deploy/seccomp/SHA256SUMS
  run_step 0 0
  expect_seccomp_refused "does not match the release's sha256 in deploy/seccomp/SHA256SUMS; use the file from the release"
  # Missing deploy/seccomp/SHA256SUMS file (without git).
  rm -f deploy/seccomp/SHA256SUMS
  : > "$STUB_LOG"
  run_step 0 0
  expect_seccomp_refused 'cannot be checked: this is not a git checkout and deploy/seccomp/SHA256SUMS is missing'
  # Missing deploy/seccomp/SHA256SUMS file (in a git checkout).
  git_commit_copy
  : > "$STUB_LOG"
  run_step 0 0
  expect_seccomp_refused 'cannot be checked: deploy/seccomp/SHA256SUMS is missing; restore it with: git checkout -- deploy/seccomp/SHA256SUMS'
  # Missing line in deploy/seccomp/SHA256SUMS (in a git checkout; "." must match literally).
  printf '%s  fa-code-executorXjson\n' "$SECCOMP_SUM" > deploy/seccomp/SHA256SUMS
  : > "$STUB_LOG"
  run_step 0 0
  expect_seccomp_refused "does not match the release's sha256 in deploy/seccomp/SHA256SUMS; restore both with: git checkout -- $SECCOMP_F deploy/seccomp/SHA256SUMS"
}
a_symlinked_or_non_regular_seccomp_profile_is_refused() {
  run_executor old111 docker-default
  cp "$SECCOMP_F" "$CASE/elsewhere.json"
  rm -f "$SECCOMP_F"
  ln -s "$CASE/elsewhere.json" "$SECCOMP_F"
  run_step 0 0
  expect_seccomp_refused "$SECCOMP_F is a symbolic link; only the regular file this checkout ships is loaded"
  rm -f "$SECCOMP_F"
  : > "$STUB_LOG"
  run_step 0 0
  expect_seccomp_refused "$SECCOMP_F is not a regular file; only the regular file this checkout ships is loaded"
}
recreate_refuses_a_mismatched_seccomp_profile() {
  run_executor old111 docker-default
  git_commit_copy
  printf '\n' >> "$SECCOMP_F"
  declare -F sandbox_profile_recreate_executor > /dev/null || fail 'sandbox_profile_recreate_executor is not defined'
  RC=0
  OUT="$(sandbox_profile_recreate_executor 2>&1)" || RC=$?
  expect_rc0
  [[ -z "$(compose_calls)" ]] || fail "compose ran despite tampered seccomp: $(compose_calls)"
  expect_out_has "warn: Not recreating code-executor: $SECCOMP_F differs from its git blob at HEAD"
}

passed=0 failed=0 n=0
run_test() {
  local name="$1"; shift
  n=$((n + 1))
  rm -f "$WORK/reason"
  if (
    # A copy of the repository layout with the shipped AppArmor and seccomp
    # profiles and their checksums, so the relative profile paths resolve from
    # the working directory. It is not a git checkout unless a case makes it
    # one.
    CASE="$WORK/case-$n"
    mkdir -p "$CASE/repo/deploy/apparmor" "$CASE/repo/deploy/seccomp" "$CASE/stubs" "$CASE/sbin" "$CASE/apparmor.d" "$CASE/policy" "$CASE/docker"
    cp "$ROOT/deploy/apparmor/fa-code-executor" "$ROOT/deploy/apparmor/fa-code-executor-abi3" "$ROOT/deploy/apparmor/fa-code-executor-relaxed" "$ROOT/deploy/apparmor/fa-code-executor-relaxed-abi3" "$CASE/repo/deploy/apparmor/"
    cp "$ROOT/deploy/apparmor/SHA256SUMS" "$CASE/repo/deploy/apparmor/" 2> /dev/null || true
    cp "$ROOT/deploy/seccomp/fa-code-executor.json" "$CASE/repo/deploy/seccomp/"
    cp "$ROOT/deploy/seccomp/SHA256SUMS" "$CASE/repo/deploy/seccomp/" 2> /dev/null || true
    cp "$WORK/stub-src/"* "$CASE/stubs/"
    STUB_LOG="$CASE/log"; : > "$STUB_LOG"
    printf 'Y\n' > "$CASE/enabled"
    printf '1\n' > "$CASE/userns"
    SANDBOX_APPARMOR_ENABLED="$CASE/enabled" SANDBOX_APPARMOR_SBIN="$CASE/sbin"
    SANDBOX_APPARMOR_D="$CASE/apparmor.d" SANDBOX_APPARMOR_POLICY="$CASE/policy" SANDBOX_USERNS_RESTRICT="$CASE/userns"
    UNAME=Linux ID_U=1000 PARSER_RC=0 DOCKER_STATE="$CASE/docker"
    export STUB_LOG SANDBOX_APPARMOR_ENABLED SANDBOX_APPARMOR_SBIN SANDBOX_APPARMOR_D SANDBOX_APPARMOR_POLICY SANDBOX_USERNS_RESTRICT UNAME ID_U PARSER_RC DOCKER_STATE
    unset SUDO_N_FAIL INSTALL_CORRUPT INSTALL_PARTIAL INSTALL_FAIL RM_FAIL SWAP_TO_LINK INSTALL_SIGNAL PARSER_MODE PARSER_NOLIST RECREATE_RC PROFILE_AFTER STUB_PROJECT DOCKER_PS_RC SWAP_AFTER_CHECK NO_HASH_OBJECT PARSER_VERSION
    PATH="$CASE/stubs:$TOOLS"
    hash -r
    set_expectations
    cd "$CASE/repo"
    "$@"
  ); then
    printf 'PASS %s\n' "$name"; passed=$((passed + 1))
  else
    printf 'FAIL %s: %s\n' "$name" "$(cat "$WORK/reason" 2>/dev/null || printf 'stopped without a reason')"; failed=$((failed + 1))
  fi
}
for t in \
  the-command-is-the-sudo-reload \
  loads-the-profile-with-sudo \
  non-root-dash-y-uses-sudo-n \
  interactive-on-a-terminal-uses-sudo-without-n \
  a-terminal-does-not-override-dash-y \
  interactive-without-a-terminal-uses-sudo-n \
  explains-before-running \
  never-loads-the-relaxed-profile \
  unconfined-loads-nothing \
  skip-is-honoured \
  skip-without-apparmor-says-only-not-needed \
  apparmor-disabled-loads-nothing \
  darwin-loads-nothing \
  parser-not-installed \
  parser-found-in-the-sbin-dirs \
  a-rerun-reloads \
  a-failed-load-warns-and-continues \
  a-failed-load-on-a-terminal-has-no-by-hand-list \
  sudo-n-failure-prints-the-hand-commands \
  root-runs-the-parser-without-sudo \
  root-on-a-terminal-runs-without-sudo \
  no-sudo-and-not-root \
  profile-missing-from-the-checkout \
  an-installed-copy-that-differs-is-not-loaded \
  a-profile-that-matches-its-git-blob-loads \
  a-profile-swapped-after-its-check-is-not-loaded \
  a-profile-edited-after-the-commit-is-refused \
  git-blob-is-checked-when-the-checkout-is-another-users \
  a-copy-without-git-is-checked-by-its-sha256sums \
  a-wrong-sha256sums-refuses-the-profile \
  an-edited-profile-without-git-is-refused \
  a-missing-sha256sums-without-git-is-refused \
  abi3-profile-loads-on-apparmor-3-parser \
  sha256sums-ships-the-profiles-hashes \
  the-userns-setting-is-reported-and-never-written \
  a-profile-loaded-in-complain-mode-is-warned-about \
  a-parser-that-lists-nothing-is-warned-about \
  standalone-runs-the-same-sequence \
  standalone-without-a-terminal-uses-sudo-n-even-without-dash-y \
  standalone-skip-and-options \
  standalone-no-recreate-loads-and-leaves-the-running-executor \
  a-running-unconfined-executor-is-recreated-after-the-load \
  a-confined-executor-is-left-alone \
  no-running-executor-recreates-nothing \
  a-failed-recreate-prints-the-hand-command-and-the-step-still-succeeds \
  the-recreate-touches-only-code-executor \
  the-helper-changes-nothing-else \
  install-runs-the-step-before-the-profile-check \
  install-ps1-names-windows \
  a-copy-that-fails-verification-leaves-the-old-profile-in-place \
  the-install-goes-through-a-temp-file-and-a-rename \
  a-symlinked-source-is-refused \
  a-non-regular-source-is-refused \
  a-git-checkout-also-checks-sha256sums \
  a-clean-filter-cannot-change-what-is-checked \
  a-source-swapped-to-a-symlink-after-the-check-is-not-copied \
  the-privileged-install-reads-stdin-not-the-source-path \
  a-failed-remove-is-reported-honestly \
  a-failed-install-leaves-no-partial-new \
  a-stale-new-from-an-earlier-run-is-replaced \
  a-signal-while-staged-removes-the-copy \
  seccomp-sha256sums-ships-the-profiles-hash \
  a-seccomp-profile-that-matches-its-git-blob-loads \
  a-seccomp-profile-edited-after-the-commit-is-refused \
  a-wrong-seccomp-sha256sums-refuses-the-step \
  a-missing-seccomp-sha256sums-or-line-is-refused \
  a-symlinked-or-non-regular-seccomp-profile-is-refused \
  recreate-refuses-a-mismatched-seccomp-profile; do
  run_test "$t" "${t//-/_}"
done
printf 'RESULT passed=%s failed=%s\n' "$passed" "$failed"
[[ "$failed" -eq 0 ]]

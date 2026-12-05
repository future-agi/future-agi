#!/usr/bin/env bash
# The baseline shard Python environment (futureagi/.venv), built once per run
# by the shard-env job of backend-ci.yml and handed to the shards as an
# artifact of that run, instead of every shard downloading, unpacking, copying
# and byte-compiling the same frozen uv.lock.
#
#   venv.sh key            print key=<digest of every input that decides what
#                          `uv sync` puts in .venv on this runner>, or nothing
#                          when this runner has no system Python $UV_PYTHON
#   venv.sh pack DIR       archive .venv with KEY into DIR and write the
#                          archive's sha256 to GITHUB_OUTPUT (the build job only)
#   venv.sh restore DIR    unpack DIR's archive into .venv only when it was
#                          built under this job's KEY, has the sha256 the build
#                          job reported (OFFERED_SHA256, a job output, never
#                          read from the artifact) and its interpreter runs
#
# Run from futureagi/. restore never fails a job: whatever it rejects leaves
# no .venv behind, so setup.sh installs exactly as it did before. setup.sh's
# `uv sync --frozen` also runs on a restored environment and repairs anything
# that differs from uv.lock; lock-wheels then installs the run's wheels on top.
# key exits 0 without a key when there is no system interpreter: the key step
# is not soft, and such a job still installs (uv fetches its own Python).
set -euo pipefail
# A failed input read inside $(...) must fail the key, not drop out of it.
shopt -s inherit_errexit

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
archive=venv.tar.zst

system_python() {
  # The runner's system interpreter for UV_PYTHON (`--system`), found before
  # any install; pack refuses a .venv that links another one.
  local found
  found=$(uv python find --system "$UV_PYTHON" 2>/dev/null) || return 1
  [[ -n $found ]] || return 1
  printf '%s\n' "$found"
}

key() {
  : "${UV_PYTHON:?}" "${PROFILE:?}" "${ImageVersion:?}" "${RUNNER_OS:?}" "${RUNNER_ARCH:?}"
  local digest interpreter
  # Stdout is the step's GITHUB_OUTPUT: messages go to stderr and the summary.
  if ! interpreter=$(system_python); then
    printf '::notice title=Shard environment::No system Python %s on this runner; this job installs its own environment.\n' \
      "$UV_PYTHON" >&2
    printf 'Shard environment: no system Python %s here; no key.\n' "$UV_PYTHON" \
      >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
    return 0
  fi
  printf 'Shard environment: keyed on the system interpreter %s.\n' "$interpreter" \
    >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
  # The builder and a shard can land on different runner images in one run,
  # so the image release is part of the key (the venv links its interpreter).
  # Every UV_* variable in the environment is too: one that a job adds
  # (link mode, bytecode, index) changes what an install would produce.
  digest=$(
    {
      printf 'workspace=%s\n' "$PWD"
      printf 'runner=%s %s %s\n' "$RUNNER_OS" "$RUNNER_ARCH" "$ImageVersion"
      printf 'python=%s\n' "$UV_PYTHON"
      printf 'profile=%s\n' "$PROFILE"
      printf 'interpreter=%s\n' "$interpreter"
      uv --version
      env | LC_ALL=C grep '^UV_' | LC_ALL=C sort || true
      sha256sum uv.lock pyproject.toml uv.toml \
        "$here/action.yml" "$here/setup.sh" "$here/venv.sh"
    } | sha256sum | cut -d' ' -f1
  )
  printf 'key=backend-shard-venv-%s\n' "$digest"
}

pack() {
  local dir=$1 interpreter digest
  : "${KEY:?}" "${UV_PYTHON:?}" "${GITHUB_OUTPUT:?}"
  # The private package never goes into anything this job hands out.
  if [[ -e ee/cloud ]]; then
    echo '::error title=Shard environment::ee/cloud is present here; refusing to pack the environment' >&2
    return 1
  fi
  [[ -x .venv/bin/python ]]
  # Only an environment on the interpreter its key names: one built on any
  # other Python would be fetched by every shard and then rejected.
  if ! interpreter=$(system_python) ||
      [[ $(realpath -- .venv/bin/python) != "$(realpath -- "$interpreter")" ]]; then
    printf '::error title=Shard environment::.venv/bin/python is not the system Python %s; refusing to pack the environment\n' \
      "$UV_PYTHON" >&2
    return 1
  fi
  mkdir -p "$dir"
  tar -cf - .venv | zstd -q -T0 -3 -o "$dir/$archive"
  printf '%s\n' "$KEY" > "$dir/key"
  # The digest leaves through the job's outputs, never inside the artifact.
  digest=$(sha256sum "$dir/$archive" | cut -d' ' -f1)
  [[ $digest =~ ^[0-9a-f]{64}$ ]]
  printf 'sha256=%s\n' "$digest" >> "$GITHUB_OUTPUT"
  printf 'Shard environment: packed %s bytes (sha256 %s).\n' "$(stat -c %s "$dir/$archive")" "$digest" \
    >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
}

restore() {
  local dir=$1 started=$SECONDS reason='' size=0
  : "${KEY:?}" "${UV_PYTHON:?}" "${GITHUB_OUTPUT:?}"
  # Jobs that are offered nothing (the control and cloud suite jobs, a
  # paired timing run, or a run whose build failed, which shard-env reports)
  # install as before without a warning.
  if [[ -z ${OFFERED:-} ]]; then
    rm -rf "$dir"
    echo 'restored=false' >> "$GITHUB_OUTPUT"
    echo 'Shard environment: none offered; installed here.' >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
    return 0
  fi
  if [[ -f $dir/$archive ]]; then size=$(stat -c %s "$dir/$archive"); fi
  if [[ ${OFFERED_KEY:-} != "$KEY" ]]; then
    # Usually the build job ran on another runner image release.
    reason='it was built under another key'
  elif [[ ${FETCHED:-} != success ]]; then
    reason='the download failed'
  elif [[ -e .venv ]]; then
    reason='.venv already exists'
  elif [[ ! -f $dir/key || ! -f $dir/$archive ]]; then
    reason='the prepared environment is incomplete'
  elif [[ $(cat "$dir/key") != "$KEY" ]]; then
    reason='it was built from other inputs'
  elif [[ ! ${OFFERED_SHA256:-} =~ ^[0-9a-f]{64}$ ]]; then
    reason='no archive digest was offered'
  elif ! printf '%s  %s\n' "$OFFERED_SHA256" "$dir/$archive" | sha256sum -c --status -; then
    reason='its archive digest does not match'
  elif ! (set -o pipefail; zstd -q -dc "$dir/$archive" | tar -xf - .venv); then
    rm -rf .venv
    reason='the archive did not unpack'
  elif ! .venv/bin/python -I -c \
      'import sys; sys.exit(".".join(map(str, sys.version_info[:3])) != sys.argv[1])' \
      "$UV_PYTHON"; then
    rm -rf .venv
    reason="its interpreter is missing or is not Python $UV_PYTHON"
  fi
  rm -rf "$dir"
  if [[ -n $reason ]]; then
    printf '::warning title=Shard environment::Not restored (%s); installing it here instead.\n' "$reason"
    echo 'restored=false' >> "$GITHUB_OUTPUT"
    printf 'Shard environment: not restored (%s).\n' "$reason" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
  else
    echo 'restored=true' >> "$GITHUB_OUTPUT"
    printf 'Shard environment: restored %s bytes in %ss.\n' "$size" "$((SECONDS - started))" \
      >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
  fi
}

case "${1:-}" in
  key) key ;;
  pack) pack "${2:?}" ;;
  restore) restore "${2:?}" ;;
  *) echo 'usage: venv.sh key | pack DIR | restore DIR' >&2; exit 2 ;;
esac

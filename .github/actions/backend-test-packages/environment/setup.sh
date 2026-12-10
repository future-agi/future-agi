#!/usr/bin/env bash
set -euo pipefail
# tuned passes flags: UV_COMPILE_BYTECODE=false loses to uv.toml's
# compile-bytecode = true (uv 0.13.9). Python compiles on first import instead.
sync_flags=()
case "$PROFILE" in
  baseline|overlap) ;;
  tuned) sync_flags=(--no-compile-bytecode --link-mode hardlink) ;;
  *) echo 'Unknown backend setup profile' >&2; exit 2 ;;
esac
if [[ ${INCLUDE_TORCH:-false} != true && -f uv.lock ]]; then
  lock_wheels="$(dirname "${BASH_SOURCE[0]}")/../../../../futureagi/.ci/lock_wheels.py"
  torch_pkgs=$(python3 -I "$lock_wheels" skip-torch-cuda uv.lock)
  while IFS= read -r pkg; do
    [[ -n $pkg ]] && sync_flags+=(--no-install-package "$pkg")
  done <<< "$torch_pkgs"
fi
# `up` never pulls (--pull never), so a registry error cannot fail the health
# gate unretried. The images come from the retried prefetch the job started in
# the background (backend-ci.yml); a job with no prefetch pulls them here.
# SERVICES (space-separated) limits both to those services; empty is all.
read -r -a services <<< "${SERVICES:-}"
pull_images() {
  local log=$RUNNER_TEMP/service-pull.log status_file=$RUNNER_TEMP/service-pull.status status
  if [[ ! -e $log ]]; then
    bash "$(dirname "${BASH_SOURCE[0]}")/../../../scripts/registry-retry.sh" "Service image pull" \
      docker compose -f docker-compose.test.yml -p futureagi-test pull --quiet ${services[@]+"${services[@]}"}
    return
  fi
  # Retries and timeouts bound the prefetch; this only covers a prefetch that died.
  for _ in $(seq 900); do [[ -s $status_file ]] && break; sleep 2; done
  cat "$log"
  [[ -s $status_file ]] || { echo "::error::The service image prefetch did not finish."; return 1; }
  status=$(< "$status_file")
  if [[ $status != 0 ]]; then
    echo "::error::The service image prefetch failed (exit $status); the test services are not started."
    return 1
  fi
}
compose() {
  local started=$SECONDS status=0
  pull_images && docker compose -f docker-compose.test.yml -p futureagi-test up -d --pull never --wait --wait-timeout 180 ${services[@]+"${services[@]}"} || status=$?
  printf 'Service startup and health: %ss (exit %s)\n' "$((SECONDS-started))" "$status"
  return "$status"
}
if [[ $PROFILE != baseline ]]; then
  # Same shell owns the only `up`, so wait returns its actual exit status.
  compose > "$RUNNER_TEMP/compose-health.log" 2>&1 &
  service_pid=$!
fi
sync_start=$SECONDS
sync_status=0
# The URL-pinned lock wheels and a wheel of the sdist-only hdbscan come from
# this run's plan job; the action's next step installs them (../lock-wheels).
uv sync --frozen --all-extras --no-install-package en-core-web-sm --no-install-package hdbscan \
  ${sync_flags[@]+"${sync_flags[@]}"} || sync_status=$?
sync_seconds=$((SECONDS - sync_start))
# `lock_wheels.py check` then requires hdbscan, whichever workflow calls it.
if [[ -d .venv ]]; then echo hdbscan > .venv/skipped-built-packages; fi
health_status=0
if [[ $PROFILE == baseline ]]; then
  compose > "$RUNNER_TEMP/compose-health.log" 2>&1 || health_status=$?
else
  wait "$service_pid" || health_status=$?
fi
cat "$RUNNER_TEMP/compose-health.log"
if (( sync_status || health_status )); then
  printf 'dependency sync=%d service health=%d\n' "$sync_status" "$health_status" >&2
  exit 1
fi
# No later `uv run` may resync away the extras or shift compilation into an
# unmeasured step. Leave production uv.toml and all non-shard builds alone.
printf 'UV_PYTHON=%s\nUV_NO_SYNC=true\n' "$UV_PYTHON" >> "$GITHUB_ENV"
import_start=$SECONDS
.venv/bin/python -c 'import sys, django, pytest; assert sys.version_info[:3] == (3, 12, 3)'
printf 'Setup profile: %s; uv cache hit: %s; sync %ss; first Django/pytest import %ss; restore through first import %ss.\n' \
  "$PROFILE" "${UV_CACHE_HIT:-false}" "$sync_seconds" "$((SECONDS-import_start))" "$(( $(date +%s) - $(cat "$RUNNER_TEMP/backend-setup-start") ))" >> "$GITHUB_STEP_SUMMARY"

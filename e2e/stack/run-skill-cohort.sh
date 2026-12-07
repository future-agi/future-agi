#!/usr/bin/env bash
# The ordinary suite is the exact complement on each of its original stacks.
set -euo pipefail
cohort=${1:?cohort name}
export SKILLS_COHORT="$cohort"
coverage=e2e/scripts/skills-coverage.py
if [[ $cohort == ordinary ]]; then
  pattern=$(python3 -I "$coverage" ordinary)
  exec bin/e2e test --grep "$pattern"
fi
tmp=$(mktemp -d "${RUNNER_TEMP:?}/skills-results.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
PLAYWRIGHT_JSON_OUTPUT_FILE="$tmp/list.json" bin/e2e test --list --reporter=json >"$tmp/discovery.log" 2>&1 || {
  rc=$?; echo "Browser discovery failed (exit $rc)" >&2; exit "$rc";
}
pattern=$(python3 -I "$coverage" pattern "$tmp/list.json" "$cohort")
# Keep raw diagnostics and private attachments on this ephemeral machine.
rc=0
export PLAYWRIGHT_JSON_OUTPUT_FILE="$tmp/results.json"
# Only the masked screenshot fixture writes here; never collect from test-results.
SKILLS_FAILURE_SCREENSHOT_DIR=$(mktemp -d "${RUNNER_TEMP}/skills-masked.XXXXXX")
export SKILLS_FAILURE_SCREENSHOT_DIR
if [[ $cohort == native ]]; then
  python3 -I e2e/stack/verify-skill-packages.py "$RUNNER_TEMP/skill-pair" "$SKILL_TRACE_PAIR_SHA256" \
    "$CTXHUB_APP_COMMIT" "$SDK_COMMIT" "$TRACEAI_COMMIT" --require-sums >/dev/null
  e2e/stack/run-skills-native-ci.sh "$RUNNER_TEMP/skill-pair" "$RUNNER_TEMP/native-python" >"$tmp/native.log" 2>&1 || rc=$?
else
  if [[ $cohort == host || $cohort == campaign-* ]]; then export SKILLS_CAMPAIGN_PREFLIGHT=1; fi
  # The receipt counts one pass on the first attempt (skills-coverage.py), never a retry.
  bin/e2e test --grep "$pattern" --retries=0 --reporter=json --trace off >"$tmp/browser.log" 2>&1 || rc=$?
fi
# Allowlisted observation lines (status, error code, elapsed ms; no bodies or ids), pass or fail.
if [[ -s $tmp/results.json ]]; then
  observed=$(python3 -I "$coverage" observations "$tmp/results.json" || true)
  if [[ -n $observed ]]; then
    printf 'Skills %s observations:\n%s\n' "$cohort" "$observed" >&2
    if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
      printf '#### Skills %s observations\n```\n%s\n```\n' "$cohort" "$observed" >> "$GITHUB_STEP_SUMMARY"
    fi
  fi
fi
if (( rc != 0 )); then
  echo "Skills $cohort failed at suite (exit $rc)" >&2
  # The native runner's own stage messages (fixed strings it prints) are safe to show.
  if [[ $cohort == native && -s $tmp/native.log ]]; then
    grep -E '^(Native |Usage)' "$tmp/native.log" | tail -3 >&2 || true
  fi
  if [[ -n ${GITHUB_OUTPUT:-} ]] && compgen -G "$SKILLS_FAILURE_SCREENSHOT_DIR/*.png" >/dev/null; then
    printf 'screenshots=%s\n' "$SKILLS_FAILURE_SCREENSHOT_DIR" >> "$GITHUB_OUTPUT"
  fi
  # The checker names only manifest identities (never Playwright errors, argv or output).
  if [[ -s $tmp/results.json ]]; then
    # IDs, status, error class and spec file:line only; raw messages stay on this machine.
    echo "Skills $cohort results:" >&2
    python3 -I "$coverage" summary "$tmp/results.json" >&2 || true
    python3 -I "$coverage" receipt "$tmp/results.json" "$cohort" "$GITHUB_SHA" "$tmp/not-for-upload.json" || true
  fi
  exit "$rc"
fi
[[ $(git rev-parse HEAD) == "${GITHUB_SHA:?}" ]]
python3 -I "$coverage" receipt "$tmp/results.json" "$cohort" "$GITHUB_SHA" "$RUNNER_TEMP/$cohort.json"
exit "$rc"

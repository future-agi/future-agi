#!/bin/bash
# Usage (from e2e/, on the stack host):
#   demo/run.sh setup  <take> <email-domain>              fresh synthetic org through public APIs
#   demo/run.sh record <take> [fast=0|1] [chapters]       record the walkthrough for that org
#   demo/run.sh all    <take> <email-domain> [fast] [chapters]
#   demo/run.sh flows                                     run every product flow dry
#   demo/run.sh <flow>                                    run one flow dry: print its steps, check its selectors
#   demo/run.sh <flow> <take>                             record it (DEMO_APP_URL and accounts from the environment)
# The stack is reached through the public origin (demo/public-origin.mjs); E2E_APP_URL defaults to it.
set -euo pipefail
step="${1:-}"; take="${2:-}"; out="${DEMO_OUT_ROOT:-$HOME/demo-out}/$take"
export E2E_APP_URL="${E2E_APP_URL:-https://app.${DEMO_PUBLIC_DOMAIN:-acme-support.example}}"
usage() { sed -n 2,8p "$0"; echo "Flows: $(cd demo/flows && ls ./*.flow.ts | sed 's#^\./##; s#\.flow\.ts$##' | tr '\n' ' ')"; exit 2; }
setup() { rm -rf "$out"; mkdir -p "$out"; node demo/setup.mjs "$out/state.json" "$1" > "$out/setup.log" 2>&1 || { tail -20 "$out/setup.log"; exit 1; }; echo "$1" > "$out/email-domain"; echo "SETUP_OK $out"; }
email_domain() { if [ -z "${DEMO_EMAIL_DOMAIN:-}" ] && [ -f "$out/email-domain" ]; then DEMO_EMAIL_DOMAIN="$(cat "$out/email-domain")"; export DEMO_EMAIL_DOMAIN; fi; }
record() {
  local fast="${1:-0}" chapters="${2:-1,2,3,4,5,6,7,8}"
  rm -rf "$out/shots" "$out/video" "$out/events.json"
  email_domain
  DEMO_STATE="$out/state.json" DEMO_OUT="$out" DEMO_FAST="$fast" DEMO_CHAPTERS="$chapters" \
    npx playwright test -c demo/playwright.demo.config.ts walkthrough > "$out/run.log" 2>&1 && code=0 || code=$?
  tail -40 "$out/run.log"; echo "EXIT=$code"
}
dry() { env -u DEMO_OUT npx playwright test -c demo/flows.config.ts "$@"; }
# A take is finished only when its video is cut, its text audited and its manifest written.
flow() {
  : "${DEMO_APP_URL:?the address of the app to record}"
  # A flow that installs its own stack finds its head while it runs; every other take has to name it before.
  grep -q '^  ownStack: true,' "demo/flows/$step.flow.ts" || node demo/recorder/manifest.ts --head > /dev/null
  mkdir -p "$out"; email_domain
  local code=0 dir raw read=--read-frames
  if [ "${DEMO_FRAME_AUDIT:-}" = off ]; then read=; fi
  for dir in "$out/$step"-desktop "$out/$step"-phone; do rm -rf "$dir"; done
  DEMO_OUT="$out" npx playwright test -c demo/flows.config.ts "flows/$step.flow.ts" || code=$?
  for dir in "$out/$step"-*/; do
    dir="${dir%/}"; raw="$dir/raw.webm"
    [ -f "$raw" ] || continue
    if grep -q '"ended": true' "$dir/events.json"; then
      python3 demo/postprocess.py "$raw" "$dir/events.json" "$dir" $read > "$dir/postprocess.json" || code=1
    else
      echo "NOT FINISHED $dir (see failure.png); this take cannot be used"
    fi
    node demo/recorder/audit.ts "$dir" || code=1
    node demo/recorder/manifest.ts "$dir" "$take" || code=1
  done
  echo "EXIT=$code"; return "$code"
}
case "$step" in
  setup) : "${2:?take}"; setup "${3:?email domain}";;
  record) : "${2:?take}"; record "${3:-0}" "${4:-}";;
  all) : "${2:?take}"; setup "${3:?email domain}"; record "${4:-0}" "${5:-}";;
  flows) dry;;
  ''|*[!a-z0-9-]*) usage;;
  *) [ -f "demo/flows/$step.flow.ts" ] || usage
     if [ -z "$take" ]; then dry "flows/$step.flow.ts"; else flow; fi;;
esac

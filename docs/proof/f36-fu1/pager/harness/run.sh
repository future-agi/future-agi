#!/usr/bin/env bash
# Observe TraceGrid pager clearance harness.
# usage: run.sh <frontend_dir> <out_dir>
# Mounts the real Observe TraceGrid in headless Chromium at 390x844 and
# 1440x900 and writes pager.json, screenshots, and run.log. Check the JSON
# for the verdict; the script exits 0 even when the measurement fails.
set -u
if [ $# -ne 2 ]; then echo "usage: $0 <frontend_dir> <out_dir>" >&2; exit 2; fi
HARNESS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FRONTEND="$(cd "$1" && pwd)" || { echo "no frontend dir: $1" >&2; exit 0; }
mkdir -p "$2"; OUT="$(cd "$2" && pwd)"
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/opt/pw-browsers}"
# Vite + Chromium run inside this one node process; it closes both before exit.
node "$HARNESS/pager.mjs" "$FRONTEND" "$OUT" 2>&1 | tee "$OUT/run.log"
exit 0

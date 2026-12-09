#!/usr/bin/env bash
# O28 walk check L-06-13 harness.
# usage: run.sh <frontend_dir> <out_dir>
# Mounts the real Observe SpanGrid/TraceGrid of <frontend_dir> in headless
# Chromium at 390x844 and 360x800, scrolls the centre viewport to Timestamp,
# writes <out_dir>/measure.json (+ PNGs, run.log). Always exits 0; the JSON
# carries pass/fail ("pass" = Spans grid at both widths).
set -u
if [ $# -ne 2 ]; then echo "usage: $0 <frontend_dir> <out_dir>" >&2; exit 2; fi
HARNESS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FRONTEND="$(cd "$1" && pwd)" || { echo "no frontend dir: $1" >&2; exit 0; }
mkdir -p "$2"; OUT="$(cd "$2" && pwd)"
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/opt/pw-browsers}"
# Vite + Chromium run inside this one node process; it closes both before exit.
node "$HARNESS/measure.mjs" "$FRONTEND" "$OUT" 2>&1 | tee "$OUT/run.log"
exit 0

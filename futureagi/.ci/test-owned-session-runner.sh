#!/usr/bin/env bash
# --help exits before service startup even if the early refusal is removed.
set -euo pipefail
cd "$(dirname "$0")/.."
run() {
    env -i PATH="$PATH" PYTHON_BIN=/bin/false FI_OWNED_SESSION_TESTS=1 "$@" bin/test --help
}
run >/dev/null
status=0
output=$(run CH25_DATABASE=caller_selected 2>&1) || status=$?
if [[ $status != 2 || $output != 'Refusing preselected database in owned session mode' ]]; then
    printf 'Expected preselected database refusal (2), got status %s: %s\n' "$status" "$output" >&2
    exit 1
fi

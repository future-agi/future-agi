#!/usr/bin/env bash
# --help exits before service startup even if the early refusal is removed.
set -euo pipefail
cd "$(dirname "$0")/.."
run() {
    env -i PATH="$PATH" PYTHON_BIN=/bin/false FI_OWNED_SESSION_TESTS=1 "$@" bin/test --help
}
run >/dev/null
# Each preselected database variable alone must be refused, even when its value
# is the neutral default bin/test would export itself.
for preselected in \
    CH25_DATABASE=caller_selected \
    CH_DATABASE=test_tfc \
    DATABASE_URL=postgres://test_user:test_password@localhost:15432/test_tfc; do
    status=0
    output=$(run "$preselected" 2>&1) || status=$?
    if [[ $status != 2 || $output != 'Refusing preselected database in owned session mode' ]]; then
        printf 'Expected preselected database refusal (2) for %s, got status %s: %s\n' \
            "${preselected%%=*}" "$status" "$output" >&2
        exit 1
    fi
done

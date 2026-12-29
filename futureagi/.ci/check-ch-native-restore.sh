#!/usr/bin/env bash
# Manual restore qualification after fetching a dump; not used by scheduled CI.
set -euo pipefail
cd "$(dirname "$0")/.."
run=${1:?usage: check-ch-native-restore.sh ABSOLUTE_RUN_DIRECTORY}
[[ $run == /* && -d $run && ! -e $run/out && ! -L $run/out ]] || {
    echo 'Restore not verified: expected an absolute run directory with no previous out' >&2
    exit 1
}

measure_rc=0
bash .ci/measure-ch-native.sh "$run/out" || measure_rc=$?
summary_rc=(0 0)
python3 -I .ci/ch_native_suites.py summary "$run/out" | tee "$run/summary.txt" \
    || summary_rc=("${PIPESTATUS[@]}")
printf 'Measurement exit: %d; summary exit: %d; tee exit: %d\n' "$measure_rc" "${summary_rc[@]}" >&2

python3 -I - "$run/out/db-preparation.json" <<'PY'
import json
import sys
from pathlib import Path

def invalid_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


receipt = Path(sys.argv[1])
try:
    prep = json.loads(receipt.read_text(encoding="utf-8"), parse_constant=invalid_constant)
except (OSError, ValueError) as exc:
    sys.exit(f"Restore not verified: {receipt}: {exc}")
if not isinstance(prep, dict):
    sys.exit(f"Restore not verified: expected a JSON object in {receipt}")
path, status = prep.get("path"), prep.get("status")
if (path, status) != ("restored dump", "ready"):
    sys.exit(f"Restore not verified: path={path!r}, status={status!r}")
print("Restore verified: restored dump (ready)")
PY

for rc in "$measure_rc" "${summary_rc[@]}"; do
    (( rc == 0 )) || exit "$rc"
done

#!/usr/bin/env bash
# Run on a fresh, disposable Linux VM with its own Docker daemon, not against
# existing services. Fixed published ports are part of the fixture contracts.
#
# To validate the restore path manually, start in futureagi/ after the workflow's
# package and locked wheel installs (Python 3.12.3, uv 0.13.9). Use Bash with gh
# installed and GH_TOKEN exported with actions:read on future-agi/future-agi:
# (
#   set -euo pipefail
#   command -v gh >/dev/null
#   : "${GH_TOKEN:?export a token with actions:read on future-agi/future-agi}"
#   run=$(mktemp -d); start=$SECONDS
#   GITHUB_REPOSITORY=future-agi/future-agi python3 -I .ci/fetch_migrated_db.py "$run/dump"
#   elapsed=$((SECONDS - start)); unset GH_TOKEN
#   rc=0
#   SAVED_DB_RECORD="$run/dump" DB_FETCH_SECONDS=$elapsed bash .ci/measure-ch-native.sh "$run/out" || rc=$?
#   python3 -I .ci/ch_native_suites.py summary "$run/out" | tee "$run/summary.txt"
#   grep -Fq 'restored dump (ready)' "$run/summary.txt"
#   exit "$rc"
# )
# A "migrated from zero" header means no usable dump was found or replayed;
# the measurement may be valid, but it is not a successful restore rerun.
# Compare Wall s and Setup s per file; the pytest log names its slowest phases.
set -euo pipefail
cd "$(dirname "$0")/.."
out=${1:?usage: measure-ch-native.sh NEW_ABSOLUTE_REPORT_DIRECTORY}
[[ $out == /* ]] || { echo 'Report directory must be absolute' >&2; exit 2; }
mkdir "$out"  # Do not mix results from different runs.
# key.sh and migrated_db.py both look up test-db in Backend CI's project.
# Serialize harnesses on this VM; refuse an existing project before arming down.
export COMPOSE_PROJECT_NAME=futureagi-test
mkdir -p "$HOME/.cache/ch-native"
exec 9>>"$HOME/.cache/ch-native/futureagi-test.lock"
flock -n 9 || { echo 'Another native measurement is running' >&2; exit 1; }
compose=(docker compose -p "$COMPOSE_PROJECT_NAME" -f docker-compose.test.yml -f .ci/compose.ch-native.yml)
project_label="label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
containers=$(docker ps -aq --filter "$project_label")
networks=$(docker network ls -q --filter "$project_label")
volumes=$(docker volume ls -q --filter "$project_label")
[[ -z $containers$networks$volumes ]] || { echo 'Compose project is already in use' >&2; exit 1; }
trap '"${compose[@]}" down -v' EXIT
"${compose[@]}" up -d --wait --wait-timeout 180

export DJANGO_SETTINGS_MODULE=tfc.settings.test LITELLM_MODE=PRODUCTION PYTHONHASHSEED=0
export PG_HOST=127.0.0.1 PG_PORT=15432 PG_DB=test_tfc PG_TEST_DB=test_tfc_test
export CH_HOST=127.0.0.1 CH25_HOST=127.0.0.1 CH_PORT=19000 CH25_HTTP_PORT=18123
export CH25_DATABASE=ch_rehearsal CH_DATABASE=ch_rehearsal FI_CH25_SCHEMA_APPLY_STRICT=1
export FI_LIVE_CH_TESTS=1 CH25_NATIVE_PORT=29073 CATALOG_SESSION_INTEGRATION=1
export FI_CH_TEST_SIDECAR_NATIVE_PORT=19000 FI_CH_TEST_SIDECAR_HTTP_PORT=18123
export FI_METRIC_CHANGES_TEST_NATIVE_PORT=19000 FI_METRIC_SCHEMA_TEST_HTTP_PORT=18123
export B20_CLICKHOUSE_PORT=19000
# The pause/resume cases require ownership of a host process, not a container
# port. Never signal a process from the calling shell's environment.
unset B20_OWNED_CH_SERVER_PID_FILE B20_OWNED_CH_SERVER_BINARY

# Verify the embedded engine and the native endpoints before enabling any DDL.
uv run --no-sync python -I - <<'PY'
import chdb
from clickhouse_driver import Client

print('chDB engine:', str(chdb.query('SELECT version()', 'CSV')).strip())
for port in (19000, 29073):
    client = Client('127.0.0.1', port=port, database='ch_rehearsal')
    try:
        if client.execute("SELECT hostName(), getMacro('replica')") != [('catalog-session-test', 'test-01')]:
            raise RuntimeError(f'Expected the owned test sidecar on {port}')
    finally:
        client.disconnect()
PY
# This job consumes the record in place: verify its checksums and full runtime
# key together (no artifact handoff). A failed replay must not enter the loop.
export UV_NO_SYNC=true  # use the locked environment installed by the workflow
unset PYTEST_ADDOPTS CI_PRESEED_DIGEST CI_PRESEED_DUMP
started=$SECONDS
status=ready
record=${SAVED_DB_RECORD:-}
db=("${compose[@]}" exec -T test-db)
if [[ -n $record ]] &&
    key=$(bash ../.github/actions/backend-test-packages/database/key.sh) &&
    bash ../.github/actions/backend-test-packages/database/verify-record.sh "$record" "$key" &&
    "${db[@]}" createdb -U test_user "$PG_TEST_DB" &&
    python3 -I .ci/db_dump.py restore "$record/dump.sql.gz" test_user "$PG_TEST_DB" "${db[@]}" &&
    CI_PRESEED_DIGEST="$out/replayed" uv run pytest .ci/migrated_db.py -q &&
    cmp "$out/replayed" "$record/preseed"; then
    prep='restored dump'
else
    # --create-db also replaces a partially restored or mismatched database.
    prep='migrated from zero'
    uv run pytest .ci/migrated_db.py --create-db -q || status=failed
fi
printf '{"path":"%s","status":"%s","seconds":%d}\n' "$prep" "$status" \
    "$(( ${DB_FETCH_SECONDS:-0} + SECONDS - started ))" > "$out/db-preparation.json"
[[ $status == ready ]] || exit 1

# Point ambient connections and DB-marked tests at the same qualified DB.
export PG_DB="$PG_TEST_DB"
uv run --no-sync python -I .ci/ch_native_suites.py run "$out"

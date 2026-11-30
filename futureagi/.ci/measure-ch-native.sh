#!/usr/bin/env bash
# Run on a fresh, disposable Linux VM with its own Docker daemon, not against
# existing services. Fixed published ports are part of the fixture contracts.
set -euo pipefail
cd "$(dirname "$0")/.."
out=${1:?usage: measure-ch-native.sh NEW_ABSOLUTE_REPORT_DIRECTORY}
[[ $out == /* ]] || { echo 'Report directory must be absolute' >&2; exit 2; }
mkdir "$out"  # Do not mix results from different runs.
# Use the same name for project selection and overlay network interpolation.
export COMPOSE_PROJECT_NAME="ch-native-$$-$RANDOM"
compose=(docker compose -p "$COMPOSE_PROJECT_NAME" -f docker-compose.test.yml -f .ci/compose.ch-native.yml)
existing=$("${compose[@]}" ps -aq)
[[ -z $existing ]] || { echo 'Compose project is already in use' >&2; exit 1; }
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
# Use Backend CI's actual DB bootstrap. Rehearsal fixtures unblock the
# ambient PG connection without requesting pytest-django's db fixture; point
# that connection at the same migrated disposable DB for the measurement.
uv run --no-sync python -m pytest .ci/migrated_db.py --create-db -q
export PG_DB="$PG_TEST_DB"
uv run --no-sync python -I .ci/ch_native_suites.py run "$out"

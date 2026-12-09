#!/usr/bin/env bash
set -euo pipefail

repo=/srv/fleet/work/w1
python=$repo/futureagi/.venv/bin/python
archive=$repo/proof/ome18-0108/tests
db=test_o18_t
wt=/tmp/o18-test-wt
scratch=
created_db=0
created_wt=0
rel_test=agentcc/tests/test_upstream_client_fk_remedy_0108.py
rel_data=agentcc/tests/data/prism_0108_first_body_431d16eb.py.txt
negative=test_0108_first_body_refuses_erase_until_the_remedy_cascades

show() { printf '$'; printf ' %q' "$@"; printf '\n'; }
run() { show "$@"; "$@"; }
sql() {
    run docker exec -i o18-test-db-1 psql -U test_user -d "$1" -v ON_ERROR_STOP=1 -X -At -c "$2"
}
cleanup() {
    local rc=$?
    set +e
    cd "$repo" || rc=1
    if (( created_wt )); then
        run git -C "$repo" worktree remove --force "$wt" || rc=1
    fi
    if [[ -n $scratch ]]; then
        run rm -rf -- "$scratch" || rc=1
    fi
    if (( created_db )); then
        sql postgres "DROP DATABASE $db" || rc=1
        sql postgres "SELECT count(*) FROM pg_database WHERE datname = '$db'" || rc=1
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Preserve pytest's results and assertions, not application/driver startup logs.
# Also remove password-bearing lines before writing any output to the archive.
pytest_output() {
    awk '
        {sub(/(INFO|DEBUG|WARNING|ERROR|CRITICAL):[[:alnum:]_.]+:.*/, "")}
        tolower($0) ~ /password|passwd|credential|license|postgres(ql)?:\/\// {next}
        /^Using existing test database|^Creating test database|^collected |^collecting|^rootdir:|^configfile:|^platform .*pytest-|^plugins:|^asyncio:|^[=_]{3}|^PASSED |^FAILED |^ERROR |^SKIPPED |^XPASS |^XFAIL |^E[[:space:]]|^> |^Traceback |^ImportError|^ModuleNotFoundError|\.py::.*(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS|Using existing test database)|\.py:[0-9]+:/ {print; fflush()}
    '
}
pytest_run() {
    show "$python" -m pytest -p no:cacheprovider -s -rA "$@"
    "$python" -m pytest -p no:cacheprovider -s -rA "$@" 2>&1 | pytest_output
}

run date -u
run git -C "$repo" rev-parse HEAD
run git -C "$repo" diff --check -- futureagi/accounts/tests/hard_erase_source_sites.py
run sha256sum "$repo/futureagi/$rel_test" "$repo/futureagi/accounts/tests/hard_erase_source_sites.py"
run git -C "$repo" hash-object "$repo/futureagi/$rel_data"
run cmp "$repo/futureagi/$rel_data" <(git -C "$repo" show 431d16eb:futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py)
run sha256sum "$repo/docs/release/sql/0108_app_organization_fk_cascade.sql"
printf '$ until [ -f /tmp/o18/full.ready ]; do sleep 10; done\n'
until [ -f /tmp/o18/full.ready ]; do sleep 10; done
for attempt in {1..10}; do
    command=(docker exec -i o18-test-db-1 psql -U test_user -d postgres -v ON_ERROR_STOP=1 -X -At -c "CREATE DATABASE $db TEMPLATE o18_full")
    show "${command[@]}"
    if out=$("${command[@]}" 2>&1); then
        printf '%s\n' "$out"
        created_db=1
        break
    fi
    printf '%s\n' "$out"
    [[ $out == *'being accessed by other users'* ]] || exit 1
    sleep 5
done
(( created_db ))

printf '$ source /tmp/o18env.sh\n'
# shellcheck source=/dev/null
source /tmp/o18env.sh
printf '$ export PG_DB=%s PG_TEST_DB=%s PYTHONDONTWRITEBYTECODE=1\n' "$db" "$db"
export PG_DB="$db" PG_TEST_DB="$db" PYTHONDONTWRITEBYTECODE=1
run cd "$repo/futureagi"

db_oid_query="SELECT oid FROM pg_database WHERE datname = '$db'"
row_count_query='SELECT count(*) FROM django_migrations'
# Record only the database OID and the number of recorded migrations. The OID
# is unchanged across runs if pytest never drops and recreates the clone.
sql postgres "$db_oid_query"
sql "$db" "$row_count_query"

suite_rc=0
printf '\n# Rehearsal before the adjacent regression suite\n'
pytest_run "$rel_test" || suite_rc=1
printf '\n# Adjacent regression suite\n'
pytest_run \
    agentcc/tests/test_upstream_client_org_fk.py \
    agentcc/tests/test_hosted_migrations.py \
    accounts/tests/test_hard_erase_sql_source.py \
    accounts/tests/test_hard_erase_migrations_flow.py \
    tfc/tests/test_migration_bridge_offline.py || suite_rc=1
printf '\n# Order-independence rerun\n'
pytest_run "$rel_test" || suite_rc=1
sql postgres "$db_oid_query"
sql "$db" "$row_count_query"

printf '\n# Negative control: substitute a zero-byte remedy in a scratch copy only\n'
show mktemp -d /tmp/o18-test-empty.XXXXXX
scratch=$(mktemp -d /tmp/o18-test-empty.XXXXXX)
printf '%s\n' "$scratch"
show touch "$scratch/empty.sql"
touch "$scratch/empty.sql"
run wc -c "$scratch/empty.sql"
run git -C "$repo" worktree add --quiet --detach "$wt" 397e9f15c4a7c52e8c637480298abe20333cc248
created_wt=1
run mkdir -p "$(dirname "$wt/futureagi/$rel_data")"
run cp "$repo/futureagi/$rel_data" "$wt/futureagi/$rel_data"
run cp "$repo/futureagi/$rel_test" "$wt/futureagi/$rel_test"
run "$python" -I -B -c 'import re, sys; from pathlib import Path; p = Path(sys.argv[1]); content, count = re.subn(r"^REMEDY = \(\n.*?^\)", "REMEDY = Path(" + repr(sys.argv[2]) + ")", p.read_text(), flags=re.M | re.S); assert count == 1; p.write_text(content)' "$wt/futureagi/$rel_test" "$scratch/empty.sql"
run grep -n '^REMEDY' "$wt/futureagi/$rel_test"
run cd "$wt/futureagi"
import_cmd=("$python" -c 'import django; django.setup(); import agentcc.migrations as m; print(m.__file__)')
show "${import_cmd[@]}"
"${import_cmd[@]}" 2>&1 | grep -Fx "$wt/futureagi/agentcc/migrations/__init__.py"
expected_rc=0
pytest_run "$rel_test::$negative" | tee "$archive/negative-control.log" || expected_rc=$?
printf 'Negative-control pytest exit status: %d\n' "$expected_rc"
if [[ $expected_rc != 1 ]] \
    || ! grep -Fq 'AssertionError: R4:' "$archive/negative-control.log" \
    || grep -Fq 'cleanup could not restore' "$archive/negative-control.log"; then
    printf 'Negative control did not fail at R4 as expected.\n'
    suite_rc=1
fi
sql postgres "$db_oid_query"
sql "$db" "$row_count_query"
# The negative control deliberately fails after applying the first body, so
# this queries the surviving FK action to prove the exception cleanup ran.
fk_query="SELECT confdeltype FROM pg_constraint WHERE conrelid = 'agentcc_mcp_upstream_client'::regclass AND contype = 'f'"
fk_cmd=(docker exec -i o18-test-db-1 psql -U test_user -d "$db" -v ON_ERROR_STOP=1 -X -At -c "$fk_query")
show "${fk_cmd[@]}"
fk_action=$("${fk_cmd[@]}")
printf '%s\n' "$fk_action"
if [[ $fk_action != c ]]; then
    printf 'Negative-control teardown did not restore the cascading FK.\n'
    suite_rc=1
fi
run sha256sum "$repo/docs/release/sql/0108_app_organization_fk_cascade.sql"
run date -u
exit "$suite_rc"

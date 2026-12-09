#!/usr/bin/env bash
# Sourced by the independent experiments. All DB commands target the local container.
set -euo pipefail
root=/srv/fleet/work/w1
proof=$root/proof/ome18-0108/adversarial
wt=/tmp/o18-adv-wt
remedy=${O18_REMEDY_SQL:-$proof/remedy-d01f8af2c.sql}
container=o18-test-db-1
app=agentcc_mcp_upstream_client
migration=0108_mcp_upstream_client_per_app
prev=0107_mcp_registration_host
migfile=futureagi/agentcc/migrations/$migration.py
pin=397e9f15c4a7c52e8c637480298abe20333cc248
old=431d16ebee2d1fdc7f443c7d99668d1c05e64362
py=$root/futureagi/.venv/bin/python

trace() { printf '+ '; printf '%q ' "$@"; printf '\n'; }
run() { trace "$@"; "$@"; }
pg_cmd=(docker exec -i "$container" psql -U test_user -v ON_ERROR_STOP=1 -X)
postgres() { run "${pg_cmd[@]}" -d postgres "$@"; }
pg() { local db=$1; shift; run "${pg_cmd[@]}" -d "$db" "$@"; }
clone() { postgres -c "CREATE DATABASE $1 TEMPLATE $2"; }
drop() { postgres -c "DROP DATABASE IF EXISTS $1"; }
apply_remedy() {
    local db=$1
    trace "${pg_cmd[@]}" -d "$db" -f -
    printf '< %s\n' "$remedy"
    "${pg_cmd[@]}" -d "$db" -f - < "$remedy"
}
pg_file() {
    local db=$1 file=$2; shift 2
    trace "${pg_cmd[@]}" -d "$db" -f - "$@"
    printf '< %s\n' "$file"
    "${pg_cmd[@]}" -d "$db" -f - "$@" < "$file"
}
run_rc() {
    local rc=0 expected=$1; shift
    "$@" || rc=$?
    printf 'exit=%d expected=%d\n' "$rc" "$expected"
    [[ $rc == "$expected" ]]
}
manage() {
    local tree=$1 db=$2; shift 2
    printf '+ (cd %q; source /tmp/o18env.sh; export PG_DB=%q; ' "$tree/futureagi" "$db"
    printf '%q ' "$py" manage.py "$@"; printf ') [startup logs omitted]\n'
    (cd "$tree/futureagi"; source /tmp/o18env.sh; export PG_DB=$db; "$py" manage.py "$@") 2>&1 |
        awk '!/^[{].*"(level|event)"/ && !/^(INFO|DEBUG|WARNING|ERROR|CRITICAL)(:|[[:space:]])/'
}
py_file() {
    local tree=$1 db=$2 file=$3; shift 3
    printf '+ (cd %q; source /tmp/o18env.sh; export PG_DB=%q; ' "$tree/futureagi" "$db"
    printf '%q ' "$py" - "$@"; printf '< %q) [startup logs omitted]\n' "$file"
    (cd "$tree/futureagi"; source /tmp/o18env.sh; export PG_DB=$db; "$py" - "$@" < "$file") 2>&1 |
        awk '!/^[{].*"(level|event)"/ && !/^(INFO|DEBUG|WARNING|ERROR|CRITICAL)(:|[[:space:]])/'
}
status_fk() {
    pg "$1" -P pager=off -c "SELECT c.oid, c.conname, c.confdeltype, c.convalidated, pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey) WHERE c.conrelid='public.$app'::regclass AND c.contype='f' AND a.attname='app_organization_id' ORDER BY c.conname"
}
status_col() {
    pg "$1" -P pager=off -c "SELECT EXISTS (SELECT FROM information_schema.columns WHERE table_schema='public' AND table_name='$app' AND column_name='app_organization_id') app_column, EXISTS (SELECT FROM public.django_migrations WHERE app='prism' AND name='$migration') recorded_0108"
}
# PG16.16 adds random \restrict and \unrestrict tokens to dumps. Strip just
# those lines; do not sort, rewrite, or remove any schema statement.
dump() {
    local db=$1 file=$2; shift 2
    trace docker exec "$container" pg_dump -U test_user -s "$@" "$db"
    printf '| sed -E %q > %q\n' '/^\\(un)?restrict /d' "$file"
    docker exec "$container" pg_dump -U test_user -s "$@" "$db" | sed -E '/^\\(un)?restrict /d' > "$file"
}
compare() {
    trace sha256sum "$1" "$2"; sha256sum "$1" "$2"
    trace diff -u "$1" "$2"; diff -u "$1" "$2"
}

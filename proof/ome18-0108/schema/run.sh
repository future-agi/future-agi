#!/usr/bin/env bash
set -Eeuo pipefail
repo=/srv/fleet/work/w1
proof="$repo/proof/ome18-0108/schema"
wt=/tmp/o18-schema-wt
pin=397e9f15c4a7c52e8c637480298abe20333cc248
old=431d16ebee2d1fdc7f443c7d99668d1c05e64362
migration=futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
new_target=0108_mcp_upstream_client_per_app
old_target=0107_mcp_registration_host
python="$repo/futureagi/.venv/bin/python"
container=o18-test-db-1
old_callback=https://connect.synthetic.example.test/agentcc/mcp/connect/callback/
hosted_callback=https://connect.synthetic.example.test/connect/callback/
target_org=01801080-0000-4000-8000-000000000001
other_org=01801080-0000-4000-8000-000000000002
remedy_path="$repo/docs/release/sql/0108_app_organization_fk_cascade.sql"
# Never echo the environment or its values. Print only non-secret command arguments.
source /tmp/o18env.sh
export PYTHONDONTWRITEBYTECODE=1

show() { printf '+' >&2; printf ' %q' "$@" >&2; printf '\n' >&2; }
run() { show "$@"; "$@"; }
psql() {
    local db=$1; shift
    run docker exec -i "$container" psql -U test_user -d "$db" -v ON_ERROR_STOP=1 -X -P pager=off "$@"
}
psql_file() {
    local db=$1 file=$2; shift 2
    show docker exec -i "$container" psql -U test_user -d "$db" -v ON_ERROR_STOP=1 -X -P pager=off "$@" -f -
    printf '  stdin: %s\n' "$file" >&2
    docker exec -i "$container" psql -U test_user -d "$db" -v ON_ERROR_STOP=1 -X -P pager=off "$@" -f - < "$file"
}
create() {
    local db=$1 tpl=$2 rc i
    for ((i=1;i<=12;i++)); do
        psql postgres -c "CREATE DATABASE $db TEMPLATE $tpl" && return 0
        rc=$?
        sleep 3
    done
    return "$rc"
}
drop() { psql postgres -c "DROP DATABASE IF EXISTS $1"; }
dump() {
    local db=$1 tag=$2 file="$proof/$2.sql"
    printf '  stdout: %s\n' "$file" >&2
    run docker exec "$container" pg_dump -U test_user --schema-only --restrict-key=O18SchemaProof "$db" > "$file"
    test -s "$file"
    run sha256sum "$file"
}
query_snapshot() {
    local db=$1 input=$2 output=$3
    printf '  stdout: %s\n' "$proof/$output" >&2
    psql_file "$db" "$proof/$input" -A -t > "$proof/$output"
    test -s "$proof/$output"
    run sha256sum "$proof/$output"
}
migration_set() {
    local db=$1 tag=$2 file="$proof/$2.migrations"
    printf '  stdout: %s\n' "$file" >&2
    psql "$db" -A -t -c 'SELECT DISTINCT app, name FROM django_migrations ORDER BY app, name' > "$file"
    test -s "$file"
    run sha256sum "$file"
}
state() {
    dump "$1" "$2"
    query_snapshot "$1" catalog.sql "$2.catalog"
    migration_set "$1" "$2"
}
filter_django_logs() {
    sed -u -E $'s/\x1b\\[[0-9;]*[[:alpha:]]//g' |
        awk '!/\[(info|warning|error|debug|critical)[[:space:]]*\]/ && !/"level"[[:space:]]*:[[:space:]]*"(info|warning|error|debug|critical)"/ && !/^(INFO|WARNING|ERROR|DEBUG|CRITICAL)(:|[[:space:]])/'
}
dj_python() {
    local db=$1; shift
    (
        cd "$wt/futureagi"
        export PG_DB="$db"
        printf '  cwd=%s PG_DB=%s\n' "$PWD" "$PG_DB" >&2
        show "$python" "$@"
        "$python" "$@" 2>&1 | filter_django_logs
    )
}
dj() { dj_python "$1" manage.py "${@:2}"; }
old_body() {
    show git -C "$repo" show "$old:$migration"
    printf '  stdout: %s\n' "$wt/$migration" >&2
    git -C "$repo" show "$old:$migration" > "$wt/$migration"
    run git -C "$wt" hash-object "$migration"
}
new_body() {
    run git -C "$wt" checkout "$pin" -- "$migration"
    run git -C "$wt" diff --exit-code HEAD -- "$migration"
    run git -C "$wt" hash-object "$migration"
}
import_path() {
    local db=$1 out="$proof/import-path-$1.txt"
    dj_python "$db" -c 'import django; django.setup(); import importlib; mod = importlib.import_module("agentcc.migrations.0108_mcp_upstream_client_per_app"); print(mod.__file__)' | tee "$out"
    run grep -Fqx "$wt/$migration" "$out"
}
seed() {
    psql_file "$1" "$proof/seed.sql" -v stage1="$2" -v old_callback="$old_callback" -v hosted_callback="$hosted_callback"
}
prereads() {
    psql_file "$1" "$proof/prereads.sql" -v old_callback="$old_callback" "${@:2}"
}
no_migrations() {
    local db=$1 out="$proof/update-$1.txt"
    dj "$db" migrate prism --plan | tee "$out"
    dj "$db" migrate prism | tee -a "$out"
    dj "$db" showmigrations prism | tee -a "$out"
    run grep -Fq 'No planned migration operations.' "$out"
    run grep -Fq 'No migrations to apply.' "$out"
    run grep -Fq "[X] $new_target" "$out"
}
compare() {
    local a=$1 b=$2 exp=$3 rc=0
    local file="$proof/$a--$b.diff"
    run diff -u "$proof/$a" "$proof/$b" > "$file" || rc=$?
    run cat "$file"
    if [[ $rc != "$exp" ]]; then
        printf 'UNEXPECTED diff status %s (expected %s): %s\n' "$rc" "$exp" "$file" >&2
        checks_failed=1
    fi
}
normalized_compare() {
    local old_file=$1 new_file=$2
    local norm="$proof/$new_file.no-action-comparison"
    # Normalize only proven FK semantics, then require the rest of the file to match.
    run sed -E \
        -e 's/(FOREIGN KEY \(app_organization_id\) REFERENCES (public\.)?accounts_organization\(id\)) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED/\1 DEFERRABLE INITIALLY DEFERRED/' \
        -e '/^agentcc_mcp_upstream_.*app_organization_id/ s/\|f\|c\|a\|s\|t\|t\|t\|/|f|a|a|s|t|t|t|/' \
        -e 's/^accounts_organization\|"?RI_FKey_cascade_del"?\|9\|f\|f$/accounts_organization|"RI_FKey_noaction_del"|9|t|t/' \
        "$proof/$new_file" > "$norm"
    compare "$old_file" "${norm##*/}" 0
}
remedy() {
    psql_file "$1" "$remedy_path"
}
fk_oid() {
    psql "$1" -A -t -c "SELECT c.oid FROM pg_constraint c JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey) WHERE c.conrelid='public.agentcc_mcp_upstream_client'::regclass AND c.contype='f' AND a.attname='app_organization_id'"
}
noop_run() {
    local db=$1 baseline=$2 tag=$3 oid_before oid_after
    oid_before=$(fk_oid "$db")
    printf '%s %s OID before no-op: %s\n' "$db" "$tag" "${oid_before:-absent}"
    remedy "$db" 2>&1 | tee "$proof/$tag.remedy.txt"
    oid_after=$(fk_oid "$db")
    printf '%s %s OID after no-op: %s\n' "$db" "$tag" "${oid_after:-absent}"
    dump "$db" "$tag"
    compare "$baseline.sql" "$tag.sql" 0
    if [[ $oid_before != "$oid_after" ]]; then
        printf 'UNEXPECTED no-op OID change on %s\n' "$db" >&2
        checks_failed=1
    fi
    run grep -Fq 'nothing to do' "$proof/$tag.remedy.txt"
}
delete_counts() {
    psql_file "$1" "$proof/delete_counts.sql" -v target_org="$target_org" -v other_org="$other_org"
}
delete_org() {
    psql "$1" -c "DELETE FROM public.accounts_organization WHERE id = '$target_org'"
}
cleanup() {
    set +e
    local name
    for name in o18_s_r2old o18_s_r2fixed o18_s_rev o18_s_rev_ok o18_s_base_check o18_s_badshape o18_s_recheck_a o18_s_recheck_as; do drop "$name"; done
    if [[ -d "$wt" ]]; then run git -C "$repo" worktree remove --force "$wt"; fi
    psql postgres -A -t -c "SELECT datname FROM pg_database WHERE left(datname,6)='o18_s_' ORDER BY datname"
    run test ! -e "$wt"
}

phase=${1:-all}
checks_failed=0
if [[ $phase == all || $phase == prep ]]; then
    run date -u
    run docker exec "$container" pg_dump --version
    run git -C "$repo" worktree add --detach "$wt" "$pin"
    new_body
    old_body
    show git -C "$repo" show "$old^:futureagi/agentcc/services/mcp_upstream_oauth.py" '|' 'sed -n 115,119p;237,250p'
    git -C "$repo" show "$old^:futureagi/agentcc/services/mcp_upstream_oauth.py" | sed -n '115,119p;237,250p'
    run sha256sum "$remedy_path"
fi
if [[ $phase == prep ]]; then exit 0; fi
if [[ $phase == cleanup ]]; then cleanup; exit; fi

if [[ $phase == all || $phase == migrate ]]; then
    run date -u
    printf '+ wait until /tmp/o18/base.ready; check deadline each iteration\n'
    until [[ -f /tmp/o18/base.ready ]]; do
        [[ $(date -u +%H%M%S) < 045600 ]] || exit 2
        sleep 10
    done
    run date -u
    for db in o18_s_a o18_s_b o18_s_as o18_s_bs; do create "$db" o18_base; done

    old_body
    import_path o18_s_a
    dj o18_s_a migrate prism "$new_target"
    seed o18_s_as true
    prereads o18_s_as -v before_0108=1
    dj o18_s_as migrate prism "$new_target"
    seed o18_s_as false
    create o18_s_r2old o18_s_as

    new_body
    import_path o18_s_b
    no_migrations o18_s_a
    state o18_s_a A
    no_migrations o18_s_as
    state o18_s_as AS
    dj o18_s_b migrate prism "$new_target"
    state o18_s_b B
    seed o18_s_bs true
    prereads o18_s_bs -v before_0108=1
    dj o18_s_bs migrate prism "$new_target"
    seed o18_s_bs false
    create o18_s_rev o18_s_bs
    create o18_s_rev_ok o18_s_bs
    state o18_s_bs BS
fi

if [[ $phase == all || $phase == prove ]]; then
    run date -u
    run sha256sum "$remedy_path"
    for pair in 'A B' 'AS BS'; do
        read -r old_tag new_tag <<< "$pair"
        compare "$old_tag.sql" "$new_tag.sql" 1
        normalized_compare "$old_tag.sql" "$new_tag.sql"
        compare "$old_tag.catalog" "$new_tag.catalog" 1
        normalized_compare "$old_tag.catalog" "$new_tag.catalog"
        compare "$old_tag.migrations" "$new_tag.migrations" 0
    done
    for db in o18_s_a o18_s_b o18_s_as o18_s_bs; do
        psql "$db" -c "SELECT applied AT TIME ZONE 'UTC' AS applied_utc FROM django_migrations WHERE app='prism' AND name='$new_target'"
    done
    run wc -l "$proof/A.migrations" "$proof/B.migrations" "$proof/AS.migrations" "$proof/BS.migrations"
    query_snapshot o18_s_as data.sql AS.data
    query_snapshot o18_s_bs data.sql BS.data
    compare AS.data BS.data 0
    run grep -Ec '^[[:alnum:]_.]+\|[0-9]+$' "$proof/AS.data"
    run tail -3 "$proof/AS.data"
    prereads o18_s_as | tee "$proof/AS.prereads.txt"
    prereads o18_s_bs | tee "$proof/BS.prereads.txt"

    remedy o18_s_a
    state o18_s_a A-remedied
    remedy o18_s_as
    state o18_s_as AS-remedied
    for ext in sql catalog migrations; do
        compare "A-remedied.$ext" "B.$ext" 0
        compare "AS-remedied.$ext" "BS.$ext" 0
    done
    query_snapshot o18_s_as data.sql AS-remedied.data
    compare AS-remedied.data BS.data 0

    noop_run o18_s_a A-remedied A-remedy-2
    noop_run o18_s_as AS-remedied AS-remedy-2
    noop_run o18_s_b B B-remedy-1
    noop_run o18_s_b B B-remedy-2
    noop_run o18_s_bs BS BS-remedy-1
    noop_run o18_s_bs BS BS-remedy-2
    create o18_s_base_check o18_base
    dump o18_s_base_check base-before
    noop_run o18_s_base_check base-before base-remedy-1

    create o18_s_r2fixed o18_s_as
    delete_counts o18_s_r2old | tee "$proof/r2-old-before.txt"
    rc=0
    delete_org o18_s_r2old 2>&1 | tee "$proof/r2-old-delete.txt" || rc=$?
    printf 'old delete exit: %s\n' "$rc"
    [[ $rc == 1 ]] || { printf 'UNEXPECTED old organization delete status\n'; checks_failed=1; }
    run grep -Fq 'violates foreign key constraint' "$proof/r2-old-delete.txt"
    delete_counts o18_s_r2old | tee "$proof/r2-old-after.txt"
    compare r2-old-before.txt r2-old-after.txt 0
    delete_counts o18_s_r2fixed | tee "$proof/r2-fixed-before.txt"
    compare r2-old-before.txt r2-fixed-before.txt 0
    delete_org o18_s_r2fixed
    delete_counts o18_s_r2fixed | tee "$proof/r2-fixed-after.txt"
    run grep -Eq '^ +0$' "$proof/r2-fixed-after.txt"
    run grep -Eq '^ +0 +\| +1 +\| +1 +\| +2$' "$proof/r2-fixed-after.txt"

    dump o18_s_rev reverse-before
    dj o18_s_rev showmigrations prism | tee "$proof/reverse-before.showmigrations"
    rc=0
    dj o18_s_rev migrate prism "$old_target" | tee "$proof/reverse-failure.txt" || rc=$?
    printf 'conflicting reverse exit: %s\n' "$rc"
    [[ $rc == 1 ]] || { printf 'UNEXPECTED conflicting reverse exit\n'; checks_failed=1; }
    run grep -Eq 'could not create unique index|duplicate key value violates unique constraint' "$proof/reverse-failure.txt"
    run grep -Fq 'psycopg.errors.UniqueViolation' "$proof/reverse-failure.txt"
    run grep -Fq 'agentcc_mcp_upstream_client_one_per_issuer' "$proof/reverse-failure.txt"
    dump o18_s_rev reverse-after
    compare reverse-before.sql reverse-after.sql 0
    dj o18_s_rev showmigrations prism | tee "$proof/reverse-after.showmigrations"
    compare reverse-before.showmigrations reverse-after.showmigrations 0
    run grep -Fq "[X] $new_target" "$proof/reverse-after.showmigrations"

    psql o18_s_rev_ok -c "DELETE FROM public.agentcc_mcp_upstream_client WHERE app_organization_id = '$other_org'"
    dj o18_s_rev_ok migrate prism "$old_target" | tee "$proof/reverse-success.txt"
    dj o18_s_rev_ok showmigrations prism | tee "$proof/reverse-success.showmigrations"
    run grep -Fq "[ ] $new_target" "$proof/reverse-success.showmigrations"
    psql o18_s_rev_ok -c "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='public.agentcc_mcp_upstream_client'::regclass AND conname='agentcc_mcp_upstream_client_one_per_issuer'"
fi

if [[ $phase == all || $phase == probe ]]; then
    run date -u
    create o18_s_badshape o18_s_b
    run sha256sum "$remedy_path"
    psql_file o18_s_badshape "$proof/unvalidated-fk.sql"
    psql_file o18_s_badshape "$proof/fk-validation.sql"
    fk_oid o18_s_badshape
    rc=0
    remedy o18_s_badshape 2>&1 | tee "$proof/unvalidated-fk-remedy.txt" || rc=$?
    printf 'drift remedy exit: %s\n' "$rc"
    psql_file o18_s_badshape "$proof/fk-validation.sql"
    fk_oid o18_s_badshape
fi

if [[ $phase == recheck ]]; then
    run date -u
    run cp "$remedy_path" "$proof/remedy-revised-as-tested.sql"
    run sha256sum "$remedy_path" "$proof/remedy-revised-as-tested.sql"
    create o18_s_recheck_a o18_base
    old_body
    dj o18_s_recheck_a migrate prism "$new_target"
    new_body
    create o18_s_recheck_as o18_s_r2old
    state o18_s_recheck_a revised-A-before
    state o18_s_recheck_as revised-AS-before
    for ext in sql catalog migrations; do
        compare "A.$ext" "revised-A-before.$ext" 0
        compare "AS.$ext" "revised-AS-before.$ext" 0
    done
    remedy o18_s_recheck_a
    state o18_s_recheck_a revised-A-after
    remedy o18_s_recheck_as
    state o18_s_recheck_as revised-AS-after
    for ext in sql catalog migrations; do
        compare "revised-A-after.$ext" "B.$ext" 0
        compare "revised-AS-after.$ext" "BS.$ext" 0
    done
    query_snapshot o18_s_recheck_as data.sql revised-AS.data
    compare revised-AS.data BS.data 0
    noop_run o18_s_recheck_a revised-A-after revised-A-noop
    noop_run o18_s_recheck_as revised-AS-after revised-AS-noop
    noop_run o18_s_b B revised-B-noop1
    noop_run o18_s_b B revised-B-noop2
    noop_run o18_s_bs BS revised-BS-noop1
    noop_run o18_s_bs BS revised-BS-noop2
    noop_run o18_s_base_check base-before revised-base-noop
    delete_counts o18_s_recheck_as | tee "$proof/revised-r2-before.txt"
    compare r2-fixed-before.txt revised-r2-before.txt 0
    delete_org o18_s_recheck_as
    delete_counts o18_s_recheck_as | tee "$proof/revised-r2-after.txt"
    compare r2-fixed-after.txt revised-r2-after.txt 0
    dump o18_s_badshape revised-drift-before
    psql_file o18_s_badshape "$proof/fk-validation.sql"
    fk_oid o18_s_badshape
    rc=0
    remedy o18_s_badshape 2>&1 | tee "$proof/revised-drift-remedy.txt" || rc=$?
    printf 'revised drift remedy exit: %s\n' "$rc"
    [[ $rc == 3 ]] || { printf 'UNEXPECTED revised drift remedy exit\n'; checks_failed=1; }
    run grep -Fq 'has an unexpected shape' "$proof/revised-drift-remedy.txt"
    dump o18_s_badshape revised-drift-after
    compare revised-drift-before.sql revised-drift-after.sql 0
    psql_file o18_s_badshape "$proof/fk-validation.sql"
    fk_oid o18_s_badshape
    run cmp "$remedy_path" "$proof/remedy-revised-as-tested.sql"
fi

if [[ $phase == all ]]; then cleanup; fi
run date -u
exit "$checks_failed"

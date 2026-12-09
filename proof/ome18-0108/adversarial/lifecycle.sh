#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
wtmp=$(mktemp -d /tmp/o18-adv-lifecycle.XXXXXX)
trap 'rm -r "$wtmp"' EXIT
run date -u
postgres -Atc 'SELECT version()'
clone o18_v_life o18_base
clone o18_v_new o18_full
clone o18_v_fake o18_base
clone o18_v_initial o18_base
run git -C "$root" worktree add --detach "$wt" "$pin"
trace git -C "$root" show "$old:$migfile"
printf '> %q\n' "$wt/$migfile"
git -C "$root" show "$old:$migfile" > "$wt/$migfile"
run git -C "$wt" hash-object "$migfile"
run git -C "$root" hash-object "$migfile"

printf '\n=== Apply actual old body and run all apps on the new tree ===\n'
manage "$wt" o18_v_life migrate prism "$migration"
status_col o18_v_life
status_fk o18_v_life
py_file "$wt" o18_v_new "$proof/plan.py"
manage "$wt" o18_v_life sqlmigrate prism "$migration" | tee "$wtmp/old.sql"
manage "$root" o18_v_life sqlmigrate prism "$migration" | tee "$wtmp/new.sql"
trace sed '/^+/d' "$wtmp/old.sql"; sed '/^+/d' "$wtmp/old.sql" > "$wtmp/old.filtered"
trace sed '/^+/d' "$wtmp/new.sql"; sed '/^+/d' "$wtmp/new.sql" > "$wtmp/new.filtered"
run_rc 1 run diff -u "$wtmp/old.filtered" "$wtmp/new.filtered"
manage "$root" o18_v_life migrate
run_rc 0 manage "$root" o18_v_life migrate --check
run_rc 0 manage "$root" o18_v_new migrate --check
py_file "$root" o18_v_life "$proof/plan.py"
py_file "$root" o18_v_new "$proof/plan.py"
status_fk o18_v_life
status_fk o18_v_new
for db in o18_v_life o18_v_new; do
    rc=0
    manage "$root" "$db" makemigrations --check --dry-run || rc=$?
    printf 'makemigrations --check database=%s exit=%d\n' "$db" "$rc"
    dump "$db" "$wtmp/$db.sql"
done
run_rc 1 compare "$wtmp/o18_v_life.sql" "$wtmp/o18_v_new.sql"

printf '\n=== Fake-initial on a non-initial migration ===\n'
manage "$wt" o18_v_initial migrate prism "$migration" --fake-initial
status_col o18_v_initial
status_fk o18_v_initial

printf '\n=== --fake 0108 at 0107; then actual NEW full migrate and checks ===\n'
manage "$wt" o18_v_fake migrate prism "$migration" --fake
status_col o18_v_fake
status_fk o18_v_fake
apply_remedy o18_v_fake
manage "$root" o18_v_fake migrate
run_rc 0 manage "$root" o18_v_fake migrate --check
py_file "$root" o18_v_fake "$proof/plan.py"
status_col o18_v_fake
status_fk o18_v_fake

printf '\n=== Actual prior image: plan on the rolled-back image, then forward without DDL ===\n'
run git -C "$wt" restore -- "$migfile"
run git -C "$wt" checkout --detach a2f1e67e
run git -C "$wt" rev-parse HEAD
for db in o18_v_life o18_v_new; do
    run_rc 1 py_file "$wt" "$db" "$proof/plan.py"
done
manage "$root" o18_v_life migrate
status_fk o18_v_life

printf '\n=== Reverse NEW RunSQL on an OLD body database; then apply NEW body ===\n'
manage "$root" o18_v_life migrate prism "$prev"
status_col o18_v_life
status_fk o18_v_life
manage "$root" o18_v_life migrate
status_col o18_v_life
status_fk o18_v_life
dump o18_v_life "$wtmp/reapplied.sql"
compare "$wtmp/reapplied.sql" "$wtmp/o18_v_new.sql"

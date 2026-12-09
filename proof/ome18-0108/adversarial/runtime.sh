#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
printf '\n=== Real pre-0108 image graph on both applied histories ===\n'
run git -C "$wt" checkout --detach "$old^"
run git -C "$wt" rev-parse HEAD
run git -C "$wt" ls-tree HEAD -- "$migfile"
clone o18_v_runtime_old o18_v_oldseed
clone o18_v_runtime_new o18_v_newseed
for db in o18_v_runtime_old o18_v_runtime_new; do
    run_rc 1 py_file "$wt" "$db" "$proof/plan.py"
    py_file "$root" "$db" "$proof/plan.py"
    status_fk "$db"
done
printf '\n=== Actual shared and per-app registration code (only external vendor call stubbed) ===\n'
for db in o18_v_runtime_old o18_v_runtime_new; do
    py_file "$wt" "$db" "$proof/registration.py" old-shared
    py_file "$root" "$db" "$proof/registration.py" new-shared
    py_file "$root" "$db" "$proof/registration.py" new-app
    pg "$db" -c "SELECT md5(jsonb_agg(to_jsonb(c)-'registered_at' ORDER BY id)::text) registered_rows_hash, count(*) registered_rows FROM public.$app c WHERE issuer LIKE 'https://synthetic-registration.example.test/%'"
done
printf '\n=== Old ORM Collector organization delete on both applied histories ===\n'
py_file "$wt" o18_v_runtime_old "$proof/old_org_delete.py" blocked
py_file "$wt" o18_v_runtime_new "$proof/old_org_delete.py" cascaded
apply_remedy o18_v_runtime_old
py_file "$wt" o18_v_runtime_old "$proof/old_org_delete.py" cascaded

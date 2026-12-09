#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
work=$(mktemp -d /tmp/o18-adv-data.XXXXXX)
trap 'rm -r "$work"' EXIT
seed=$root/proof/ome18-0108/schema/seed.sql
old_db=o18_v_data_old
new_db=o18_v_data_new

clone o18_v_newseed o18_full
pg_file o18_v_newseed "$seed" -v stage1=1 -v old_callback=https://backend.example.test/agentcc/mcp/connect/callback/
pg_file o18_v_newseed "$seed" -v stage1=0 -v hosted_callback=https://app.example.test/connect/callback/
status_fk o18_v_newseed
printf '\n=== Canonical histories and matched seed; captures raw RI trigger identities ===\n'
clone "$old_db" o18_v_oldseed
clone "$new_db" o18_v_newseed
ri() {
    pg "$1" -P pager=off -c "SELECT c.oid fk_oid, c.conname, t.tgname, t.tgrelid::regclass AS relation, t.tgfoid::regproc AS trigger_function, t.tgtype, t.tgdeferrable, t.tginitdeferred, t.tgenabled FROM pg_constraint c JOIN pg_trigger t ON t.tgconstraint=c.oid WHERE c.conrelid='public.$app'::regclass AND c.contype='f' ORDER BY t.tgrelid::regclass::text,t.tgtype"
}
fingerprint() {
    pg "$1" -P pager=off -c "SELECT count(*) client_count, md5(jsonb_agg((to_jsonb(c)-'registered_at') ORDER BY id)::text) row_digest FROM public.$app c"
    pg "$1" -P pager=off -c "SELECT (SELECT count(*) FROM public.$app WHERE app_organization_id = '01801080-0000-4000-8000-000000000001') c1, (SELECT count(*) FROM public.accounts_organization WHERE id = '01801080-0000-4000-8000-000000000001') o1, (SELECT count(*) FROM public.$app WHERE app_organization_id = '01801080-0000-4000-8000-000000000002') c2, (SELECT count(*) FROM public.accounts_organization WHERE id = '01801080-0000-4000-8000-000000000002') o2"
}
org_delete() {
    pg "$1" -c "DELETE FROM public.accounts_organization WHERE id='01801080-0000-4000-8000-000000000001'"
}
for db in "$old_db" "$new_db"; do
    status_fk "$db"
    ri "$db"
    fingerprint "$db"
done

printf '\n=== Matched workload before remediation: deferred NO ACTION vs immediate cascade ===\n'
run_rc 1 org_delete "$old_db"
org_delete "$new_db"
pg_file "$old_db" "$proof/delete_reinsert.sql"
pg_file "$new_db" "$proof/delete_reinsert.sql"

printf '\n=== Remedy converges schema, but cannot reconcile previous data effects ===\n'
apply_remedy "$old_db"
for db in "$old_db" "$new_db"; do
    ri "$db"
    fingerprint "$db"
    dump "$db" "$work/$db.sql"
done
compare "$work/$old_db.sql" "$work/$new_db.sql"

printf '\n=== Validated catalog key whose data already has an orphan (bypassed check during a synthetic load) ===\n'
clone o18_v_orphan o18_v_oldseed
status_fk o18_v_orphan
pg o18_v_orphan -c "SET session_replication_role=replica; UPDATE public.$app SET app_organization_id='01801080-0000-4000-8000-000000000099' WHERE app_organization_id='01801080-0000-4000-8000-000000000001'; RESET session_replication_role"
dump o18_v_orphan "$work/orphan-before.sql"
fingerprint o18_v_orphan
status_fk o18_v_orphan
run_rc 3 apply_remedy o18_v_orphan
status_fk o18_v_orphan
fingerprint o18_v_orphan
dump o18_v_orphan "$work/orphan-after.sql"
compare "$work/orphan-before.sql" "$work/orphan-after.sql"

#!/bin/bash
# Lead's re-proof of the FINAL remedy file on PostgreSQL 16 (compose project o18).
set -u
R=/srv/fleet/work/w1/docs/release/sql/0108_app_organization_fk_cascade.sql
P() { docker exec -i "$@" o18-test-db-1 psql -U test_user -X -v ON_ERROR_STOP=1; }
q() { local db=$1; shift; docker exec -i o18-test-db-1 psql -U test_user -X -v ON_ERROR_STOP=1 -d "$db" "$@"; }
say() { echo; echo "\$ $*"; }
fk="SELECT oid, conname, confdeltype, condeferrable, condeferred, convalidated, obj_description(oid,'pg_constraint') AS comment FROM pg_constraint WHERE conrelid='agentcc_mcp_upstream_client'::regclass AND contype='f'"
remedy() { local db=$1; shift; say "psql -d $db $* -f remedy"; docker exec -i "$@" o18-test-db-1 psql -U test_user -X -v ON_ERROR_STOP=1 -d "$db" < "$R" 2>&1; echo "exit=$?"; }
dump() { docker exec o18-test-db-1 pg_dump -U test_user -s "$1" | grep -v '^\\\(un\)\?restrict' ; }
mk() { say "CREATE DATABASE $1 TEMPLATE $2"; q test_tfc -qc "CREATE DATABASE $1 TEMPLATE $2"; }
echo "remedy sha256: $(sha256sum $R | cut -d' ' -f1)"; echo "repo HEAD: $(git -C /srv/fleet/work/w1 rev-parse HEAD)"; date -u
# Old-body DB from the 0107 template, migrated with the first 0108 body in a scratch worktree.
WT=/tmp/o18-lead-wt; git -C /srv/fleet/work/w1 worktree add -q --detach $WT 397e9f15c4a7c52e8c637480298abe20333cc248
git -C /srv/fleet/work/w1 show 431d16ebee2d1fdc7f443c7d99668d1c05e64362:futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py > $WT/futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
say "git hash-object (old body in worktree)"; git hash-object $WT/futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
mk o18_l_old o18_base
say "PG_DB=o18_l_old manage.py migrate prism 0108 (OLD body, worktree)"
(cd $WT/futureagi && source /tmp/o18env.sh && PG_DB=o18_l_old /srv/fleet/work/w1/futureagi/.venv/bin/python manage.py migrate prism 0108_mcp_upstream_client_per_app --no-input 2>&1 | grep -E "Applying prism|No migrations|Error" )
git -C /srv/fleet/work/w1 worktree remove --force $WT
mk o18_l_new o18_s_b
for db in o18_l_old o18_l_new; do say "$db FK before"; q $db -Atc "$fk"; done
# 1 old: remedy twice
mk o18_l_old_c o18_l_old
q o18_l_old_c -qc "COMMENT ON CONSTRAINT agentcc_mcp_upstream_app_organization_id_c23b4713_fk_accounts_ ON agentcc_mcp_upstream_client IS 'synthetic operator note'"
mk o18_l_oldx o18_l_old
remedy o18_l_old; q o18_l_old -Atc "$fk"; dump o18_l_old > /tmp/o18/l_old1.sql
remedy o18_l_old; q o18_l_old -Atc "$fk"; dump o18_l_old > /tmp/o18/l_old2.sql
dump o18_s_b > /tmp/o18/l_b.sql
say "diff old-after-remedy vs new-only (o18_s_b)"; diff <(sed 1,20d /tmp/o18/l_old1.sql) <(sed 1,20d /tmp/o18/l_b.sql) && echo IDENTICAL
say "diff old after run 1 vs run 2"; diff /tmp/o18/l_old1.sql /tmp/o18/l_old2.sql && echo IDENTICAL
# 2 new-only: twice, no change
dump o18_l_new > /tmp/o18/l_new0.sql
remedy o18_l_new; remedy o18_l_new; q o18_l_new -Atc "$fk"; dump o18_l_new > /tmp/o18/l_new2.sql
say "diff new-only before vs after two runs"; diff /tmp/o18/l_new0.sql /tmp/o18/l_new2.sql && echo IDENTICAL
# 3 never-applied 0108
mk o18_l_0107 o18_base; remedy o18_l_0107
# 4 search_path without public: must stop, change nothing
remedy o18_l_oldx -e PGOPTIONS=-csearch_path=pg_catalog; q o18_l_oldx -Atc "$fk"
# 5 default REPEATABLE READ + concurrent second run waiting on the lock
sed 's/^COMMIT;$/SELECT pg_sleep(3);\nCOMMIT;/' "$R" > /tmp/o18/remedy-slow.sql
say "session 1: remedy with a 3 s pause before COMMIT; session 2 (default_transaction_isolation=repeatable read) starts 1 s later"
( docker exec -i o18-test-db-1 psql -U test_user -X -v ON_ERROR_STOP=1 -d o18_l_oldx < /tmp/o18/remedy-slow.sql 2>&1 | sed 's/^/[s1] /' ) &
sleep 1
docker exec -i -e "PGOPTIONS=-c default_transaction_isolation=repeatable\ read" o18-test-db-1 psql -U test_user -X -v ON_ERROR_STOP=1 -d o18_l_oldx < "$R" 2>&1 | sed 's/^/[s2] /'
wait; q o18_l_oldx -Atc "$fk"
# 6 comment kept
remedy o18_l_old_c; q o18_l_old_c -Atc "$fk"
# 7 disabled RI trigger on a cascading key: must stop
mk o18_l_dis o18_l_new
t=$(q o18_l_dis -Atc "SELECT tgname FROM pg_trigger WHERE tgconstraint=(SELECT oid FROM pg_constraint WHERE conrelid='agentcc_mcp_upstream_client'::regclass AND contype='f') AND tgrelid='accounts_organization'::regclass AND tgfoid='\"RI_FKey_cascade_del\"'::regproc")
say "ALTER TABLE accounts_organization DISABLE TRIGGER <the key's cascade trigger>"; q o18_l_dis -qc "ALTER TABLE accounts_organization DISABLE TRIGGER \"$t\""
remedy o18_l_dis
# 8 NOT VALID cascading key: must stop
mk o18_l_nv o18_l_new
q o18_l_nv -q -c "ALTER TABLE agentcc_mcp_upstream_client DROP CONSTRAINT agentcc_mcp_upstream_app_organization_id_c23b4713_fk_accounts_" -c "ALTER TABLE agentcc_mcp_upstream_client ADD CONSTRAINT agentcc_mcp_upstream_app_organization_id_c23b4713_fk_accounts_ FOREIGN KEY (app_organization_id) REFERENCES accounts_organization(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED NOT VALID"
remedy o18_l_nv; q o18_l_nv -Atc "$fk"
# 9 0108 recorded (--fake) without its column: must stop
mk o18_l_fake o18_base
q o18_l_fake -qc "INSERT INTO django_migrations(app,name,applied) VALUES ('prism','0108_mcp_upstream_client_per_app',now())"
remedy o18_l_fake
for db in o18_l_old o18_l_new o18_l_old_c o18_l_oldx o18_l_0107 o18_l_dis o18_l_nv o18_l_fake; do q test_tfc -qc "DROP DATABASE $db"; done
say "lead DBs left"; q test_tfc -Atc "select count(*) from pg_database where datname like 'o18_l_%'"

#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
work=$(mktemp -d /tmp/o18-adv-drift.XXXXXX)
trap 'rm -r "$work"' EXIT
old_db=o18_v_drift_old
new_db=o18_v_drift_new
canonical_fk=
# Read the actual Django name from a clone rather than relying on hash format.
get_fk_name() {
    "${pg_cmd[@]}" -d "$1" -Atc "SELECT conname FROM pg_constraint WHERE conrelid='public.$app'::regclass AND contype='f'"
}
get_org_delete_trigger() {
    "${pg_cmd[@]}" -d "$1" -Atc "SELECT t.tgname FROM pg_trigger t JOIN pg_constraint c ON c.oid=t.tgconstraint WHERE c.conrelid='public.$app'::regclass AND t.tgrelid='public.accounts_organization'::regclass AND (t.tgtype & 8)=8"
}
counts() {
    pg "$1" -P pager=off -c "SELECT (SELECT count(*) FROM public.$app WHERE app_organization_id = '01801080-0000-4000-8000-000000000001') target_client, (SELECT count(*) FROM public.accounts_organization WHERE id = '01801080-0000-4000-8000-000000000001') target_org, (SELECT count(*) FROM public.$app c LEFT JOIN public.accounts_organization o ON o.id = c.app_organization_id WHERE c.app_organization_id IS NOT NULL AND o.id IS NULL) orphans"
}
org_delete() {
    pg "$1" -c "DELETE FROM public.accounts_organization WHERE id = '01801080-0000-4000-8000-000000000001'"
}
refresh_old() {
    drop "$old_db"
    clone "$old_db" o18_v_oldseed
    status_fk "$old_db"
    printf '+ get_fk_name %q [defined in drift.sh]\n' "$old_db"
    canonical_fk=$(get_fk_name "$old_db")
    printf '%s\n' "$canonical_fk"
}
remedy_path() {
    local db=$1 path=$2
    trace docker exec -i -e "PGOPTIONS=-c search_path=$path" "$container" psql -U test_user -v ON_ERROR_STOP=1 -X -d "$db" -f -
    printf '< %s\n' "$remedy"
    docker exec -i -e "PGOPTIONS=-c search_path=$path" "$container" psql -U test_user -v ON_ERROR_STOP=1 -X -d "$db" -f - < "$remedy"
}

run date -u
run sha256sum "$remedy"
printf '\n=== Canonical first body, search_path excludes public ===\n'
refresh_old
remedy_path "$old_db" pg_catalog
status_col "$old_db"
status_fk "$old_db"
remedy_path "$old_db" public,pg_catalog
status_fk "$old_db"

printf '\n=== Canonical first body but a same-named second schema is first in search_path ===\n'
refresh_old
pg "$old_db" -c "CREATE SCHEMA synthetic_shadow; CREATE TABLE synthetic_shadow.accounts_organization (id uuid PRIMARY KEY); CREATE TABLE synthetic_shadow.$app (app_organization_id uuid, CONSTRAINT synthetic_shadow_fk FOREIGN KEY (app_organization_id) REFERENCES synthetic_shadow.accounts_organization(id) DEFERRABLE INITIALLY DEFERRED)"
pg "$old_db" -c "SELECT conrelid::regclass, conname, confdeltype FROM pg_constraint WHERE conrelid IN ('public.$app'::regclass,'synthetic_shadow.$app'::regclass) AND contype='f' ORDER BY conname"
remedy_path "$old_db" synthetic_shadow,public,pg_catalog
pg "$old_db" -c "SELECT conrelid::regclass, conname, confdeltype FROM pg_constraint WHERE conrelid IN ('public.$app'::regclass,'synthetic_shadow.$app'::regclass) AND contype='f' ORDER BY conname"

printf '\n=== Renamed FK (name preservation is intentionally not normalization) ===\n'
refresh_old
drop "$new_db"
clone "$new_db" o18_v_newseed
pg "$old_db" -c "ALTER TABLE public.$app RENAME CONSTRAINT \"$canonical_fk\" TO \"Synthetic Upstream FK\""
apply_remedy "$old_db"
status_fk "$old_db"
status_fk "$new_db"
apply_remedy "$old_db"
status_fk "$old_db"
dump "$old_db" "$work/renamed.sql"
dump "$new_db" "$work/canonical.sql"
run_rc 1 compare "$work/renamed.sql" "$work/canonical.sql"

printf '\n=== Dropped FK: hard failure, no new FK or recorded-state edit ===\n'
refresh_old
pg "$old_db" -c "ALTER TABLE public.$app DROP CONSTRAINT \"$canonical_fk\""
dump "$old_db" "$work/before.sql"
run_rc 3 apply_remedy "$old_db"
dump "$old_db" "$work/after.sql"
compare "$work/before.sql" "$work/after.sql"
status_col "$old_db"
status_fk "$old_db"

printf '\n=== Two FKs: hard failure, no changes ===\n'
refresh_old
pg "$old_db" -c "ALTER TABLE public.$app ADD CONSTRAINT synthetic_second_fk FOREIGN KEY (app_organization_id) REFERENCES public.accounts_organization(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED"
dump "$old_db" "$work/before.sql"
run_rc 3 apply_remedy "$old_db"
dump "$old_db" "$work/after.sql"
compare "$work/before.sql" "$work/after.sql"
status_fk "$old_db"

printf '\n=== Existing orphan hidden behind a NOT VALID FK ===\n'
refresh_old
pg "$old_db" -c "ALTER TABLE public.$app DROP CONSTRAINT \"$canonical_fk\"; UPDATE public.$app SET app_organization_id='01801080-0000-4000-8000-000000000099' WHERE app_organization_id='01801080-0000-4000-8000-000000000001'; ALTER TABLE public.$app ADD CONSTRAINT \"$canonical_fk\" FOREIGN KEY (app_organization_id) REFERENCES public.accounts_organization(id) DEFERRABLE INITIALLY DEFERRED NOT VALID"
counts "$old_db"
dump "$old_db" "$work/before.sql"
run_rc 3 apply_remedy "$old_db"
dump "$old_db" "$work/after.sql"
compare "$work/before.sql" "$work/after.sql"
counts "$old_db"
status_fk "$old_db"

printf '\n=== Claimed cascade with its DELETE trigger disabled (drift on current body) ===\n'
printf '+ get_org_delete_trigger %q [defined in drift.sh]\n' "$new_db"
tg=$(get_org_delete_trigger "$new_db")
printf '%s\n' "$tg"
pg "$new_db" -c "ALTER TABLE public.accounts_organization DISABLE TRIGGER \"$tg\""
status_fk "$new_db"
pg "$new_db" -c "SELECT tgname,tgenabled,tgfoid::regproc FROM pg_trigger WHERE tgrelid='public.accounts_organization'::regclass AND tgname='$tg'"
counts "$new_db"
apply_remedy "$new_db"
org_delete "$new_db"
counts "$new_db"

printf '\n=== Same custom FK comment before remedy but different afterwards ===\n'
refresh_old
drop "$new_db"
clone "$new_db" o18_v_newseed
for db in "$old_db" "$new_db"; do
    pg "$db" -c "COMMENT ON CONSTRAINT \"$canonical_fk\" ON public.$app IS 'Synthetic constraint documentation'"
    pg "$db" -c "SELECT conname, confdeltype, obj_description(oid,'pg_constraint') FROM pg_constraint WHERE conrelid='public.$app'::regclass AND conname='$canonical_fk'"
    apply_remedy "$db"
    pg "$db" -c "SELECT conname, confdeltype, obj_description(oid,'pg_constraint') FROM pg_constraint WHERE conrelid='public.$app'::regclass AND conname='$canonical_fk'"
done
dump "$old_db" "$work/remedied.sql"
dump "$new_db" "$work/comment-current.sql"
run_rc 1 compare "$work/remedied.sql" "$work/comment-current.sql"

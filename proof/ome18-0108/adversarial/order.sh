#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
work=$(mktemp -d /tmp/o18-adv-order.XXXXXX)
trap 'rm -r "$work"' EXIT
old_db=o18_v_order_old
new_db=o18_v_order_new
clone "$old_db" o18_v_oldseed
clone "$new_db" o18_v_newseed
apply_remedy "$old_db"
q="SELECT tgname FROM pg_trigger t JOIN pg_constraint c ON c.oid=t.tgconstraint WHERE c.conrelid='public.$app'::regclass AND t.tgrelid='public.accounts_organization'::regclass AND (t.tgtype & 8)=8"
for db in "$old_db" "$new_db"; do
    pg "$db" -Atc "$q"
done
old_tg=$("${pg_cmd[@]}" -d "$old_db" -Atc "$q")
new_tg=$("${pg_cmd[@]}" -d "$new_db" -Atc "$q")
export LC_ALL=C
if [[ $old_tg < $new_tg ]]; then
    lower=$old_tg upper=$new_tg
else
    lower=$new_tg upper=$old_tg
fi
observer=$lower'!'
[[ $lower < $observer && $observer < $upper ]]
printf 'Chosen ordering: %s < %s < %s\n' "$lower" "$observer" "$upper"
for db in "$old_db" "$new_db"; do
    pg_file "$db" "$proof/order.sql" -v "observer=$observer"
    dump "$db" "$work/$db.sql"
done
compare "$work/$old_db.sql" "$work/$new_db.sql"
for db in "$old_db" "$new_db"; do
    pg "$db" -c "DELETE FROM public.accounts_organization WHERE id='01801080-0000-4000-8000-000000000001'"
    pg "$db" -c "SELECT (SELECT max(clients_visible) FROM public.synthetic_cascade_observations) seen_during_parent_after_delete, (SELECT count(*) FROM public.$app WHERE app_organization_id='01801080-0000-4000-8000-000000000001') seen_after_statement"
done

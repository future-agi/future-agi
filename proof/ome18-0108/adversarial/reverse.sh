#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
work=$(mktemp -d /tmp/o18-adv-reverse.XXXXXX)
trap 'rm -r "$work"' EXIT
db=o18_v_reverse
clone "$db" o18_v_oldseed
status_fk "$db"
logical="SELECT count(*) all_clients, count(app_organization_id) per_app, count(*) FILTER (WHERE metadata_digest <> '') nonempty_digest FROM public.$app"
collision='SELECT count(*) duplicate_pairs FROM (SELECT issuer, redirect_uri FROM public.agentcc_mcp_upstream_client GROUP BY issuer, redirect_uri HAVING count(*)>1) d'
attrs="SELECT attnum,CASE WHEN attisdropped THEN '<dropped>' ELSE attname END attname,attisdropped FROM pg_attribute WHERE attrelid='public.$app'::regclass AND attnum>0 ORDER BY attnum"

printf '\n=== NEW reverse RunSQL on first-body DB with collisions aborts atomically ===\n'
pg "$db" -c "$collision"
dump "$db" "$work/before.sql"
run_rc 1 manage "$root" "$db" migrate prism "$prev"
status_col "$db"
status_fk "$db"
dump "$db" "$work/after.sql"
compare "$work/before.sql" "$work/after.sql"

printf '\n=== Collision-free first-body DB can reverse, losing app ownership/digests ===\n'
pg "$db" -c "DELETE FROM public.$app WHERE app_organization_id = '01801080-0000-4000-8000-000000000002'"
pg "$db" -c "$collision"
pg "$db" -c "$logical"
pg "$db" -c "$attrs"
manage "$root" "$db" migrate prism "$prev"
status_col "$db"
pg "$db" -c "$attrs"
manage "$root" "$db" migrate prism "$migration"
status_col "$db"
status_fk "$db"
pg "$db" -c "$logical"
pg "$db" -c "$attrs"

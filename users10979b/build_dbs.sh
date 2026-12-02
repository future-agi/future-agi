#!/bin/bash
# Build the three cluster databases u_empty / u_us / u_us_mp on the test sidecar (127.0.0.1:18123) with the
# repo's v2 apply_schema (the HEAD checkout /srv/c/repo; the schema files are identical at base, bootstrap.sh
# proves BASE..HEAD touches no schema file). Merges on every spans table are stopped BEFORE any insert so the
# per-day part layout the seed creates stays fixed for every walk. In u_us_mp merges on BOTH remap tables are
# stopped too, so the 20 insert batches stay 20 active parts per table (the seed gates >= 20, no OPTIMIZE).
set -euo pipefail
exec >> /srv/c/logs/build_dbs.log 2>&1
q(){ curl -sS --fail-with-body "127.0.0.1:18123/" --data-binary "$1"; }
cd /srv/c/repo/futureagi
source /srv/c/lane/env.sh
TABLES="'spans', 'end_users', 'trace_sessions', 'end_user_id_remap', 'trace_session_id_remap'"
for db in u_empty u_us u_us_mp; do
  echo "== $(date -u +%FT%TZ) $db"
  q "DROP DATABASE IF EXISTS $db"
  q "CREATE DATABASE $db"
  DJANGO_SETTINGS_MODULE=tfc.settings.test .venv/bin/python -m tracer.services.clickhouse.v2.apply_schema \
     --ch-host 127.0.0.1 --ch-http-port 18123 --ch-user default --ch-password "" --ch-database $db | tail -1
  [[ $(q "SELECT count() FROM system.tables WHERE database = '$db' AND name IN ($TABLES)") == 5 ]] \
     || { echo "STOP $db is missing one of $TABLES"; exit 1; }
  q "SYSTEM STOP MERGES $db.spans"
  if [[ $db == u_us_mp ]]; then
    q "SYSTEM STOP MERGES $db.end_user_id_remap"
    q "SYSTEM STOP MERGES $db.trace_session_id_remap"
  fi
  for t in spans end_users trace_sessions end_user_id_remap trace_session_id_remap; do
    [[ $(q "SELECT count() FROM $db.$t") == 0 ]] || { echo "STOP $db.$t is not empty"; exit 1; }
  done
  q "SELECT '$db' AS db, groupArray(name) AS tables FROM system.tables WHERE database = '$db' FORMAT JSONEachRow"
done
echo "== $(date -u +%FT%TZ) build_dbs done"

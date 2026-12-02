#!/bin/bash
# Build the five fixture databases sb_s / sb_g / sb_c / sb_d / sb_m on the test sidecar (127.0.0.1:18123) with the
# repo's own v2 apply_schema (the HEAD checkout; the change touches no schema file - bootstrap.sh proved the diff
# stays in futureagi/tracer/ Python), as the carrybench did, then stop merges on each spans table BEFORE any
# insert so the older versions of the flip spans stay physically present and the part layout is fixed.
set -euo pipefail
exec >> /srv/c/logs/build_dbs.log 2>&1
q(){ curl -sS --fail-with-body "127.0.0.1:18123/?database=default" --data-binary "$1"; }
cd /srv/c/repo/futureagi
source /srv/c/lane/env.sh
for db in sb_s sb_g sb_c sb_d sb_m; do
  echo "== $(date -u +%FT%TZ) $db"
  q "DROP DATABASE IF EXISTS $db"
  q "CREATE DATABASE $db"
  DJANGO_SETTINGS_MODULE=tfc.settings.test .venv/bin/python -m tracer.services.clickhouse.v2.apply_schema \
     --ch-host 127.0.0.1 --ch-http-port 18123 --ch-user default --ch-password "" --ch-database $db | tail -1
  [[ $(q "SELECT count() FROM system.tables WHERE database = '$db' AND name = 'spans'") == 1 ]] \
     || { echo "STOP $db.spans was not created"; exit 1; }
  q "SYSTEM STOP MERGES $db.spans"
  [[ $(q "SELECT count() FROM $db.spans") == 0 ]] || { echo "STOP $db.spans is not empty"; exit 1; }
  q "SELECT '$db' AS db_name, groupArray(name) AS table_names FROM system.tables WHERE database = '$db' FORMAT JSONEachRow"
done
echo "== $(date -u +%FT%TZ) build_dbs done"

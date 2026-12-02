#!/bin/bash
# Cache-drop preflight (run_all.sh step cache_preflight, after bootstrap, before build_dbs): runs, once each,
# the exact cache drops the driver's _drop_caches runs before every cold request (test_zz_users10979b.py
# CACHE_DROP_SQL and PAGE_CACHE_DROP_CMD), on the same endpoint (HTTP 127.0.0.1:18123, database=default, POST
# body), so a statement the server rejects stops the run before the seed instead of invalidating every walk.
# Every statement and its outcome go to results/cache_drop_preflight.txt. All six are attempted; the script
# exits 1 if any failed. No -e: several rcs are collected in one pass.
set -uo pipefail
set +e
OUT=/srv/c/results/cache_drop_preflight.txt
: > "$OUT"
q(){ curl -sS --fail-with-body "127.0.0.1:18123/?database=default" --data-binary "$1"; }
failed=0
for stmt in "SYSTEM DROP MARK CACHE" "SYSTEM DROP UNCOMPRESSED CACHE" "SYSTEM DROP QUERY CACHE" \
            "SYSTEM DROP INDEX MARK CACHE" "SYSTEM DROP INDEX UNCOMPRESSED CACHE"; do
  res=$(q "$stmt" 2>&1); rc=$?
  if (( rc == 0 )); then
    printf 'OK   %s\n' "$stmt" | tee -a "$OUT"
  else
    failed=1
    printf 'FAIL %s (curl rc=%s): %s\n' "$stmt" "$rc" "$res" | tee -a "$OUT"
  fi
done
page='sync; echo 3 > /proc/sys/vm/drop_caches'
res=$(sudo sh -c "$page" 2>&1); rc=$?
if (( rc == 0 )); then
  printf 'OK   sudo sh -c "%s"\n' "$page" | tee -a "$OUT"
else
  failed=1
  printf 'FAIL sudo sh -c "%s" (rc=%s): %s\n' "$page" "$rc" "$res" | tee -a "$OUT"
fi
if (( failed )); then
  echo "STOP cache-drop preflight failed; see $OUT" | tee -a "$OUT"
  exit 1
fi
echo "cache-drop preflight OK" | tee -a "$OUT"

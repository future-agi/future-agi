#!/bin/bash
# One walk: one arm (base|head), one mode (b1|ie), one cluster (u_empty|u_us|u_us_mp), one fixture (S|L), one rep,
# in a fresh pytest process against that cluster's ClickHouse database (CH25_DATABASE = CH_DATABASE = the cluster
# name), importing the app from the arm's worktree (/srv/c/wt-base | /srv/c/wt-head).
# Usage: run_walk.sh <base|head> <b1|ie> <u_empty|u_us|u_us_mp> <S|L> <rep-tag>
# Mode ie exists only for u_us S (the instant-eval unpaginated statement path).
# Exits with pytest's rc, or 1 when the walk JSON for this bench_run/arm/mode/cluster/fixture/rep is missing or is
# not this walk (pytest exits 0 on a skip).
# SQL dry run (run_all.sh step sql_dryrun, before the seed): BENCH_DRYRUN=1 with rep tag "dry" runs the driver in
# dry-run mode (every driver SQL statement once on the empty cluster db, plus one B1 / ie request pair on the empty
# schema) and writes results/dry-<mode>-<cluster>-<arm>.json, which does not match summarize.py's walk-*.json glob.
# Rep "dry" without BENCH_DRYRUN=1, or BENCH_DRYRUN=1 with another rep, is refused.
set -uo pipefail
ARM=$1; MODE=$2; CLUSTER=$3; FX=$4; REP=$5
: "${BENCH_RUN:?BENCH_RUN must be set}"
DRY=${BENCH_DRYRUN:-0}
case $ARM in base|head) ;; *) echo "STOP bad arm $ARM"; exit 1 ;; esac
case $MODE in b1|ie) ;; *) echo "STOP bad mode $MODE"; exit 1 ;; esac
case $CLUSTER in u_empty|u_us|u_us_mp) ;; *) echo "STOP bad cluster $CLUSTER"; exit 1 ;; esac
case $FX in S|L) ;; *) echo "STOP bad fixture $FX"; exit 1 ;; esac
if [[ $MODE == ie && ( $CLUSTER != u_us || $FX != S ) ]]; then echo "STOP mode ie runs on u_us S only"; exit 1; fi
case "$DRY:$REP" in
  1:dry) ;;
  0:dry) echo "STOP rep tag dry needs BENCH_DRYRUN=1"; exit 1 ;;
  0:r[1-9]|0:r[1-9][0-9]) ;;
  *) echo "STOP BENCH_DRYRUN=$DRY with rep $REP"; exit 1 ;;
esac
DB=$CLUSTER
WT=/srv/c/wt-$ARM
if [[ $DRY == 1 ]]; then
  OUT=/srv/c/results/dry-$MODE-$CLUSTER-$ARM.json
  # The first dry walk's pytest session also creates the Postgres test database (about 12 min in the earlier run).
  LIMIT=${DRY_WALK_LIMIT_S:-1800}
else
  OUT=/srv/c/results/walk-$MODE-$CLUSTER-$FX-$ARM-$REP.json
  LIMIT=${WALK_LIMIT_S:-600}
fi
TEST=$WT/futureagi/tracer/tests/test_zz_users10979b.py
exec >> /srv/c/logs/walks.log 2>&1
rm -f "$OUT"
cp /srv/c/lane/test_zz_users10979b.py "$TEST"
cd $WT/futureagi && echo "== $(date -u +%FT%TZ) arm=$ARM ref=$(git rev-parse HEAD) mode=$MODE cluster=$CLUSTER fixture=$FX db=$DB rep=$REP dryrun=$DRY limit=$LIMIT"
source /srv/c/lane/env.sh
export PYTHONPATH=$WT/futureagi CH25_DATABASE=$DB CH_DATABASE=$DB
export FI_SKIP_CH25_SCHEMA_APPLY=1
export BENCH_ARM=$ARM BENCH_MODE=$MODE BENCH_CLUSTER=$CLUSTER BENCH_FIXTURE=$FX BENCH_DB=$DB BENCH_REP=$REP
export BENCH_WT=$WT BENCH_OUT=$OUT BENCH_DRYRUN=$DRY
export BENCH_FIXTURES=/srv/c/results/fixtures.json BENCH_STATES=/srv/c/results/states.txt
timeout $LIMIT /srv/c/repo/futureagi/.venv/bin/python -m pytest -q -s -p no:cacheprovider tracer/tests/test_zz_users10979b.py 2>&1 | tail -60
rc=${PIPESTATUS[0]}
rm -f "$TEST"
if (( rc == 0 )); then
  /srv/c/repo/futureagi/.venv/bin/python -I - "$OUT" "$BENCH_RUN" "$ARM" "$MODE" "$CLUSTER" "$FX" "$REP" "$DRY" <<'PY' || rc=1
import json, sys
path, run, arm, mode, cluster, fx, rep, dry = sys.argv[1:]
try:
    with open(path) as fh:
        d = json.load(fh)
except Exception as exc:
    sys.exit(f"STOP walk output {path} unreadable: {exc}")
key = (d.get("bench_run"), d.get("arm"), d.get("mode"), d.get("cluster"), d.get("fixture"), d.get("rep"))
if key != (run, arm, mode, cluster, fx, rep):
    sys.exit(f"STOP walk output {path} is not this walk: {key}")
if dry == "1":
    # A dry run sends no measured request: it must be marked dry, valid, and have run statements and a request pair.
    if d.get("dry_run") is not True or d.get("valid") is not True or not d.get("statements") or d.get("requests") or len(d.get("dry_requests") or []) != 2:
        sys.exit(f"STOP dry-run output {path} is not a valid dry run")
elif d.get("dry_run") or not d.get("requests"):
    sys.exit(f"STOP walk output {path} is not this walk")
PY
fi
echo "walk rc=$rc out=$OUT"
exit $rc

#!/bin/bash
# One cursor walk: one state (base|head), one cell, one rep, in a fresh pytest process against the cell's
# ClickHouse database (CH25_DATABASE = CH_DATABASE).
# Usage: run_walk.sh <base|head> <S_eq|S_in|S_lat|G_eq|C_eq|D_eq|M_eq> <rep-tag>
# Exits with pytest's rc, or 1 when the walk JSON for this bench_run/state/cell/rep is missing or is not this walk
# (pytest exits 0 on a skip).
# SQL dry run (run_all.sh, before the seed): BENCH_DRYRUN=1 with rep tag "dry" runs the same driver on the EMPTY
# database and writes results/dry-<cell>-<state>.json, which does not match summarize.py's walk-*.json glob. Rep
# "dry" without BENCH_DRYRUN=1, or BENCH_DRYRUN=1 with another rep, is refused.
set -uo pipefail
STATE=$1; CELL=$2; REP=$3
: "${BENCH_RUN:?BENCH_RUN must be set}"
DRY=${BENCH_DRYRUN:-0}
case $STATE in base|head) ;; *) echo "STOP bad state $STATE"; exit 1 ;; esac
case $CELL in
  S_eq|S_in|S_lat) DB=sb_s ;;
  G_eq) DB=sb_g ;;
  C_eq) DB=sb_c ;;
  D_eq) DB=sb_d ;;
  M_eq) DB=sb_m ;;
  *) echo "STOP bad cell $CELL"; exit 1 ;;
esac
case "$DRY:$REP" in
  1:dry) ;;
  0:dry) echo "STOP rep tag dry needs BENCH_DRYRUN=1"; exit 1 ;;
  0:r[1-9]|0:r[1-9][0-9]) ;;
  *) echo "STOP BENCH_DRYRUN=$DRY with rep $REP"; exit 1 ;;
esac
WT=/srv/c/wt-$STATE
if [[ $DRY == 1 ]]; then
  OUT=/srv/c/results/dry-$CELL-$STATE.json
  # The first dry walk's pytest session also creates the Postgres test database (about 9 min in the carrybench).
  LIMIT=${DRY_WALK_LIMIT_S:-1800}
else
  OUT=/srv/c/results/walk-$CELL-$STATE-$REP.json
  LIMIT=${WALK_LIMIT_S:-600}
fi
TEST=$WT/futureagi/tracer/tests/test_zz_statusbench.py
exec >> /srv/c/logs/walks.log 2>&1
rm -f "$OUT"
cp /srv/c/lane/test_zz_statusbench.py "$TEST"
cd $WT/futureagi && echo "== $(date -u +%FT%TZ) state=$STATE ref=$(git rev-parse HEAD) cell=$CELL db=$DB rep=$REP dryrun=$DRY limit=$LIMIT"
source /srv/c/lane/env.sh
export PYTHONPATH=$WT/futureagi CH25_DATABASE=$DB CH_DATABASE=$DB CH25_EVAL_LOGGER_TABLE=tracer_eval_logger
export FI_SKIP_CH25_SCHEMA_APPLY=1
export BENCH_STATE=$STATE BENCH_CELL=$CELL BENCH_DB=$DB BENCH_REP=$REP BENCH_WT=$WT BENCH_OUT=$OUT BENCH_DRYRUN=$DRY
export BENCH_FIXTURES=/srv/c/results/fixtures.json BENCH_STATES=/srv/c/results/states.txt
timeout $LIMIT /srv/c/repo/futureagi/.venv/bin/python -m pytest -q -s -p no:cacheprovider tracer/tests/test_zz_statusbench.py 2>&1 | tail -60
rc=${PIPESTATUS[0]}
rm -f "$TEST"
if (( rc == 0 )); then
  /srv/c/repo/futureagi/.venv/bin/python -I - "$OUT" "$BENCH_RUN" "$STATE" "$CELL" "$REP" "$DRY" <<'PY' || rc=1
import json, sys
path, run, state, cell, rep, dry = sys.argv[1:]
try:
    with open(path) as fh:
        d = json.load(fh)
except Exception as exc:
    sys.exit(f"STOP walk output {path} unreadable: {exc}")
if (d.get("bench_run"), d.get("state"), d.get("cell"), d.get("rep")) != (run, state, cell, rep):
    sys.exit(f"STOP walk output {path} is not this walk")
if not d.get("responses") or d.get("valid") is not True:
    sys.exit(f"STOP walk output {path} has no responses or is not valid")
if (d.get("dry_run") is True) != (dry == "1"):
    sys.exit(f"STOP walk output {path} dry_run={d.get('dry_run')} but BENCH_DRYRUN={dry}")
PY
fi
echo "walk rc=$rc out=$OUT"
exit $rc

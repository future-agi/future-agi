#!/bin/bash
# Whole TH-8459 status-seed lane (PR #5342) under nohup. Single attempt. Every step's rc goes to STATUS; ALL_DONE
# only when every rc is 0 and the evidence tar succeeded, else FAILED. Evidence (tgz + sha256) is packed either way.
# Usage: run_all.sh <scratch_sha> <head_sha> <base_sha>   (full shas; see bootstrap.sh for the SHA contract)
# Any other argument count still writes run_all.log and STATUS, packs evidence and ends FAILED (checked below,
# after the exec and the marker cleanup).
set -uo pipefail
SCRATCH=${1:-}; HEAD_SHA=${2:-}; BASE_SHA=${3:-}
# Even N: with the (rep + cell index) alternation below each state runs first in exactly N/2 reps of every cell.
N=6
CELLS=(S_eq S_in S_lat G_eq C_eq D_eq M_eq)
# Deadline guard (3.5 h = LANE_DEADLINE_S from the start of this script):
# - a walk starts only if it can finish, at its full timeout WALK_LIMIT_S, by WALK_DEADLINE_S;
# - summarize's timeout is capped at what is left before LANE_DEADLINE_S minus PACK_RESERVE_S (disk check, tar,
#   sha256), so the pack ends by LANE_DEADLINE_S unless a walk overran its own timeout (summarize takes seconds);
# - pre-walk steps are bounded by their own timeouts, and the dry walks and the seed only start while
#   SECONDS <= SEED_START_LIMIT_S. That limit is sized from a pessimistic walk time (WALK_EST_S, the README's upper
#   estimate) and the seed's full timeout, so that all N_WALKS walks still pass the walk guard: the last walk must
#   start by WALK_DEADLINE_S - WALK_LIMIT_S, i.e. the walks must start by
#   WALK_DEADLINE_S - WALK_LIMIT_S - (N_WALKS - 1) * WALK_EST_S. Past the limit the run ends FAILED before the seed
#   instead of seeding and ending INVALID at the walk guard.
LANE_DEADLINE_S=12600
WALK_DEADLINE_S=12000
PACK_RESERVE_S=120
SUMMARIZE_MAX_S=600
SEED_LIMIT_S=1200
WALK_EST_S=75
export WALK_LIMIT_S=600 DRY_WALK_LIMIT_S=1800
N_WALKS=$(( N * ${#CELLS[@]} * 2 ))
# 12000 - 600 - 83 * 75 - 1200 = 3975 s with N=6 and 7 cells.
SEED_START_LIMIT_S=$(( WALK_DEADLINE_S - WALK_LIMIT_S - (N_WALKS - 1) * WALK_EST_S - SEED_LIMIT_S ))
exec >> /srv/c/run_all.log 2>&1
mkdir -p /srv/c/results /srv/c/logs
rm -f /srv/c/ALL_DONE /srv/c/FAILED /srv/c/BOOTSTRAP_DONE /srv/c/SEED_DONE /srv/c/DRYRUN_DONE /srv/c/WALKS_DONE
export BENCH_RUN=$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n')
echo "bench_run $BENCH_RUN scratch $SCRATCH head $HEAD_SHA base $BASE_SHA"
STATUS=/srv/c/results/STATUS
: > $STATUS
ok=1
step(){ local name=$1; shift; echo "== $(date -u +%FT%TZ) $name (t=${SECONDS}s)"; "$@"; local rc=$?; echo "$name rc=$rc" | tee -a $STATUS; (( rc == 0 )) || ok=0; return $rc; }
# Per-step disk check: free GiB on the filesystems holding /srv/c and docker's data (/var/lib), smaller of the two.
disk_ok(){
  local name=$1 need=$2 avail
  avail=$(df --output=avail -B1G /srv/c /var/lib 2>/dev/null | tail -n +2 | tr -d ' ' | sort -n | head -1)
  echo "disk $name avail ${avail:-?}GiB need ${need}GiB" | tee -a $STATUS
  [[ -n $avail ]] && (( avail >= need ))
}
time_ok(){
  local name=$1 limit=$2
  if (( SECONDS > limit )); then echo "time $name t=${SECONDS}s > ${limit}s" | tee -a $STATUS; return 1; fi
}
finish(){
  echo "result $([[ $ok == 1 ]] && echo PASS || echo FAIL) t=${SECONDS}s" >> $STATUS
  cd /srv/c && tar -czf /srv/c/evidence.tgz results logs run_all.log 2>/dev/null
  local trc=$?
  # A failed pack ends the run FAILED, never ALL_DONE (the STATUS inside the tgz may predate this line).
  if (( trc != 0 )); then echo "pack rc=$trc" | tee -a $STATUS; echo "result FAIL" >> $STATUS; ok=0; fi
  sha256sum evidence.tgz > evidence.sha256
  echo "== $(date -u +%FT%TZ) packed $(cat evidence.sha256)"
  if [[ $ok == 1 ]]; then touch /srv/c/ALL_DONE; else touch /srv/c/FAILED; fi
  exit 0
}
gate(){ "$@" || { ok=0; finish; }; }

# Argument count, at top level ($# inside a function is the function's own count): a bad launch still leaves
# run_all.log, STATUS, evidence.tgz and the FAILED marker (the marker cleanup above has already run).
if (( $# != 3 )); then
  echo "args rc=1 (got $# arguments; usage: run_all.sh <scratch_sha> <head_sha> <base_sha>)" | tee -a $STATUS
  ok=0
  finish
fi
echo "seed_start_limit ${SEED_START_LIMIT_S}s (n_walks $N_WALKS x ${WALK_EST_S}s est, seed ${SEED_LIMIT_S}s, walk_deadline ${WALK_DEADLINE_S}s)" | tee -a $STATUS

gate disk_ok bootstrap 30
step bootstrap timeout 2700 bash /srv/c/lane-boot/bootstrap.sh "$SCRATCH" "$HEAD_SHA" "$BASE_SHA" || finish
cd /srv/c/repo/futureagi && source /srv/c/lane/env.sh
gate disk_ok cache_preflight 20
step cache_preflight timeout 300 bash /srv/c/lane/cache_preflight.sh || finish
# The rule is fixed before any walk runs (dry walks included).
step rule bash -c "cp /srv/c/lane/rule.txt /srv/c/results/RULE.txt && echo 'bench_run $BENCH_RUN n=$N cells=${CELLS[*]}' >> /srv/c/results/RULE.txt" || finish
gate disk_ok build_dbs 20
step build_dbs timeout 900 bash /srv/c/lane/build_dbs.sh || finish

# SQL dry run on the EMPTY databases, before the seed (pitfall 3): (1) every seed read once, no insert;
# (2) one dry walk per cell on both trees: every driver statement and a real cursor walk on the empty schema;
# (3) summarize.py over the dry JSONs must run to its end. Any failure ends the run here.
gate disk_ok sql_dryrun 20
step sql_dryrun_seed bash -c "env SEED_DRYRUN=1 timeout 900 /srv/c/repo/futureagi/.venv/bin/python /srv/c/lane/seed_fixtures.py /srv/c/results/seed_dryrun.json > /srv/c/logs/seed_dryrun.log 2>&1" || finish
for cell in "${CELLS[@]}"; do
  for s in base head; do
    gate time_ok "dry_${cell}_${s}" $SEED_START_LIMIT_S
    step "dry_${cell}_${s}" env BENCH_DRYRUN=1 bash /srv/c/lane/run_walk.sh "$s" "$cell" dry || finish
  done
done
step summarize_dry bash -c "BENCH_RUN=$BENCH_RUN timeout 300 /srv/c/repo/futureagi/.venv/bin/python -I /srv/c/lane/summarize.py /srv/c/results 1 --dry > /srv/c/logs/summarize_dry.log 2>&1; rc=\$?; cat /srv/c/logs/summarize_dry.log; (( rc == 0 )) && grep -q '^SUMMARIZE_DRY_OK' /srv/c/logs/summarize_dry.log" || finish
touch /srv/c/DRYRUN_DONE

gate time_ok seed $SEED_START_LIMIT_S
gate disk_ok seed 20
step seed bash -c "timeout $SEED_LIMIT_S /srv/c/repo/futureagi/.venv/bin/python /srv/c/lane/seed_fixtures.py /srv/c/results/fixtures.json > /srv/c/logs/seed.log 2>&1" || finish
touch /srv/c/SEED_DONE

# N reps x 7 cells x 2 states; in rep i, cell index j runs base first when i + j is odd, head first when even.
# One fresh pytest process per walk; a failed walk is recorded and the lane continues (summarize decides).
for i in $(seq 1 $N); do
  for j in "${!CELLS[@]}"; do
    cell=${CELLS[$j]}
    if (( (i + j) % 2 )); then order="base head"; else order="head base"; fi
    for s in $order; do
      if (( SECONDS + WALK_LIMIT_S > WALK_DEADLINE_S )); then
        echo "walk_deadline rc=1 (${SECONDS}s + ${WALK_LIMIT_S}s > ${WALK_DEADLINE_S}s before walk_${cell}_${s}_r$i)" | tee -a $STATUS
        ok=0
        break 3
      fi
      if ! disk_ok "walk_${cell}_${s}_r$i" 5; then
        echo "walk_disk rc=1 (before walk_${cell}_${s}_r$i)" | tee -a $STATUS
        ok=0
        break 3
      fi
      step "walk_${cell}_${s}_r$i" bash /srv/c/lane/run_walk.sh "$s" "$cell" "r$i"
    done
  done
done
touch /srv/c/WALKS_DONE
gate disk_ok summarize 1
# Summarize gets what is left before LANE_DEADLINE_S minus PACK_RESERVE_S, at most SUMMARIZE_MAX_S. Floor 30 s:
# `timeout 0` would mean no limit (the floor is only reached if a walk overran its own timeout).
SUMMARIZE_LIMIT_S=$(( LANE_DEADLINE_S - PACK_RESERVE_S - SECONDS ))
if (( SUMMARIZE_LIMIT_S > SUMMARIZE_MAX_S )); then SUMMARIZE_LIMIT_S=$SUMMARIZE_MAX_S; fi
if (( SUMMARIZE_LIMIT_S < 30 )); then SUMMARIZE_LIMIT_S=30; fi
echo "summarize_limit ${SUMMARIZE_LIMIT_S}s (t=${SECONDS}s)" | tee -a $STATUS
step summarize bash -c "BENCH_RUN=$BENCH_RUN timeout $SUMMARIZE_LIMIT_S /srv/c/repo/futureagi/.venv/bin/python -I /srv/c/lane/summarize.py /srv/c/results $N > /srv/c/logs/summarize.log 2>&1; rc=\$?; cat /srv/c/logs/summarize.log; exit \$rc"
# A note by design (README run order step 8): past the lane deadline the evidence is still packed and the marker
# is decided by the step rcs alone.
if (( SECONDS > LANE_DEADLINE_S )); then echo "lane_deadline exceeded t=${SECONDS}s > ${LANE_DEADLINE_S}s" | tee -a $STATUS; fi
finish

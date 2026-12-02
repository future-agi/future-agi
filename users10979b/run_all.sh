#!/bin/bash
# Whole TH-10979 users remap lane (PR #5363, base vs head) under nohup. Single attempt. Every step's rc goes to
# STATUS; ALL_DONE only when every rc is 0 and the evidence tar succeeded, else FAILED. Evidence (tgz + sha256) is
# packed either way. No set -e: several rcs are collected, a failed walk is recorded and the lane continues.
# Usage: run_all.sh <scratch_sha> <head_sha> <base_sha>   (full shas; see bootstrap.sh for the SHA contract)
# Any other argument count still writes run_all.log and STATUS, packs evidence and ends FAILED (checked below,
# after the exec and the marker cleanup).
set -uo pipefail
set +e
SCRATCH=${1:-}; HEAD_SHA=${2:-}; BASE_SHA=${3:-}
# Even N: with the per-rep flips below each cluster runs first in exactly N/2 reps and each ref runs first in
# exactly N/2 reps of every (fixture, cluster) cell.
N=6
CLUSTER_COUNT=3
# Deadline guard (3.5 h = LANE_DEADLINE_S from the start of this script):
# - a walk starts only if it can finish, at its full timeout WALK_LIMIT_S, by WALK_DEADLINE_S;
# - summarize's timeout is capped at what is left before LANE_DEADLINE_S minus PACK_RESERVE_S (disk check, tar,
#   sha256), so the pack ends by LANE_DEADLINE_S unless a walk overran its own timeout (summarize takes seconds);
# - pre-walk steps are bounded by their own timeouts, and the dry walks and the seed only start while
#   SECONDS <= SEED_START_LIMIT_S, sized from a pessimistic walk time (WALK_EST_S) and the seed's full timeout so
#   that all N_WALKS walks still pass the walk guard: the walks must start by
#   WALK_DEADLINE_S - WALK_LIMIT_S - (N_WALKS - 1) * WALK_EST_S. Past the limit the run ends FAILED before the seed
#   instead of seeding and ending INVALID at the walk guard.
LANE_DEADLINE_S=12600
WALK_DEADLINE_S=12000
PACK_RESERVE_S=120
SUMMARIZE_MAX_S=600
SEED_LIMIT_S=1200
# Walks: per rep and fixture CLUSTER_COUNT clusters x 2 refs (b1), plus one ie walk per ref on u_us S.
WALKS_PER_REP=$(( 2 * CLUSTER_COUNT * 2 + 2 ))
N_WALKS=$(( N * WALKS_PER_REP ))
# Sizing from the previous users floor run (bench 800c8779, evidence users-unpack.bhH1): 24 walks 10:36:19 ->
# 10:59:11 = 1372 s = 57 s per walk (range 55-67 s, pytest start-up dominates); bootstrap 379 s; the first dry
# walk 731 s (it builds the Postgres test database), later dry walks 42 s; the seed (two databases) 86 s.
# This run's walks add EXPLAIN C1 x3 + the spans probe replay (about 10 s on L) and mostly the same start-up, so
# the walk estimate is 80 s (pessimistic), a dry walk 60 s, the bootstrap 700 s (two worktrees, apt), the seed
# 200 s (three databases).
PREV_WALK_S=57; PREV_BOOTSTRAP_S=379; PREV_FIRST_DRY_S=731; PREV_DRY_S=42; PREV_SEED_S=86
WALK_EST_S=80
DRY_EST_S=60
EST_BOOTSTRAP_S=700
EST_BUILD_S=90
EST_SEED_DRY_S=60
N_DRY_WALKS=8
EST_DRY_S=$(( EST_SEED_DRY_S + PREV_FIRST_DRY_S + (N_DRY_WALKS - 1) * DRY_EST_S ))
EST_SEED_S=200
EST_WALKS_S=$(( N_WALKS * WALK_EST_S ))
EST_END_S=$PACK_RESERVE_S
EST_PRESEED_S=$(( EST_BOOTSTRAP_S + EST_BUILD_S + EST_DRY_S ))
EST_TOTAL_S=$(( EST_PRESEED_S + EST_SEED_S + EST_WALKS_S + EST_END_S ))
export WALK_LIMIT_S=600 DRY_WALK_LIMIT_S=1800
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
# The budget, printed (and kept in STATUS): sized from the previous run's walk times (see above).
{
  echo "budget previous run: walk ${PREV_WALK_S}s avg, bootstrap ${PREV_BOOTSTRAP_S}s, first dry walk ${PREV_FIRST_DRY_S}s, later dry ${PREV_DRY_S}s, seed ${PREV_SEED_S}s"
  echo "budget walks: N=$N reps x $WALKS_PER_REP walks/rep (2 fixtures x $CLUSTER_COUNT clusters x 2 refs + 2 ie) = $N_WALKS walks x ${WALK_EST_S}s est = ${EST_WALKS_S}s"
  echo "budget pre-seed: bootstrap ${EST_BOOTSTRAP_S}s + cache_preflight/build_dbs ${EST_BUILD_S}s + sql_dryrun ${EST_DRY_S}s (seed dry ${EST_SEED_DRY_S}s + first dry ${PREV_FIRST_DRY_S}s + $((N_DRY_WALKS - 1)) x ${DRY_EST_S}s) = ${EST_PRESEED_S}s"
  echo "budget total: pre-seed ${EST_PRESEED_S}s + seed ${EST_SEED_S}s + walks ${EST_WALKS_S}s + summarize/pack ${EST_END_S}s = ${EST_TOTAL_S}s ($((EST_TOTAL_S / 60)) min) vs lane deadline ${LANE_DEADLINE_S}s (3.5 h)"
  echo "budget guards: walk_deadline ${WALK_DEADLINE_S}s (walk starts only while t + ${WALK_LIMIT_S}s <= it), seed_start_limit ${SEED_START_LIMIT_S}s = ${WALK_DEADLINE_S} - ${WALK_LIMIT_S} - $((N_WALKS - 1)) x ${WALK_EST_S} - ${SEED_LIMIT_S}, pack reserve ${PACK_RESERVE_S}s"
} | tee -a $STATUS
if (( EST_TOTAL_S > LANE_DEADLINE_S || EST_PRESEED_S > SEED_START_LIMIT_S )); then
  echo "budget rc=1 (the estimate exceeds the lane deadline or the seed start limit)" | tee -a $STATUS
  ok=0
  finish
fi

gate disk_ok bootstrap 30
step bootstrap timeout 2700 bash /srv/c/lane-boot/bootstrap.sh "$SCRATCH" "$HEAD_SHA" "$BASE_SHA" || finish
cd /srv/c/repo/futureagi && source /srv/c/lane/env.sh
gate disk_ok cache_preflight 20
step cache_preflight timeout 300 bash /srv/c/lane/cache_preflight.sh || finish
# The rule is fixed before any walk runs (dry walks included): the pre-declared text, then this run's identity.
step rule bash -c "cp /srv/c/lane/rule.txt /srv/c/results/RULE.txt && { echo; echo 'bench_run $BENCH_RUN n=$N'; cat /srv/c/results/states.txt; } >> /srv/c/results/RULE.txt" || finish
gate disk_ok build_dbs 20
step build_dbs timeout 900 bash /srv/c/lane/build_dbs.sh || finish

# SQL dry run on the EMPTY databases, before the seed (pitfall 3): (1) every seed read, SYSTEM STOP MERGES and
# OPTIMIZE once, no insert; (2) one dry walk per cluster x ref (b1, fixture S) and one ie dry walk per ref: every
# driver statement once, plus a real request pair on the empty schema; (3) summarize.py --selftest must run to
# its end. Any failure ends the run here.
gate disk_ok sql_dryrun 20
step sql_dryrun_seed bash -c "env SEED_DRYRUN=1 timeout 900 /srv/c/repo/futureagi/.venv/bin/python /srv/c/lane/seed_fixtures.py /srv/c/results/seed_dryrun.json > /srv/c/logs/seed_dryrun.log 2>&1" || finish
# The first dry walk's pytest session also creates the Postgres test database (about 12 min in the earlier run).
for arm in base head; do
  for c in u_empty u_us u_us_mp; do
    gate time_ok "dry_b1_${c}_${arm}" $SEED_START_LIMIT_S
    step "dry_b1_${c}_${arm}" env BENCH_DRYRUN=1 bash /srv/c/lane/run_walk.sh "$arm" b1 "$c" S dry || finish
  done
  gate time_ok "dry_ie_u_us_${arm}" $SEED_START_LIMIT_S
  step "dry_ie_u_us_${arm}" env BENCH_DRYRUN=1 bash /srv/c/lane/run_walk.sh "$arm" ie u_us S dry || finish
done
step summarize_selftest bash -c "timeout 120 /srv/c/repo/futureagi/.venv/bin/python -I /srv/c/lane/summarize.py --selftest > /srv/c/logs/summarize_selftest.log 2>&1; rc=\$?; tail -8 /srv/c/logs/summarize_selftest.log; (( rc == 0 )) && grep -q '^SELFTEST_OK' /srv/c/logs/summarize_selftest.log" || finish
touch /srv/c/DRYRUN_DONE

gate time_ok seed $SEED_START_LIMIT_S
gate disk_ok seed 20
step seed bash -c "timeout $SEED_LIMIT_S /srv/c/repo/futureagi/.venv/bin/python /srv/c/lane/seed_fixtures.py /srv/c/results/fixtures.json > /srv/c/logs/seed.log 2>&1" || finish
# The multi-part gate, recorded before any walk: u_us_mp >= 20 active parts in BOTH remap tables, u_empty and u_us
# exactly 1 (the seed proved it from SQL; this reads it again, after the seed's last statement, in its own file).
parts_gate(){
  local out=/srv/c/results/parts_gate.txt rc=0 db t n
  : > $out
  for db in u_empty u_us u_us_mp; do
    for t in end_user_id_remap trace_session_id_remap; do
      n=$(curl -sS --fail-with-body "127.0.0.1:18123/?database=default" --data-binary "SELECT count() FROM system.parts WHERE database = '$db' AND table = '$t' AND active" 2>&1) || true
      n=$(printf '%s' "$n" | tr -d ' \n')
      if [[ $n =~ ^[0-9]+$ ]] && { { [[ $db == u_us_mp ]] && (( n >= 20 )); } || { [[ $db != u_us_mp ]] && (( n == 1 )); }; }; then
        echo "OK   $db.$t active parts $n" | tee -a $out
      else
        echo "FAIL $db.$t active parts '$n' (u_us_mp needs >= 20, the others exactly 1)" | tee -a $out
        rc=1
      fi
    done
  done
  return $rc
}
step parts_gate parts_gate || finish
touch /srv/c/SEED_DONE

# One walk with its guards. Returns 1 only when the lane must stop starting walks (deadline or disk); a failed walk
# is recorded by step and the lane continues (summarize decides).
run_one(){
  local arm=$1 mode=$2 c=$3 fx=$4 rep=$5 name="walk_${2}_${3}_${4}_${1}_${5}"
  if (( SECONDS + WALK_LIMIT_S > WALK_DEADLINE_S )); then
    echo "walk_deadline rc=1 (${SECONDS}s + ${WALK_LIMIT_S}s > ${WALK_DEADLINE_S}s before $name)" | tee -a $STATUS
    ok=0
    return 1
  fi
  if ! disk_ok "$name" 5; then
    echo "walk_disk rc=1 (before $name)" | tee -a $STATUS
    ok=0
    return 1
  fi
  step "$name" bash /srv/c/lane/run_walk.sh "$arm" "$mode" "$c" "$fx" "$rep"
  return 0
}
# N reps; per rep the cluster order flips (odd: u_empty u_us u_us_mp, even: reversed) and the ref order flips
# (odd: base head, even: head base); per fixture and cluster both refs run back to back; then the ie walk per ref
# on u_us S. One fresh pytest process per walk.
walk_all(){
  local i fx c a corder arms
  for i in $(seq 1 $N); do
    if (( i % 2 )); then corder=(u_empty u_us u_us_mp); arms=(base head); else corder=(u_us_mp u_us u_empty); arms=(head base); fi
    for fx in S L; do
      for c in "${corder[@]}"; do
        for a in "${arms[@]}"; do
          run_one "$a" b1 "$c" "$fx" "r$i" || return 0
        done
      done
    done
    for a in "${arms[@]}"; do
      run_one "$a" ie u_us S "r$i" || return 0
    done
  done
}
walk_all
touch /srv/c/WALKS_DONE
gate disk_ok summarize 1
# Summarize gets what is left before LANE_DEADLINE_S minus PACK_RESERVE_S, at most SUMMARIZE_MAX_S. Floor 30 s:
# `timeout 0` would mean no limit (the floor is only reached if a walk overran its own timeout).
SUMMARIZE_LIMIT_S=$(( LANE_DEADLINE_S - PACK_RESERVE_S - SECONDS ))
if (( SUMMARIZE_LIMIT_S > SUMMARIZE_MAX_S )); then SUMMARIZE_LIMIT_S=$SUMMARIZE_MAX_S; fi
if (( SUMMARIZE_LIMIT_S < 30 )); then SUMMARIZE_LIMIT_S=30; fi
echo "summarize_limit ${SUMMARIZE_LIMIT_S}s (t=${SECONDS}s)" | tee -a $STATUS
# summarize exits 1 for INVALID and FAIL-EQUALITY (the lane then ends FAILED); PASS and FAIL exit 0 (a result).
step summarize bash -c "BENCH_RUN=$BENCH_RUN timeout $SUMMARIZE_LIMIT_S /srv/c/repo/futureagi/.venv/bin/python -I /srv/c/lane/summarize.py /srv/c/results $N > /srv/c/logs/summarize.log 2>&1; rc=\$?; cat /srv/c/logs/summarize.log; exit \$rc"
# A note by design (README run order step 8): past the lane deadline the evidence is still packed and the marker
# is decided by the step rcs alone.
if (( SECONDS > LANE_DEADLINE_S )); then echo "lane_deadline exceeded t=${SECONDS}s > ${LANE_DEADLINE_S}s" | tee -a $STATUS; fi
finish

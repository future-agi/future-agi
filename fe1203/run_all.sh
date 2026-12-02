#!/bin/bash
# Whole fe1203 lane under nohup. Every step's rc and elapsed time go to results/STATUS; ALL_DONE only when all
# are 0 and the evidence tar succeeded, else FAILED. Evidence packing is attempted either way.
# Usage: run_all.sh <scratch_sha> <base_sha> <auth_sha>
#   scratch = BASE + fe1203/ (one commit directly on BASE); base = dev d9221c4cb... (merge of PR #5355);
#   auth = perf/auth-first-paint-v2 head (exactly 1 commit on BASE). Two trees, five cells; no TRACE tree.
# No -e: each step's rc is collected by step(); pre-walk steps end the run on failure (|| finish).
set -uo pipefail
SCRATCH=$1; BASE=$2; AUTH=$3
# The reviewed trees (also hard-coded in bootstrap.sh): the arguments must be exactly these full SHAs.
EXP_BASE=d9221c4cb35745cd1309cc4493fbc3938ccacb3f
EXP_AUTH=062c950bfffb1e5be907f7b8b612d2e30727b1f4
N=5
# Time budget for 5 cells x 2 trees (4 auth cells + inapp-first-d400): the dry run is 10 walks (every cell on
# both trees), the measured phase 50 walks (5 reps x 10). The whole run must end within 2 h (7,200 s) plus the
# summarize and evidence tar. A measured walk starts only if it can finish at its full limit by WALK_DEADLINE_S,
# leaving 300 s for summarize and the tar. WALK_LIMIT_S bounds one walk: 2 stub starts (10 s each) + LH pass (150 s
# + 10 s kill grace) + PW pass (120 s + 10 s) + parse/slack.
WALK_DEADLINE_S=7200
WALK_LIMIT_S=360
# Static bounds assume the README's 45 s per walk (the fe1202 run measured about 21 s per auth walk and 37 s for
# the in-app cell, so the real figure is about 25 s on average). The last measured walk must START by
# WALK_DEADLINE_S - WALK_LIMIT_S = 6,840 s; the measured phase needs 50 x 45 = 2,250 s of start window, so the dry
# run must end by DRY_DEADLINE_S = 6,840 - 2,250 = 4,590 s; the dry run itself needs 10 x 45 = 450 s, so builds
# must end by BUDGET_S = 4,590 - 450 = 4,140 s (each build's timeout is capped by the budget left). After the dry
# run, measured_fit re-projects the measured phase from the dry walks' own mean duration (+10 %) and stops the run
# before measuring if it cannot fit, instead of burning VM time on a phase whose cut would leave cells short of 5
# reps (INVALID). So every phase is bounded and the run ends by about 7,500 s (2 h 05 min).
BUDGET_S=4140
DRY_DEADLINE_S=4590
# Dry-walk timing (set by dry_walks, read by measured_fit).
DRY_SECS=0
DRY_N=0
exec >> /srv/c/run_all.log 2>&1
mkdir -p /srv/c/results /srv/c/logs
rm -f /srv/c/ALL_DONE /srv/c/FAILED /srv/c/BOOTSTRAP_DONE /srv/c/BUILDS_DONE /srv/c/WALKS_DONE
export BENCH_RUN=$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n')
echo "bench_run $BENCH_RUN scratch=$SCRATCH base=$BASE auth=$AUTH"
echo "time budget: builds by ${BUDGET_S}s, dry run (10 walks) by ${DRY_DEADLINE_S}s, last measured walk (50 walks) starts by $((WALK_DEADLINE_S - WALK_LIMIT_S))s, run ends by about $((WALK_DEADLINE_S + 300))s; expected total 35-60 min"
STATUS=/srv/c/results/STATUS
: > $STATUS
ok=1
L=/srv/c/lane
step(){
  local name=$1; shift
  local t0=$SECONDS
  echo "== $(date -u +%FT%TZ) $name (run ${SECONDS}s)"
  "$@"; local rc=$?
  echo "$name rc=$rc elapsed=$((SECONDS - t0))s at=${SECONDS}s" | tee -a $STATUS
  (( rc == 0 )) || ok=0
  return $rc
}
reap_leftovers(){
  # An outer timeout (bootstrap 2700 s, build_step) kills only its own process group. Each nested GNU timeout
  # (git fetch, npm, playwright install, yarn install/build) runs in a group of its own and survives with its
  # child, still writing logs/. SIGTERM to a timeout process is forwarded to its command and that command's
  # group, so terminating every leftover timeout of this user stops those children before the evidence tar.
  # A timeout that is an ancestor of this shell (a wrapper around run_all.sh, if any) is left alone.
  local me _ x p anc=" " left
  local -a pids=()
  me=$(id -u)
  p=$$
  while [[ -n $p && $p -gt 1 ]]; do anc+="$p "; p=$(awk '/^PPid:/{print $2}' "/proc/$p/status" 2>/dev/null); done
  for x in $(pgrep -u "$me" -x timeout); do [[ $anc == *" $x "* ]] || pids+=("$x"); done
  if (( ${#pids[@]} > 0 )); then
    echo "reap: terminating leftover timeout pids ${pids[*]}"
    kill -TERM "${pids[@]}" 2>/dev/null
    for _ in $(seq 1 60); do
      left=0; for x in "${pids[@]}"; do kill -0 "$x" 2>/dev/null && left=1; done
      (( left == 0 )) && break; sleep 0.25
    done
    kill -KILL "${pids[@]}" 2>/dev/null
  fi
  pkill -f -- "$L/stub_api.py" 2>/dev/null
  pkill -f -- '/ms-playwright/chromium-' 2>/dev/null
  sleep 1
}
finish(){
  echo "result $([[ $ok == 1 ]] && echo PASS || echo FAIL) total=${SECONDS}s" >> $STATUS
  reap_leftovers
  [[ -f /srv/c/nginx/nginx.pid ]] && nginx -p /srv/c/nginx -c /srv/c/nginx/nginx.conf -s quit 2>/dev/null
  cd /srv/c && tar -czf /srv/c/evidence.tgz results logs run_all.log 2>/dev/null
  local trc=$?
  # A failed pack ends the run FAILED, never ALL_DONE (the STATUS inside the tgz may predate this line).
  if (( trc != 0 )); then echo "pack rc=$trc" | tee -a $STATUS; echo "result FAIL" >> $STATUS; ok=0; fi
  sha256sum evidence.tgz > evidence.sha256
  echo "== $(date -u +%FT%TZ) packed $(cat evidence.sha256) total=${SECONDS}s"
  if [[ $ok == 1 ]]; then touch /srv/c/ALL_DONE; else touch /srv/c/FAILED; fi
  exit 0
}
# The arguments must be exactly the reviewed full SHAs (bootstrap.sh checks the same after the fetch).
args_check(){
  [[ $BASE == "$EXP_BASE" ]] || { echo "STOP base argument is $BASE, expected $EXP_BASE"; return 1; }
  [[ $AUTH == "$EXP_AUTH" ]] || { echo "STOP auth argument is $AUTH, expected $EXP_AUTH"; return 1; }
  [[ $SCRATCH =~ ^[0-9a-f]{40}$ ]] || { echo "STOP scratch argument '$SCRATCH' is not a full 40-character SHA"; return 1; }
}
# Collects several walk rcs: no early exit inside (set +e is already in force; -e was never set).
smoke_walks(){
  local bad=0 rc cw
  for cw in "auth-login-desktop BASE" "inapp-first-d400 BASE"; do
    # shellcheck disable=SC2086
    bash $L/run_walk.sh smoke $cw >> /srv/c/logs/walks.log 2>&1 < /dev/null; rc=$?
    echo "smoke $cw rc=$rc" | tee -a $STATUS
    # 0 valid, 4 = only UNKNOWN stub paths (the dry run enumerates those); anything else is a setup failure.
    [[ $rc == 0 || $rc == 4 ]] || bad=1
  done
  python3 -I $L/dry_report.py /srv/c/results smoke > /dev/null 2>&1
  return $bad
}
dry_walks(){
  local rc t c t1 fails=0
  for t in BASE AUTH; do
    for c in $(python3 -I $L/cells.py dry $t); do
      if (( SECONDS + WALK_LIMIT_S > DRY_DEADLINE_S )); then
        echo "dry_deadline (${SECONDS}s + ${WALK_LIMIT_S}s > ${DRY_DEADLINE_S}s before dry-$c-$t)" | tee -a $STATUS
        fails=$((fails + 1)); break 2
      fi
      t1=$SECONDS
      bash $L/run_walk.sh dry "$c" "$t" >> /srv/c/logs/walks.log 2>&1 < /dev/null; rc=$?
      DRY_SECS=$((DRY_SECS + SECONDS - t1)); DRY_N=$((DRY_N + 1))
      echo "dry $c $t rc=$rc elapsed=$((SECONDS - t1))s" | tee -a $STATUS
      (( rc == 0 )) || fails=$((fails + 1))
    done
  done
  # One consolidated list of every UNKNOWN / declined / third-party hit across all dry walks.
  python3 -I $L/dry_report.py /srv/c/results dry; rc=$?
  echo "dry_failures=$fails dry_report rc=$rc" | tee -a $STATUS
  (( fails == 0 && rc == 0 ))
}
# stdin from /dev/null: the measured loop reads its walk list from stdin, nothing in a walk may consume it.
walk_measured(){ bash $L/run_walk.sh "$@" >> /srv/c/logs/walks.log 2>&1 < /dev/null; }
budget_guard(){
  echo "builds finished at ${SECONDS}s; budget ${BUDGET_S}s"
  (( SECONDS <= BUDGET_S ))
}
# One tree's build with its timeout capped at min(4200 s, budget left).
build_step(){
  local left=$((BUDGET_S - SECONDS))
  (( left > 300 )) || { echo "no build budget left (${SECONDS}s of ${BUDGET_S}s used)"; return 1; }
  (( left > 4200 )) && left=4200
  echo "build $1 timeout ${left}s"
  timeout "$left" bash $L/build_tree.sh "$@"
}
disk_guard(){ local f; f=$(df --output=avail -B1G /srv/c | tail -1 | tr -d ' '); echo "free ${f} GiB (need $1)"; (( f >= $1 )); }
# Can every measured walk still start by WALK_DEADLINE_S - WALK_LIMIT_S? Projection: mean dry-walk time x measured
# walks + 10 %. A cut inside the last rep would leave cells short of N valid reps (INVALID verdicts), so stop now.
measured_fit(){
  local i k n_meas=0 est last_start=$((WALK_DEADLINE_S - WALK_LIMIT_S))
  for i in $(seq 1 $N); do
    k=$(python3 -I $L/cells.py measured "$i" | wc -l) || return 1
    n_meas=$((n_meas + k))
  done
  (( DRY_N > 0 && n_meas > 0 )) || { echo "no dry-walk timings (dry walks ${DRY_N}) or no measured walks (${n_meas})"; return 1; }
  est=$(( (DRY_SECS * n_meas * 11 + DRY_N * 10 - 1) / (DRY_N * 10) ))
  echo "dry walks ${DRY_N} took ${DRY_SECS}s (mean $((DRY_SECS / DRY_N))s); measured ${n_meas} walks projected ${est}s (+10 %);" \
       "now ${SECONDS}s; ${SECONDS}s + ${est}s must be <= ${last_start}s"
  (( SECONDS + est <= last_start ))
}

step args_check args_check || finish
step bootstrap timeout 2700 bash /srv/c/lane-boot/bootstrap.sh "$SCRATCH" "$BASE" "$AUTH" || finish
export PATH=/srv/c/node/bin:$PATH
# Read the full SHAs bootstrap resolved (states.txt) so every later step uses exactly those.
BASE=$(awk '$1=="base"{print $2}' /srv/c/results/states.txt)
AUTH=$(awk '$1=="auth"{print $2}' /srv/c/results/states.txt)
step states_read bash -c "[[ \${#1} == 40 && \${#2} == 40 ]]" _ "$BASE" "$AUTH" || finish
step stub_selfcheck timeout 180 python3 -I $L/stub_selfcheck.py || finish
# The rule and the cell table are fixed before any walk runs.
step rule bash -c "cp $L/rule.txt /srv/c/results/RULE.txt && cp $L/cells.json /srv/c/results/CELLS.json && echo 'bench_run $BENCH_RUN n=$N' >> /srv/c/results/RULE.txt" || finish
step build_BASE build_step BASE "$BASE" || finish
step serve_BASE bash $L/serve.sh BASE || finish
# Two walks on the first build (one auth, one in-app) before the second build: a broken nginx / stub /
# Lighthouse / Playwright setup costs about 10 minutes instead of two builds.
step smoke smoke_walks || finish
step build_AUTH build_step AUTH "$AUTH" || finish
step serve_all bash $L/serve.sh BASE AUTH || finish
touch /srv/c/BUILDS_DONE
step budget_guard budget_guard || finish
step disk_dry disk_guard 5 || finish
# Dry run: every cell on both trees once (10 walks, unrecorded: phase "dry" never enters summarize). Runs all of
# them even after a failure, then STOPs on any UNKNOWN stub path, harness error, Lighthouse/Playwright error,
# missing build or invalid walk.
step dry_run dry_walks || finish
step disk_walks disk_guard 4 || finish
step measured_fit measured_fit || finish
# N reps, rep-major; inside rep i cell k runs its two trees in ABBA-alternating order (cells.py measured).
for i in $(seq 1 $N); do
  while read -r c t; do
    if (( SECONDS + WALK_LIMIT_S > WALK_DEADLINE_S )); then
      echo "walk_deadline rc=1 (${SECONDS}s + ${WALK_LIMIT_S}s > ${WALK_DEADLINE_S}s before r$i-$c-$t)" | tee -a $STATUS
      ok=0
      break 2
    fi
    step "walk_r${i}_${c}_${t}" walk_measured "r$i" "$c" "$t"
  done < <(python3 -I $L/cells.py measured "$i")
done
touch /srv/c/WALKS_DONE
step summarize bash -c "BENCH_RUN=$BENCH_RUN timeout 240 python3 -I $L/summarize.py /srv/c/results $N > /srv/c/logs/summarize.log 2>&1; rc=\$?; cat /srv/c/logs/summarize.log; exit \$rc"
finish

#!/bin/bash
# run_walk.sh <phase> <cell> <tree>: one walk = LH pass then PW pass, each against a freshly started stub
# (cell delays, own log) and the tree's nginx, then parse_walk.py.
#   phase: smoke | dry | r1..r9 (measured; the tree must be one of the cell's two trees)
# Output: /srv/c/results/walks/<phase>-<cell>-<tree>/ {lh.json, lh.meta.json, pw.json, stub-{lh,pw}.jsonl,
#   stub-{lh,pw}.out, nginx-{lh,pw}.log (byte-offset slices of the tree's access log), rcs.txt, walk.json, *.out}
# Exit: parse_walk.py's code (0 valid, 4 UNKNOWN-only invalid, 3 other invalid, 1 harness failure); 1 on a
# guard failure here. No -e: every pass rc is captured and written to rcs.txt.
set -uo pipefail
PHASE=$1; CELL=$2; TREE=$3
L=/srv/c/lane; R=/srv/c/results
NODE=/srv/c/node/bin/node
STUB_PORT=8000
LH_LIMIT=150
PW_LIMIT=120
WALK=$PHASE-$CELL-$TREE
W=$R/walks/$WALK
say(){ echo "== $(date -u +%FT%TZ) [$WALK] $*"; }
case $PHASE in
  smoke|dry) python3 -I "$L/cells.py" check "$CELL" "$TREE" || exit 1 ;;
  r[1-9]) python3 -I "$L/cells.py" check "$CELL" "$TREE" measured || exit 1 ;;
  *) echo "bad phase $PHASE"; exit 1 ;;
esac
[[ ! -e $W ]] || { echo "STOP walk dir $W exists (duplicate walk)"; exit 1; }
free=$(df --output=avail -B1G /srv/c | tail -1 | tr -d ' ')
(( free >= 2 )) || { echo "STOP only ${free} GiB free before $WALK"; exit 1; }
PORT=$(python3 -I "$L/cells.py" port "$TREE") || exit 1
NGLOG=$R/server/nginx-$TREE.log
[[ -f $NGLOG ]] || { echo "STOP $NGLOG missing (serve.sh not run for $TREE)"; exit 1; }
curl -sf -o /dev/null "http://127.0.0.1:$PORT/speedapp-blank.html" || { echo "STOP $TREE not served on :$PORT"; exit 1; }
mkdir -p "$W" || exit 1
: > "$W/rcs.txt"
sha256sum "/srv/c/trees/$TREE/frontend/dist/index.html" | cut -c1-64 > "$W/index.sha256"
git -C "/srv/c/trees/$TREE" rev-parse HEAD > "$W/tree.head"

kill_browsers(){
  # Chromium left behind by a pass killed at its timeout (both passes use the Playwright-pinned binary).
  pkill -f -- '/ms-playwright/chromium-' 2>/dev/null || true
  for _ in $(seq 1 20); do pgrep -f -- '/ms-playwright/chromium-' >/dev/null || return 0; sleep 0.25; done
  pkill -9 -f -- '/ms-playwright/chromium-' 2>/dev/null || true
}

run_pass(){
  local p=$1 spid up=1 rc=99 off end
  if curl -s -o /dev/null --max-time 1 "http://127.0.0.1:$STUB_PORT/__harness/health"; then
    # A stub left over from an earlier pass (this harness's own process): stop it, then re-check.
    echo "stray stub on :$STUB_PORT before the $p pass; stopping it" | tee -a "$W/rcs.err"
    pkill -f -- "$L/stub_api.py" 2>/dev/null; sleep 1
    if curl -s -o /dev/null --max-time 1 "http://127.0.0.1:$STUB_PORT/__harness/health"; then
      echo "stub_$p=98" >> "$W/rcs.txt"; echo "$p=99" >> "$W/rcs.txt"; return
    fi
  fi
  python3 -I "$L/stub_api.py" --cell "$CELL" --log "$W/stub-$p.jsonl" > "$W/stub-$p.out" 2>&1 &
  spid=$!
  for _ in $(seq 1 50); do
    if curl -s --max-time 1 "http://127.0.0.1:$STUB_PORT/__harness/health" 2>/dev/null | grep -qF "\"cell\": \"$CELL\""; then up=0; break; fi
    sleep 0.2
  done
  echo "stub_$p=$up" >> "$W/rcs.txt"
  if (( up == 0 )); then
    off=$(stat -c %s "$NGLOG")
    say "$p pass"
    if [[ $p == lh ]]; then
      timeout -k 10 "$LH_LIMIT" "$NODE" "$L/lh_pass.mjs" --cell "$CELL" --tree "$TREE" --out "$W/lh.json" > "$W/lh.out" 2>&1
      rc=$?
    else
      timeout -k 10 "$PW_LIMIT" "$NODE" "$L/pw_pass.mjs" --cell "$CELL" --tree "$TREE" --out "$W/pw.json" > "$W/pw.out" 2>&1
      rc=$?
    fi
    sleep 0.5  # nginx writes each access-log line when the response completes; let the last ones land
    end=$(stat -c %s "$NGLOG")
    tail -c +"$((off + 1))" "$NGLOG" | head -c "$((end - off))" > "$W/nginx-$p.log"
  fi
  echo "$p=$rc" >> "$W/rcs.txt"
  kill "$spid" 2>/dev/null; wait "$spid" 2>/dev/null
  kill_browsers
}

kill_browsers
run_pass lh
run_pass pw
python3 -I "$L/parse_walk.py" "$W" "$PHASE" "$CELL" "$TREE" > "$W/parse.out" 2>&1
prc=$?
cat "$W/parse.out"
echo "parse=$prc" >> "$W/rcs.txt"
exit $prc

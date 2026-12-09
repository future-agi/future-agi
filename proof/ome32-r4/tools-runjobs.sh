#!/bin/bash
# usage: runjobs.sh <tree-dir> <plan-out-dir> <dest-out-dir> <port-base> <slots> job...
set -u
TREE=$1; PLAN=$2; OUT=$3; PORT0=$4; SLOTS=$5; shift 5
TC=/srv/fleet/work/tc
mkdir -p "$OUT/jobs" "$OUT/redis" "$OUT/tmp"
cd "$TREE/agentcc-gateway" || exit 2
git -C "$TREE" rev-parse HEAD > "$OUT/rev.txt"
RLIB=$TC/redis/usr/lib/x86_64-linux-gnu:$TC/sysroot/usr/lib/x86_64-linux-gnu
ENVV=(env -i PATH=$TC/bin:/usr/bin:/bin HOME=$HOME GOPATH=$TC/gopath GOCACHE=$TC/gocache CC=$TC/bin/gcc CGO_ENABLED=1 GOTOOLCHAIN=local GOPROXY=off GOFLAGS=-mod=readonly GOSUMDB=off TMPDIR=$OUT/tmp HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1)
runjob() {
  local name=$1 idx=$2 port=$((PORT0+$2))
  local rd=$OUT/redis/$name; mkdir -p "$rd"
  LD_LIBRARY_PATH=$RLIB $TC/redis/usr/bin/redis-server --port $port --bind 127.0.0.1 --save '' --appendonly no --dir "$rd" > "$rd/redis.log" 2>&1 &
  local rpid=$!; sleep 0.5
  local base=${name%%@*}
  mapfile -t A < <(python3 -c "import json;j=dict((n,a) for n,a in json.load(open('$PLAN/plan.json'))['jobs']);print('\n'.join(j['$base']))")
  printf "%s\0" "-timeout=${TIMEOUT:-30m}" "${A[@]}" > "$OUT/jobs/$name.args0"
  date -u +%FT%TZ > "$OUT/jobs/$name.start"
  "${ENVV[@]}" TEST_REDIS_ADDR=127.0.0.1:$port TEST_REDIS_DB=0 TEST_CACHE_REDIS_ADDR=127.0.0.1:$port go test -race -count=1 -timeout=${TIMEOUT:-30m} -json "${A[@]}" > "$OUT/jobs/$name.json" 2> "$OUT/jobs/$name.stderr"
  echo $? > "$OUT/jobs/$name.exit"; date -u +%FT%TZ > "$OUT/jobs/$name.end"
  kill $rpid 2>/dev/null; wait $rpid 2>/dev/null
}
i=0
for name in "$@"; do
  while [ "$(jobs -rp | wc -l)" -ge "$SLOTS" ]; do sleep 5; done
  runjob "$name" $i & i=$((i+1))
done
wait; date -u +%FT%TZ > "$OUT/DONE"

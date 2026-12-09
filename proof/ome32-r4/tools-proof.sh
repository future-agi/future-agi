#!/bin/bash
# usage: proof.sh <tree-dir> <out-dir> <port-base> <slots>
set -u
TREE=$1; OUT=$2; PORT0=$3; SLOTS=${4:-4}
TC=/srv/fleet/work/tc
mkdir -p "$OUT/jobs" "$OUT/redis"
cd "$TREE/agentcc-gateway" || exit 2
git -C "$TREE" rev-parse HEAD > "$OUT/rev.txt"
RLIB=$TC/redis/usr/lib/x86_64-linux-gnu:$TC/sysroot/usr/lib/x86_64-linux-gnu
ENVV=(env -i PATH=$TC/bin:/usr/bin:/bin HOME=$HOME GOPATH=$TC/gopath GOCACHE=$TC/gocache CC=$TC/bin/gcc CGO_ENABLED=1 GOTOOLCHAIN=local GOPROXY=off GOFLAGS=-mod=readonly GONOSUMDB= GOSUMDB=off TMPDIR=$OUT/tmp HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1)
mkdir -p "$OUT/tmp"
"${ENVV[@]}" go version > "$OUT/go-version.txt" 2>&1
"${ENVV[@]}" go env CC > "$OUT/go-env-CC.txt" 2>&1
"${ENVV[@]}" go env > "$OUT/go-env.txt" 2>&1
"$TC/bin/gcc" --version > "$OUT/gcc-version.txt" 2>&1
"${ENVV[@]}" go list ./... > "$OUT/packages.txt" 2>"$OUT/packages.err"
"${ENVV[@]}" go test -race -count=1 -list . ./internal/server > "$OUT/server-list.txt" 2>"$OUT/server-list.err"; echo $? > "$OUT/server-list.exit"
python3 - "$OUT" <<'PY'
import sys,re,json
out=sys.argv[1]
names=[l.strip() for l in open(out+'/server-list.txt') if re.match(r'^(Test|Example|Fuzz)\w*$',l.strip())]
special={'TestCAT2PlanDispatchMatrix','TestSpendGuardLaunchEnvelopeParity'}
rest=sorted(n for n in names if n not in special)
K=8
shards=[rest[i::K] for i in range(K)]
jobs=[]
jobs.append(('server-spendguard-cat2false',['-p=1','-parallel=8','-run','^TestSpendGuardLaunchEnvelopeParity$/^cat2=false$','./internal/server']))
jobs.append(('server-spendguard-cat2true',['-p=1','-parallel=8','-run','^TestSpendGuardLaunchEnvelopeParity$/^cat2=true$','./internal/server']))
for s in ['request','org','node']:
    jobs.append((f'server-cat2-{s}',['-p=1','-parallel=4','-run',f'^TestCAT2PlanDispatchMatrix$/^source={s}$','./internal/server']))
for i,sh in enumerate(shards):
    jobs.append((f'server-shard{i+1:02d}',['-p=1','-parallel=4','-run','^('+'|'.join(sh)+')$','./internal/server']))
    open(f'{out}/server-shard{i+1:02d}.names','w').write('\n'.join(sh)+'\n')
pk=[l.strip() for l in open(out+'/packages.txt') if l.strip()]
srv=[p for p in pk if p.endswith('/internal/server')]
cmd=[p for p in pk if '/cmd/' in p or p.endswith('/internal/security/e2e')]
state=[p for p in pk if p not in srv and p not in cmd and re.search(r'/internal/(mcp|redisstate|plugins|video)(/|$)',p)]
other=[p for p in pk if p not in srv and p not in cmd and p not in state]
jobs.append(('lane-other',['-p=4','-parallel=4']+other))
jobs.append(('lane-state',['-p=1','-parallel=4']+state))
jobs.append(('lane-cmd',['-p=1','-parallel=4']+cmd))
# residual selectors: prove no other CAT2 source / spendguard mode exists
jobs.append(('server-cat2-residual',['-p=1','-parallel=4','-run','^TestCAT2PlanDispatchMatrix$','-skip','^TestCAT2PlanDispatchMatrix$/^source=(request|org|node)$','./internal/server']))
jobs.append(('server-spendguard-residual',['-p=1','-parallel=4','-run','^TestSpendGuardLaunchEnvelopeParity$','-skip','^TestSpendGuardLaunchEnvelopeParity$/^cat2=(false|true)$','./internal/server']))
json.dump({'lanes':{'server':srv,'cmd':cmd,'state':state,'other':other},'jobs':jobs},open(out+'/plan.json','w'),indent=1)
with open(out+'/jobs.txt','w') as f:
    for n,a in jobs: f.write(n+'\n')
PY
runjob() {
  local name=$1 idx=$2
  local port=$((PORT0+idx))
  local rd=$OUT/redis/$name; mkdir -p "$rd"
  LD_LIBRARY_PATH=$RLIB $TC/redis/usr/bin/redis-server --port $port --bind 127.0.0.1 --save '' --appendonly no --dir "$rd" --daemonize no > "$rd/redis.log" 2>&1 &
  local rpid=$!
  sleep 0.5
  local args; args=$(python3 -c "import json,sys;j=dict((n,a) for n,a in json.load(open('$OUT/plan.json'))['jobs']);print('\0'.join(j['$name']),end='')" | tr '\0' '\n')
  mapfile -t A <<< "$args"
  printf '%s\n' "go test -race -count=1 -timeout=30m -json ${A[*]:0:4} ..." > "$OUT/jobs/$name.cmd"
  printf '%s\0' "${A[@]}" > "$OUT/jobs/$name.args0"
  date -u +%FT%TZ > "$OUT/jobs/$name.start"
  "${ENVV[@]}" TEST_REDIS_ADDR=127.0.0.1:$port TEST_REDIS_DB=0 TEST_CACHE_REDIS_ADDR=127.0.0.1:$port go test -race -count=1 -timeout=30m -json "${A[@]}" > "$OUT/jobs/$name.json" 2> "$OUT/jobs/$name.stderr"
  echo $? > "$OUT/jobs/$name.exit"
  date -u +%FT%TZ > "$OUT/jobs/$name.end"
  kill $rpid 2>/dev/null; wait $rpid 2>/dev/null
}
( "${ENVV[@]}" go vet ./... > "$OUT/vet.txt" 2>&1; echo $? > "$OUT/vet.exit" ) &
i=0
while read -r name; do
  while [ "$(jobs -rp | wc -l)" -ge $((SLOTS+1)) ]; do sleep 5; done
  runjob "$name" $i &
  i=$((i+1))
done < "$OUT/jobs.txt"
wait
date -u +%FT%TZ > "$OUT/DONE"

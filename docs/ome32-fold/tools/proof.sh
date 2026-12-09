#!/bin/bash
# usage: proof.sh <tree> <outdir> <race|norace> <slots>
# r4-style harness: per-job redis-server, internal/server split into heavy-root jobs + 8 shards + residual selectors,
# state packages at -p=1. Runs inside the o32-go-redis image.
tree=$1; out=$2; mode=$3; slots=$4
mkdir -p "$out"
docker run --rm --user $(id -u):$(id -g) -e HOME=/tmp -e GOTOOLCHAIN=local -e MODE=$mode -e SLOTS=$slots -e SKIPRE="$SKIPRE" \
  -v o32-gomod:/go/pkg/mod -v o32-gocache:/tmp/.cache -v "$tree":/src -v "$out":/out -v /srv/fleet/work/o32-scratch/plan.py:/plan.py:ro \
  -w /src/agentcc-gateway o32-go-redis bash -c '
set -u
RACE=""; [ "$MODE" = race ] && RACE="-race"
mkdir -p /out/jobs /out/redis
git -C /src rev-parse HEAD > /out/head.txt 2>/dev/null || true
go version > /out/go-version.txt
go list ./... > /out/packages.txt 2> /out/list.stderr
go test $RACE -list ".*" ./internal/server > /out/server-list.txt 2> /out/server-list.stderr
python3 /plan.py /out
( go vet ./... > /out/vet.txt 2>&1; echo $? > /out/vet.exit ) &
runjob() {
  name=$1; port=$((7000+$2)); rd=/out/redis/$name; mkdir -p $rd
  redis-server --port $port --bind 127.0.0.1 --save "" --appendonly no --dir $rd --daemonize no > $rd/redis.log 2>&1 &
  rpid=$!; sleep 0.5
  mapfile -t A < <(python3 -c "import json;j=dict((n,a) for n,a in json.load(open(\"/out/plan.json\"))[\"jobs\"]);print(\"\n\".join(j[\"$name\"]))")
  date -u +%FT%TZ > /out/jobs/$name.start
  TEST_REDIS_ADDR=127.0.0.1:$port TEST_REDIS_DB=0 TEST_CACHE_REDIS_ADDR=127.0.0.1:$port go test $RACE -count=1 -timeout=45m -json "${A[@]}" > /out/jobs/$name.json 2> /out/jobs/$name.stderr
  echo $? > /out/jobs/$name.exit; date -u +%FT%TZ > /out/jobs/$name.end
  kill $rpid 2>/dev/null; wait $rpid 2>/dev/null
}
i=0
while read -r name; do
  while [ "$(jobs -rp | wc -l)" -ge $((SLOTS+1)) ]; do sleep 2; done
  runjob "$name" $i &
  i=$((i+1))
done < <(grep -Ev "${SKIPRE:-^\$}" /out/jobs.txt)
wait
date -u +%FT%TZ > /out/DONE
'
echo "exit=$?" > "$out/container.exit"

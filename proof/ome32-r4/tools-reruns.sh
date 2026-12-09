#!/bin/bash
O=/srv/fleet/work/o32; TC=/srv/fleet/work/tc; R=$O/reruns; mkdir -p $R/tmp
RLIB=$TC/redis/usr/lib/x86_64-linux-gnu:$TC/sysroot/usr/lib/x86_64-linux-gnu
ENVV=(env -i PATH=$TC/bin:/usr/bin:/bin HOME=$HOME GOPATH=$TC/gopath GOCACHE=$TC/gocache CC=$TC/bin/gcc CGO_ENABLED=1 GOTOOLCHAIN=local GOPROXY=off GOFLAGS=-mod=readonly GOSUMDB=off TMPDIR=$R/tmp HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1)
LD_LIBRARY_PATH=$RLIB $TC/redis/usr/bin/redis-server --port 16800 --bind 127.0.0.1 --save '' --appendonly no --dir $R/tmp > $R/redis.log 2>&1 &
RP=$!; sleep 0.5
declare -A SEL=( [catalogrefresh]='^TestCatalogRefreshRateLimited$' [streamhold-msgpt]='^TestStreamHold_AnswerOverTheBoundIsRefused$/^messages,_pass-through$' [streamhold-parent]='^TestStreamHold_AnswerOverTheBoundIsRefused$' )
for id in catalogrefresh streamhold-msgpt streamhold-parent; do
 for i in 1 2 3 4 5; do
  for tree in base tip; do
   f=$R/$tree-$id-$i
   (cd $O/$tree/agentcc-gateway && "${ENVV[@]}" TEST_REDIS_ADDR=127.0.0.1:16800 TEST_REDIS_DB=0 go test -race -count=1 -timeout=30m -json -run "${SEL[$id]}" ./internal/server > $f.json 2> $f.stderr; echo $? > $f.exit)
   echo "go test -race -count=1 -timeout=30m -json -run '${SEL[$id]}' ./internal/server  # tree=$tree rev=$(git -C $O/$tree rev-parse HEAD)" > $f.cmd
  done
 done
done
kill $RP; date -u > $R/DONE

#!/bin/bash
# usage: runjob.sh <base|tip> <job> <redisport> <go test args...>
tree=$1; job=$2; port=$3; shift 3
T=/srv/fleet/work/tc
case $tree in base) WT=/srv/fleet/work/wt-base;; tip) WT=/srv/fleet/work/wt-tip;; *) exit 2;; esac
OUT=/srv/fleet/work/proof/$tree; [ -e $OUT/$job.args ] && { echo "skip $tree $job (already started)"; exit 0; }; mkdir -p $OUT/redis-$job
LD_LIBRARY_PATH=$T/redis/usr/lib/x86_64-linux-gnu $T/redis/usr/bin/redis-server --port $port --bind 127.0.0.1 --save '' --appendonly no --dir $OUT/redis-$job --daemonize no >$OUT/redis-$job/log 2>&1 &
RP=$!
sleep 0.5
start=$(date -u +%FT%TZ)
printf '%s\n' "$@" > $OUT/$job.args
cd $WT/agentcc-gateway
env -i PATH=$T/gotc/golang.org/toolchain@v0.0.1-go1.26.10.linux-amd64/bin:$T/bin:/usr/bin:/bin HOME=$HOME \
  GOPATH=/srv/fleet/work/gopath GOCACHE=/srv/fleet/work/gocache CC=$T/bin/gcc CGO_ENABLED=1 \
  GOTOOLCHAIN=local GOPROXY=off GOFLAGS=-mod=readonly \
  HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1 \
  TEST_REDIS_ADDR=127.0.0.1:$port TEST_REDIS_DB=0 TEST_CACHE_REDIS_ADDR=127.0.0.1:$port TEST_CACHE_REDIS_DB=1 \
  go test "$@" > $OUT/$job.json 2> $OUT/$job.stderr
rc=$?
end=$(date -u +%FT%TZ)
kill $RP 2>/dev/null; wait $RP 2>/dev/null
printf '{"job":"%s","tree":"%s","rev":"%s","exit":%d,"start":"%s","end":"%s","host":"%s"}\n' "$job" "$tree" "$(git -C $WT rev-parse HEAD)" $rc "$start" "$end" "$(hostname)" > $OUT/$job.meta

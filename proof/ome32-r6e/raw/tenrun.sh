#!/bin/bash
# 10 sequential default-size runs of the work gate, then -race on models+privacy.
export PATH=/srv/fleet/work/tc/go/bin:$PATH CC=/srv/fleet/work/tc/bin/gcc
cd /srv/fleet/work/w1-proof/agentcc-gateway
O=/srv/fleet/work/proof-out
git rev-parse HEAD > $O/tenrun-head.txt
for i in $(seq 1 10); do
  s=$(date -u +%H:%M:%S)
  go test -count=1 -v -run WorkIsLinear ./internal/models/ > $O/tenrun-$i.log 2>&1
  echo "run $i exit $? $s-$(date -u +%H:%M:%S)" >> $O/tenrun-meta.txt
done
go test -race -count=1 -json ./internal/privacy/... ./internal/models/... > $O/race.json 2> $O/race.stderr
echo "race exit $?" >> $O/tenrun-meta.txt

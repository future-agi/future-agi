. /srv/fleet/work/tc/env.sh
cd /srv/fleet/work/w1/agentcc-gateway; O=/srv/fleet/work/proofraw
git rev-parse HEAD > $O/tenrun-head.txt
for r in 1 2 3 4 5 6 7 8 9 10; do
  s=$(date -u +%FT%TZ); go test -count=1 -json ./internal/models/... > $O/tenrun-$r.json 2>$O/tenrun-$r.err; e=$?
  echo "run $r start $s end $(date -u +%FT%TZ) exit $e" >> $O/tenrun-meta.txt
done

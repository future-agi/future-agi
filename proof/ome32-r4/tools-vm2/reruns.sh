#!/bin/bash
# reruns.sh <listfile: "pkg id" per line> ; 5 iterations, base then tip each, sequential
cd /srv/fleet/work/scripts
mkdir -p /srv/fleet/work/proof/reruns
port=${2:-16700}
while read pkg id; do
  [ -z "$id" ] && continue
  for i in 1 2 3 4 5; do
    for tree in base tip; do
      job="rerun-p2f_${id}-$i"
      echo "$(date -u +%FT%TZ) $tree $job load=$(cut -d' ' -f1-3 /proc/loadavg)" >> /srv/fleet/work/proof/reruns/load.log
      ./runjob.sh $tree $job $port -race -count=1 -json -timeout=30m -run "^${id}\$" $pkg
      port=$((port+1))
    done
  done
done < "$1"

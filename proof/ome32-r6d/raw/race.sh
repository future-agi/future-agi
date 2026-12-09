# usage: race.sh <tree> <tag>
. /srv/fleet/work/tc/env.sh
cd "$1/agentcc-gateway"; O=/srv/fleet/work/proofraw
go test -race -count=1 -json ./internal/models/... ./internal/privacy/... > $O/race-$2-models-privacy.json 2>$O/race-$2-models-privacy.err; echo "exit $?" > $O/race-$2-models-privacy.exit
go test -race -count=1 -json -run 'Redact|Privacy|Secret|Echo' ./internal/server/... > $O/race-$2-server.json 2>$O/race-$2-server.err; echo "exit $?" > $O/race-$2-server.exit

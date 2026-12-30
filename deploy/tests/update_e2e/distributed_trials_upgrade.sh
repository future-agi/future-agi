#!/usr/bin/env bash
# This is a separate installation, not evidence for the Standalone scheduler.
set -euo pipefail
stable=${1:?current stable release tag required}
head=${2:?immutable PR head SHA required}
[[ $stable =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ && $head =~ ^[0-9a-f]{40}$ ]]
[[ $(git rev-parse HEAD) == "$head" ]]
source_sha=$(git rev-parse --verify "refs/tags/$stable^{commit}")
# The services of one commit's Distributed stack that keep traces, scores and metrics.
stores() { git show "$1:docker-compose.distributed.yml" | sed -nE 's/^  (clickhouse|trajectdb):$/\1/p'; }
from=$(stores "$source_sha") to=$(stores "$head")
if [[ $from == *clickhouse* && $to == *trajectdb* ]]; then
    # trajectdb_crossing, as in deploy/update/crossing.py: no installer moves this data, so there is no
    # upgrade to try. Red by design, before anything is installed: a green job reads as an upgrade.
    printf '::warning title=Manual by design (expected while the source runs ClickHouse)::%s\n' \
        "$stable keeps its data in ClickHouse and $head reads TrajectDB only. Moving it is manual (docs/MIGRATION_TRAJECTDB.md); no trial ran."
    exit 1
fi
install_dir="$RUNNER_TEMP/distributed-trials-install"
git worktree add --detach "$install_dir" "$source_sha"
cd "$install_dir"

# The runner is disposable. Keep one project, .env and every data store across
# the upgrade; no down, volume reset, mock schema, or synthetic migrations.
export COMPOSE_PROJECT_NAME="trials-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
export FUTURE_AGI_TELEMETRY_DISABLED=true FUTURE_AGI_TELEMETRY_URL=http://127.0.0.1:9
# These auxiliary images aren't rebuilt by --from-source. Retain their
# release tags across the upgrade rather than silently pulling :latest.
# code-executor is rebuilt from checkout as :local during --from-source upgrade.
export SIMULATION_RUNNER_VERSION="$stable" SERVING_VERSION="$stable"
FUTURE_AGI_VERSION="$stable" FRONTEND_VERSION="$stable" AGENTCC_GATEWAY_VERSION="$stable" \
    FI_COLLECTOR_VERSION="$stable" CODE_EXECUTOR_VERSION="$stable" ./bin/install --distributed -y
backend=$(docker compose ps -q backend)
stable_image=$(docker image inspect --format '{{.Id}}' "futureagi/future-agi:$stable")
[[ $(docker inspect --format '{{.Image}}' "$backend") == "$stable_image" ]]

volume() {
    local id
    id=$(docker compose ps -q "$1") || return 1
    docker inspect "$id" | jq -er --arg target "$2" \
        '.[0].Mounts[] | select(.Type == "volume" and .Destination == $target) | .Name | select(length > 0)'
}
pg=$(volume postgres /var/lib/postgresql/data)
tdb=$(volume trajectdb /data)
mirror=$(volume trajectdb-pg-mirror /data)
printf 'Distributed upgrade: %s (%s) -> %s\n' "$stable" "$source_sha" "$head"
git checkout --detach "$head"
[[ $(git rev-parse HEAD) == "$head" ]]
# On failure, show the one-shot setup containers' state and recent logs
# (CI-generated test credentials are masked) before exiting.
dump_setup() {
    docker compose ps -a --format '{{.Service}} {{.State}} {{.ExitCode}}' || true
    docker compose logs --no-color --tail 200 trajectdb-bootstrap trajectdb-pg-mirror 2>&1 |
        sed -E 's/(password|PASSWORD|passwd|api[-_]key|API_KEY)([=:" ]+)[^ "&]+/\1\2***/g' || true
}
if ! ./bin/install --distributed --from-source -y; then
    printf 'Upgrade install to %s failed; setup diagnostics follow\n' "$head"
    dump_setup
    exit 1
fi
[[ $(volume postgres /var/lib/postgresql/data) == "$pg" ]]
[[ $(volume trajectdb /data) == "$tdb" ]]
# Without its checkpoint the mirror would stop, or skip what changed since another one.
[[ $(volume trajectdb-pg-mirror /data) == "$mirror" ]]

# A leftover successful stable bootstrap is not a successful upgrade.
bootstrap=$(docker compose ps -a -q trajectdb-bootstrap)
image=$(docker image inspect --format '{{.Id}}' futureagi/future-agi:local)
[[ $(docker inspect --format '{{.Image}} {{.State.Status}} {{.State.ExitCode}}' "$bootstrap") == "$image exited 0" ]]
assert_trials() {
    # Nothing the installer waits for depends on the mirror, so wait here.
    timeout 300 bash -c 'until docker compose exec -T trajectdb-pg-mirror trajectdb healthcheck \
        --url http://127.0.0.1:8082/readyz; do sleep 5; done' || return 1
    # The key stays in the container's environment, out of this log and of the host's process list.
    # shellcheck disable=SC2016
    bash scripts/assert-oss-trials.sh docker compose exec -T trajectdb-pg-mirror \
        sh -c 'exec trajectdb query --url "$TRAJECTDB_PG_TARGET_URL" --api-key "$TRAJECTDB_API_KEY" "$@"' trials
}
# Keep both observations if the first column check reveals a schema gap;
# a successful rerun must not erase the initial failure.
status=0
printf 'Checking trials after upgrade\n'
assert_trials || status=1
# Invoke the service's actual bootstrap_install command in a new one-shot
# container. Merely inspecting the first job twice, or
# `compose up` reusing a completed container, would not prove idempotency.
docker compose run --rm --no-deps -T trajectdb-bootstrap
printf 'Checking trials after the bootstrap ran again\n'
assert_trials || status=1
exit "$status"

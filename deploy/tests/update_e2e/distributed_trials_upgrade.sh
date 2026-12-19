#!/usr/bin/env bash
# This is a separate installation, not evidence for the Standalone scheduler.
set -euo pipefail
stable=${1:?current stable release tag required}
head=${2:?immutable PR head SHA required}
[[ $stable =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ && $head =~ ^[0-9a-f]{40}$ ]]
[[ $(git rev-parse HEAD) == "$head" ]]
source_sha=$(git rev-parse --verify "refs/tags/$stable^{commit}")
install_dir="$RUNNER_TEMP/distributed-trials-install"
git worktree add --detach "$install_dir" "$source_sha"
cd "$install_dir"

# The runner is disposable. Keep one project, .env and both data stores across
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
ch=$(volume clickhouse /var/lib/clickhouse)
printf 'Distributed upgrade: %s (%s) -> %s\n' "$stable" "$source_sha" "$head"
git checkout --detach "$head"
[[ $(git rev-parse HEAD) == "$head" ]]
# On failure, show the one-shot setup containers' state and recent logs
# (CI-generated test credentials are masked) before exiting.
dump_setup() {
    docker compose ps -a --format '{{.Service}} {{.State}} {{.ExitCode}}' || true
    docker compose logs --no-color --tail 200 clickhouse-native-bootstrap peerdb-init clickhouse-cdc-bootstrap 2>&1 |
        sed -E 's/(password|PASSWORD|passwd)([=:" ]+)[^ "&]+/\1\2***/g' || true
}
if ! ./bin/install --distributed --from-source -y; then
    printf 'Upgrade install to %s failed; setup diagnostics follow\n' "$head"
    dump_setup
    exit 1
fi
[[ $(volume postgres /var/lib/postgresql/data) == "$pg" ]]
[[ $(volume clickhouse /var/lib/clickhouse) == "$ch" ]]

# A leftover successful stable bootstrap is not a successful upgrade.
bootstrap=$(docker compose ps -a -q clickhouse-cdc-bootstrap)
image=$(docker image inspect --format '{{.Id}}' futureagi/future-agi:local)
[[ $(docker inspect --format '{{.Image}} {{.State.Status}} {{.State.ExitCode}}' "$bootstrap") == "$image exited 0" ]]
assert_trials() {
    local db password
    db=$(docker compose exec -T clickhouse printenv CLICKHOUSE_DB) || return 1
    password=$(docker compose exec -T clickhouse printenv CLICKHOUSE_PASSWORD) || return 1
    bash scripts/assert-oss-trials.sh "$db" docker compose exec -T clickhouse clickhouse-client --password "$password"
}
# Keep both observations if the first column check reveals a schema gap;
# a successful rerun must not erase the initial failure.
status=0
printf 'Checking trials after upgrade\n'
assert_trials || status=1
# Invoke the service's actual --phase cdc --apply --wait-for-mirrors command
# in a new one-shot container. Merely inspecting the first job twice, or
# `compose up` reusing a completed container, would not prove idempotency.
docker compose run --rm --no-deps -T clickhouse-cdc-bootstrap
printf 'Checking trials after CDC reapply\n'
assert_trials || status=1
exit "$status"

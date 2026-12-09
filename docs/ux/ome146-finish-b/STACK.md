# OME-146 finish B: managed-stack commands

The build source is the worktree containing the invoked `bin/e2e`, not the shell's working directory. Its `build_target frontend` uses `$ROOT/frontend`, then builds the managed frontend wrapper from `$ROOT`. Both frontend builds tag the same local image (`futureagi/frontend:e2e-local`), so build and run base before replacing that tag with tip. Keep the Compose root on the base worktree for both arms; only the image changes on tip.

## Base build and client dependencies

```sh
BASE=/srv/fleet/work/w1-base
TIP=/srv/fleet/work/w1
SCRATCH=/srv/fleet/work/e2e-scratch/ome146-logs
mkdir -p "$SCRATCH" /srv/fleet/work/e2e-scratch/ome146-buildx-download "$HOME/.docker/cli-plugins"
git -C "$BASE" rev-parse HEAD # 18ee4db1414c903c1b55c3728169969c5067a077
curl -fLsS --retry 2 --max-time 120 \
  https://github.com/docker/buildx/releases/download/v0.29.1/buildx-v0.29.1.linux-amd64 \
  -o /srv/fleet/work/e2e-scratch/ome146-buildx-download/docker-buildx
install -m 755 /srv/fleet/work/e2e-scratch/ome146-buildx-download/docker-buildx "$HOME/.docker/cli-plugins/docker-buildx"
docker buildx version
"$BASE/bin/e2e" build frontend > "$SCRATCH/base-frontend.log" 2>&1
"$BASE/bin/e2e" build backend > "$SCRATCH/base-backend.log" 2>&1
(cd "$TIP/e2e" && npx --yes yarn@1.22.22 install --frozen-lockfile --ignore-engines && npx playwright install chromium)
```

Base frontend image: `sha256:0210c35b0b5195fdc1d38c893868ceec70ddda303ca9338b40675da31247077f`. Local backend image: `sha256:c82ca178e1f5de55523d1f50e20d05ce9e662cb48f42986028f7de4405c06178`.

## Base stack boot

The normal graph start was attempted without the still-building frontend (same graph as `bin/e2e up` otherwise). It hit two port collisions: `otlp-sink` / `link-canary` on 28084 and `siem-sink` / `link-worker-canary` on 28085. Stop only the conflicting OTLP sink, leave the SIEM sink unstarted, and start the already-created services with `--no-deps`. The browser flow does not use either mock sink. No Compose file or host security setting was changed. Verify container launch options before starting the graph.

```sh
export FUTURE_AGI_VERSION=e2e-local FRONTEND_VERSION=e2e-local
CLI=/srv/fleet/work/w1-base/bin/e2e

# Prepull service images and build the two unpublished local sinks required to create the normal graph.
"$CLI" compose pull postgres clickhouse redis minio temporal agentcc-gateway \
  fi-collector fi-property-catalog-consumer mock-llm mock-slack webhook-sink smtp-sink \
  storage-sink peerdb-server peerdb-flow-worker peerdb-flow-snapshot-worker peerdb-minio \
  peerdb-catalog peerdb-flow-api peerdb-temporal property-catalog-kafka \
  property-catalog-topic-init property-catalog-runtime-volume-init link-canary link-worker-canary code-executor
"$CLI" compose build otlp-sink siem-sink
"$CLI" compose create --no-build --no-deps postgres clickhouse redis minio temporal
verify_containers() {
  for id in $(docker ps -aq --filter label=com.docker.compose.project=futureagi-e2e); do
    docker inspect --format '{{json .HostConfig}}' "$id" | jq -e \
      '(.Privileged|not) and (.NetworkMode != "host") and (.PidMode != "host") and ([.CapAdd[]? | sub("^CAP_"; "")] | index("SYS_ADMIN") | not)' \
      >/dev/null || return 1
  done
}
verify_containers && "$CLI" compose up -d --no-deps postgres clickhouse redis minio temporal
SERVICES=(backend worker worker-exact-aggregation worker-sql-workbench code-executor link-canary link-worker-canary \
  postgres clickhouse redis minio temporal agentcc-gateway fi-collector fi-property-catalog-consumer mock-llm mock-slack \
  webhook-sink smtp-sink storage-sink peerdb-server peerdb-flow-worker peerdb-flow-snapshot-worker peerdb-minio)
"$CLI" compose create --no-build "${SERVICES[@]}"
verify_containers || exit 1
# This starts the dependency containers before the port collision. Stop the waiting CLI after confirming the conflict.
"$CLI" compose up -d --no-build --wait --wait-timeout 1200 "${SERVICES[@]}"

"$CLI" compose stop otlp-sink
"$CLI" compose create --no-build --no-deps frontend
verify_containers || exit 1
"$CLI" compose up -d --no-build --no-deps property-catalog-topic-init peerdb-temporal-init peerdb-flow-api \
  peerdb-flow-worker peerdb-flow-snapshot-worker mock-llm link-canary link-worker-canary frontend clickhouse-native-bootstrap
"$CLI" compose up -d --no-build --no-deps fi-collector fi-property-catalog-consumer
"$CLI" compose up -d --no-build --no-deps backend worker worker-exact-aggregation worker-sql-workbench
```

A 200 from `/health/` alone is not sufficient: the first provisioning attempt raced the Postgres schema job and sign-up returned 500. Wait for the existing `postgres-schema-bootstrap` job to finish before running the flow:

```sh
test "$(docker wait futureagi-e2e-postgres-schema-bootstrap-1)" = 0
curl -fsS -o /dev/null http://localhost:8100/health/
curl -fsS -o /dev/null http://localhost:3100/
(cd /srv/fleet/work/w1/e2e && E2E_ARM=base npx playwright test \
  --project=experiments-serial --workers=1 --reporter=list \
  --output=/srv/fleet/work/e2e-scratch/ome146-logs/base-pw-results-final \
  flows/experiments/ome146-finish-b-managed.spec.ts)
```

## Tip replay, on the same live stack

Use the final shared working tree after the product lanes finish. Do not rebuild the backend or tear down the stack.

```sh
/srv/fleet/work/w1/bin/e2e build frontend > /srv/fleet/work/e2e-scratch/ome146-logs/tip-frontend.log 2>&1
FUTURE_AGI_VERSION=e2e-local FRONTEND_VERSION=e2e-local \
  /srv/fleet/work/w1-base/bin/e2e compose up -d --no-build --no-deps --force-recreate frontend
curl -fsS -o /dev/null http://localhost:8100/health/
until curl -fsS -o /dev/null http://localhost:3100/; do sleep 2; done
(cd /srv/fleet/work/w1/e2e && E2E_ARM=tip npx playwright test \
  --project=experiments-serial --workers=1 --reporter=list \
  --output=/srv/fleet/work/e2e-scratch/ome146-logs/tip-pw-results \
  flows/experiments/ome146-finish-b-managed.spec.ts)
```

The flow reseeds under a fresh actor and writes to `managed-base/` or `managed-tip/`. `OME146_FINISH_B_ONLY` takes comma-separated case names and `OME146_FINISH_B_WIDTHS` takes comma-separated widths. Pair either with `OME146_FINISH_B_DIAGNOSTIC=<lowercase-slug>` to write to `/srv/fleet/work/e2e-scratch/ome146-logs/managed-<arm>-<lowercase-slug>/` and leave the published arm untouched.

The seeded SDK results and Call recordings do not depend on collector acceptance. In this stack, `/v1/traces` returned 401 even with scoped credentials and documented Basic authentication; the flow records an explicit SDK recorded-steps limitation and still walks the comparison, Call and Alerts screens. The Alerts preview uses a real monitor and project; an empty preview is not evidence about populated desktop x-axis labels.

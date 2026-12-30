# Deterministic issue escalation (TH-8613)

Issues start For review. Automatic escalation compares findings in a settled
one-hour window with the preceding 24 hours' hourly average. Defaults require
at least 20 findings, three times the baseline, and 10 additional findings,
confirmed across 15 minutes. Recovery requires the count to stay below the
configured recovery limit for 10 minutes. The incident baseline stays frozen
until recovery. Checks run every five minutes with a ten-minute processing
allowance; a quiet issue therefore recovers without another finding arriving.

Workspace administrators can edit eight thresholds from Error Feed's settings
button. Selecting any issue status manually protects that choice from automatic
updates, including selecting its current status. Workspace policy revisions,
issue status revisions and membership revisions fence concurrent updates.

## Schema and rollout

Migration 0117 adds one workspace policy table, issue ownership/evidence fields,
and finding occurrence timestamps. Migration 0118 provisions workspace policies
and recovers finding times in bounded batches; it changes no issue status.
No AuditLog or source-configuration/task schema changes are included.

Existing issues keep their status. Rows written before 0117, or by old pods during
the rollout, carry `legacy_unknown` ownership. Open ones (For review, Escalating)
join automation, because the old schema cannot tell a creation default from a
user's choice; Acknowledged and Resolved stay out of it. In `enabled` mode the
first check makes the issue system-owned. A legacy Escalating issue then freezes
the current baseline and recovers once it stays quiet; it is not escalated again
without fresh confirmation. In `shadow` mode nothing visible changes, so issues that
were Escalating stay Escalating until a workspace is enabled. A missing source timestamp blocks automatic
transitions only when its finding was recorded inside the evaluation range (the
current and baseline windows plus the processing allowance, about 25 hours): a
finding is recorded after it occurs, so older rows can never change a count.
Runtime retries recover those recent times with one batched TrajectDB read per
issue per check. Unavailable timestamps are never replaced with migration time.
Omega completion times available in PostgreSQL are recovered during migration.
While a check keeps failing, the Feed APIs return `escalation_error`
(`evidence_unavailable` or `calculation_failed`) next to the last successful
`escalation` reason. For proactive preparation of full history, run
`python manage.py prepare_feed_escalation_evidence --help` for selected workspaces.
The preparation writes, so it needs the operator settings `SERVICE_TYPE=bootstrap`,
`STARTUP_DB_MUTATION_MODE=operator` and `NO_STARTUP_DB_MUTATIONS=false`.

Automation defaults to `ERROR_FEED_ESCALATION_MODE=shadow` and scanner sources.
After checking shadow results, select workspace UUIDs in
`ERROR_FEED_ESCALATION_WORKSPACE_IDS`, qualified sources in
`ERROR_FEED_ESCALATION_SOURCES`, and set the mode to `enabled`. `disabled` stops
checks. These deployment controls do not replace the workspace's UI thresholds.

## Reproduce the focused checks

From `futureagi/`, use `bin/test` with the repository's isolated test services:

```sh
bin/test tracer/tests/test_feed_escalation_*.py \
  tracer/tests/test_cluster_severity_status.py \
  tracer/tests/test_feed_f6_memberships.py tracer/tests/test_feed_alerts.py
```

From `frontend/`, run the escalation-settings API test and the three Error Feed
component tests with Vitest, then `yarn lint` and `yarn contracts:check`.
From `e2e/`, run `yarn typecheck`, `yarn catalog:check`, and
`yarn test harness/error-feed-profile.spec.ts`.

## Managed E2E profile

The nine `ESC-E2E-*` flows need the dedicated entitled local profile; they reject
shared development/remote backends. Generate a short-lived development license
outside the checkout (the script refuses official bundled licensing roots):

```sh
license_dir=$(mktemp -d /tmp/error-feed.XXXXXXXX)
export TH8613_LICENSE_ENV="$license_dir/license.env"
python e2e/scripts/create-error-feed-license.py --output "$TH8613_LICENSE_ENV"
export E2E_STACK=error-feed
```

Use a fresh isolated runner and a clean **integration checkout**, not either PR
by itself. Supply `DIALOG_PR_HEAD` and `PROFILE_PR_HEAD` from the review record
as full commit SHAs. The standard backend includes `ee/usage`, not `ee/cloud/`.
Keep its entrypoint and command; do not use a slim or modified container. Install
the [E2E prerequisites](../../e2e/README.md) and `jq` first, and run the following
blocks from the repo root in the same Bash shell.

```bash
set -eu
umask 077
test -z "$(git status --porcelain)"
proof=$(mktemp -d)
printf 'Proof directory: %s\n' "$proof"
revision=$(git rev-parse HEAD)
for pin in "${DIALOG_PR_HEAD:?set the reviewed dialog SHA}" "${PROFILE_PR_HEAD:?set the reviewed profile SHA}"; do
  test "$(git rev-parse --verify "${pin}^{commit}")" = "$pin"
  git merge-base --is-ancestor "$pin" "$revision"
done
# Keep the reviewed close-button step; exercise the merged profile and source harness below.
git diff --exit-code --quiet "$DIALOG_PR_HEAD" HEAD -- e2e/flows/error-feed/escalation-settings.spec.ts \
  frontend/src/pages/dashboard/error-feed/components/EscalationSettingsDialog.jsx
# Use this checkout for the Compose fixture mounts as well as the image contexts.
# The driver's default path verifies the local checkout directly (no staged bind root).
unset TH8613_BIND_ROOT
printf 'dialog=%s\nprofile=%s\nintegration=%s\ntree=%s\n' \
  "$DIALOG_PR_HEAD" "$PROFILE_PR_HEAD" "$revision" "$(git rev-parse 'HEAD^{tree}')" > "$proof/source.txt"
export DOCKER_DEFAULT_PLATFORM=linux/amd64
tag=th8613-local
export FUTURE_AGI_VERSION=$tag FRONTEND_VERSION=$tag E2E_GOOGLE_IMAGE_TAG=$tag
export AGENTCC_GATEWAY_VERSION=$tag CODE_EXECUTOR_VERSION=$tag
export FI_COLLECTOR_VERSION=$tag E2E_FI_COLLECTOR_VERSION=$tag
docker buildx build --load --provenance=false --metadata-file "$proof/backend.json" \
  --build-arg IMAGE_VARIANT=standard --build-arg REVISION="$revision" \
  -f futureagi/Dockerfile.oss -t "futureagi/future-agi:$tag" futureagi
docker buildx build --load --provenance=false --metadata-file "$proof/frontend.json" \
  --build-arg VITE_HOST_API=http://localhost:28113 --build-arg REVISION="$revision" \
  -f frontend/Dockerfile -t "futureagi/frontend:$tag" frontend
docker build -t "futureagi/fi-collector:$tag" fi-collector
docker build -t "futureagi/agentcc-gateway:$tag" agentcc-gateway
docker build -t "futureagi/code-executor:$tag" futureagi/code-executor
bin/e2e image-plan "$tag" > "$proof/images.txt"
docker image inspect --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}}' "futureagi/future-agi:$tag" > "$proof/startup.txt"
```

Run the stack lifecycle below as **one subshell** on the fresh runner. The exit
trap captures service status before teardown, including on a failed `up` or
browser run. It leaves the logs in the proof directory and preserves the first
failure's exit status. Never save `docker inspect` environment dumps.

```bash
(
  set -euo pipefail
  cleanup() {
    rc=$?
    trap - EXIT HUP INT TERM
    set +e
    bin/e2e compose ps --all --format '{{.Service}} {{.State}} {{.Health}} {{.ExitCode}}' > "$proof/status.txt"
    bin/e2e down > "$proof/down.log" 2>&1
    down_rc=$?
    rm -rf -- "$license_dir"
    rm -f -- "$raw_report"
    printf 'proof=%s\nteardown=%s\n' "$rc" "$down_rc" > "$proof/exit.txt"
    if [ "$rc" -ne 0 ]; then exit "$rc"; fi
    exit "$down_rc"
  }
  raw_report=$(mktemp)
  trap cleanup EXIT
  trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
  bin/e2e up > "$proof/up.log" 2>&1
  bin/e2e verify-images "$proof/images.txt" "$tag" > "$proof/running-images.txt"
  for job in postgres-schema-bootstrap trajectdb-bootstrap metrics-schema-bootstrap error-feed-feature-bootstrap; do
    id=$(bin/e2e compose ps --all --quiet "$job")
    test "$(docker inspect --format '{{.State.Status}} {{.State.ExitCode}}' "$id")" = 'exited 0'
  done
  mirror=$(bin/e2e compose ps --status running --quiet trajectdb-pg-mirror)
  test "$(docker inspect --format '{{.State.Health.Status}}' "$mirror")" = healthy
  backend=$(bin/e2e compose ps --status running --quiet backend)
  test "$(docker inspect --format '{{.State.Health.Status}}' "$backend")" = healthy
  bin/e2e compose logs --no-color --no-log-prefix postgres-schema-bootstrap |
    grep -Fx 'Migrations completed successfully' > "$proof/postgres-migrate.txt"
  bin/e2e compose exec -T backend python -c 'import sqlglot; print(sqlglot.__version__)'

  run_one() {
    name=$1; required_step=$2; shift 2
    : > "$raw_report"
    PLAYWRIGHT_JSON_OUTPUT_FILE="$raw_report" PLAYWRIGHT_LIST_PRINT_STEPS=1 \
      bin/e2e test "$@" --workers=1 --retries=0 --reporter=list,json > "$proof/$name.log" 2>&1
    # Keep only the selected result and the required step, not fixture attachments.
    jq -e --arg step "$required_step" '
      [.suites[] | recurse(.suites[]?) | .specs[]?.tests[]?.results[]?] as $r |
      select(($r | length) == 1 and $r[0].status == "passed") | $r[0] |
      [.steps[]? | select(.title == $step and .error == null) | {title,duration}] as $found |
      select($step == "" or ($found | length) == 1) | {status,duration,steps:$found}' \
      "$raw_report" > "$proof/$name.json"
  }
  for case_id in SOURCE-PREFLIGHT SOURCE-PUBLICATION SOURCE-SESSION; do
    run_one "$case_id" '' harness/error-feed-source.spec.ts --grep "$case_id:"
  done
  for attempt in 1 2; do
    run_one "esc-004-$attempt" 'UI/API: the close button closes a clean dialog without a prompt' \
      flows/error-feed/escalation-settings.spec.ts --grep ESC-E2E-004
  done
)
```

The database must have `usage_apicalllog` with its primary key. The fixture
owner's authenticated settings request must return 200 for the expected
workspace; the mere presence of a license variable is not proof.

The profile uses backend port 28113 and collector HTTP port 34320 to avoid the
manual demo stack. Default bind mounts point directly at this checkout. On a VM
that shares only a temporary staging directory, set `TH8613_BIND_ROOT` and provide
`th8613-worktree.json` there with `profile: "th8613"` and the absolute
`source_root`; the driver verifies the checkout marker and production module
digests before publishing fixtures. Do not point this profile at a shared DB.

## Validation evidence

Require two passing step reports including the clean close-button step; a skipped
or fixture-only run does not count. Record PR heads, integration commit/tree,
architecture, backend/frontend manifest and config digests, and the running-image
check. Exclude licenses, tokens and environment dumps. This is not hosted release
qualification: that requires its own paired CE/EE source pins and image digests.

On affected pull requests and merge groups, and on pushes to dev/main, nightly
runs and manual dispatches, CI runs the nine flows plus three source-harness
cases with one worker and no retries. The harness checks effective entitlement,
collector publication, Temporal evaluation and session trace breadth. The gate
checks the entitled specs on disk against `e2e/error-feed-cases.json` and requires
one observed pass per pinned case. Ordinary shards exclude these specs. On failure,
only the case receipt is uploaded; raw reporter output is deleted with the stack.

The profile uses production Django settings. Account setup has a separate
six-minute fixture budget because it runs before a flow can extend its own
timeout; each account-creation command remains bounded to two minutes.

# Production deployment

This directory holds the production overlay for self-hosted Future AGI on Docker Compose. It layers on the **Distributed** setup in `docker-compose.distributed.yml` at the repo root, which is geared for local evaluation with safe defaults; this overlay re-binds required secrets with `${VAR:?error}` guards so compose refuses to boot on dev fallbacks. The **Standalone** setup (`docker-compose.yml`) has no production overlay, and Kubernetes has its own path, the [Helm chart](helm/futureagi/README.md). See [Deployment modes](../INSTALLATION.md#deployment-modes).

Before you start:

- Every setting, its default and what breaks when it is wrong: [Configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference). Work through the [production checklist](https://docs.futureagi.com/docs/self-hosting/production/checklist).
- What an install sends to Future AGI, and how to turn it off (`FUTURE_AGI_TELEMETRY_DISABLED=true` in `deploy/.env.production`): [Telemetry and outbound connections](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry).
- The images, their tags and how to verify one: [Container images](https://docs.futureagi.com/docs/self-hosting/images).

## Quickstart

First prepare configuration without starting services. The script preserves an
existing environment file byte-for-byte; it never regenerates its credentials.
For a new file it preserves explicitly supplied application secrets, generating
only missing ones, and makes TrajectDB's certificate. All seven reviewed
application/collector/runner image versions must be supplied explicitly.
For retained data with a missing environment file, restore the original configuration
instead of generating new application credentials.
An existing file without the three TrajectDB settings (`TRAJECTDB_API_KEY`,
`TRAJECTDB_OIDC_HS256_SECRET`, `TRAJECTDB_TLS_DIR`) gets them added.

```bash
./deploy/setup.sh --skip-up
```

After the initialization prerequisite below has been independently satisfied:

```bash
./deploy/setup.sh --confirm-initialized
```

`--confirm-initialized` is an operator acknowledgement, not proof of initialization.
The existing check-only startup jobs still validate the actual schema.
`--non-interactive` preserves an existing file; for a new one it requires explicit
`BASE_URL`, `FRONTEND_URL`, `VITE_HOST_API` and all image versions listed below.
Missing required input or closed stdin fails instead of looping. Optional
provider-key prompts disable terminal echo; supplied provider keys are preserved. Supply
secrets through a protected environment/file, not command-line arguments or logs.
New prompted values are single-line; existing operator-managed dotenv files are
validated by Compose without being shell-sourced or rewritten.
Setup clears ambient application/TrajectDB/provider secret and credential-path
overrides before Compose reads the file, so an export cannot silently replace an
installed credential. New supplied values are saved with Compose-safe quoting
(including dollar signs, quotes and trailing backslashes). Update
missing entries explicitly with the existing values; do not regenerate the file.

Run the production Compose commands below from the checkout with Python 3.
The helper reads `--env-file` and gives the backend and gateway only its admin
token entries through private, per-command env files. Use literal token values,
not references to other variables; single quotes protect literal dollar signs.
Fresh setup does not import the optional `AGENTCC_ADMIN_TOKEN_PREVIOUS`.
To end an overlap, remove or empty that entry in the file and rerun the
production `up` command for both services.
If an overlap is in progress with `AGENTCC_ADMIN_TOKEN_PREVIOUS` in the
repository-root `.env`, move it into `deploy/.env.production` before you
upgrade: the helper's backend env file overrides the root `.env` and sets the
previous token empty. Then delete the `AGENTCC_ADMIN_TOKEN_PREVIOUS` line from
the root `.env`, also when its overlap has already ended: a production install
takes the previous token only from `deploy/.env.production`.
The helper requires a non-empty `AGENTCC_ADMIN_TOKEN` and an env file that
only its owner can open (mode `600`, as setup writes it). It names the setting
or the file and stops before Compose runs; the production overlay also stops
`backend` and `agentcc-gateway` without the token. For a file other users can
open, run `chmod 600 deploy/.env.production` as its owner.

Manual flow (only after the same prerequisite; do not copy over an existing file):

```bash
install -m 600 deploy/.env.production.example deploy/.env.production
# fill in REQUIRED values; use the installed credentials for retained data
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml config --quiet
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml pull
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml up -d --no-build --wait --wait-timeout 1200
```

Set `BASE_URL` to the API's public HTTPS address, for example `BASE_URL=https://api.example.com`. The backend uses it to build sign-in callbacks. An HTTP callback points the browser away from the HTTPS API, and the browser won't send Secure cookies over HTTP. On an existing installation, add `BASE_URL` to `deploy/.env.production` before upgrading; keep the rest of the file. If a required value is unset or empty, the `config --quiet` command above names it and exits before any service starts.

### Optional TrajectDB cold storage

For durable GCS, S3 or file-backed object storage, layer the cold-storage
overlay after Distributed and the production overlay. It adds the explicit
`--object-store-primary` writer mode, publish interval and local block caches
without changing the zero-configuration default stack.

```bash
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml \
  -f deploy/docker-compose.production.yml \
  -f deploy/docker-compose.cold-storage.yml up -d --wait
```

Set `TRAJECTDB_OBJECT_STORE_URI` and the optional cache, HMAC/S3 credential and
tiering variables described in [`docs/COLD_STORAGE_TRAJECTDB.md`](../docs/COLD_STORAGE_TRAJECTDB.md).
Apply or preview the Hot to Warm to Cold to Tape to Expire policy with
`python manage.py apply_trajectdb_retention_policy --dry-run` before a live
administrator call.

## Prerequisites

- Docker Engine 24.0+ and Docker Compose v2.24+, except v2.24.1 (it rejects the
  production overlay) and, for `bin/update`, v2.25.0
- A reverse proxy that terminates TLS in front of the frontend (Caddy / nginx / Traefik / ALB)
- (Optional) Managed Postgres and S3-compatible object store if you don't want the bundled `postgres` / `minio` containers. A managed Postgres needs `wal_level=logical` and a user that may create replication slots and publications: `trajectdb-pg-mirror` reads its changes
- 4+ vCPU and enough RAM for the store: 2–4 GiB is for a small single-user or
  development store. A multi-reader store with 500k–2M+ spans needs 16–32 GiB
  of RAM headroom on TrajectDB v1.14.2. `--max-query-memory-mb 512` is a
  per-query cap, not a global server limit. TrajectDB v1.14.16 is expected to
  add `--max-total-query-memory-mb` for a total cap.

### Required initialization boundary

Production is **check-only**, not a fresh-database installer. Before boot, a
separately approved initialization/upgrade must have established current PostgreSQL
migrations and the current TrajectDB schema.

The overlay runs `migrate --check --noinput`, and its `trajectdb-bootstrap` job
compares TrajectDB's record of applied schema files with this release's. Missing or
incompatible state must block boot. Neither setup nor
this guide runs initialization, rewrites sources, or grants
migration authority. Do not remove these guards or run the mutating root-only
Compose stack as a production workaround. Retain partial state after a failed check
and review the exact failed job before explicitly resuming.

### Performing that initialization (first install)

The prohibition above is on using the mutating root stack as a _workaround_ — on
letting `up` apply schema implicitly. It is not a prohibition on initializing at
all. A first install has to run these jobs once, deliberately, one at a time,
reviewing each before the next.

Run them against the production env file, overriding only the command so each job
applies instead of checking. `run --rm` starts that one job (and any datastore it
depends on that is not running yet); it never brings up the application.

```bash
cd <repo root>
COMPOSE="python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml"

# 1. PostgreSQL schema, system evals and personas, and Temporal schedules.
#    Run the image's own entrypoint with SERVICE_TYPE=bootstrap rather than a
#    hand-written `manage.py migrate`: the bootstrap path is what also seeds
#    system evals and built-in personas and registers Temporal schedules, and
#    ordinary startup now deliberately does none of these. All three overrides
#    are required; together they are the explicit operator authorization -- the
#    overlay pins this job to `migrate --check` with NO_STARTUP_DB_MUTATIONS=true,
#    and both the
#    entrypoint and Django's own startup guard refuse a bare `migrate` without
#    them.
#    If PostgreSQL sits behind a transaction-mode PgBouncer pooler, also pass
#    `-e PG_DIRECT_HOST=<direct-postgres-host> -e PG_DIRECT_PORT=5432` (and
#    optional `-e PG_MIGRATION_LOCK_TIMEOUT_MS=20000`) so migrations connect
#    directly via `default_direct` with a connection-level `lock_timeout`
#    instead of running through PgBouncer.
$COMPOSE run --rm \
  -e SERVICE_TYPE=bootstrap \
  -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false \
  --entrypoint bash postgres-schema-bootstrap ./entrypoint.sh

# 2. The TrajectDB schema: spans, scores, the observed-attribute indexes, and the
#    tables the Postgres mirror fills. It repeats step 1's work, which changes
#    nothing by then, and checks that Postgres can feed the mirror
#    (wal_level=logical, a primary key on every mirrored table).
#    The overlay's own command for this job only compares; the second line runs it.
$COMPOSE run --rm \
  -e SERVICE_TYPE=bootstrap \
  -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false \
  --entrypoint python trajectdb-bootstrap manage.py bootstrap_install
$COMPOSE run --rm trajectdb-bootstrap   # expect "TrajectDB schema is at this release"

# 3. The extra columns Metrics needs.
#    Only while METRICS_ENABLED=1; with it off this exits without a change.
#    Run it again whenever you turn Metrics on. The overlay's advisory --check
#    only logs a missing schema: the product starts, and Metrics answers
#    metric_schema_not_installed until this ran. A rerun applies only what is
#    missing.
$COMPOSE run --rm metrics-schema-bootstrap --apply
```

Order matters: PostgreSQL migrations, then the TrajectDB schema, then Metrics.
Step 2 logs the mirror as `pending`: `trajectdb-pg-mirror` starts with the stack,
makes its own replication slot and publication, and copies the tables.

Step 1 prints the commands it runs. It must reach `migrate`, `seed_system_evals`,
`seed_system_personas` and `register_temporal_schedules` and exit 0 with "One-shot
database bootstrap completed successfully"; an install whose step 1 stopped at
`migrate` has no system evals, no built-in personas and no registered schedules.
`seed_system_personas` only adds the missing built-in personas: it never deletes
or overwrites a row, and only reports a built-in persona that differs from its
template, is not in the template, or is duplicated. A built-in persona that was
soft-deleted is added again, and the output names the deleted row. It fails the
step if any of the 18 could not be added or is still missing afterwards. In
between, `seed_ready_environments --lock` downloads the ready environments from GitHub,
registers them, and publishes verified locks using their sealed Train/Test assignments.
Legacy packages are backfilled deterministically; publication failures remain unlocked
and are reported. Without egress to github.com it logs "seed_ready_environments failed (continuing)" and the
install starts without them.

Then boot normally. From that point the overlay is check-only for the lifetime of
the install, and `--confirm-initialized` is your acknowledgement that the steps
above were completed and reviewed:

```bash
./deploy/setup.sh --confirm-initialized
```

Upgrades re-run the same jobs with the same commands. They are idempotent — every
one is a no-op against current state — so a stalled upgrade can be resumed from the
job that failed rather than restarted from step 1.

### Upgrading an existing install: moving to TrajectDB

From this release TrajectDB is the only store of traces, spans, scores and
metrics. The ClickHouse and PeerDB containers of earlier releases are gone, and
nothing reads their volumes: **an upgraded install shows no traces from before
the upgrade until you migrate them.** Relational data stays in Postgres and is
copied by the mirror.

1. Keep the old ClickHouse volume and the old stack's backups until the migration
   is done and checked. `up` neither removes nor changes them.
2. Run `./deploy/setup.sh --skip-up` on the existing env file. It adds the three
   missing TrajectDB settings and makes the certificate.
3. Move the old traces with [the migration guide](../docs/MIGRATION_TRAJECTDB.md),
   **before the new release starts**: transfer while the old release runs, verify
   with the writers stopped, then stop ClickHouse. No release writes to both
   stores. A new release that starts first writes beside the missing old data, and
   the two stores can no longer be proven equal.
4. Run the first-install steps above on the new images.
5. Once PeerDB is stopped for good, drop the replication slots it left in
   Postgres. A slot nobody reads keeps WAL on disk without limit:

   ```sql
   SELECT slot_name, active, pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn))
   FROM pg_replication_slots WHERE slot_name LIKE 'peerflow%';
   -- for each one that is not active:
   SELECT pg_drop_replication_slot('<slot_name>');
   ```

### Upgrading an existing install: backfill before you cut over

**This release changes where custom-attribute suggestions come from, and the change
is not self-healing.**

Previously `dashboard/metrics` and `dashboard/filter_values` served custom-attribute
keys and values by scanning spans, because the catalog read path was gated off by
default (`PROPERTY_CATALOG_READ_MODE=off`). That gate is gone: both endpoints now
read the observed indexes exclusively, and those indexes contain only what has been
ingested since they were created.

An existing installation with empty observed indexes initially has no historical
custom-attribute suggestions. Live ingestion fills them from the moment the new
collector runs; earlier observations require a backfill or validated legacy
import. Suggestions stay usable as they arrive, with no user-facing coverage
notice. This does not disable actual filtering over the source records.

`query_complete: true` means the requested index page was read successfully, not
that all retained history has been indexed. The API keeps `query_exact: false`;
an empty page or exhausted cursor is not backfill-completion evidence. Pickers
read source spans only to decide whether an indexed value may be shown, so a value
held by deleted spans alone is left out for text, numbers and models. They do not
search spans for values, infer coverage from the oldest observation, or require
an arrival-time index. Actual catalog read failures still return errors.

Deleting a trace or span does not remove its values from the indexes, so they can
still be suggested. A value that holds a URL is checked against the stored spans
each time it is read, and is left out once the spans that hold it are deleted.

Run the span backfill for each project over your retention window before you rely
on the new pickers.

The backfill binary reads spans with the collector's own TrajectDB settings. It
verifies project ownership through `FI_PG_DSN`, and refuses to start without it.
It also writes its resume checkpoint to a path you supply, and the
collector image runs with a read-only root filesystem, so that path must be a
writable mount that survives `--rm`.

```bash
# Durable, survives --rm, and owned by the image's runtime user (nonroot, uid
# 65532): a root-owned directory is not writable from inside the container.
sudo install -d -o 65532 -g 65532 -m 0750 /var/lib/futureagi/backfill

python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  run --rm \
  -v /var/lib/futureagi/backfill:/backfill \
  -e FI_PG_DSN="postgres://<pg user>:<pg password>@postgres:5432/<pg db>?sslmode=disable" \
  --entrypoint /usr/local/bin/fi-observed-catalog-backfill fi-collector \
  --project <project uuid> \
  --since  <RFC3339, e.g. the oldest span you intend to keep filterable> \
  --until  <RFC3339, now> \
  --checkpoint /backfill/<project uuid>.json \
  --apply
```

On TrajectDB it only ever runs one bounded `SELECT` per page. To read with a key
that cannot write, set `TRAJECTDB_READER_API_KEY` in the env file and pass the same
value as `-e FI_OBSERVED_BACKFILL_TRAJECTDB_API_KEY`. Kafka
destination and per-span limits are inherited from the `fi-collector` service
environment and need no override.

It takes one project per invocation and pages one hour-bucket at a time, so budget
roughly one page per hour of range and re-run with the same `--checkpoint` to
resume — give each project its own checkpoint file, since a checkpoint is bound to
the exact project, range and Kafka destination that created it. Without `--apply`
it previews and publishes nothing, which is the right way to check scope first.

It replays the **newest hour first** so recent suggestions arrive first. Track
progress through the CLI receipts and checkpoint, not picker metadata. A
completed scan proves publication for that bounded scan; verify consumer offsets
and indexed data separately before claiming migration completion. In particular,
publication receipts deliberately report `consumer_visibility_verified: false`.
Resuming with the same `--checkpoint` is safe; a checkpoint written by an older
oldest-first build is rejected rather than resumed in the wrong direction.

A fresh install needs none of this for spans sent to the collector: there is no
history to recover. Spans the backend stores itself, created through the REST span
endpoints (one by one or in bulk) or sent to the Langfuse-compatible ingestion
endpoint, do not pass through the collector, so the indexes never see them. They
can be filtered as usual. To have their attributes suggested, run the same
backfill for those projects, and run it again, with a new checkpoint file, for the
time range of later spans.

## Claude Agent SDK authoring through hosted AgentCC

For hosted ALK jobs, the Claude Agent SDK talks to AgentCC's Anthropic-compatible endpoint;
AgentCC routes the Claude-shaped model alias to Vertex Gemini. Configure these values on
**both the backend and simulation-runner worker** (the shared `x-backend-env` in this Compose
stack forwards them):

```dotenv
ALK_HARNESS=claude
ALK_HARNESS_MODEL=vertex_ai/gemini-3.7-flash
AGENTCC_BASE_URL=https://gateway.futureagi.com
AGENTCC_HARNESS_API_KEY=<production-virtual-key>
```

Keep `AGENTCC_INTERNAL_API_KEY` unchanged: it authenticates platform-to-local-gateway
traffic, not the remote authoring run. Set the production virtual key through your secret
manager; do not commit it. The production gateway must grant that key access to a Vertex
provider and map the Claude SDK's `claude-sonnet-4-6` alias to the desired Gemini model.
Verify the mapping with one
short authoring run before moving full suites. The simulated caller's model is configured
separately by `SIMULATOR_LLM_PROVIDER` and `SIMULATOR_LLM_MODEL`; `SIMULATOR_LLM_THINKING`
optionally lowers its deliberation (for example `minimal`) where the model supports it.

Each hosted sandbox launch first mints its own short-lived gateway key through
`AGENTCC_ADMIN_TOKEN`: scoped to the run's models, capped in spend, and revoked when the run
ends. `AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY` decides what happens when that key cannot be
minted. Unset or blank, it is `false` on a self-hosted install and `true` when
`CLOUD_DEPLOYMENT` names a Future AGI Cloud region; an explicit value wins either way, so
`false` turns it off on Cloud.

- Off: the launch still starts. Normal builds, certify/prove validations and release runs
  fall back to the shared `AGENTCC_HARNESS_API_KEY`; launches that place no calls use a
  per-run reading token instead.
- On (`true`, `1`, `yes` or `on`): the launch is refused with HTTP `503`
  (`sandbox_ephemeral_key_unavailable`, `sandbox_ephemeral_key_org_required` or
  `sandbox_ephemeral_key_issue_failed`), whether or not it places calls. It never falls
  back to `AGENTCC_HARNESS_API_KEY`.

Turn it on for multi-tenant self-hosted installs, where sandboxes run code you do not control
and must never hold the long-lived platform key. Set it on the backend and on every worker
that launches sandboxes (the simulation-runner worker). Before turning it on, check that:

- `AGENTCC_ADMIN_TOKEN` is set on those same services;
- a platform organization resolves: `RL_METERING_PLATFORM_ORG_ID`, or an active stored
  gateway key whose hash matches `AGENTCC_HARNESS_API_KEY`;
- `AGENTCC_SANDBOX_EPHEMERAL_KEYS` is left on (the default). With it off no per-run key is
  minted, so calling launches are refused.

## Email alerts need Temporal

Two kinds of alert email are sent by a Temporal worker, not by the backend that
receives the request:

- **AI Gateway email alerts** (Gateway settings > General > Email alerts). An
  event such as `error.occurred` queues the email on the `default` task queue.
  Send test is sent directly by the backend, so it works without Temporal; a
  passing test does not prove that events will be emailed.
- **Observe monitor alerts.** The `check-alerts` schedule runs on `tasks_l` every
  `FI_SCHEDULE_CHECK_ALERTS_SECONDS` (60 by default) and checks each monitor on
  the same queue; the email is sent from there.

So both need a reachable Temporal server (`TEMPORAL_HOST`, `TEMPORAL_NAMESPACE`)
and a worker polling `default` and `tasks_l`. The Compose `worker` service polls
every queue (`TEMPORAL_ALL_QUEUES=true`); with per-queue workers, run
`worker-default` and `worker-tasks-l`. The standalone install runs the worker in
the app container (`FI_EMBEDDED_TEMPORAL_WORKER=true`). Monitor checks also need
the Temporal schedules registered, which `REGISTER_TEMPORAL_SCHEDULES` controls:
the bootstrap run (step 1 above, `postgres-schema-bootstrap`) registers them when
it is `true`, and the standalone app registers them unless it is `false`. A
container with `NO_STARTUP_DB_MUTATIONS=true` never registers them.

When the email for a gateway alert cannot be queued, or the provider refuses it,
the alert shows **Last delivery failed** with the reason, and a failed queueing
does not use up its cooldown. When no worker polls `default`, the Email alerts
panel shows a warning.

## Jev evals, Instant eval and Insights

Jev evals work on every edition, on each organization's own TypeSafe key. Instant
eval and Insights need an Enterprise licence that lists `instant_eval` and
`insights`; Future AGI Cloud plans include them.

The gateway calls TypeSafe for every Jev eval, so `agentcc-gateway` needs egress to
`api.typesafe.ai`. Behind an outbound proxy, set `HTTPS_PROXY` (and `NO_PROXY` for
the internal hosts) on the gateway service through a compose override; the Helm
chart's `global.proxy` already sets them. Every decision call honours them:
System One and OpenAI-format decision models, from `config.yaml` providers,
organization-owned providers and calls made with the caller's own key, and so
does the speech relay. An organization's own `base_url` is still checked for
internal and metadata addresses before the call goes to the proxy; that check
resolves DNS before every HTTP/1.1 request, so a transient DNS failure refuses
the request even on a live pooled connection, and the proxy's own egress policy
should restrict destinations too. Chat providers still connect directly: allow
that egress. As a fallback, `JEV_TRANSPORT=direct` on the backend
and workers calls TypeSafe from there instead. Instant eval limits, Jev concurrency and the Insights models are in
the [Configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference#jev-evals-instant-eval-and-insights).

## 1. Generate secrets

```bash
SECRET_KEY=$(openssl rand -hex 32)
AGENTCC_INTERNAL_API_KEY=$(openssl rand -hex 32)
AGENTCC_ADMIN_TOKEN=$(openssl rand -hex 32)
# Shared by the gateway and the backend: the gateway sends its request logs
# with it, and the backend records only batches that carry it.
AGENTCC_WEBHOOK_SECRET=$(openssl rand -hex 32)
PG_PASSWORD=$(openssl rand -hex 16)
MINIO_ROOT_PASSWORD=$(openssl rand -hex 16)
# Fernet key for integration credentials stored in Postgres (optional until
# you connect an integration; without it, connecting one fails).
INTEGRATION_ENCRYPTION_KEY=$(python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())")
# Encrypts the accounts people connect in the LLM gateway. Without it the
# gateway makes a new key at every start and those accounts are lost.
GATEWAY_POOL_MASTER_KEY=$(python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())")
```

For a new installation, paste each into `deploy/.env.production`. For retained
installations, reuse the original values: a new `INTEGRATION_ENCRYPTION_KEY`
cannot decrypt credentials stored with the old one. A retained file without
`AGENTCC_WEBHOOK_SECRET` records no gateway request logs: add the line with a
new value (it is safe to set at any time), then run the production `up -d`
command again so `backend` and `agentcc-gateway` are recreated with it. Only those
two containers read `AGENTCC_WEBHOOK_SECRET`. A retained file without
`GATEWAY_POOL_MASTER_KEY` gets one from `deploy/setup.sh` or `./bin/update apply`;
accounts connected in the LLM gateway before that may have to be connected again. Setup clears ambient secret variables,
so a value exported in the shell is not used: put it in the env file.

### TrajectDB keys and certificate

- `TRAJECTDB_API_KEY` (`openssl rand -hex 32`): the key of the backend, the
  collector and the mirror. To change it, edit the env file and run the
  production `up -d` command: it recreates the server and its clients. Nothing
  stored depends on the value.
- `TRAJECTDB_ADMIN_API_KEY` (optional): splits schema changes and the mirror from
  the application key. Leave it unset unless you accept that deleting a trace in
  the app then fails, because only an admin key may delete.
- `TRAJECTDB_READER_API_KEY` (optional): a key that can only read, for your own tools.
- `TRAJECTDB_OIDC_HS256_SECRET` (`openssl rand -hex 32`): signs the short-lived
  tokens SQL Workbench reads with, each limited to one project.
- `TRAJECTDB_TLS_DIR`: absolute path of a directory with `ca.crt`, `tls.crt` and
  `tls.key`. TrajectDB serves only TLS 1.3 here. `deploy/setup.sh` makes the
  directory (`deploy/trajectdb-tls`, valid for ten years) and throws the CA's key
  away.

For a certificate of your own, `tls.crt` must name `trajectdb`, carry an authority
key identifier (current Python refuses one without), and chain to `ca.crt`; uid
`10001` must be able to read `tls.key`. To renew the generated one, move the
directory away, run `./deploy/setup.sh --skip-up` with `TRAJECTDB_TLS_DIR` removed
from the env file, then `up -d --force-recreate`: every client reads the CA when it
starts.

## 2. Pin a release

Each image is independently versioned. Include the collector release in `.env.production`:

| Variable                    | Image                                                                    |
| --------------------------- | ------------------------------------------------------------------------ |
| `FUTURE_AGI_VERSION`        | `futureagi/future-agi` (backend + worker)                                |
| `FRONTEND_VERSION`          | `futureagi/frontend`                                                     |
| `FI_COLLECTOR_VERSION`      | `futureagi/fi-collector` (collector, consumer and packaged backfill)     |
| `AGENTCC_GATEWAY_VERSION`   | `futureagi/agentcc-gateway`                                              |
| `SERVING_VERSION`           | `futureagi/serving` (CPU; `<version>-gpu` is the CUDA build, amd64 only) |
| `CODE_EXECUTOR_VERSION`     | `futureagi/code-executor`                                                |
| `SIMULATION_RUNNER_VERSION` | `futureagi/future-agi-simulation-runner` (separate SDK worker image)     |

Use reviewed release tags and record their verified registry digests, source SHAs
and CPU architecture manifests; a version-looking tag alone is not immutable proof.
Releases publish every image for `linux/amd64` and `linux/arm64` (built natively)
except the `-gpu` serving variant. The serving image runs PyTorch on the CPU; on
GPU nodes pin `SERVING_VERSION=<version>-gpu` and reserve the GPU for the service.
`FUTURE_AGI_VERSION` names the default, feature-complete backend
(`futureagi/future-agi:<version>`: the minimal ffmpeg build, git, the Vertex AI and
hosted-sandbox SDKs); its `-slim` tags are the base of Standalone's app image,
not for this overlay ([Backend variants](https://docs.futureagi.com/docs/self-hosting/images#backend-variants)).
Features that need a further optional extra are listed in
[INSTALLATION.md](../INSTALLATION.md#optional-feature-extras).
None of these image variables has a production fallback; missing/empty pins fail
configuration, including the simulation runner pin before its profile is enabled.
The backend pin covers bootstrap and ordinary workers; the SDK worker retains its
separate runner pin. Setup rejects collector `local`/`latest`, both
collector services select the same image, and the production overlay removes their
inherited build configuration. `up --no-build` additionally forbids source builds.
To pin image content, name the verified digest in the image reference through one
more Compose file (`image: futureagi/future-agi:<tag>@sha256:<digest>` per service; see
[Verifying an image](https://docs.futureagi.com/docs/self-hosting/images#verifying-an-image)) rather than in the version
variables, which are also reported as the version in telemetry and licence activation.
No example tag or digest here is a qualified release. Backend, all applicable
workers and frontend must match the reviewed source; unchanged dependencies need
not be rebuilt. Keep these receipts for both fresh and retained-volume rehearsals.

From this release, upgrade the gateway first: `AGENTCC_GATEWAY_VERSION` must be
at this release (or later) before `FUTURE_AGI_VERSION` is. The backend calls Jev
evaluators through the gateway's `/v1/systemone` (an older gateway answers 404,
which every Jev eval reports as a final `JEV_PROVIDER_ERROR`) and sends
`privacy.gateway_log_storage_mode` in org config pushes
(`PUT /-/orgs/{org_id}/config`). An older gateway rejects that field with a 400
under strict JSON decoding, so it refuses org config pushes from this backend
until it is upgraded, and edge ZDR log storage enforcement needs the upgraded
gateway. A newer gateway with an older backend is fine.

The existing `FI_OBSERVED_CATALOG_MAX_KEYS_PER_SPAN` (default 128) and
`FI_OBSERVED_CATALOG_MAX_ARRAY_MEMBERS_PER_SPAN` (default 256) apply equally to
the collector and the packaged backfill invoked through the consumer service.
Set the same reviewed values in this env file; do not override them independently
for a repair run. These are extraction budgets, not tenant/activation settings.

## 3. Boot

```bash
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  pull
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  up -d --no-build --wait --wait-timeout 1200
```

Verify:

```bash
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml ps
curl -fsS http://localhost:3000/ > /dev/null && echo "frontend ok"
curl -fsS http://localhost:8000/health/ > /dev/null && echo "backend ok"
```

## Deployment topologies

The frontend image talks to backend via whatever URL you put in `VITE_HOST_API`. There is no in-container proxy — the browser calls the backend URL directly. Pick the shape:

### A. Split-domain

```
TLS proxy (Caddy/nginx)
   ├── app.example.com → frontend  (port 3000)
   └── api.example.com → backend   (port 8000)
```

Set `FRONTEND_URL=https://app.example.com` and set both `BASE_URL` and `VITE_HOST_API` to `https://api.example.com`. Make sure backend's `CORS_ALLOWED_ORIGINS` includes `https://app.example.com`.

### B. Single-origin via reverse proxy route-split

```
TLS proxy (Caddy/nginx)
   app.example.com
     ├── /api/* → backend  (port 8000)
     └── /*    → frontend  (port 3000)
```

Set `VITE_HOST_API=/api` for the browser and `BASE_URL=https://app.example.com/api` for the backend. The backend needs the full public address, not just the path. Backend doesn't need CORS for cross-origin since SPA calls same origin. The skill and context install commands use `https://app.example.com/api` (the UI's address plus `/api`); set `VITE_PUBLIC_API_ORIGIN` to override that address (Distributed: pass it to the `frontend` service in a compose override; Helm: `frontend.extraEnv`).

On Kubernetes, use the [Helm chart](helm/futureagi/README.md) instead (`helm install futureagi oci://ghcr.io/future-agi/charts/futureagi --version X.Y.Z`, signed and published with every release): it covers the Gateway API and Ingress, TLS, external datastores, secrets, upgrades and backups.

## Native HTTPS for the gateway and dashboard (Compose)

The Distributed `agentcc-gateway` and `frontend` images can serve HTTPS
without a proxy. Keep their existing HTTP ports during migration, then turn
HTTP off after clients move. The dashboard still calls the **API separately**:
serve the API over HTTPS yourself and set `VITE_HOST_API=https://api.example.com`
and `AGENTCC_GATEWAY_PUBLIC_URL=https://gateway.example.com` on the backend,
`serving` and every worker service. Native backend TLS and an API proxy inside
nginx are not supplied.

Create a **local override** alongside the root Distributed Compose file
(do not change that file). Mount each certificate **directory**, not individual
files: replacing a file atomically or kubelet swapping Secret symlinks will
not update a single-file bind mount. Put a full chain in `tls.crt` and the
matching key in `tls.key`; protect the private key, but keep it readable by
the user each image reads it as: the gateway runs as uid and gid 65532
(`chown 65532:65532 certs/gateway/tls.key; chmod 0400 certs/gateway/tls.key`),
and the frontend's nginx runs as uid 101 (`nginx`), so its key must be
readable by that uid (`chown 101:101 certs/dashboard/tls.key; chmod 0400 certs/dashboard/tls.key`). Both images expect a key readable by its owner and at most also by
its group (`0400` or `0600`, or `0440` from a Kubernetes Secret mounted with
an `fsGroup`); a key that its group can write or anyone else can read or write
still loads, but the image logs a warning naming the file and its mode (never
the key) at startup and on each certificate rotation (a mode change alone is
checked at the next rotation). Neither image refuses a key for its mode.
Kubernetes mounts Secret files `0644` unless the volume sets `defaultMode` (or
the item a `mode`), so in your own manifests set `0440` there together with
an `fsGroup` the container runs in. The Helm chart does this for both images
whenever the pod has an `fsGroup`, as it does by default, so a default Helm
install logs no warning; without one (OpenShift security-context adaptation,
or the `fsGroup` removed) the chart keeps the Secret default `0644` so the key
stays readable, and the warning is expected. A missing, empty or unreadable
key still fails startup. For example:

```yaml
# docker-compose.native-tls.yml, next to docker-compose.distributed.yml
x-gateway-urls: &gateway-urls
  environment:
    AGENTCC_GATEWAY_PUBLIC_URL: https://gateway.example.com
services:
  agentcc-gateway:
    ports:
      - "8443:8443"
    volumes:
      - ./certs/gateway:/run/futureagi-tls:ro
    environment:
      AGENTCC_HTTP_ENABLED: "true"
      AGENTCC_TLS_ENABLED: "true"
      AGENTCC_TLS_PORT: "8443"
      AGENTCC_TLS_CERT_FILE: /run/futureagi-tls/tls.crt
      AGENTCC_TLS_KEY_FILE: /run/futureagi-tls/tls.key
      AGENTCC_TLS_MIN_VERSION: "1.2"
      AGENTCC_TLS_RELOAD_INTERVAL: 30s
  frontend:
    ports:
      - "443:8443"
    volumes:
      - ./certs/dashboard:/run/futureagi-tls:ro
    environment:
      FRONTEND_HTTP_ENABLED: "true"
      FRONTEND_HTTP_PORT: "8080"
      FRONTEND_TLS_ENABLED: "true"
      FRONTEND_TLS_PORT: "8443"
      FRONTEND_TLS_CERT_FILE: /run/futureagi-tls/tls.crt
      FRONTEND_TLS_KEY_FILE: /run/futureagi-tls/tls.key
      FRONTEND_TLS_RELOAD_INTERVAL: "30"
      VITE_HOST_API: https://api.example.com
  # Every service of docker-compose.distributed.yml that calls the gateway.
  backend: *gateway-urls
  serving: *gateway-urls
  worker: *gateway-urls
  worker-default: *gateway-urls
  worker-tasks-s: *gateway-urls
  worker-tasks-l: *gateway-urls
  worker-tasks-xl: *gateway-urls
  worker-sql-workbench: *gateway-urls
  worker-exact-aggregation: *gateway-urls
  worker-trace-ingestion: *gateway-urls
  worker-agent-compass: *gateway-urls
  worker-simulation-runner: *gateway-urls
```

From the checkout root, add the TLS override after the production overlay:

```bash
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  -f docker-compose.native-tls.yml up -d --no-build --wait --wait-timeout 1200
```

The existing Compose ports still publish HTTP; to remove them later, use a
dedicated override that replaces the `ports` list
(`!override` requires Docker Compose v2.24.4 or newer), set the two
`*_HTTP_ENABLED` variables to `false`, and add `AGENTCC_INTERNAL_URL` and
`AGENTCC_GATEWAY_INTERNAL_URL` set to `https://agentcc-gateway:8443` to the
`x-gateway-urls` environment, so every service above calls the gateway over
HTTPS (they all set the HTTP URLs through `x-backend-env`). Mount a CA bundle directory and set
`SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` to the bundle file for in-cluster
trust (`SSL_CERT_FILE` is required: clients that pin the checked address,
such as integration host URLs, read only it or `SSL_CERT_DIR`); it replaces the image's trust store, so include the public roots
(e.g. append the issuing CA to the system bundle) when the backend also
calls public providers;
the gateway certificate needs the `agentcc-gateway` DNS name. For an HTTPS-only
gateway set `HEALTHCHECK_URL=https://127.0.0.1:8443/healthz` in the override;
the frontend image healthcheck selects HTTPS automatically. Both services
refuse an expired certificate at startup, retain their last good certificate
on a bad or expired renewal and poll for replacements (every 30s by default);
confirm rotation with no container restart.

### Read-only root filesystem (frontend image outside Helm)

The Helm chart already runs the frontend on a read-only root with its own
nginx configuration. To run the `frontend` image with its built-in
configuration on a read-only root (Compose, `docker run` or another
orchestrator), keep these paths writable; the same mounts serve plain HTTP and
native HTTPS:

| Path | Written by | Mount |
|---|---|---|
| `/tmp` | the entrypoint, on every start: `/tmp/futureagi-nginx/listen.conf` holds the HTTP and HTTPS `listen` directives; nginx: `nginx.pid` | tmpfs |
| `/var/cache/nginx` | nginx temporary files | tmpfs |
| `/usr/share/nginx/html/config.js` | the entrypoint, on every start: the browser settings (`VITE_*`) | a writable bind mount of that one file; a mount over `/usr/share/nginx/html` would hide the app |

```yaml
# docker-compose.read-only.yml, next to docker-compose.distributed.yml
services:
  frontend:
    read_only: true
    tmpfs:
      - /tmp
      - /var/cache/nginx
    volumes:
      - ./frontend-runtime/config.js:/usr/share/nginx/html/config.js
```

Create the file before the first start, writable by the image's user, uid 101
(`mkdir -p frontend-runtime && touch frontend-runtime/config.js && sudo chown
101:101 frontend-runtime/config.js`): for a missing source Docker creates a
directory instead. For HTTPS, add the certificate directory mount and `FRONTEND_TLS_*`
settings above. Without a writable `/tmp` the container exits with
`[entrypoint] cannot write /tmp/futureagi-nginx/listen.conf`. Without a
writable `config.js` it still starts, but logs `[entrypoint] warning: cannot
write /usr/share/nginx/html/config.js` and serves the image's empty placeholder,
so the browser gets none of the `VITE_*` settings. Moving `config.js` elsewhere with
`CONFIG_PATH` needs your own nginx configuration that serves `/config.js` from
that path, as the Helm chart does.

## Reverse proxy + TLS

For the API to use forwarded client addresses, set `AUTH_TRUSTED_PROXY_CIDRS`
when configuring the proxy: list the proxy's address as the API sees it and
any earlier proxies that append to `X-Forwarded-For`. Without this setting,
request logs and per-IP limits use the connection address instead.

The same setting decides whether the API trusts `X-Forwarded-Proto`. Each proxy
listed in `AUTH_TRUSTED_PROXY_CIDRS` must overwrite `X-Forwarded-Proto` with the
scheme the browser used (not append to a value a client sent). On a connection
from a listed proxy, the rightmost non-empty value `https` makes the API build
`https://` absolute URLs, such as the OAuth callback address of an MCP
connector. If the setting is empty, `X-Forwarded-Proto` is ignored and those
URLs follow the scheme of the connection the API sees.

### Caddy

```
app.example.com {
    reverse_proxy localhost:3000
}
```

### nginx

```nginx
server {
    listen 443 ssl http2;
    server_name app.example.com;
    ssl_certificate     /etc/letsencrypt/live/app.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/app.example.com/privkey.pem;
    client_max_body_size 1G;
    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

## Backups

### Postgres

For a nightly backup, replace `/opt/futureagi` with the absolute path to the
production checkout and `/backups` with an existing directory writable by the
backup user. Add this line to that user's crontab:

```cron
0 2 * * * cd /opt/futureagi && /bin/bash deploy/backup-postgres.sh /backups
```

The script publishes `pg-YYYY-MM-DD.sql.gz` only after both `pg_dump` and
`gzip` succeed.

Restore from the checkout root:

```bash
gunzip < /backups/pg-2026-05-07.sql.gz | \
  python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  exec -T postgres psql -U futureagi futureagi
```

### TrajectDB

Holds traces, evals, analytics — also irreplaceable. The snapshot is taken while
the server runs. The mirror's container has the command, the key and the CA:

```bash
COMPOSE="python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml"
name=tdb-$(date +%F)
$COMPOSE exec -T trajectdb-pg-mirror trajectdb backup \
  --url https://trajectdb:4318 --ca-cert /run/trajectdb/ca.crt --out "$name"
$COMPOSE exec -T trajectdb trajectdb verify-backup --backup "/data/backups/$name"
# It is on the server's own volume until you copy it off the host:
$COMPOSE cp "trajectdb:/data/backups/$name" /backups/
```

`trajectdb restore --backup <snapshot> --data-dir <empty directory>` turns a snapshot
back into a data directory. Three things to know before you need it:

- **Restore the mirror's position with it.** The position is in the
  `trajectdb-pg-mirror-data` volume. With an older data directory and a newer
  position, `/readyz` says ready and the rows in between are never copied. After
  restoring TrajectDB alone, stop `trajectdb-pg-mirror`, remove the files in that
  volume, and start it with `--allow-rebootstrap-on-missing-checkpoint` added to
  its command in an override file: it copies the tables again. Take the flag out
  afterwards.
- **Deleted traces come back.** A trace deleted after the snapshot is in the
  restored data; delete it again.
- Take the Postgres dump and the snapshot close together. Traces refer to projects
  and organizations that are only in Postgres.

### MinIO

For internal MinIO, configure `mc mirror` to an off-host bucket, or replace the bundled `minio` service with managed S3 (set `STORAGE_BACKEND=s3` and supply AWS creds).

## Upgrades

> Upgrading from a release that stored traces in ClickHouse: read
> [Moving to TrajectDB](#upgrading-an-existing-install-moving-to-trajectdb) first.
>
> Upgrading onto this release from one without the observed catalog is not just an
> image bump: read [Upgrading an existing install: backfill before you cut over](#upgrading-an-existing-install-backfill-before-you-cut-over)
> first, or every custom-attribute picker is empty for all history until you backfill.

### Upgrading a production install

The overlay's bootstrap jobs only check the schema, so a release's
initialization jobs have to run on the **new** images before those images
start. The jobs take their images from the pins in `deploy/.env.production`,
so the order is: check out the release, pin it, pull, initialize, start.
Check out the target release's updater, Compose helper and production overlay
together before initialization or apply; copying the overlay alone is not sufficient.

If your `deploy/.env.production` predates the required `BASE_URL`, add it first
(`BASE_URL=https://<api-host>`, the public HTTPS address of the API): Compose
refuses to start the production overlay without it.

On a Linux host with AppArmor, `code-executor` now runs unprivileged under the
`fa-code-executor` AppArmor profile, and Docker does not start it until the
host has loaded that profile. Load it once from the checkout of the release,
before you apply: `sudo bash bin/lib/sandbox-profile.sh --no-recreate` (it
leaves the running `code-executor` to the update). `./bin/update --production`
and `deploy/setup.sh` refuse to restart while it is not loaded. To opt out, set
`CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor-relaxed` (once loaded) or
`unconfined` in `deploy/.env.production`.

The UI (`FRONTEND_PORT`, `3000`) and LLM gateway (`AGENTCC_GATEWAY_PORT`,
`8090`) now listen on `127.0.0.1` unless `deploy/.env.production` sets
`FI_UI_BIND` and `FI_GATEWAY_BIND`; releases up to v1.68.0 listened on every
interface. `./bin/update --production apply --stage` keeps an install that
listened on every interface as it was: it writes the variables with an empty
value, which means every IPv4 and IPv6 interface (`0.0.0.0` or `::` when the
port was published on IPv4 only or IPv6 only), and says so. This manual
upgrade and `deploy/setup.sh` do not. The manual upgrade says nothing;
`deploy/setup.sh`, on an existing file, prints a notice naming whichever of the
two variables the file leaves unset, and writes neither (set it to `127.0.0.1`
to keep the default and silence the notice).

- **Not affected:** a TLS proxy on the same host that forwards to
  `localhost:3000` or `127.0.0.1:3000`, as in the Caddy and nginx examples
  in "Reverse proxy + TLS" above.
- **Affected:** a proxy or load balancer on another machine; a proxy in a
  container that reaches the host's port through the Docker bridge or the
  host's address; SDKs and other clients that call the gateway on `:8090` from
  another machine. After the upgrade they get connection refused.

To keep the old behaviour, add these lines to `deploy/.env.production` before
the `up` below (or run `$COMPOSE up -d --no-build` again after adding them):

```
FI_UI_BIND=0.0.0.0
FI_GATEWAY_BIND=0.0.0.0   # only if callers on other machines use :8090
```

Both ports serve plain HTTP, and `0.0.0.0` or an empty value publishes them on
every interface of the host. Docker's published ports bypass host firewalls
such as `ufw`, so restrict them to the proxy's address with your cloud
firewall, security group or the `DOCKER-USER` chain, and keep them off the
internet (the pre-flight checklist below: the frontend is not exposed publicly
on port 3000). Leave both unset (or `127.0.0.1`) when the proxy runs on the
host.

```bash
COMPOSE="python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml"

git fetch --tags && git checkout vX.Y.Z
# bump the relevant version variable(s) in deploy/.env.production
# (FUTURE_AGI_VERSION / FRONTEND_VERSION / FI_COLLECTOR_VERSION / AGENTCC_GATEWAY_VERSION /
#  SERVING_VERSION / CODE_EXECUTOR_VERSION / SIMULATION_RUNNER_VERSION);
# AGENTCC_GATEWAY_VERSION first, then FUTURE_AGI_VERSION (see "2. Pin a release")
$COMPOSE pull
# run the release's initialization jobs: the commands of "Performing that
# initialization" above that its release notes call for (every release with
# database migrations needs steps 1 and 2, and step 3 is a no-op unless
# METRICS_ENABLED=1); `run --rm` starts nothing else
$COMPOSE up -d --no-build --wait --wait-timeout 1200
# once every backend, worker and fi-collector (including any outside this
# Compose project) runs the release: the post-rollout step
$COMPOSE run --rm --no-deps \
  -e SERVICE_TYPE=bootstrap \
  -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false \
  --entrypoint python post-rollout-reconcile manage.py reconcile_oss_upgrade_data --phase post-rollout
```

The overlay's `post-rollout-reconcile` job only reports the seal status of API
key secrets. The post-rollout step above encrypts at rest the credentials
earlier releases kept in plaintext (API key secrets and monitor delivery URLs),
and earlier releases cannot read the result. It prints one JSON summary and is
idempotent, so running it again changes nothing. Before a later rollback, see
[update/README.md](update/README.md#roll-back).

The step also encrypts gateway webhook headers and signing secrets that earlier
releases kept only in plaintext. v1.68.0 and earlier read and write only the
plaintext columns: once this release has created a webhook or changed its
headers or secret, an earlier release sends that webhook without them. After a
rollback to such a release, enter the headers and secret of those webhooks
again.

The step also encrypts Model Hub provider and BYOK credentials that earlier
releases stored in the reversible legacy encoding, and new and edited
credentials are written encrypted by default. Both need a persistent, valid
`INTEGRATION_ENCRYPTION_KEY`; without one, credentials keep the legacy
encoding, the backend logs `model_hub_credential_fernet_default_unavailable`,
and the step reports `skipped_no_encryption_key`. A credential the step cannot
convert keeps its stored value and is counted in `failed_rows`. To keep the
legacy encoding while pods of a release that cannot read `enc::` still run,
pass `-e FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=false` to the backend and to this
step, and drop it once the rollout finishes. Before a later rollback to an
earlier release, convert them back to the format earlier releases read:

```bash
$COMPOSE run --rm --no-deps \
  -e SERVICE_TYPE=bootstrap \
  -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false \
  --entrypoint python post-rollout-reconcile manage.py encrypt_provider_credentials --reverse
```

Do not run `up` (or `deploy/setup.sh`) between the pin and the initialization:
it would start the new images on the old schema, and the check-only bootstrap
job stops it.

Only use a separately rehearsed, compatible predecessor for rollback; restore its
exact image/configuration receipt after approval. Changing tags alone does not
undo schema changes or establish a healthy recovery. Preserve old data,
topics, volumes and obsolete workloads until their explicit retirement is approved.

### Signed updates with bin/update

**This is a manual upgrade flow, not automatic apply.** One-time
[automatic-update setup](update/README.md#automatic-updates-standalone) supports
only the qualified base Standalone layout. Production and Distributed upgrades
remain operator-run; Helm uses its [own upgrade flow](helm/futureagi/README.md#upgrading).
For a production install, make sure `deploy/.env.production` sets `BASE_URL` to the
public HTTPS address of the API before you upgrade; the production overlay requires it.

`./bin/update --production` does the same upgrade with a signed release, in
two steps around your initialization jobs. `apply --stage` runs your backup
hook, writes only the seven version pins in `deploy/.env.production`, pulls the
images and verifies each against the release's signed digest, and restarts
nothing. You then run the release's initialization jobs exactly as above; they
use the staged, verified images. `apply` then starts the stack with the same
`--env-file`, compose files and `up -d --no-build --wait` as above, with the
file authoritative over shell exports. Check out the release tag first:
bin/update refuses to start new images with another release's compose files.
The job commands it prints run through the helper, which takes only an env
file at mode `600`. Set that mode before `apply --stage`: bin/update records
the file's mode when it writes the pins, so leave it unchanged until `apply`
has finished.

```bash
git fetch --tags && git checkout vX.Y.Z
./bin/update --production check
./bin/update --production apply --stage
# the release's initialization jobs, run with the Compose command apply --stage
# prints (this install's env file and compose files), as above
./bin/update --production apply
# then the post-rollout step of "Upgrading a production install" above
```

After `apply`, run the post-rollout step above with the same Compose command.

A plain `--production apply` with nothing staged is refused before the backup.
`apply --stage` prints the Compose command to run the jobs with; use it rather
than the `$COMPOSE` above when your env file is not `deploy/.env.production`.
Run the jobs from a shell that does not export any key of the env file
(Compose prefers your shell over the env file), and soon after `apply --stage`:
its backup is the one to restore from, so take a fresh one first if the old
release kept writing data in between.
It never reverts migrations: `./bin/update --production rollback --yes` puts
the previous pins back and verifies the previous digests (a staged update that
was never started can be rolled back the same way), and a backup restore is
the way back from a migration the old release cannot run on. A production
install whose env file is not `deploy/.env.production` passes
`--env-file PATH` to every one of these commands. See
[`update/README.md`](update/README.md).

**Retiring RabbitMQ and the catalog sequencer.** The stack no longer runs
RabbitMQ: Redis carries live updates (the channel layer), and
`RABBITMQ_USER`/`RABBITMQ_PASSWORD` are no longer read. Nor does it run the
Kafka catalog sequencer that releases up to v1.41.1 ran (`fi-property-catalog-sequencer`,
`property-catalog-supervisor`, `property-catalog-postgres-bootstrap`). `up`
leaves their old containers running, because it never removes containers of
services the files no longer define. Once the upgraded stack is healthy and
their retirement is approved, remove them and, when you no longer need their
data (a rollback to an older release does), their volumes, which nothing mounts any more
(the prefix is your Compose project name):

```bash
python3 -I deploy/update/production_compose.py docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml up -d --no-build --remove-orphans
docker volume rm futureagi_rabbitmq-data
# Only on installs that ran v1.41.1 or earlier:
docker volume rm futureagi_property-catalog-sequencer-data
```

## Omega gateway (`--profile omega`, optional)

By default, neither `docker-compose.yml` nor `docker-compose.distributed.yml`
starts an Omega gateway. With no upstream configured, nginx answers
`GET /omega/api/healthz` with HTTP 200 JSON `{"live":false}`, and both
`/omega/api/*` and `/omega/console/*` with HTTP 404 JSON.

> **Opt-in Omega EE and Console bundle profiles (`--profile omega-ee`, `--profile omega-console-bundle`).**
> This checkout ships the nginx routes, the Compose overlays (with a source build
> for `omega-gateway` and opt-in `omega-ee` and `omega-console-bundle` profiles),
> the gateway's Console listener, `/accounts/omega/session-exchange/`, runtime
> `VITE_OMEGA_CONSOLE` / `VITE_OMEGA_CONSOLE_URL` injection, and the Omega
> pages (the **Agent infrastructure** sidebar group). No prebuilt `omega-ee` or
> `omega-console-static` image is published yet: build both, then
> [add Omega with the installer](#add-omega-with-the-installer), which turns on
> `omega`, `omega-console-bundle` and `omega-ee` together and writes
> `OMEGA_REMOTE_BASE_URL=http://omega-ee:8787` to `.env` when it is unset. (The
> overlays themselves keep `OMEGA_REMOTE_BASE_URL` at
> `http://host.docker.internal:8787` and fall back `OMEGA_EE_INTERNAL_URL` to
> `${OMEGA_REMOTE_BASE_URL:-}`, for an Omega EE of your own.) See [Omega Console](#omega-console). In auto mode
> (`VITE_OMEGA_CONSOLE` unset), a healthy gateway answering `{"live":true}` on
> `/omega/api/healthz` turns the **Agent infrastructure** sidebar group on;
> without a reachable gateway (or with `VITE_OMEGA_CONSOLE=0`), the sidebar
> group stays hidden and the Omega pages say they aren't turned on for this
> deployment.

### Add Omega with the installer

`./bin/install --with-omega` adds the gateway, the Console and an Omega EE
server to a new install or to one that runs already, Standalone or Distributed.

1. **Images.** Put the two Omega EE images on this machine. Build them in an
   Omega EE checkout, with the Omega sources in its `vendor/omega` (Omega EE's
   README says which commit):

   ```bash
   docker build -f deploy/Dockerfile -t futureagi/omega-ee:local .
   docker build --target console-static -f deploy/Dockerfile -t futureagi/omega-console-static:local .
   ```

   For images in a registry, set `OMEGA_EE_IMAGE` and
   `OMEGA_CONSOLE_STATIC_IMAGE` in `.env` instead. In a new checkout, make
   `.env` first: `cp .env.example .env`.
2. **Model.** Choose what Console chats answer with, in `.env`:

   ```bash
   OMEGA_EE_ARGS=--backend openai --model <model>
   OPENAI_API_KEY=<your key>
   ```

   The model has to be one your Omega EE build knows. With another one its
   server stops at the start with `invalid_agent_loop` in its log, and the
   installer says that `omega-ee` keeps stopping.
3. **Address.** If people open Future AGI on anything but
   `http://localhost:3000`, set `OMEGA_ALLOWED_ORIGINS` to that address, for
   example `https://futureagi.example.com`. For a plain `http` address of this
   machine, such as `http://192.0.2.10:3000`, also set
   `OMEGA_GATEWAY_LOCAL_HOSTS=192.0.2.10`.
4. **Install:** `./bin/install --with-omega` (add `--distributed` for a new
   Distributed install). People get into Omega through Future AGI, and its
   published image can be older than this checkout and have no sign-in for
   Omega. The installer looks into the image and says so; `--from-source` then
   builds Future AGI from this checkout.

The installer first checks that the images, the key files `.env` names and the
settings are right. If something is missing it lists all of it at once and
stops; `.env` and a running install stay as they were. Then it makes the key
files ([Required settings](#required-settings-env)), generates
`OMEGA_OS_API_KEY` and `OMEGA_EE_INTERNAL_TOKEN`, and records the overlay and
its profiles in `COMPOSE_FILE` and `COMPOSE_PROFILES`, so plain
`docker compose` commands include Omega from then on. Before anything starts,
Compose reads the whole stack, your own Compose files included. If it cannot,
the installer says why, puts `.env` back and stops. With `--no-up` nothing
starts, so a value that you still have to fill in is only named. It ends once the gateway answers `{"ready":true}` on `/omega/api/readyz`, or
names the service that does not run and exits with 1; Future AGI keeps running.

- **Your own Omega EE on another machine:** first do steps 1 to 4 of
  [Connect Omega to Future AGI](CONNECT-OMEGA.md). With `OMEGA_REMOTE_BASE_URL`
  set, the installer adds the gateway and the Console only.
- **`docker-compose.override.yml`:** Compose does not load it by itself once
  `COMPOSE_FILE` is set. When `.env` has no such setting yet, the installer
  adds a file that is there, as the last one. If you make the file later, or
  your own setting leaves it out, add `:docker-compose.override.yml` to
  `COMPOSE_FILE` yourself; until then the installer says that it is not used.
- **What the installer leaves off:** sandboxes, and their internet access
  ([Sandboxes on Omega EE](../INSTALLATION.md#sandboxes-on-omega-ee-optional)),
  and on Standalone the approval of tool calls
  ([Tool approvals on Standalone](../INSTALLATION.md#tool-approvals-on-standalone)).
- **Take Omega out:** remove the Omega overlay from `COMPOSE_FILE` and the
  `omega`, `omega-console-bundle` and `omega-ee` entries from
  `COMPOSE_PROFILES`, then run the Compose command `up -d --remove-orphans`.
  The Console's data stays in the `omega_ee_data` volume.

### Start the overlay without the installer

To run an Omega gateway alongside a self-hosted install, layer the matching
Compose overlay and enable the `omega` profile:

- **Standalone:**
  ```bash
  docker compose -f docker-compose.yml -f deploy/docker-compose.omega.standalone.yml --profile omega up -d
  ```
- **Distributed:**
  ```bash
  docker compose -f docker-compose.distributed.yml -f deploy/docker-compose.omega.distributed.yml --profile omega up -d
  ```

Both overlays start `omega-gateway` (bound to `127.0.0.1:${OMEGA_GATEWAY_PORT:-8088}`
and `127.0.0.1:${OMEGA_CONSOLE_PORT:-8089}`) and default `OMEGA_GATEWAY_UPSTREAM`
and `OMEGA_CONSOLE_UPSTREAM` on `app` / `frontend` so nginx proxies
`/omega/api/` and `/omega/console/`. nginx resolves `omega-gateway` per
request, so if the gateway is not running (for example it is stopped, or
`COMPOSE_PROFILES=omega` is set in `.env` without the overlay) `/omega/*`
answers 502 and the rest of the UI keeps working. Both upstreams take
`http(s)://host[:port]` with no path.

### Required settings (`.env`)

Make the key files first. The script needs `openssl`, keeps every file that is
already there, and prints the four `.env` lines that name them:

```bash
./services/omega-gateway/scripts/init-keys.sh
```

They are in `.futureagi-omega` in the checkout (mode `0700`, ignored by git and
by image builds). Keep the folder private and in your backups. The files can
stay mode `0600` whoever owns them: at each Compose `up` the one-shot
`omega-keys-init` service copies each file into a volume of the one service
that reads it, owned by that service's user, and only Future AGI gets the
private key. After you change a file, run the Compose `up -d` command again,
then the Compose `restart` command for `omega-gateway`, `omega-ee` and `app`
(Standalone) or `backend worker worker-tasks-s` (Distributed).

Give each path in full, or starting with `./` for one in the checkout. Compose
reads `keys/issuer.pem` as the name of a volume and stops, and it stops at a path
that leads through a file: then Future AGI does not start either.

When a setting, or what one of the files holds, is wrong, Compose says that
`omega-keys-init` did not complete, and only Omega stays off: Future AGI runs.
On Distributed the installer and the updater wait for every service, so they
report a failure then although Future AGI runs. The log of `omega-keys-init`
names the setting to put right; a fault that only the gateway finds is in the
log of `omega-gateway`. Until then the Omega services restart.

If you ran an Omega gateway before `OMEGA_ISSUER_PRIVATE_KEY_PATH` existed:

- With the `omega-ee` service of the overlay, run the script and put its four
  lines in `.env`.
- With an Omega EE of your own, keep your files. Set
  `OMEGA_ISSUER_PRIVATE_KEY_PATH` to the private key that belongs to your JWKS
  file and `OMEGA_SQUAD_DELEGATION_KEY_ID` to its name there. Signing settings
  you already give Future AGI, in `.env` or in `docker-compose.override.yml`,
  stay in force: they win over the defaults in `deploy/omega-app-defaults.env`.
  If they are in a file that `docker-compose.override.yml` names as `env_file`,
  remove every line for the same settings from `.env`, an empty one too: it
  would win.
- If you had made the `omega-ee` service of the overlay start with changes of
  your own, its data is in a volume without a name. The service now uses
  `omega_ee_data`, which was empty until then. Before you update, stop the
  service and copy the data; `docker inspect` on its container shows the old
  volume, mounted at `/data`:

  ```bash
  docker run --rm -v <old volume>:/from:ro -v <project>_omega_ee_data:/to alpine:3.21 cp -a /from/. /to/
  ```

Compose refuses to start the overlay until the first three are set:

| Setting | What it is |
| --- | --- |
| `OMEGA_HOST_EVENTS_SECRETS_FILE` | Host path of the secrets file Future AGI, `omega-gateway` and Omega EE share. `OMEGA_GATEWAY_HOST_EVENTS_KEY_ID` picks the key in it, by its whole name (default `selfhost-1`). Future AGI takes the same key unless `OMEGA_HOST_EVENTS_KEY_ID` names another one. When the file has no key of that name, Omega runs but is not told who was removed ([where that shows](#when-omega-is-not-told-who-was-removed)). |
| `OMEGA_ASSERTION_JWKS_FILE` | Host path of the public keys (JWKS) people's Omega sessions are checked with. |
| `OMEGA_GATEWAY_ROUTE_POLICY_FILE` | Host path of the gateway route policy file; `services/omega-gateway/config/selfhost-route-policy.json` is the default one. |
| `OMEGA_ISSUER_PRIVATE_KEY_PATH` | Host path of the private key Future AGI signs those sessions with. It has to be the other half of a key in the file above, named `OMEGA_SQUAD_DELEGATION_KEY_ID` there (default `selfhost-1`). Without it nobody can open Omega. |
| `OMEGA_OS_API_KEY` | The operator key of the `omega-ee` service: a long random value, for example from `openssl rand -hex 32`. Without it the service does not start. Future AGI uses the same key for connector triggers. |

These have a default that fits an install you open on `http://localhost:3000`:

| Setting | What it is |
| --- | --- |
| `OMEGA_ALLOWED_ORIGINS` | The address people open Future AGI on, for example `https://futureagi.example.com` (default `http://localhost:${FRONTEND_PORT:-3000}`). On any other address the Console page says that Omega Console isn't reachable. |
| `OMEGA_GATEWAY_LOCAL_HOSTS` | Machines the gateway may use plain `http` with, by name or IPv4 address, separated by commas. Needed only when `OMEGA_ALLOWED_ORIGINS` or `OMEGA_REMOTE_BASE_URL` is an `http://` address of another machine; the gateway does not start without it. |
| `OMEGA_ASSERTION_ISSUER` | The name Future AGI signs sessions as (default `https://localhost/omega`). It has to start with `https://`; nothing is fetched from it. An Omega EE you run elsewhere has to trust the same name. |
| `OMEGA_OS_ALLOWED_HOSTS` | The `host:port` names the `omega-ee` service answers to (default `omega-ee:8787,127.0.0.1:8787`). |
| `OMEGA_EE_ARGS` | The model Console chats answer with: start options of the `omega-ee` service, such as `--backend openai --model <model>`. The service reads that provider's key (`OPENAI_API_KEY`) and address (`OPENAI_BASE_URL`) from `.env`; a server on this machine is `http://host.docker.internal:<port>/v1`. |
| `OMEGA_CONSOLE_STATIC_DIR` | Host path of a locally built Omega Console (overrides the `omega_console_static` volume; use this until `omega-console-static` is published). |
| `OMEGA_CONSOLE_STATIC_IMAGE` | Opt-in `omega-console-static` bundle image used by `--profile omega-console-bundle` (no image is published yet; defaults to local tag `futureagi/omega-console-static:local`; once published by Omega EE's `publish-ee-registry` workflow, set to `us-central1-docker.pkg.dev/futureagiprimary/omega-ee/omega-console-static:<version>` and pin by `@sha256:...` digest). |
| `OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL` | Optional dedicated Django auth-revocation Redis URL for `omega-gateway` API-key assertion pooling (defaults to `redis://:${REDIS_PASSWORD:-local-dev-only-redis-password}@app:6379/0` in the Standalone Omega overlay alongside `REDIS_BIND=0.0.0.0` and the staged `app` host-events keyring, and `redis://redis:6379/0` in the Distributed Omega overlay alongside the shared `backend` host-events keyring; set `OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL=""` to disable pooling explicitly or set `rediss://...` to override with TLS/external Redis). |
| `OMEGA_EE_IMAGE` | Opt-in `omega-ee` runtime image used by `--profile omega-ee` (and `./bin/install --with-omega`); defaults to local tag `futureagi/omega-ee:local`. It serves the Console. Sandboxes and Deployments are off in it, because it has no Docker engine: they need an Omega EE on a machine of its own ([Sandboxes on Omega EE](../INSTALLATION.md#sandboxes-on-omega-ee-optional)). |

The gateway runs with a read-only root filesystem: the key files are in
`/etc/omega-gateway/keys`, and the route policy and the Console files are
mounted read-only at `/etc/omega-gateway/route-policy.json` and
`/srv/omega-console`.
The service defines a Docker `healthcheck` against
`http://127.0.0.1:8088/healthz`. Set `OMEGA_REMOTE_BASE_URL` to your Omega EE
endpoint, without a `/` at the end (default `http://host.docker.internal:8787`).
Future AGI tells the same address when a person is removed; those messages are
signed, not encrypted, so give an Omega EE on another machine an `https://`
address.

#### When Omega is not told who was removed

Omega also runs when Future AGI cannot send those messages, because
`OMEGA_HOST_EVENTS_KEY_ID` names no key in the secrets file or the secret has a
space at its start or end. They wait, and go out once that is put right. The
installer says so at the end of its run. At any later time, and after you change
these settings without the installer, look at two logs: the last line of
`omega-keys-init` names what to put right, and `app` (Standalone) or
`worker-tasks-s` (Distributed) repeats `omega_host_events_channel_misconfigured`
until it is.

No `omega-gateway` image is published yet. With `OMEGA_GATEWAY_IMAGE` unset,
Compose builds the gateway from this checkout's `services/omega-gateway` and
tags it `futureagi/omega-gateway:local` (add `--build` to `up` to rebuild after
an update). The Compose `pull` command leaves an Omega image that is on this
machine as it is; until the gateway is built once, pass it
`--ignore-buildable`. When a tag has moved to a newer image, add `--policy always` and
the service's name to fetch it. Set
`OMEGA_GATEWAY_IMAGE` to run an image you can pull instead (if pulling that tag
fails, standard Compose `image` + `build` behaviour builds from
`services/omega-gateway` under that tag).

### Omega Console

The UI's Console page frames the Console at `/omega/console/?embed=1` on the
UI's own origin unless `VITE_OMEGA_CONSOLE_URL` points elsewhere. With the
overlay, the UI's nginx proxies `/omega/console/` to the gateway's Console
listener (port 8089), which serves the Console build only under
`/omega/console/`: nginx passes that prefix through unchanged, and leaves the
UI's own `X-Frame-Options` and `frame-ancestors 'none'` off those responses,
so the Console's own CSP decides who may frame it. Without
`OMEGA_CONSOLE_UPSTREAM`, `/omega/console/` answers 404 JSON, which the Console
page reports as "not configured".

1. Provide the embedded Console bundle (base `/omega/console/`):
   - **Local source build (available today):** in an Omega EE checkout, build
     `apps/console` with `build:embed` (`OMEGA_CONSOLE_BASE=/omega/console/`,
     output `apps/console/dist-embed`) and point `OMEGA_CONSOLE_STATIC_DIR` in
     `.env` at that directory to bind-mount it directly:

     ```bash
     # In an Omega EE checkout (a pnpm workspace):
     pnpm install --frozen-lockfile
     NODE_OPTIONS=--max-old-space-size=12288 pnpm --filter @omega/console build:embed
     # .env: OMEGA_CONSOLE_STATIC_DIR=/absolute/path/to/omega-ee/apps/console/dist-embed
     ```
   - **Opt-in bundle image (once published or locally built):** no
     `omega-console-static` image is published in Artifact Registry yet. Once
     published by Omega EE's `publish-ee-registry` workflow (or built locally
     and tagged `futureagi/omega-console-static:local`), enable
     `--profile omega-console-bundle` alongside `--profile omega` and set
     `OMEGA_CONSOLE_STATIC_IMAGE` in `.env`. Canonical target coordinates once
     published:

     - **Registry:** `us-central1-docker.pkg.dev`
     - **Repository:** `futureagiprimary/omega-ee/omega-console-static`
     - **Canonical path:** `us-central1-docker.pkg.dev/futureagiprimary/omega-ee/omega-console-static:<version>` (pin by `@sha256:...` digest once published)
     - **Staging / prerelease target:** `us-central1-docker.pkg.dev/fagi-omega-staging/omega-staging/omega-console-static:<version>`

     Authenticate Docker to the private Artifact Registry first
     (`gcloud auth configure-docker us-central1-docker.pkg.dev`). The
     `omega-console-bundle` init container unpacks `/srv/omega-console` into the
     shared `omega_console_static` volume before `omega-gateway` starts.

2. Leave `OMEGA_CONSOLE_FRAME_ANCESTORS` unset to allow the UI origin in
   `OMEGA_ALLOWED_ORIGINS` (default `http://localhost:${FRONTEND_PORT:-3000}`),
   or set it in `.env` (the gateway reads `.env`) to the exact origin users
   open Future AGI on. The Console's CSP `frame-ancestors` names only that
   origin.
3. Start the stack with the overlay and check the Console through the UI
   (port `3000` by default):

   ```bash
   curl -sS -o /dev/null -w '%{http_code}\n' 'http://localhost:3000/omega/console/?embed=1'   # 200
   curl -sSI 'http://localhost:3000/omega/console/?embed=1' | grep -i frame-ancestors     # your UI origin
   ```

   The UI's Console page loads this URL in its frame.

This same-origin route is for local installs. In production run the Console on
its own origin: on Helm, set `omega.gateway.console.enabled=true` and
`omega.gateway.console.host`. `omega.gateway.console.bundleImage.repository` is
empty (`""`) by default (opt-in) so installs serving the Console from a gateway
image via `omega.gateway.console.staticDir` keep working without an
initContainer or shadowing `emptyDir`. Once `omega-console-static` is published
by Omega EE's `publish-ee-registry` workflow, opt in by setting
`omega.gateway.console.bundleImage.repository=futureagiprimary/omega-ee/omega-console-static`
(registry defaults to `us-central1-docker.pkg.dev`) and pinning
`omega.gateway.console.bundleImage.digest` (`sha256:...`) or `tag`. The chart
derives `VITE_OMEGA_CONSOLE=1` and
`VITE_OMEGA_CONSOLE_URL=https://<console host>/omega/console/?embed=1` on the
frontend automatically (outside Helm, set `VITE_OMEGA_CONSOLE_URL` directly).

### Runtime frontend toggle

`VITE_OMEGA_CONSOLE` and `VITE_OMEGA_CONSOLE_URL` are written into
`/config.js` at container start by `frontend/docker-entrypoint.sh`, so changing
them needs a restart of `app` or `frontend`, not an image rebuild. Leave
`VITE_OMEGA_CONSOLE` empty to follow `GET /omega/api/healthz`, or set `1`/`true`
(on) or `0`/`false` (off) to turn the Omega pages and the **Agent
infrastructure** sidebar group on or off. `VITE_OMEGA_CONSOLE_URL` moves the
Console frame off the default `/omega/console/?embed=1` (see
[Omega Console](#omega-console)).

## Omega product rollout admission

Self-hosted installs that customize per-organization Omega product admission (`console`, `sandboxes`, `deployments`, `studio_tab`, `hub`) use the shell-free `omega_rollout` workflow (`grant-operator`, `resolve-org --email`, and `allow ... --cohort staff --reason`) documented in [`INSTALLATION.md`](../INSTALLATION.md#sandboxes-on-omega-ee-optional).

## Resource sizing

| Service         | RAM        | CPU           |
| --------------- | ---------- | ------------- |
| backend         | 1–2 GB     | 1–2 cores     |
| worker          | 1 GB       | 1 core        |
| agentcc-gateway | 256 MB     | 0.5 core      |
| serving         | 512 MB     | 0.5 core      |
| code-executor   | 1 GB (cap) | 2 cores (cap) |
| postgres        | 1–2 GB     | 1 core        |
| trajectdb       | 16–32 GB headroom | 2 cores       |
| trajectdb-pg-mirror | up to 1 GB | 0.5 core  |
| redis           | 256 MB     | 0.5 core      |
| minio           | 512 MB     | 0.5 core      |
| temporal        | 512 MB     | 0.5 core      |
| **total**       | **~25–45 GB** | **~10 cores** |

`--max-query-memory-mb 512` limits each query independently on v1.14.2. It does
not cap the whole server, so concurrent readers can use substantially more RAM.
Use the 2–4 GiB profile only for small single-user or development stores and
plan 16–32 GiB of headroom for multi-reader stores with 500k–2M+ spans.
TrajectDB v1.14.16 is expected to add `--max-total-query-memory-mb` for a
server-wide limit.

## Pre-flight checklist

- [ ] `SECRET_KEY`, `AGENTCC_INTERNAL_API_KEY`, `AGENTCC_ADMIN_TOKEN`, `AGENTCC_WEBHOOK_SECRET` are 32+ random bytes
- [ ] `PG_PASSWORD`, `REDIS_PASSWORD`, `MINIO_ROOT_PASSWORD`, `TRAJECTDB_API_KEY` and `TRAJECTDB_OIDC_HS256_SECRET` are set to non-default values (generated by `deploy/setup.sh`; avoid appending duplicate values when exported in the shell); `INTEGRATION_ENCRYPTION_KEY` set before connecting integrations
- [ ] `TRAJECTDB_TLS_DIR` holds `ca.crt`, `tls.crt` and `tls.key`, and other users of the host cannot open the directory
- [ ] Check-only initialization prerequisite independently verified; no implicit production migrations
- [ ] Backend/workers/frontend and collector/consumer/backfill have matching source, registry digest and architecture receipts; `FI_COLLECTOR_VERSION` is explicit (not `local`/`latest`); remaining image versions are pinned
- [ ] `FRONTEND_URL` matches the public URL behind your reverse proxy, and `APP_URL` is the same URL (invite, password-reset, and default WebAuthn/passkey origin; set `WEBAUTHN_ALLOWED_ORIGINS` if passkeys are used through an additional proxy origin)
- [ ] `BASE_URL` is the full public HTTPS address of the API; `VITE_HOST_API` matches it or uses `/api` if the proxy routes by path
- [ ] Backend CORS allows the frontend origin (split-domain only)
- [ ] Reverse proxy terminates TLS; frontend container is not exposed publicly on port 3000
- [ ] `code-executor` is running and reachable from the backend and workers; `CODE_EXECUTOR_LOCAL_FALLBACK` is unset or `false`; it is on the `executor` network only, and any service your overrides add that calls it lists `networks: [default, executor]`
- [ ] Postgres, TrajectDB (with its mirror's position) and MinIO data volumes are on persistent storage
- [ ] Backup crons (Postgres + TrajectDB) scheduled and tested with restore dry-run
- [ ] Docker daemon and host OS get security patches on a known cadence
- [ ] The rest of the [production checklist](https://docs.futureagi.com/docs/self-hosting/production/checklist) holds: `ENV_TYPE=production`, public URLs, locked-down origins, email or share-by-link invites
- [ ] `OSS_RETURN_PASSWORD_RESET_LINK` is unset or `false`
- [ ] Telemetry decided: off by default (`FUTURE_AGI_TELEMETRY_DISABLED=true`), or explicitly opt in with `FUTURE_AGI_ANALYTICS=true` ([what is sent](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry))

### Passkeys / WebAuthn

Passkey registration derives `WEBAUTHN_ORIGIN` from `WEBAUTHN_ORIGIN`, `FRONTEND_BASE_URL`, `FRONTEND_URL`, `APP_URL`, or defaults to `http://localhost:3000` (with RP ID derived from the hostname). If the UI is accessed through an additional reverse-proxy origin (such as `http://localhost:3080`), add it to `WEBAUTHN_ALLOWED_ORIGINS`.

### External object-storage bucket privacy

When using an external S3-compatible bucket instead of the bundled MinIO store, keep these object prefixes private (deny anonymous reads): `agent-fix/`, `harness-sources/`, `code-archives/`, `harness-conversations/`, `falcon-ai/`, `agent-contracts/`, `harness-environments/`, `harness-suites/`, `harness-authoring/`, `harness-sealed/`, `harness-assembled/`, `harness-bundles/`, `harness-bundle-uploads/`, `harness-releases/`, `harness-diagnostics/`, `environment-source-imports/`, `environment-source-snapshots/`, `harness-design-documents/`, `harness-trial-media/`, `knowledge-base/`, `rl-logs/`, `compare/`, and `environment-contracts/`.

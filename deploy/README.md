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
only missing ones. Catalog reader/writer passwords, all eight reviewed
application/collector/runner/checker image versions and the Omega Hub's runner
host (see [Omega Hub](#omega-hub)) must be supplied explicitly.
For retained data with a missing environment file, restore the original configuration
instead of generating new application or catalog credentials.

```bash
./deploy/setup.sh --skip-up
```

After the initialization prerequisite below has been independently satisfied:

```bash
./deploy/setup.sh --confirm-initialized
```

`--confirm-initialized` is an operator acknowledgement, not proof of initialization.
The existing check-only startup jobs still validate the actual schema/mirror state.
`--non-interactive` preserves an existing file; for a new one it requires explicit
`BASE_URL`, `FRONTEND_URL`, `VITE_HOST_API`, all image versions listed below and both catalog-password
inputs. Missing required input or closed stdin fails instead of looping. Optional
provider-key prompts disable terminal echo; supplied provider keys are preserved. Supply
secrets through a protected environment/file, not command-line arguments or logs.
New prompted values are single-line; existing operator-managed dotenv files are
validated by Compose without being shell-sourced or rewritten.
Setup clears ambient application/catalog/provider secret and credential-path
overrides before Compose reads the file, so an export cannot silently replace an
installed credential. New supplied values are saved with Compose-safe quoting
(including dollar signs, quotes and trailing backslashes). Update
missing entries explicitly with the existing values; do not regenerate the file.

Manual flow (only after the same prerequisite; do not copy over an existing file):

```bash
cp deploy/.env.production.example deploy/.env.production
# fill in REQUIRED values; use the installed credentials for retained data
docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml config --quiet
docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml pull
docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml up -d --no-build --wait --wait-timeout 1200
```

Set `BASE_URL` to the API's public HTTPS address, for example `BASE_URL=https://api.example.com`. The backend uses it to build sign-in callbacks. An HTTP callback points the browser away from the HTTPS API, and the browser won't send Secure cookies over HTTP. On an existing installation, add `BASE_URL` to `deploy/.env.production` before upgrading; keep the rest of the file. If a required value is unset or empty, `docker compose config` names it and exits before any service starts.

To run the Omega Hub, set `COMPOSE_PROFILES=hub` in `deploy/.env.production` (a new file from
`deploy/setup.sh` already has it), and add `-f deploy/docker-compose.production.hub.yml` right
after `-f deploy/docker-compose.production.yml` to every production Compose command in this
guide, `$COMPOSE` included. Without `COMPOSE_PROFILES=hub` the Hub is off, no Hub service runs
and the Hub's settings are not needed; see [Omega Hub](#omega-hub).

## Prerequisites

- Docker Engine 24.0+ and Docker Compose v2.24+, except v2.24.1 (it rejects the
  production overlay) and, for `bin/update`, v2.25.0
- A reverse proxy that terminates TLS in front of the frontend (Caddy / nginx / Traefik / ALB)
- (Optional) Managed Postgres and S3-compatible object store if you don't want the bundled `postgres` / `minio` containers
- 4+ vCPU and 12–16 GB RAM on the host (ClickHouse and the worker each hold ~1 GB); the stack boots in 6 GB, which is enough for a smoke test only

### Required initialization boundary

Production is **check-only**, not a fresh-database installer. Before boot, a
separately approved initialization/upgrade must have established current PostgreSQL
migrations, native ClickHouse objects, the two isolated observed indexes and their
reader/writer grants, and compatible PeerDB namespace/peers/mirrors. All source and
native database routing must match. See [the native bootstrap contract](../fi-collector/PROPERTY_CATALOG_OSS.md).

The overlay runs `migrate --check --noinput`, observed-index `--check`, and native/
CDC/PeerDB checks without `--apply`. Missing or incompatible state must block boot;
a compatible in-progress snapshot has a bounded readiness wait. Neither setup nor
this guide runs initialization, replaces mirrors, rewrites sources, or grants
migration authority. Do not remove these guards or run the mutating root-only
Compose stack as a production workaround. Retain partial state after a failed check
and review the exact failed job before explicitly resuming.

### Performing that initialization (first install)

The prohibition above is on using the mutating root stack as a _workaround_ — on
letting `up` apply schema implicitly. It is not a prohibition on initializing at
all. A first install has to run these jobs once, deliberately, one at a time,
reviewing each before the next.

Run them against the production env file, overriding only the command so each job
applies instead of checking. `run --rm` starts the named job and any required
dependencies that are not already satisfied; it does not bring up the application.

```bash
cd <repo root>
COMPOSE="docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml"
# With the Omega Hub on (COMPOSE_PROFILES lists hub), add
# -f deploy/docker-compose.production.hub.yml at the end of COMPOSE.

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
$COMPOSE run --rm \
  -e SERVICE_TYPE=bootstrap \
  -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false \
  --entrypoint bash postgres-schema-bootstrap ./entrypoint.sh

# 2. Native ClickHouse objects.
$COMPOSE run --rm clickhouse-native-bootstrap --phase native --apply

# 3. PeerDB Temporal namespace, then peers and mirrors. peerdb-server creates
#    PeerDB's own catalog tables when it starts, and `run --rm peerdb-init`
#    does not start it: start it first and wait for its `peers` table, or
#    peerdb-init stops with "PeerDB inventory request failed" (relation
#    "peers" does not exist).
$COMPOSE run --rm peerdb-temporal-init --apply
$COMPOSE up -d --no-build peerdb-server
until $COMPOSE exec -T peerdb-catalog psql -U postgres -tAc \
  "select 1 from information_schema.tables where table_name = 'peers'" | grep -q 1; do sleep 3; done
$COMPOSE run --rm peerdb-init --apply

# 4. CDC-derived objects, once the mirrors above report ready.
$COMPOSE run --rm clickhouse-cdc-bootstrap \
  --phase cdc --apply --wait-for-mirrors --timeout 900

# 5. The two observed indexes and their reader/writer grants.
#    This job takes no --apply flag: the script provisions when given NO
#    arguments and only validates when given --check, and the production
#    overlay pins it to --check. Clearing the command is what makes it apply.
#    It CREATEs a database, tables and two roles, so it needs an administrative
#    ClickHouse login -- the overlay's own CLICKHOUSE_USER is the read-only
#    observed_catalog_reader and cannot provision. Supply your admin credential:
$COMPOSE run --rm \
  -e CLICKHOUSE_USER=<clickhouse admin user> \
  -e CLICKHOUSE_PASSWORD=<clickhouse admin password> \
  --entrypoint /bin/sh property-catalog-clickhouse-bootstrap \
  /bootstrap/bootstrap_clickhouse.sh

# 6. The Metrics ClickHouse schema (packaged files 009, 011 and 028-038).
#    Only while METRICS_ENABLED=1; with it off this exits without a change.
#    Run it again whenever you turn Metrics on. The overlay's advisory --check
#    only logs a missing schema: the product starts, and Metrics answers
#    metric_schema_not_installed until this ran. Each file has a receipt, so a
#    rerun applies only what is missing.
$COMPOSE run --rm metrics-schema-bootstrap --apply
```

The writer and reader passwords this step installs come from
`PROPERTY_CATALOG_CONSUMER_PASSWORD` and `PROPERTY_CATALOG_API_PASSWORD` in your
env file. They are installed once and never rotated by setup, so for a retained
installation reuse the exact values already in place rather than generating new
ones.

Order matters: PostgreSQL migrations, then native ClickHouse tables, then the
PeerDB snapshot/CDC pair, then the observed indexes. Step 4 depends on step 3's
mirrors existing, which is why it waits rather than assuming.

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

A retained legacy span mirror from an older `--distributed` install is inspected but
left untouched. Its source/destination identity, mapping and health must still
pass validation; upgrading does not require deleting that mirror or its data.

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
do not probe source spans, infer coverage from the oldest observation, or require
an arrival-time index. Actual catalog read failures still return errors.

Run the span backfill for each project over your retention window before you rely
on the new pickers.

The backfill binary does not reuse the collector's own ClickHouse or PostgreSQL
settings. It reads its span source from `FI_OBSERVED_BACKFILL_CH_*` and verifies
project ownership through `FI_PG_DSN`, and it refuses to start if either is
missing. It also writes its resume checkpoint to a path you supply, and the
collector image runs with a read-only root filesystem, so that path must be a
writable mount that survives `--rm`.

```bash
# Durable, survives --rm, and owned by the image's runtime user (nonroot, uid
# 65532): a root-owned directory is not writable from inside the container.
sudo install -d -o 65532 -g 65532 -m 0750 /var/lib/futureagi/backfill

docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  run --rm \
  -v /var/lib/futureagi/backfill:/backfill \
  -e FI_OBSERVED_BACKFILL_CH_URL=http://clickhouse:8123 \
  -e FI_OBSERVED_BACKFILL_CH_DATABASE=<the native span database, e.g. $CH25_DATABASE> \
  -e FI_OBSERVED_BACKFILL_CH_USERNAME=<a read-only ClickHouse user on that database> \
  -e FI_OBSERVED_BACKFILL_CH_PASSWORD=<its password> \
  -e FI_PG_DSN="postgres://<pg user>:<pg password>@postgres:5432/<pg db>?sslmode=disable" \
  --entrypoint /usr/local/bin/fi-observed-catalog-backfill fi-collector \
  --source spans \
  --project <project uuid> \
  --since  <RFC3339, e.g. the oldest span you intend to keep filterable> \
  --until  <RFC3339, now> \
  --checkpoint /backfill/<project uuid>.json \
  --apply
```

With the Omega Hub on, add `-f deploy/docker-compose.production.hub.yml` after
`-f deploy/docker-compose.production.yml` in that command.

The source credential only ever runs one bounded `SELECT` per page against the
span table, so give it a read-only login rather than the writer. Kafka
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

A fresh install needs none of this: there is no history to recover.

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
# Pepper of the keyed hash that stores API secrets; the backend and fi-collector
# read the same value. Never change it once keys exist.
FI_API_SECRET_PEPPER=$(openssl rand -hex 32)
AGENTCC_INTERNAL_API_KEY=$(openssl rand -hex 32)
AGENTCC_ADMIN_TOKEN=$(openssl rand -hex 32)
# Shared by the gateway and the backend: the gateway sends its request logs
# with it, and the backend records only batches that carry it.
AGENTCC_WEBHOOK_SECRET=$(openssl rand -hex 32)
PG_PASSWORD=$(openssl rand -hex 16)
MINIO_ROOT_PASSWORD=$(openssl rand -hex 16)
# Fernet key: encrypts every organization's system API key and the integration
# credentials stored in Postgres. Required: the app refuses to start without it.
INTEGRATION_ENCRYPTION_KEY=$(python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())")
```

For a new installation, paste each into `deploy/.env.production` (`setup.sh`
generates all of them). For retained installations, reuse the original values:
a new `INTEGRATION_ENCRYPTION_KEY` cannot decrypt what the old one encrypted, and
a new `FI_API_SECRET_PEPPER` makes every API key fail. Also supply
`PROPERTY_CATALOG_API_PASSWORD` and `PROPERTY_CATALOG_CONSUMER_PASSWORD` matching
the separately provisioned `observed_catalog_reader`/`observed_catalog_writer`.
Setup never generates or rotates catalog passwords; changing an env value does not
change an installed ClickHouse user's password.

Upgrading a retained installation to a release that stores API secrets as a
keyed hash: add `FI_API_SECRET_PEPPER` (new) and, if it is still empty,
`INTEGRATION_ENCRYPTION_KEY` to `deploy/.env.production` before pulling the new
images. Generating the encryption key is safe only while it is empty: with this
overlay's `ENV_TYPE=production` nothing can have been encrypted without it.
Without either value, `compose config` (and `setup.sh`) names the missing
variable, and the app refuses to start.

The catalog consumer detects table topology automatically; no quorum env setting
is needed. Plain `AggregatingMergeTree` tables need only their existing table
grants. For `ReplicatedAggregatingMergeTree`, also grant the writer these metadata
columns (use your actual writer name):

```sql
GRANT SELECT(database, table, total_replicas) ON system.replicas TO observed_catalog_writer;
```

Apply that grant on each replica when users are managed locally. It grants no
access to source spans. The ClickHouse endpoint must route to the same replication
group, with consistent catalog engines on every endpoint. Pause catalog writes
while changing that topology. Single replicas use synchronous local inserts;
multiple replicas retain automatic majority quorum. An unreadable or unsupported
topology stops the consumer without committing the Kafka record.

## 2. Pin a release

Each image is independently versioned. Include the collector release in `.env.production`:

| Variable                    | Image                                                                            |
| --------------------------- | -------------------------------------------------------------------------------- |
| `FUTURE_AGI_VERSION`        | `futureagi/future-agi` (backend + worker)                                        |
| `FRONTEND_VERSION`          | `futureagi/frontend`                                                             |
| `FI_COLLECTOR_VERSION`      | `futureagi/fi-collector` (collector, consumer and packaged backfill)             |
| `AGENTCC_GATEWAY_VERSION`   | `futureagi/agentcc-gateway`                                                      |
| `SERVING_VERSION`           | `futureagi/serving` (CPU; `<version>-gpu` is the CUDA build, amd64 only)         |
| `CODE_EXECUTOR_VERSION`     | `futureagi/code-executor`                                                        |
| `SIMULATION_RUNNER_VERSION` | `futureagi/future-agi-simulation-runner` (separate SDK worker image)             |
| `OMEGA_HUB_CHECKER_VERSION` | `futureagi/omega-hub-checker` (the Omega Hub's checker, [Omega Hub](#omega-hub)) |
| `OMEGA_HUB_RUNNER_IMAGE`    | the image uploads run in, a full reference pinned by digest (not a tag)          |

Use reviewed release tags and record their verified registry digests, source SHAs
and CPU architecture manifests; a version-looking tag alone is not immutable proof.
Releases publish every image for `linux/amd64` and `linux/arm64` (built natively)
except the `-gpu` serving variant. The serving image runs PyTorch on the CPU; on
GPU nodes pin `SERVING_VERSION=<version>-gpu` and reserve the GPU for the service.
`FUTURE_AGI_VERSION` names the default, feature-complete backend
(`futureagi/future-agi:<version>`: Debian's ffmpeg, git, the Vertex AI and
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

`CODE_EXECUTOR_VERSION` is required here, so this overlay always runs the
code executor by the tag you set. The digest that `docker-compose.distributed.yml`
uses by default (`deploy/code-executor-image.json`,
[INSTALLATION.md](../INSTALLATION.md#code-executor-image-pin)) applies only
when the variable is empty. To run the executor by digest, name the digest in
an extra Compose file, as for the other images.

From this release, upgrade the gateway first: `AGENTCC_GATEWAY_VERSION` must be
at this release (or later) before `FUTURE_AGI_VERSION` is. The backend calls Jev
evaluators through the gateway's `/v1/systemone`; an older gateway answers 404,
which every Jev eval reports as a final `JEV_PROVIDER_ERROR`. A newer gateway
with an older backend is fine.

The existing `FI_OBSERVED_CATALOG_MAX_KEYS_PER_SPAN` (default 128) and
`FI_OBSERVED_CATALOG_MAX_ARRAY_MEMBERS_PER_SPAN` (default 256) apply equally to
the collector and the packaged backfill invoked through the consumer service.
Set the same reviewed values in this env file; do not override them independently
for a repair run. These are extraction budgets, not tenant/activation settings.

## 3. Boot

```bash
docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  pull
docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  up -d --no-build --wait --wait-timeout 1200
```

With the Omega Hub on, add `-f deploy/docker-compose.production.hub.yml` after
`-f deploy/docker-compose.production.yml` in both commands.

**Code executor confinement.** The overlay keeps the executor settings of
`docker-compose.distributed.yml`:

- it is not privileged;
- seccomp uses `deploy/seccomp/fa-code-executor.json`. Compose reads that file
  from the checkout when it creates the container, so nothing is installed
  on the host for it;
- AppArmor uses the profile `fa-code-executor`, which must already be loaded
  on the Docker host if AppArmor is on there. Otherwise Docker cannot start
  the container.

Load the profile once, before the first boot:

```bash
sudo install -m 0644 deploy/apparmor/fa-code-executor /etc/apparmor.d/fa-code-executor
sudo apparmor_parser -r /etc/apparmor.d/fa-code-executor
```

The enforcing profile has not yet been qualified on a live host. The opt-outs
go in `deploy/.env.production`:

- `CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor-relaxed`: load
  `deploy/apparmor/fa-code-executor-relaxed` the same way first;
- `CODE_EXECUTOR_APPARMOR_PROFILE=unconfined`;
- `CODE_EXECUTOR_SECCOMP_PROFILE=unconfined`.

[`seccomp/README.md`](seccomp/README.md) lists what each profile allows and
why.

Verify:

```bash
docker compose ps
curl -fsS http://localhost:3000/ > /dev/null && echo "frontend ok"
curl -fsS http://localhost:8000/health/ > /dev/null && echo "backend ok"
```

## Omega Hub

The Omega Hub is the registry of agents, tools and skills that people publish
and install with `omega hub add`. It runs in the backend; the `hub-checker`
service checks every upload, and a maintainer approves it before anyone else
can see it. Each upload's keyless test and demo run with the network off in a
container of the runner image on a **dedicated runner host**: a VM of its own
whose Docker runs containers on gVisor and accepts only mutual-TLS clients
([deploy/hub-runner](hub-runner/README.md)). The checker holds only its token
and that host's client certificate: no database, storage or provider
credential, and never this host's Docker.

**To run the Hub in production, set `COMPOSE_PROFILES=hub` in
`deploy/.env.production`** (a new file from `deploy/setup.sh` already has it).
That turns the Hub on in the backend and selects the Hub's production file,
`deploy/docker-compose.production.hub.yml`, with its settings and the checker:
it goes right after `deploy/docker-compose.production.yml`, and `deploy/setup.sh`
and `bin/update --production` add it themselves. With that file Compose refuses
to start without the Hub's settings. Without `COMPOSE_PROFILES=hub` the Hub is
off: no Hub service runs, and uploads are refused even when the file holds a
checker token. No runner daemon runs on the app host either way.

What a web upload goes through: **received** (the backend stores it and queues
a check) → **checking** (the checker claimed it) → **in review** (it passed;
only its publisher and the maintainers can see it) or **checks failed** →
**approved** by a maintainer → listed and installable.

### 1. The runner host

Set it up with [deploy/hub-runner/README.md](hub-runner/README.md): its own VM,
gVisor as the only runtime, inbound TCP 2376 from this host only, outbound only
to your registry. Put its client certificate (`ca.pem`, `cert.pem`, `key.pem`)
in a directory on this host readable by the checker only, and load or push the
runner image (the release manifest's `runtimes.hubRunner`) there. Then set:

| Variable                                        | Value                                                                                   |
| ----------------------------------------------- | --------------------------------------------------------------------------------------- |
| `COMPOSE_PROFILES`                              | `hub` (add other profiles after a comma, e.g. `hub,full`); without it the Hub is off    |
| `OMEGA_HUB_CHECKER_TOKEN`                       | 32+ random bytes (`deploy/setup.sh` generates it); the backend and the checker share it |
| `OMEGA_HUB_CHECKER_VERSION`                     | the reviewed `futureagi/omega-hub-checker` release                                      |
| `OMEGA_HUB_RUNNER_IMAGE`                        | the runner image by digest, `<repository>@sha256:<digest>`                              |
| `OMEGA_HUB_RUNNER_DOCKER_HOST`                  | `tcp://<runner host>:2376`                                                              |
| `OMEGA_HUB_RUNNER_TLS_DIR`                      | the directory with the client certificate                                               |
| `OMEGA_HUB_APP_URL`, `OMEGA_HUB_PUBLIC_API_URL` | `<FRONTEND_URL>/dashboard/hub`, `<VITE_HOST_API>/omega-hub/v1`                          |

The checker's entrypoint refuses to start (and `up --wait` fails) unless that
daemon answers over TLS, its default runtime is gVisor, a container of the
runner image really sees gVisor's kernel, and the image is there or can be
pulled.

### 2. The maintainers

Nothing is listed until a maintainer approves it, and only Admins and Owners of
one organisation can be maintainers:

```bash
COMPOSE="docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml \
  -f deploy/docker-compose.production.hub.yml"
# 1. Each maintainer signs up in the UI; one of them creates the maintainers'
#    organisation and invites the other as Admin.
# 2. Its id goes into deploy/.env.production as OMEGA_HUB_MAINTAINER_ORG_ID,
#    and the backend and workers restart with it:
$COMPOSE up -d --no-build backend worker
# 3. Grant each one; the audit log records who granted it (--by, an existing user).
#    It prints "is a maintainer now = True" once they are Admin or Owner there:
$COMPOSE exec backend python manage.py omega_hub_maintainer grant \
  --email maintainer-a@example.com --by maintainer-a@example.com
$COMPOSE exec backend python manage.py omega_hub_maintainer grant \
  --email maintainer-b@example.com --by maintainer-a@example.com
```

Behind a reverse proxy, also set `OMEGA_HUB_TRUSTED_PROXY_DEPTH=1` (or
`OMEGA_HUB_CLIENT_IP_HEADER`), so the Hub's throttles see each client.

### 3. Turning it on

The Hub is one of the Omega products under controlled rollout. Set
`VITE_OMEGA_CONSOLE=1` on the frontend, then admit organisations; every change
names a staff operator holding `omega_rollout.operate_rollout`:

```bash
$COMPOSE exec backend python manage.py omega_rollout stage hub S0 --actor ops@example.com --reason "first install"
$COMPOSE exec backend python manage.py omega_rollout allow hub --org <organisation id> --cohort staff \
  --actor ops@example.com --reason "first publishers"
$COMPOSE exec backend python manage.py omega_rollout status
```

A product no organisation is admitted to stays hidden, and `kill hub` pauses
it (submissions, reviews and the checker's claims stop; browsing keeps working).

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

In both shapes, the backend's port 8000 listens on `127.0.0.1` only (`BACKEND_BIND`, default `127.0.0.1`): run the TLS proxy on the Docker host, or set `BACKEND_BIND` to the host address a proxy elsewhere connects to. `BACKEND_BIND=0.0.0.0` publishes the API, around the proxy, to everyone who can reach the host.

In both shapes, passkeys belong to the UI's public address. With `WEBAUTHN_RP_ID` and `WEBAUTHN_ORIGIN` unset, the backend takes them from `FRONTEND_URL` (else `APP_URL`): for `https://app.example.com` the passkey domain is `app.example.com` and the expected origin `https://app.example.com`, never the API's address. Set those two variables only to override that. Write `FRONTEND_URL` as a full `https://` URL. A missing or `localhost` URL keeps the local defaults (`localhost`, `http://localhost:3031`). Passkeys added while the UI was on `localhost` do not work on the public address; register them again there.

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
and the frontend's nginx master reads its key as root before it starts the
workers. Both images expect a key readable by its owner and at most also by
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
      - "443:443"
    volumes:
      - ./certs/dashboard:/run/futureagi-tls:ro
    environment:
      FRONTEND_HTTP_ENABLED: "true"
      FRONTEND_HTTP_PORT: "80"
      FRONTEND_TLS_ENABLED: "true"
      FRONTEND_TLS_PORT: "443"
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

Run `docker compose -f docker-compose.distributed.yml -f docker-compose.native-tls.yml up -d`
from the repository root. The existing Compose ports still publish HTTP; to
remove them later, use a dedicated override that replaces the `ports` list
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
| `/tmp` | the entrypoint, on every start: `/tmp/futureagi-nginx/listen.conf` holds the HTTP and HTTPS `listen` directives | tmpfs |
| `/var/cache/nginx` | nginx temporary files | tmpfs |
| `/run` | `nginx.pid` | tmpfs |
| `/usr/share/nginx/html/config.js` | the entrypoint, on every start: the browser settings (`VITE_*`) | a writable bind mount of that one file; a mount over `/usr/share/nginx/html` would hide the app |

```yaml
# docker-compose.read-only.yml, next to docker-compose.distributed.yml
services:
  frontend:
    read_only: true
    tmpfs:
      - /tmp
      - /var/cache/nginx
      - /run
    volumes:
      - ./frontend-runtime/config.js:/usr/share/nginx/html/config.js
```

Create the file before the first start (`mkdir -p frontend-runtime && touch
frontend-runtime/config.js`): for a missing source Docker creates a directory
instead. For HTTPS, add the certificate directory mount and `FRONTEND_TLS_*`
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

### Omega gateway

This overlay runs no Omega gateway, and nothing in it needs one. You need it
only to use Omega EE through this install: set it up as
[Omega gateway (optional)](../INSTALLATION.md#omega-gateway-optional) in
INSTALLATION.md says (cloud mode on a server, with
`OMEGA_GATEWAY_BASE_PATH=/omega/api`), then add a route for `/omega/api/*` to
your proxy, ahead of the frontend, that keeps the path unchanged, does not
buffer responses (event streams) and writes no query strings to its access log
(terminal channel tokens travel in the URL). Caddy: the two `handle` blocks
of the INSTALLATION.md example, with your gateway's address. nginx: a
`location /omega/api/` with `proxy_buffering off` and an `access_log` whose
format uses `$uri`, not `$request` (the default `combined` format logs the
query string).

Check the gateway directly, then through the proxy:

```bash
curl -sS http://<gateway host:port>/omega/api/healthz    # {"live":true}: the gateway runs
curl -sS https://app.example.com/omega/api/healthz       # {"live":true}: the route reaches it
```

`{"live":false}` through the proxy is the frontend's own answer: the route is
missing or comes after `/`.

## Backups

### Postgres

```bash
# nightly cron
0 2 * * * docker compose exec -T postgres \
  pg_dump -U futureagi futureagi | gzip > /backups/pg-$(date +\%F).sql.gz
```

Restore:

```bash
gunzip < pg-2026-05-07.sql.gz | docker compose exec -T postgres psql -U futureagi futureagi
```

### ClickHouse

Holds traces, evals, analytics — also irreplaceable. Use `clickhouse-backup` (recommended) or a per-table dump:

```bash
# Per-table dump (simple, blocks reads briefly)
docker compose exec -T clickhouse clickhouse-client \
  --query "BACKUP DATABASE default TO File('/var/lib/clickhouse/backups/$(date +%F)')"
```

For incremental backups to S3, see [`clickhouse-backup`](https://github.com/Altinity/clickhouse-backup).

### MinIO

For internal MinIO, configure `mc mirror` to an off-host bucket, or replace the bundled `minio` service with managed S3 (set `STORAGE_BACKEND=s3` and supply AWS creds).

## Upgrades

> Upgrading onto this release from one without the observed catalog is not just an
> image bump: read [Upgrading an existing install: backfill before you cut over](#upgrading-an-existing-install-backfill-before-you-cut-over)
> first, or every custom-attribute picker is empty for all history until you backfill.

> Upgrading onto the release that stores API secrets as a keyed hash: add
> `FI_API_SECRET_PEPPER` and, if it is empty, `INTEGRATION_ENCRYPTION_KEY` to
> `deploy/.env.production` first ([1. Generate secrets](#1-generate-secrets)).
> Upgrade fi-collector before the backend: a collector of the previous release
> refuses every key the new backend has sealed. Afterwards,
> `docker compose ... exec backend python manage.py api_secrets status` must exit 0
> (no API secret left in plaintext).

> **Temporal upgrade runbook (`temporalio==1.35.0`):** backend and worker images
> pin `temporalio==1.35.0`, and Compose stacks run a single digest-pinned
> `temporalio/auto-setup` release (>= `1.29.7`). Before upgrading across a
> Temporal SDK or server bump, follow the
> [Temporal upgrade runbook](../docs/ops/temporal-upgrade-runbook.md): verify
> workflow replay, pause Temporal schedules (`register_temporal_schedules
> --pause`), drain workers, back up Temporal persistence, bring up the target
> Temporal server before workers, and unpause schedules after rollout.

### Upgrading a production install

The overlay's bootstrap jobs only check the schema, so a release's
initialization jobs have to run on the **new** images before those images
start. The jobs take their images from the pins in `deploy/.env.production`,
so the order is: check out the release, pin it, pull, initialize, start.

If your `deploy/.env.production` predates the required `BASE_URL`, add it first
(`BASE_URL=https://<api-host>`, the public HTTPS address of the API): Compose
refuses to start the production overlay without it.

```bash
COMPOSE="docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml"
# With the Omega Hub on (COMPOSE_PROFILES lists hub), add
# -f deploy/docker-compose.production.hub.yml at the end of COMPOSE.

git fetch --tags && git checkout vX.Y.Z
# bump the relevant version variable(s) in deploy/.env.production
# (FUTURE_AGI_VERSION / FRONTEND_VERSION / FI_COLLECTOR_VERSION / AGENTCC_GATEWAY_VERSION /
#  SERVING_VERSION / CODE_EXECUTOR_VERSION / SIMULATION_RUNNER_VERSION /
#  OMEGA_HUB_CHECKER_VERSION); review OMEGA_HUB_RUNNER_IMAGE separately by digest
# AGENTCC_GATEWAY_VERSION first, then FUTURE_AGI_VERSION (see "2. Pin a release")
$COMPOSE pull
# run the release's initialization jobs: the commands of "Performing that
# initialization" above that its release notes call for (every release with
# database migrations needs step 1); `run --rm` may also start required
# dependencies, but not the application
$COMPOSE up -d --no-build --wait --wait-timeout 1200
```

Do not run `up` (or `deploy/setup.sh`) between the pin and the initialization:
it would start the new images on the old schema, and the check-only bootstrap
job stops it.

Only use a separately rehearsed, compatible predecessor for rollback; restore its
exact image/configuration receipt after approval. Changing tags alone does not
undo schema/mirror changes or establish a healthy recovery. Preserve old data,
topics, volumes and obsolete workloads until their explicit retirement is approved.

### Signed updates with bin/update

**This is a manual upgrade flow, not automatic apply.** One-time
[automatic-update setup](update/README.md#automatic-updates-standalone) supports
only the qualified base Standalone layout. Production and Distributed upgrades
remain operator-run; Helm uses its [own upgrade flow](helm/futureagi/README.md#upgrading).
For a production install, make sure `deploy/.env.production` sets `BASE_URL` to the
public HTTPS address of the API before you upgrade; the production overlay requires it.

`./bin/update --production` updates the seven managed version keys with a
signed release, in two steps around your initialization jobs. `apply --stage`
runs your backup hook, changes only those keys in `deploy/.env.production`,
pulls the managed Future AGI images and verifies their digests against the
release's signed manifest, and restarts nothing. Other service images are
outside that digest check. You then run the release's initialization jobs
exactly as above; they use the staged, verified images. `apply` then starts
the stack with the same `--env-file`, compose files and
`up -d --no-build --wait` as above, with the file authoritative over shell
exports. With the Omega Hub on (`COMPOSE_PROFILES` lists `hub`) it adds
`-f deploy/docker-compose.production.hub.yml` after the production overlay
itself; Hub operators add it the same way to the Compose commands they run by
hand. A Hub stack started before the Hub's settings moved to that file is
refused until it has been started once with it: run the printed
`... up -d --no-build --wait` with the hub file, or re-run `deploy/setup.sh`. Check out the release tag first: bin/update refuses to start new
images with another release's compose files.

The seven keys are `FUTURE_AGI_VERSION`, `FRONTEND_VERSION`,
`FI_COLLECTOR_VERSION`, `AGENTCC_GATEWAY_VERSION`, `SERVING_VERSION`,
`CODE_EXECUTOR_VERSION` and `SIMULATION_RUNNER_VERSION`. It does not update
`OMEGA_HUB_CHECKER_VERSION` or `OMEGA_HUB_RUNNER_IMAGE`; review and update
those separately when the release requires it, keeping the runner image
pinned by digest.

```bash
git fetch --tags && git checkout vX.Y.Z
./bin/update --production check
./bin/update --production apply --stage
# the release's initialization jobs, run with the Compose command apply --stage
# prints (this install's env file and compose files), as above
./bin/update --production apply
```

For a fresh production update whose manifest sets `migration.requires_bootstrap`,
plain `apply` is refused before the backup; use `apply --stage` first.
Without that flag, plain `apply` can proceed directly to rollout.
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
docker compose --env-file deploy/.env.production \
  -f docker-compose.distributed.yml -f deploy/docker-compose.production.yml up -d --no-build --remove-orphans
docker volume rm futureagi_rabbitmq-data
# Only on installs that ran v1.41.1 or earlier:
docker volume rm futureagi_property-catalog-sequencer-data
```

With the Omega Hub on, add `-f deploy/docker-compose.production.hub.yml` after
`-f deploy/docker-compose.production.yml` in the `up` command, or `--remove-orphans`
removes the Hub's checker too.

## Resource sizing

| Service         | RAM        | CPU           |
| --------------- | ---------- | ------------- |
| backend         | 1–2 GB     | 1–2 cores     |
| worker          | 1 GB       | 1 core        |
| agentcc-gateway | 256 MB     | 0.5 core      |
| serving         | 512 MB     | 0.5 core      |
| code-executor   | 1 GB (cap) | 2 cores (cap) |
| postgres        | 1–2 GB     | 1 core        |
| clickhouse      | 2–4 GB     | 2 cores       |
| redis           | 256 MB     | 0.5 core      |
| minio           | 512 MB     | 0.5 core      |
| temporal        | 512 MB     | 0.5 core      |
| **total**       | **~10 GB** | **~10 cores** |

## Pre-flight checklist

- [ ] `SECRET_KEY`, `FI_API_SECRET_PEPPER`, `AGENTCC_INTERNAL_API_KEY`, `AGENTCC_ADMIN_TOKEN` are 32+ random bytes
- [ ] `INTEGRATION_ENCRYPTION_KEY` is a Fernet key (32 random bytes, URL-safe base64), kept from the original install on retained data
- [ ] `PG_PASSWORD`, `MINIO_ROOT_PASSWORD` set to non-default values
- [ ] Both catalog passwords match the provisioned identities; retained credentials were not rotated
- [ ] Check-only initialization prerequisite independently verified; no implicit production migrations or mirror repair
- [ ] MCP shared-static revision rollout coordinated across gateway, Django and workers: reviewed `prism` migration 0063 complete, all gateway replicas upgraded before new Django pushes, active org configs refreshed with nonzero revisions, and each serving replica uses the revision-capable resolver plus the same Redis authority. Account for the temporary fail-closed mixed-version interval; never roll back one component alone or discard revision/pending state. See [W4 rollout and rollback requirements](../docs/gateway/release-notes.md#w4-shared-credential-rollout-gateway-and-django-together).
- [ ] At that coordinated deploy, register `agentcc-mcp-shared-evictions-retry` (every minute, at most 20 slots / 3 per org / 60-second start budget, no-op without obligations); verify unsupported `501 revision_revocation_unsupported` responses retain pending obligations and a later capable purge clears them. Registration is unpaused; no feature/account is enabled by the retry. Hosted multi-replica revoke/disconnect acceptance is independently recorded.
- [ ] Backend/workers/frontend and collector/consumer/backfill have matching source, registry digest and architecture receipts; `FI_COLLECTOR_VERSION` is explicit (not `local`/`latest`); remaining image versions are pinned
- [ ] `FRONTEND_URL` matches the public URL behind your reverse proxy, and `APP_URL` is the same URL (invite and password-reset links; unset, they point at `localhost:3000`)
- [ ] `BASE_URL` is the full public HTTPS address of the API; `VITE_HOST_API` matches it or uses `/api` if the proxy routes by path
- [ ] Backend CORS allows the frontend origin (split-domain only)
- [ ] Reverse proxy terminates TLS; frontend container is not exposed publicly on port 3000
- [ ] `code-executor` is running and reachable from the backend and workers; `CODE_EXECUTOR_LOCAL_FALLBACK` is unset or `false`
- [ ] Where AppArmor is on, the Docker host has loaded `fa-code-executor` (`sudo grep fa-code-executor /sys/kernel/security/apparmor/profiles` prints `(enforce)`), or `.env.production` names a documented opt-out on purpose; `docker inspect` of `code-executor` shows `Privileged: false` and a seccomp profile in `SecurityOpt`
- [ ] `hub-checker` is running: its log says the runner host's default runtime is `runsc` and a runner container sees gVisor; the runner host is its own VM, firewalled to this host on 2376 and to your registry outbound ([Omega Hub](#omega-hub))
- [ ] `OMEGA_HUB_MAINTAINER_ORG_ID` is set and `omega_hub_maintainer grant` said `is a maintainer now = True` for each maintainer; `OMEGA_HUB_TRUSTED_PROXY_DEPTH` matches your proxies
- [ ] Postgres, ClickHouse, MinIO data volumes are on persistent storage
- [ ] Backup crons (Postgres + ClickHouse) scheduled and tested with restore dry-run
- [ ] Docker daemon and host OS get security patches on a known cadence
- [ ] The rest of the [production checklist](https://docs.futureagi.com/docs/self-hosting/production/checklist) holds: `ENV_TYPE=production`, public URLs, locked-down origins, email or share-by-link invites
- [ ] `OSS_RETURN_PASSWORD_RESET_LINK` is unset or `false`
- [ ] Telemetry decided: left on, or `FUTURE_AGI_TELEMETRY_DISABLED=true` (sends no deployment telemetry to Future AGI; [what is sent](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry))

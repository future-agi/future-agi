# Observed attributes in OSS and local development

The Distributed stack (`docker-compose.distributed.yml`) runs one Kafka
observation topic and one consumer:

`fi-collector → futureagi.observed-attributes.v1 → fi-property-catalog-consumer`

The consumer writes `observed_attribute_keys` and `observed_attribute_values`
in the isolated `property_catalog` ClickHouse database. Standalone
(`docker-compose.yml`) and the Helm chart have no Kafka: their collector runs
with `FI_OBSERVED_CATALOG_MODE=direct` and replays its spool straight into the
same two tables with the consumer's sink, as the same writer user:

`fi-collector → local spool → observed_attribute_keys/values`

Extraction, limits, the spool, the row contract and the min/max duplicate
semantics are shared. Direct replay merges up to 1000 spooled rows into one
write per table instead of one per record; a spool file is removed only once
both writes are confirmed. Definitions and values
from relational metadata keep their native readers. The live pipeline has no sequencer,
activation, epoch, revision, projection, Python supervisor or catalog schedule.

## Suggestion semantics

Ordinary historical values may remain after a span changes. A suggestion is not
proof that a current trace matches it; filtering still uses the source records.
Strings, numbers and booleans retain their types. Current eval/annotation choices
and dataset/prompt/simulation definitions remain native, permission-checked reads.

Pickers show the observations currently indexed, without a history-coverage
notice. Live ingestion and bounded backfills can add suggestions while users
browse. A successful response's `query_complete: true` describes that page read;
`query_exact: false` means it is not an authoritative inventory of current or
historical source values. An empty page or `browse_status: exhausted` only means
there are no more indexed matches for that request. No picker request scans
source spans to infer backfill progress. Actual read failures remain errors.

Keys preserve their exact spelling (up to 4 KiB UTF-8). Selectable string values
allow 16 KiB raw UTF-8, or 4 KiB for array members; objects keep discoverable keys
without fabricated scalar values. Extraction defaults to 128 keys and 256 array
members per span. `FI_OBSERVED_CATALOG_MAX_KEYS_PER_SPAN` and
`FI_OBSERVED_CATALOG_MAX_ARRAY_MEMBERS_PER_SPAN` tune those per-span resource
budgets (ceilings 4096/16384). Reaching a budget retains eligible observations
and logs `observed_catalog_policy_exclusion`; it does not claim a complete index
or request a repair that would repeat the same exclusion. There is no
workspace/project allowlist or tenant cap.

The UI uses the existing read-only POST contract for dashboard `metrics` and
`filter_values`, keeping long names/cursors out of URLs. GET remains supported
for existing clients. Both methods enforce the same workspace permissions.

Explicit privacy erasure requires coordinated quiescing/draining of affected
writers, source erasure, derived-index/cache purge, and retention checks for
Kafka/spool history before resuming. Otherwise a replay can restore suggestions.
This feature does not perform automatic destructive source or catalog cleanup.

## Run the local stack

From the repository root:

```sh
docker compose -f docker-compose.distributed.yml up -d --build
```

The installer's distributed stack (`bin/install --distributed` or `bin/install.ps1 -Distributed`)
uses the same topology. The standalone install (`docker-compose.yml`) writes the
same index without Kafka (see above); its bootstrap creates the index and users. For development, layer `docker-compose.distributed.dev.yml` over
`docker-compose.distributed.yml` after the normal application bootstrap. The dev overlay skips application migrations;
use the standard E2E harness for a fresh installation test.

Kafka, topic creation and the two-index bootstrap have explicit startup
dependencies. The consumer image is built from this checkout and also contains
`fi-observed-catalog-backfill`. Collector and consumer must use the same image.

The application uses a separate, ordered native-data bootstrap:

```text
PG migrations/seeds → native ClickHouse tables → PeerDB initial snapshot/CDC
                                              → CDC schema checks → backend/workers
```

The collector waits for PG and native tables; the observation consumer needs only
Kafka and its two isolated indexes. Native relational sources use PeerDB; they
are not replaced with periodically rescanned catalog snapshots. New mirrors copy
existing PostgreSQL rows before switching to CDC. The separate span-backfill
command below handles historical span observations.

All bootstrap jobs use the same backend image as the application. Django's old
broad ClickHouse migration is skipped; the native initializer creates only its
explicit native objects, and the CDC initializer owns only derived dependencies.
Existing peer bindings, destination schemas and source ownership are checked
before setup. No existing mirror is reset, resynced or silently reconfigured.
New peers and mirrors use the flow HTTP API, not the PeerDB SQL server. Each new
mirror explicitly enables nullable source columns and initial snapshotting,
independent of worker environment defaults. The SQL server and optional UI remain
available separately; a CREATE acknowledgement is not CDC readiness.
The new initializer never creates the retired span mirror, regardless of legacy
drop-flag settings; the collector remains the native span writer. Upgrades accept
a retained `public.tracer_observation_span` → `tracer_observation_span` mapping
only after the same endpoint, ownership, mapping and health checks as other
mirrors. It is left untouched, not counted as a new bootstrap dependency.
Unknown, transformed, foreign or duplicate mappings still block bootstrap.
Failed jobs retain partial state and block dependants. Inspect their logs before
explicitly resuming; do not remove volumes or use the legacy bulk-copy helper to
hide a setup failure.

Development and production overlays run these checks without `--apply` and check
that PostgreSQL migrations are already current. A compatible, already-running
initial snapshot gets a bounded read-only wait; missing or incompatible setup
still fails instead of being created or repaired automatically. They do not inherit local
fresh-install mutations. Native/source/collector databases must currently be
co-located; incompatible split routing fails validation. Hosted/replicated
installation still requires its separately qualified deployment path.

The pinned PeerDB/ClickHouse combination mirrors a whole SQL NULL in
`simulate_agent_definition.languages` as an empty `Array(String)`. PeerDB's
[nullable mapping excludes arrays](https://github.com/PeerDB-io/peerdb/blob/v0.36.9/flow/model/qvalue/kind.go#L98-L104),
and ClickHouse does not support
[`Nullable(Array(...))`](https://clickhouse.com/docs/reference/data-types/nullable).
Current catalog readers do not consume this column; agent APIs retain their
PostgreSQL source. This is a specific raw-mirror fidelity limitation, not a
general equivalence between NULL and empty values. Scalar nullability, JSON eval
choices/annotations/tags and observed attribute arrays keep their own contracts.

## Configuration

The collector's PostgreSQL auth endpoint may be supplied either as the legacy
`FI_PG_WRITE`/`FI_PG_READ` URI or, for new deployments, as separate fields:
`FI_PG_{WRITE,READ}_{HOST,PORT,DATABASE,USER}` plus an optional `PASSWORD`. The separate form is
recommended because passwords are never interpolated into a URI by Compose and
characters such as `%`, `@`, `?`, or whitespace remain unambiguous. Explicit
`FI_PG_WRITE`/`FI_PG_READ` connection strings take precedence over complete field
sets, preserving their TLS options. Any partial or invalid field set fails
startup, including when a legacy URI is present. Empty/unset passwords use the
driver's normal password resolution or passwordless authentication.

Separate fields honor the standard `PGSSLMODE` and `PGSSL*` certificate
environment instead of forcing plaintext. Production/remote databases **must
explicitly configure `verify-full`** with the appropriate CA and any required
client certificates, via `PGSSL*` variables or each endpoint's URI options.
An unset mode retains the libpq-compatible `prefer` default for local
compatibility, which permits plaintext fallback and is not a secure production
default. Strict explicit TLS never gains a plaintext fallback. See
[PostgreSQL authentication configuration](README.md#postgresql-authentication-configuration)
for precedence, IPv6 syntax and TLS configuration. Root Compose forwards the four
TLS variables; certificate files still require read-only deployment mounts.

See the repository-root `.env.example` for local defaults.

| Setting                              | Default / purpose                                             |
| ------------------------------------ | ------------------------------------------------------------- |
| `PROPERTY_CATALOG_DATABASE`          | `property_catalog`; must differ from the source-span database |
| `PROPERTY_CATALOG_CONSUMER_PASSWORD` | Local writer password                                         |
| `PROPERTY_CATALOG_API_PASSWORD`      | Local reader password                                         |
| `PROPERTY_CATALOG_KAFKA_PORT`        | `29092`, bound to host loopback                               |
| `OBSERVED_CATALOG_KAFKA_TOPIC`       | `futureagi.observed-attributes.v1`                            |
| `OBSERVED_CATALOG_KAFKA_GROUP`       | `futureagi.observed-attributes.consumer.v1`                   |
| `OBSERVED_CATALOG_MAX_SPOOL_FILES`   | `10000`                                                       |
| `OBSERVED_CATALOG_MAX_SPOOL_BYTES`   | `536870912`                                                   |

Collector/consumer process variables use the `FI_OBSERVED_CATALOG_` prefix.
The producer uses `MODE=kafka`, `KAFKA_BROKERS`, `KAFKA_TOPIC`, and
`SPOOL_DIR`. The consumer uses `KAFKA_BROKERS`, `KAFKA_TOPIC`, `KAFKA_GROUP`
and `CH_URL`, `CH_DATABASE`, `CH_USERNAME`, `CH_PASSWORD`. A direct-mode
collector uses `MODE=direct`, `SPOOL_DIR` and the consumer's `CH_*` settings.

Old `FI_PROPERTY_CATALOG_*`, candidate/ordered-topic and lifecycle settings do
not configure this transport. Keep the fresh observation topic/group defaults;
never point the new consumer at historical catalog events or offsets.

The backend uses `PROPERTY_CATALOG_CH_HOST`, `PROPERTY_CATALOG_CH_PORT`
(native TCP, default 9000), `PROPERTY_CATALOG_CH_USER`, and
`PROPERTY_CATALOG_CH_PASSWORD`. Compose supplies the dedicated reader identity
with `readonly=2`, which permits per-request query settings without permitting
writes. Bootstrap binds password
parameters with ClickHouse escaped-text encoding; `+/=`, quotes, backslashes and
Unicode secrets are supported.

## Storage and recovery

After the source insert returns, the collector synchronously enqueues and
fsyncs observations to its local spool. Replay publishes them to Kafka; the
consumer commits offsets only after both index writes succeed. In direct mode
replay writes the index itself and deletes a spool file only after both index
writes succeed; on shutdown it makes one bounded final attempt, since a
Kubernetes `emptyDir` spool does not outlive its pod. Duplicate
delivery is supported by the min/max observation identities. The existing
source writer's asynchronous acknowledgement behavior is unchanged.

There is no pending-ready journal. A failure between the source insert and
local enqueue, a full/lost spool, or expired Kafka history can leave missing
observations. Repair a bounded source range with `fi-observed-catalog-backfill`;
ordinary restarts do not launch historical scans.

Alert on the structured `observed_catalog_handoff_gap` log event. Accompanying
`observed_catalog_repair_scope` events identify verified organization/workspace/
project IDs and inclusive UTC source-time bounds, without attribute payloads.
These conservatively cover the failed batch, including any observations already
persisted. A nonzero `unresolved_spans` count requires ownership/timestamp
investigation before selecting a repair scope. Logs are not a durable journal:
an abrupt crash before handoff can still require source-range reconciliation.

In Kafka mode, also alert on the consumer's JSON `observed catalog consumer lag`
line, which it writes at most once a minute, including while idle. Its fields
are `partitions`, `max_lag_records` (high watermark minus the committed next
offset), `max_lag_seconds` (age of the last committed record while behind),
`retention_seconds`, `lag_retention_ratio` and `seconds_since_last_poll`. Set
`FI_OBSERVED_CATALOG_KAFKA_RETENTION_MS` to the topic's `retention.ms` for the
ratio. The topic may also delete by size (`retention.bytes`), so alert on
`max_lag_records` against the records a partition holds within that size, and
on a missing lag line.

For a span backfill, set `PROJECT_ID` to one current project UUID and `SINCE` /
`UNTIL` to an inclusive/exclusive RFC3339 range. Supply read-only source
credentials in `FI_PG_DSN` and `FI_OBSERVED_BACKFILL_CH_URL`,
`FI_OBSERVED_BACKFILL_CH_DATABASE`, `FI_OBSERVED_BACKFILL_CH_USERNAME`,
`FI_OBSERVED_BACKFILL_CH_PASSWORD`. The PG connection verifies current project
ownership; it is not the catalog writer.

When using logged bounds, convert them to RFC3339 UTC and choose `UNTIL` strictly
after `source_last_seen` (at least one microsecond) to include the final span.

Apply publishes to Kafka, or with `FI_OBSERVED_CATALOG_MODE=direct` writes the
index through the `FI_OBSERVED_CATALOG_CH_*` writer settings, as a direct-mode
collector does. Standalone's `app` container has the binary and those
settings (see INSTALLATION.md, "Filters suggest no attributes or values for
older traces").

Preview first; without `--apply` the command does not publish observations:

```sh
docker compose run --rm --no-deps \
  --entrypoint /usr/local/bin/fi-observed-catalog-backfill \
  -e FI_PG_DSN -e FI_OBSERVED_BACKFILL_CH_URL \
  -e FI_OBSERVED_BACKFILL_CH_DATABASE -e FI_OBSERVED_BACKFILL_CH_USERNAME \
  -e FI_OBSERVED_BACKFILL_CH_PASSWORD \
  fi-property-catalog-consumer \
  --source spans --project "$PROJECT_ID" --since "$SINCE" --until "$UNTIL" \
  --page-size 64 --max-pages 100 --page-delay 100ms
```

Every hour of the range takes at least one page, and a run stops after
`--max-pages`. A preview keeps no checkpoint, so give it a `--max-pages` of at
least the range's hours (busy hours take more), or narrow the range.

To apply the reviewed scope, repeat with `--apply --checkpoint /backfill/progress.json`
and mount an operator-owned writable directory at `/backfill`. The container
runs as UID/GID 65532, so grant that identity access to the checkpoint directory.
Keep the checkpoint across bounded invocations and resume the same scope.

Like live ingestion, span backfill retains eligible observations when keys,
values or array members exceed the shared extraction budgets, or individual
attributes have invalid names or scalars. Progress reports
`policy_exclusion_spans` (affected spans, not omitted-value count). Applied
checkpoints also retain `recorded_policy_exclusion_spans`; older checkpoints
resume without this optional field. An older binary can drop that counter when
rewriting progress, so it is not an audited lifetime total. Malformed source
maps and unknown extraction gaps remain fatal. No source values are truncated,
converted or changed.

Rows with a missing or mismatched source organization are never published.
Apply records their physical identities, without attributes, in the private
`CHECKPOINT.quarantine.jsonl` file before advancing. Preserve this file with the
checkpoint and investigate its records before claiming historical coverage.
`quarantined_spans` reports each page; `recorded_quarantined_spans` counts rows
in checkpointed pages. Retries can repeat audit entries. Ownership is rechecked
before each publish, and a failed audit write or ownership change cannot advance
progress. Preview reports exclusions but writes no audit or checkpoint.

For historical catalog rows, select `--source legacy` with an explicit
`--legacy-epoch`, `--legacy-revision`, and `--legacy-build`; omit time-range
flags. Apply additionally requires `--verified-legacy`. This reads the selected
old data and publishes new observations; it does not mutate or delete the old
catalog. Confirm these flags against the shipped binary's `--help`.

The collector keeps both its observation spool and the existing span dead-letter
file on `fi-collector-data`. Kafka keeps `property-catalog-kafka-data`.
Removing obsolete service/volume declarations does not remove existing physical
volumes. Preserve old sequencer state, Kafka topics, ClickHouse tables and rows
during upgrades. Retire only the inventoried old lifecycle processes and
schedules as a coordinated deployment step; do not use broad orphan/volume
cleanup to migrate.

## Schema

Local bootstrap applies
`futureagi/tracer/services/clickhouse/v2/observed_catalog/schema.sql` directly
to the isolated database. It grants the writer SELECT/INSERT and the reader
SELECT on the two new tables only. Before credentials or grants are changed,
a read-only metadata gate checks the actual column names/types, min/max timestamp
aggregates, full sorting/primary identity (including `value_json`), partitioning,
constraints and absence of TTL. An incompatible pre-existing table fails startup;
`IF NOT EXISTS` does not silently accept it or rewrite existing data.
No PostgreSQL bootstrap or source-table grant is required for these two isolated
indexes; application-native data has the separate startup sequence above.

The local bootstrap creates plain AggregatingMergeTree tables. For replicated
deployments, render the separate schema through the existing
`apply_schema_rewriter.py` with the deployment's cluster/Keeper topology.
Do not route it through the source schema runner or modify historical numbered
SQL files. Existing catalog tables may coexist with the new indexes.

## Validate

Service-free deployment checks:

```sh
python3 -m unittest discover -s deploy/tests -p 'test_observed_catalog_*.py' -v
```

For bounded ClickHouse/Kafka/PostgreSQL and OTLP HTTP integration without the
root application stack, use the three-service fixture and explicit loopback
commands in [TESTING.md](../TESTING.md#observed-catalog-integration-isolated-dependencies).
The CI job uses this fixture, repeats bootstrap, and rejects missing or skipped
integration proofs. Three-replica qualification is optional and separate.

Use the existing `fi-collector` Go suite, backend `futureagi/bin/test`, and
`bin/e2e` Observe flows for runtime validation. E2E builds backend and collector
from source with `bin/e2e build backend` and `bin/e2e build collector`; set
`FUTURE_AGI_VERSION=e2e-local E2E_FI_COLLECTOR_VERSION=e2e-local` for startup.
The E2E stack explicitly includes the consumer and maps Kafka to port 29093.
Native eval/annotation/dataset/prompt/simulation journeys need separate E2E
validation; passing Observe flows does not qualify all native sources or a
production deployment.

Check project ownership and ports before starting a harness alongside another
checkout. `futureagi/bin/test down` deletes its test volumes; do not use it to
make room for another task.

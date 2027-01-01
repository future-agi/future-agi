# fi-collector

A custom Go OTLP receiver and ClickHouse 25.3 writer for Future AGI's v2 spans
schema. It uses OTel `pdata` and gRPC libraries, **not** the OpenTelemetry Collector
service/processor/exporter framework or OCB. The writer uses **HTTP JSONEachRow**,
not the native `clickhouse-go` protocol.

```text
SDK → OTLP/HTTP JSON or protobuf, or OTLP/gRPC
    → authentication + usage check + byte leases
    → converter (typed Maps + JSON overflow + GenAI hot columns)
    → in-memory pending rows (retain accounted work leases)
    → bounded concurrent flushers → ClickHouse HTTP JSONEachRow
    → optional best-effort curated dimensions and configured sidecars
```

Default batch triggers are **5,000 rows or 5 seconds**, not a hard maximum batch
size. Current ingestion uses byte leases from reading through synchronous writer
and sidecar ownership. See the operational limits below before treating an OTLP
acknowledgement as durable storage. A byte budget is not a hard RSS bound.

## Layout and build

- `cmd/fi-collector`: custom entrypoint; YAML plus `FI_*` environment configuration.
- `pkg/server`: HTTP/gRPC receivers, usage checks, byte admission and batching.
- `exporter/clickhouse25exporter/converter.go`: OTLP-to-v2 row conversion.
- `pkg/adapter`, `pkg/chwriter`: attribute splitting and HTTP inserts/retries.
- `pkg/curatedwriter`, `pkg/observedcatalog`, `pkg/traceavailable`: sidecar paths.
- `config/collector.yaml`: current configuration (no local/prod OCB configs).
- `cmd/loadgen`: deterministic seeding tool; direct converter/writer by default,
  optional OTLP/gRPC wire mode. Its manifest is not a loss/throughput benchmark.
- `cmd/otlpbench`, `pkg/ingestbench`, `benchmark/`: bounded OTLP measurement and
  independent persistence verification, reporting and sizing inputs.

From this directory, with the Go toolchain declared in `go.mod`:

```bash
go build -o bin/fi-collector ./cmd/fi-collector
go test ./...
./bin/fi-collector --help
```

The relative output path works from a clean checkout: `go build` creates `bin/`
if it does not exist. No absolute output path or prebuilt binary is required.

To run against an existing local Future AGI stack, use `config/collector.yaml`.
Set `FI_CH_URL` to the ClickHouse **HTTP** endpoint (not the native-protocol
port), `FI_CH_DATABASE` to the database containing the v2 spans schema, and
configure PostgreSQL authentication as described below. The YAML `clickhouse`
and `db` hostnames belong to the container network; replace them with reachable
endpoints when running the binary outside that network. Do not copy placeholder
credentials from the YAML into a deployment.

```bash
# Still in fi-collector/; configure the database endpoints and auth first.
FI_DEAD_LETTER_FILE=dead_letter.jsonl \
  ./bin/fi-collector --config config/collector.yaml
```

`FI_DEAD_LETTER_FILE` must be a clean path. Leading `./` segments are
accepted and dropped; otherwise the collector refuses to start with any `.`
or `..` component, or repeated or trailing separators. The collector never
writes rows through a symlink, FIFO or other non-regular file at the file
name itself; such a write fails and counts as lost rows. A symlinked parent directory still works. At startup and on the
first append, a dead-letter file the collector owns with a single link is set
to `0600`; a file with another owner or several links keeps its mode and still
receives rows, with a warning. Only the default directory
(`/var/lib/fi-collector`) is set to `0700` at startup.

Set `FI_AUTH_REDIS_ADDR` for quota enforcement, usage metering, and cache
invalidation. For self-hosted/local deployments without the Cloud usage-event
consumer, set `USAGE_EVENTS_ENABLED=false` so its Redis stream does not grow
undrained. See `config/collector.yaml` for the remaining settings.

There is no Makefile or OCB install step. For real deployments, use the
[root application Compose stack](../docker-compose.yml), which configures the
collector alongside the rest of the platform. The fixture below is only for a
local development smoke test; it is not a deployment or benchmark configuration.

## Standalone development smoke test

```bash
cd fi-collector/
docker compose -f docker-compose.standalone.yml up --build --wait
# SDKs → localhost:4317 (gRPC) or http://localhost:4318/v1/traces (HTTP)
# ClickHouse 25.3 at localhost:8123 (HTTP) / 9000 (native)
curl --fail http://localhost:9464/healthz
```

This rig is for
**local development only**, not a production sidecar. Published ports bind to
`127.0.0.1`; PostgreSQL has no published host port. The dedicated PostgreSQL
volume is initialized from `test/standalone/seed.sql`, which supplies only the
collector's auth/project/subscription tables, not the full platform schema.
Do not apply that SQL to an existing platform database.

Authentication is **not bypassed**: `FI_PG_WRITE` and `FI_PG_READ` point to the
seeded database. Send the public local-test pair `X-Api-Key: standalone-api-key`
and `X-Secret-Key: standalone-secret-key` (lowercase metadata keys for gRPC).
The seed uses UUID organization/workspace/user IDs; projects are auto-created
with UUID IDs by the normal resolver. Do not substitute human-readable IDs:
ClickHouse's `org_id` and `project_id` columns require UUIDs.

Each OTLP `ResourceSpans` must have a nonempty string **resource attribute**
`project_name` (not merely a span attribute). Alternatively, `X-Project-Name`
(`FI-Project-Name` alias, lowercase for gRPC) supplies the fallback for resources
without one. Missing routing is rejected. An unknown name creates an Observe
project in the authenticated workspace; clients must not invent `fi.project_id`
or `fi.org_id` attributes.

### Export a span and verify storage

From a local Python environment, send an authenticated span and flush the SDK:

```bash
pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-grpc
python - <<'PY'
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

provider = TracerProvider(resource=Resource.create({
    "service.name": "standalone-smoke",
    "project_name": "standalone-smoke",
}))
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
    endpoint="localhost:4317",
    insecure=True,
    headers=(("x-api-key", "standalone-api-key"),
             ("x-secret-key", "standalone-secret-key")),
)))
with provider.get_tracer("standalone-smoke").start_as_current_span("standalone-smoke"):
    pass
provider.force_flush()
provider.shutdown()
PY
```

After the collector's batch flush (up to 5 seconds by default), verify an actual
**span** row, not just a successful export response or a row in `traces`:

```bash
curl --fail --get 'http://localhost:8123/' --data-urlencode \
  "query=SELECT trace_id, org_id, project_id, name FROM spans WHERE name = 'standalone-smoke' ORDER BY start_time DESC LIMIT 1 FORMAT PrettyCompact"
```

Expect `org_id = 00000000-0000-4000-8000-000000000001` and a nonzero UUID
`project_id`. If no span appears, inspect the collector logs with
`docker compose -f docker-compose.standalone.yml logs fi-collector` and the
dead-letter file `/var/lib/fi-collector/dead_letter.jsonl` in its persistent volume.
A successful request alone is not proof of a ClickHouse span insert.

The rig omits Redis, so quota enforcement, billing emission and immediate
key/project cache invalidation are unavailable (auth still uses PostgreSQL and
TTL-bound caches). It does not provide platform UI, custom model pricing or
simulation routing. Use the full platform stack for those features; hosted
collectors must keep their existing auth database, private credentials and TLS
configuration. Never reuse these public test credentials remotely.

PostgreSQL init scripts run only on an empty `pg-data` volume. Ordinary
`docker compose -f docker-compose.standalone.yml down` preserves the data.
To reset this disposable rig after seed/schema changes, the following command
**deletes all of this compose stack's database and dead-letter volumes**; do not
run it against data you want to retain:

```bash
docker compose -f docker-compose.standalone.yml down -v
docker compose -f docker-compose.standalone.yml up --build --wait
```

### Observed attributes

Observed attributes are disabled by default. Configured direct mode writes the
observed catalog from the collector; Kafka mode uses a durable observation spool
and `fi-property-catalog-consumer`. That spool is for attribute observations after
source inserts, **not a durable queue for incoming canonical span payloads**. See
[OSS/local setup and recovery](PROPERTY_CATALOG_OSS.md).

## PostgreSQL authentication configuration

The collector still needs PostgreSQL to resolve API keys and project IDs. For
each write/read endpoint, configuration precedence is:

1. Explicit `FI_PG_WRITE` / `FI_PG_READ` connection string, preserved verbatim
   (including its TLS options).
2. Separate `FI_PG_{WRITE,READ}_{HOST,PORT,DATABASE,USER}` fields. All four are
   required together; `PASSWORD` is optional. Use a DNS hostname or an
   **unbracketed** IPv4/IPv6 address, with the numeric port supplied separately.
3. YAML `auth.pg_write` / `auth.pg_read`.

Any nonempty separate field activates validation, even when an explicit
connection string is also set. Partial fields, invalid hosts or invalid ports
fail startup with an error naming the setting, without logging its value;
they never silently select a fallback. If no read endpoint is configured, auth
reuses the write endpoint. Separate passwords are URL-encoded by Go, not by a
deployment template; an empty/unset `PASSWORD` leaves the driver's normal
`PGPASSWORD` / password-file or passwordless-authentication behavior available.

The separate-field form does **not** force `sslmode=disable`. Like the Python
backend's libpq connection, pgx honors `PGSSLMODE`, `PGSSLROOTCERT`, `PGSSLCERT`,
and `PGSSLKEY`. Explicit connection-string options take precedence over these
environment variables. Invalid TLS settings fail connection initialization;
they do not trigger a fallback to another configured endpoint.

Production/remote PostgreSQL **must explicitly configure `verify-full`**:
set `PGSSLMODE=verify-full` and provide the appropriate CA with `PGSSLROOTCERT`
(plus `PGSSLCERT`/`PGSSLKEY` if client certificates are required), or supply the
equivalent TLS options in each explicit connection string. Audit both write and
read strings: their options override the shared environment.
`verify-full` verifies the server identity and has no plaintext fallback.
`require` requires encryption but is not equivalent to hostname verification.
For an intentionally non-TLS local database, set `PGSSLMODE=disable` explicitly.
With no SSL mode configured, pgx retains libpq's `prefer` default for OSS/local
compatibility: it tries TLS but **can fall back to plaintext**. This default is
deliberately compatible with Python/libpq and existing non-TLS local PostgreSQL,
not a secure default for remote connections. The collector does not infer
deployment type from hostnames: production TLS is mandatory deployment
configuration, not automatic runtime enforcement. The root Compose file forwards
these four TLS variables; mount certificate files read-only at their configured
container paths using a deployment override. Other deployments must explicitly
pass the variables and mounts to the collector process/container.

## PII redaction in the collector

`FI_PII_SCRUB=off|enforce` controls redaction for incoming OTLP traces over HTTP
and gRPC. The default, `enforce`, follows each authenticated project's setting
before writing spans. Set `off` only on an operator's explicit decision: it
turns redaction off for every project. Without authentication there is no
project setting to enforce; the collector binary requires authentication to start.

`FI_PII_PHONE_MATCHER=superset|parity` chooses how redaction finds phone
numbers, once for the whole process. The default, `superset` (also when the
variable is unset), masks every 7–15 digit phone shape without checking that
the number exists anywhere. It masks more than the Python scrubber, never
less, and is what production runs. `parity` ports python-phonenumbers' matcher
onto `github.com/nyaruka/phonenumbers` v1.5.0, so a number that the Python
scrubber would not mask is stored as sent; the collector logs a warning at
start-up when it is selected. Its metadata comes from that library (last
updated in its v1.4.4) and is older than the Python scrubber's phonenumbers
9.0.26, its parser differs in places, and the national-prefix check is the
collector's own port because the library's never fails; see
[pkg/piiscrub/DIVERGENCES.md](pkg/piiscrub/DIVERGENCES.md). Any other value
stops the collector at start-up, like an unknown `FI_PII_SCRUB` value.

Settings are read from the **Postgres primary** (`auth.pg_write`), not a read
replica. A setting becomes stale at `auth.pii_max_age` (default 30 seconds),
measured from the start of the last successful read. Active projects refresh
every half that interval (15 seconds by default), leaving the other half for
scheduling jitter and read latency. Callers that need a new setting share one
primary read per project, with a 2-second timeout. A failed read does not
restart the age clock.

| Project setting at the time of the decision | What the collector does in `enforce` mode |
| --- | --- |
| The last known setting is on. | Redact in the last known mode, regardless of its age or a failed refresh. |
| The setting is fresh and off. | Store the content as sent. |
| An off setting went stale during this request, without a read failure. | Store as sent if its age is less than `auth.pii_max_age` plus the 2-second read timeout. |
| A refresh failed after a known off setting. | Store as sent and count a grace pass while the last successful read is at most `auth.cache_ttl` old (default 5 minutes). |
| A known off setting is too old for the applicable limit above. | Redact and count a stale-redact decision for the project. Do not return 503 for age alone. |
| No setting has been read successfully. | If a setting is unresolved and no project can be accepted, store nothing and return HTTP 503 with `Retry-After: 5` or gRPC `Unavailable` with a 5-second `RetryInfo` delay. Otherwise report the unresolved or deleted spans as OTLP partial success and accept the rest. |
| The project is no longer in the caller's authentication scope. | Restart authentication rather than use a setting from the old scope. |

A skipped or failed settings refresh keeps end-user identity resolution intact rather than omitting end-user identities, so raw `user.id` stays as sent within the grace window and redacted values in `user.id` are replaced with tokens past the grace window.

Confirmed deletion alone does not trigger a retry. For a live hidden simulation
project, the fallback read selects redaction if its source settings cannot be checked.

**Redaction mode.** While redaction is on, `pii_redaction_mode` in the project's
metadata selects what happens to content:

- `mask_pii`, or no value, scans content and replaces the personal data found in
  it, as described under Scope.
- `hide_io` replaces content with `[hidden: io]`, the text that the backend's
  shared trace view uses. It covers the attributes that hold inputs, outputs,
  messages, prompts, transcripts and tool payloads, span metadata and request
  parameters, status messages, and the text of event attributes. The same names
  nested in any other attribute, including one that holds JSON text, are hidden
  too. JSON text that cannot be decoded and names one of them is hidden whole.

`hide_io` keeps what describes a span: ids, roles, tool names, the model and
provider, tags, token counts, cost and timings, numbers in event attributes, and
short text under names such as `.id` or `.type`. Span and event names, end-user
IDs, `user.metadata` and the kept attributes follow the same scan rules as
`mask_pii`. Text that an application stores under a name of its own that
does not say it is content stays as sent.

When several projects decide one setting (projects that share a name, or the
sources of a hidden simulation project), `hide_io` applies if any of them that
has redaction on selects it. A known off setting that is too old is scanned, not
hidden. So is a hidden simulation project whose source settings cannot be
checked.

**Redaction work limits.** The default 16 MiB body cap bounds the bytes to
search, not the number of distinct strings. Separately, the collector admits
up to 80,000 candidate findings per export attempt and 10,000 per text value, before
deduplication. At 16 MiB that is about one candidate per 210 bytes. The
near-limit coding-batch regression fixture needs 65,536 candidates just for
namespace separators and phone numbers in log fields, before any contact
details. Denser batches can still hit the limit even without personal data.
Only candidates submitted for validation or anonymization cost a unit. With
the default phone matcher each phone range left after other entities costs a
unit; with `parity` a phone candidate costs one unit however many default
regions parse it. A candidate-free scan costs nothing. A cache hit reuses the result at no cost,
even after exhaustion. This includes a cached marker for an identical value
that exceeded the per-value cap; each occurrence still counts as masked.
Across all projects, an attempt caches at most 65,536 entries and 16 MiB of
key text. Once the cache is full, new values are still scanned under the same
limits.

For `N` distinct redacting projects, each gets a reserve of `20,000 / N`
units, rounded down, with a minimum of one. After spending its reserve, any
project can use the shared remainder in scan order. With two projects, each
is guaranteed 10,000 units and either can draw from the other 60,000. All
resource groups for a project use the same reserve and cache. Projects are
scanned in ascending order of an estimate of the bytes the redaction walk will
scan, with ties in request order. The estimate counts the values the walk
selects (content attribute values, event attribute values, status messages,
nested map keys and the digits of integers scanned as numbers), each distinct
text once per project, because the cache scans a repeat only once. It counts
the whole text of a JSON document, although the walk scans only its keys and
leaves, and it counts a repeat again once the project's texts reach the cache
limits, which all projects share. When a project's last resource group has
been scanned, its unspent reserve returns to the shared remainder, so a small
project does not hold back units a larger one scanned later needs.

The guarantees are: every project keeps its reserve wherever it falls in the
order, unspent reserves return to the shared remainder, projects with a smaller
estimate go first, at most 80,000 candidates are admitted per attempt, and a
value refused by a limit is masked, never stored unscanned. Bytes only
approximate candidate counts, so a request whose total demand is within 80,000
can still see masks: for example, a project with a lot of candidate-free text,
or with large JSON documents, is scanned after a candidate-dense project with
fewer bytes, which cannot use the later project's reserve.

An authentication restart discards the old results and scans the original
request under the new settings with a fresh 80,000-unit allowance. Only one
restart is permitted: at most 160,000 candidates are admitted across both
attempts, and only the accepted attempt reports masks.

If another candidate would exceed either limit, its value is replaced with
`[REDACTED: could not be scanned]`, not stored partially scanned. A refused
scalar end-user ID is replaced with `<UNSCANNABLE>` instead, or with
`<UNSCANNABLE:digest>` when the project has a signing key. Both HTTP and
gRPC return an OTLP `partial_success.error_message`. The warning adds zero to
`rejected_spans`: the masked spans were accepted and should not be retried.
Under a project key, a structured end-user ID whose key or leaf hits a limit
is dropped instead (see Scope); that drop is counted only in
`dropped_identities_total` and does not trigger the partial-success notice.
The collector logs at most one work-limit warning per minute, without content.

Load [the redaction alert rules](config/pii-alerts.rules.yaml) in the scraping
Prometheus server's `rule_files`.
`FiCollectorPIIStaleRedacts` alerts on each increase in
`fi_collector_pii_project_stale_redacts_total`: check the primary and settings
refreshes for that project. `FiCollectorPIIRefusals` alerts on a nonzero rate
of redaction-related 503s and gRPC refusals (`rate(fi_collector_pii_refusals_total[5m]) > 0`).
Use `fi_collector_pii_never_read_refusals_total` to identify the subset due to
unavailable settings. Both rules also detect a positive first sample.

**Scope.** In projects with redaction on, the collector scans:

- Resource and span attributes `user.id`, `user.id.hash` and `langfuse.user.id`.
  Detected values get per-value tokens, or plain entity tokens when no project
  key is configured. The collector derives each project's signing key from
  `ID_TOKEN_SECRET` (the span-row ID redaction key) and warns once at startup
  if it is empty. Set `FI_REQUIRE_ID_TOKEN_SECRET=true` where signed tokens
  are mandatory: the collector then exits at startup, with a fixed message,
  instead of running with plain tokens. Unset or `false` keeps the warning.
  The collector never reads the application's `SECRET_KEY`; the standalone
  image starts it without that variable. Before rolling out shared tokens in
  a region, provision the same dedicated key for both the collector and
  backend in that region.
  Integral numeric IDs are scanned as their exact decimal digits; a clean
  scalar retains its type. A double of 2^53 or more with 16–19 integer digits
  is stored as a card token without the checksum, because its low digits are
  no longer exact. `user.id.type=phone` includes unformatted numbers. Findings
  in structured IDs use the project signer too. A digit run counts as part of
  a slug only when a letter or digit touches it directly: `user-4155550100`
  becomes `user-<PHONE_NUMBER>`, while `order_4155550100x` is kept.
  An attribute set keeps no end-user ID when a structured ID would need a map
  of more than 4,096 keys rebuilt, when a project key is configured and a
  structured ID is refused as a whole or has a key or leaf replaced by
  `[REDACTED: could not be scanned]`, or when repeated `user.id.type` values
  disagree; the drop is counted in `dropped_identities_total`.
- Content attributes on resources and spans, including `user.metadata`, as
  well as span status messages and event attribute values. For flattened
  `user.metadata.*` entries, both the key suffix and the value are scrubbed.
  An email address followed by more name segments, as in
  `user.metadata.<address>.is_primary`, is replaced up to its domain's listed
  suffix and the trailing segments are kept; with an unlisted suffix, the
  token runs to the first character a domain label cannot hold, which can
  take in the start of the next segment. The top-level keys of the nested
  `user.metadata` map, and of a JSON object in a `user.metadata` string,
  follow the same name rule. Colliding key names receive numbered suffixes,
  assigned in lexical order of the original names in both the nested
  `user.metadata` map and the flattened attributes. In an attribute map with
  more than 4,096 entries, a flattened entry whose name would change is
  dropped instead and counted in `dropped_metadata_total`.

Redaction does not cover:

- Other non-content resource and span attributes, such as `customer.email` and
  `session.id`. These are stored as sent.
- Span names and event names. They are not scrubbed.
- Data already stored before deployment. It is not rewritten.
- Dead-letter replay. It replays stored rows without running the scrub again.

## Pricing Configuration

### FI_PRICING_JSON

Optional path to a litellm `model_prices_and_context_window.json` file. When set, the
collector uses the file at this path to price token-based cost; when empty or unset, the
collector falls back to an embedded snapshot of the litellm pricing table (current at build time).
If the file at this path can't be read or parsed, the collector logs a warning and falls back to
the embedded snapshot rather than disabling token-based pricing.

Use this to refresh pricing without rebuilding the collector:

```bash
# Mount a newer pricing file (e.g., from a ConfigMap or shared volume)
FI_PRICING_JSON=/etc/fi-collector/model_prices.json ./bin/fi-collector --config config/collector.yaml
```

### FI_PRICING_CATALOGUE_URL and FI_PRICING_SYNC_INTERVAL

The collector refreshes its pricing table at runtime from a reviewed catalogue. Unset
`FI_PRICING_CATALOGUE_URL` uses the default (the catalogue on `main`); set it to an empty string to turn
the sync off (air-gapped). `FI_PRICING_SYNC_INTERVAL` sets the period (default 24h, minimum 1h). A fetch
that fails, does not parse, or is much smaller than the embedded table is ignored and the last good
table stays. When `FI_PRICING_JSON` pins a file and no URL is set, the sync stays off.

Refresh the embedded snapshot by re-vendoring `fi-collector/pkg/pricing/model_prices.json` at build
time (this is a compile-time `//go:embed`):

```bash
# From the repository root (not fi-collector/)
curl -fsSL https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json \
  -o fi-collector/pkg/pricing/model_prices.json
cd fi-collector
go build -o bin/fi-collector ./cmd/fi-collector
```

**Note:** Token-based cost computation first applies an exact configured price (`CustomAIModel`)
for the span's model name, including for models the litellm table also prices. Custom model pricing
is stored in the Django Postgres database; the collector reads only the prices visible from the
authenticated workspace, the same visibility the Django app applies, and caches each for 24 hours.
The litellm table lookups (exact key, the OpenRouter rate for OpenRouter traffic, a provider-checked
prefix, then the other Claude version spelling) are fallbacks. When none applies, the span's cost
is 0.

## Ingest limits and backpressure

```
SDK ──OTLP/HTTP or gRPC──► fi-collector
                            ├─ auth, quota, live-heap check     (nothing read yet)
                            ├─ wire lease, then read the body   (capped; read deadline)
                            ├─ scan the body, work lease        (limits; price of decode + rows)
                            ├─ decode, route/stamp, reprice     (final authenticated shape)
                            ├─ convert, park the rows           (the rows keep their lease)
                            └─ flush: inserts of a bounded size, ─► ClickHouse 25.3
                               up to 3 at once
```

One budget bounds the memory that all OTLP requests (plain, gzip and gRPC)
hold at once, from reading a body until ClickHouse has stored its rows. A
request leases its body before reading it and the price of decoding and
storing it (measured from the body before it is decoded) before decoding it.
When the budget is full, requests wait their turn while it frees up (up to
2 s in all per request, for both leases together, `FI_INGEST_MAX_WAIT`), then
get **503 + Retry-After: 1** (HTTP) or **UNAVAILABLE** (gRPC), which OTLP
exporters retry. The wait is short on purpose: the OpenTelemetry SDKs give an
export 10 s in all, retries included, so a longer wait used up their budget
before they could retry, and they dropped the batch. At 2 s the Python SDK's
exporters get about three attempts per export. A request that can never succeed (over a cap, too large for the whole
work pool, malformed) gets **413/400** or **INVALID_ARGUMENT**, which exporters
do not retry. gRPC calls are authenticated before their message is read.
HTTP's new 30 s body-read deadline starts after the initial wire lease;
gRPC's starts before the length prefix and includes the wire wait. Client
export deadlines may expire earlier (the Collector otlp exporter commonly
uses 5 s per attempt); for large batches that fit, consider 15 s or smaller
batches. Lease ordering prevents cross-pool waits, not same-pool growth:
gzip and chunked plain bodies can wait while holding part of the wire pool
until the no-progress timeout refuses them. Header/auth/routing resource additions
are reserved before conversion by checking the final decoded shape without
serializing another body. This may grow the existing work reservation under the
same wait budget; an occupied pool is retryable, but a final shape larger than
the whole pool or stored-size limit is permanently refused before enqueue or
usage emission. Promoted string columns, their JSON escaping, and zero-parent
curated roots are included. More accurate accounting is not a promise that a
previously accepted batch still fits, nor acceptance of burst-delivery loss.

Quota refusals are HTTP 429 without Retry-After and gRPC RESOURCE_EXHAUSTED
without RetryInfo. The Go SDK and Collector otlp exporter do not retry that
gRPC status; some other SDKs do. Usage caps (such as the Developer 1 GB/month
ingest cap) are enforced only while the Redis usage counters can be read. When
Redis is configured but does not answer the quota check (cached plan, billing
mode or allowance, the counter, or a budget pause flag), the request is
admitted without the check, whatever the plan (fail open), and counted in
`fi_collector_quota_checks_failed_open_total`; the collector logs at most one
line a minute about it. A pause flag that is read and set still refuses. When
the org's plan or allowance cannot be read from PostgreSQL on a cache miss,
the request is refused with 503 + Retry-After: 1 / UNAVAILABLE (counted as
`quota_unavailable`), and exporters retry it. A failed plan read is not cached,
so the next request reads it again; an org without a subscription row is on
the free plan. A free org from before Pricing V2 keeps its earlier monthly
allowances (50 GiB of storage, 50,000 events) where the plan has lower ones. Temporary project resolution failures are
503 + Retry-After: 1 / UNAVAILABLE and are not negatively cached. This includes
an authentication-cache entry expired, evicted or replaced before or during
project lookup/create, even a same-workspace replacement. The old lookup cannot merge
into the replacement; the failed export enqueues no spans and emits no usage.
Retry authenticates again; a revoked key remains rejected. Project creation
may already have succeeded, so retry resolves the persisted project.
Deterministic value/check failures may drop resources; their rejected span
count is reported in OTLP partial success.

Resource `project_name` values are kept verbatim, including significant spaces,
commas, and format/variation characters in visible names such as `deploy ✈️`
and `team 👩‍💻`. This applies both to existing and newly created projects.
Ingest still rejects invalid UTF-8, names over 255 Unicode characters, Unicode
Cc controls, and entirely invisible/blank names. These are collector safeguards:
the app serializers accept some invisible/control names, trim edge whitespace,
and are not changed here. The stricter header-only rules (including rejection
of format/variation characters and line separators) do not apply to resource
names. Use resource attributes for names that cannot be sent in a header.

Storage-mode ingestion usage (`observe_add.amount`) uses the canonical OTLP
protobuf size of accepted traces **after** project-header filling, org/project
stamping and permanent resource drops. HTTP protobuf, HTTP JSON, either with
gzip, and gRPC use the same calculation. It includes accepted resource/scope
metadata and stamped attributes; it is decoded semantic bytes, not wire bytes,
JSON text length, or compressed/stored ClickHouse table bytes. This preserves
gRPC's existing byte basis and intentionally replaces HTTP's decompressed-body
length, including on full success for protobuf/JSON/plain/gzip. It is not raw
JSON or compressed-body length: gzip already used the decompressed body before
this change. JSON formatting no longer changes usage, gzip ratio still does not,
and rejected resources never contribute. Event-mode usage still
counts accepted distinct traces plus accepted spans. Fully dropped or empty
batches emit no ingestion usage. Usage follows enqueue, not confirmation of a
durable database insert; existing retry/dedup semantics are unchanged.

Standalone defaults to `GOMEMLIMIT=512MiB` (`FI_COLLECTOR_GOMEMLIMIT` in
Standalone): a 216 MiB ingest budget and a 144 MiB work pool, with three
ClickHouse inserts at once (`FI_INSERT_CONCURRENCY=3`). At those defaults,
measured Standalone throughput tops out at roughly **3,200–4,100 spans/s** over
OTLP HTTP/JSON on an `n2d-standard-32` host; sustained bursts beyond that
ceiling receive `503 "server busy"` (`Retry-After: 1`) so exporters retry rather
than OOMing the container. 8,192 spans with 50 short string attributes each can
exceed the 144 MiB work pool; start Collector pipelines at
`send_batch_size`/`send_batch_max_size` 4096 and reduce further when needed.
`GOMEMLIMIT` is soft, not a hard RSS bound. To raise Standalone burst headroom on
a larger host, raise `FI_COLLECTOR_GOMEMLIMIT` (for example `1GiB`–`2GiB`),
optionally tune `FI_INGEST_BUDGET_MIB`, `FI_INSERT_CONCURRENCY`, and
`FI_INGEST_BATCH_SIZE`, or switch to Distributed / Helm for sustained high
volume. The 512MiB default was measured on the collector alone; whole-container
load at minimum Standalone resources has not been measured, so leave headroom.

| Setting | Default | What |
|---|---|---|
| `FI_INGEST_BUDGET_MIB` (`server.ingest_budget_mib`) | about half of the Go memory limit, less a fixed allowance | the budget. Without GOMEMLIMIT the collector sets the Go memory limit to 90% of its container's memory limit; with neither, the budget is 256 MiB. |
| `FI_OTLP_MAX_BODY_MIB` (`server.otlp_max_body_mib`) | 16 | largest OTLP/HTTP body, as sent and after gzip decompression; lowered to fit a sixth of the budget |
| `FI_GRPC_MAX_RECV_MIB` (`server.grpc_max_recv_mib`) | the body cap | largest OTLP/gRPC message |
| `FI_OTLP_MAX_CONNECTIONS` (`server.otlp_max_connections`) | 0 (no cap) | open connections per listener |
| `FI_INGEST_MAX_WAIT` (`server.ingest_max_wait`) | 2s | longest a request waits, both leases together, before 503 + Retry-After: 1 / UNAVAILABLE. A Go duration (`1500ms`, `3s`); keep it well under your exporters' export timeout |
| `FI_INSERT_CONCURRENCY` (`server.insert_concurrency`) | 3 from a 512 MiB Go memory limit up (and with none), 2 from 384 MiB, else 1 | ClickHouse inserts of pending rows that run at once. Each takes two insert buffers out of the budget's fixed allowance |
| `FI_INGEST_BATCH_SIZE` (`server.batch_max_rows`) | 5000 | maximum pending span rows before a batch flushes to ClickHouse (also flushed by `FI_BATCH_MAX_AGE`, default `5s`) |
| `FI_SHUTDOWN_DRAIN_TIMEOUT` (`server.shutdown_drain_timeout`) | 5s | how long, from the start of shutdown, the drains at shutdown wait. The listeners get the first half of it: gRPC calls not answered by then are cut (their clients retry) and the HTTP listener stops waiting on open requests (one WARN, event `shutdown_listener_deadline`), so the final drain always has at least the second half; then the rows not stored are dead-lettered (one WARN, event `shutdown_drain_deadline`, gives the rows dead-lettered or lost since shutdown began). A Go duration. Dead-letter writes and usage reports usually finish within a few seconds past it, and Error Feed notifications can add up to 10s more, so keep it at least 5s under the stop grace period after any preStop sleep (15s with Error Feed on); the 5s default fits the 10s default stop grace of Docker Compose and supervisord, so raise it only together with the grace |

Per request, a body may also hold at most 65,536 spans, 10,000 ResourceSpans,
1,048,576 attributes (array entries included), 64 KiB of resource attributes
per ResourceSpans, attribute values nested at most 64 levels, and rows of at
most 8 times the body cap once encoded for ClickHouse. The resolved limits
are logged at startup ("ingest limits"), and `/healthz` reports the budget's
use and the requests refused by transport, reason and code under `ingest`.

If ClickHouse is slow or down, the pending rows keep their share of the
budget until their inserts finish (or are dead-lettered), so new requests
wait and then get 503 / UNAVAILABLE instead of growing memory.

Pending rows are stored by up to `FI_INSERT_CONCURRENCY` inserts at once:
each wake-up of the flusher (row count, age, or a request waiting for the
budget) swaps the pending batch out to one free inserter, and a large
batch's inserts (each of about the insert size) also go out at once, within
the same cap. A batch's leases
are released when its insert has ended and every batch swapped out before it
has too, so a lease is never released while ClickHouse may still be reading
its rows. Shutdown waits for the inserts under way, then stores what is
left. Span rows carry their own `_version`, so the order in which concurrent
inserts land does not matter; the curated `end_users`/`trace_sessions` rows
are version-stamped when their batch is swapped out, in swap order. At one
insert at a time (R1 on #3598), Standalone stored about 500-800
attribute-heavy spans a second.

A chunk failure does not suppress stored-root notifications or catalog handoff
for confirmed successful sibling chunks. These sidecars follow exact input-row
positions, not span IDs (IDs may repeat), and unconfirmed/ambiguous or merely
async-accepted chunks are excluded. Retry and dead-letter policy are unchanged;
there is no extra canonical insert or ingestion usage event for a sidecar.
All row leases remain held through the synchronous catalog and best-effort
curated writes. The HTTP writer also waits for its transport to close every
request body, including redirect/replay bodies, before releasing encoding
ownership; response EOF alone is not that lifetime boundary.

Refusals from the ingest pipeline over OTLP/HTTP (400, 413, 429, 503) carry
a `google.rpc.Status` body in the request's media type (protobuf or JSON),
with the same message as the gRPC status, so exporters can log why; 415 and
405, and the auth middleware's refusals, stay text/plain.

## Measurement and durability boundaries

Successful OTLP responses acknowledge in-memory enqueue before ClickHouse insertion.
The byte budget bounds accounted ingestion ownership, not hard RSS, crash loss or
exactly-once storage. Graceful shutdown closes enqueue before the final drain.
Unauthenticated `/healthz` requests return only minimal `{"status":...}` (preserving
the `200`/`503` readiness status code so container and Kubernetes probes work without
credentials). With `Authorization: Bearer <FI_COLLECTOR_ADMIN_TOKEN>`, the admin
`/healthz` retains `ingest` and adds build/runtime/writer/limits and
observational pending-plus-in-flight row counts (`admission`). These counts include
synchronous sidecars; some counted rows may already be query-visible.
`limits.admission_model` is `byte-leases-v1`; `max_pending_rows: 0` is a legacy
receipt field, not an unbounded-memory configuration. `FI_MAX_PENDING_ROWS` is
obsolete and rejected at startup. Use the byte-budget settings above. gRPC gzip
remains disabled because its decompression cannot be covered by the wire leases;
HTTP gzip is supported and budgeted.

The admin listener (`:9464` by default) also serves `/metrics` in the
Prometheus text format when authorized with `Authorization: Bearer <FI_COLLECTOR_ADMIN_TOKEN>`,
returning `401 Unauthorized` when `FI_COLLECTOR_ADMIN_TOKEN` is unset, blank, or
mismatched, and `200` when authorized even while `/healthz` answers `503`. The
following process-wide series have no labels:

| Series | Type | When |
|---|---|---|
| `fi_collector_usage_events_enabled` | gauge | always: 1 when usage events are written, 0 when they are disabled |
| `fi_collector_start_time_seconds` | gauge | always: process start, Unix seconds |
| `fi_collector_quota_checks_failed_open_total` | counter | always: quota checks admitted without enforcing usage caps because the Redis usage counter store did not answer |
| `fi_collector_writer_dead_letter_write_failures_total` | counter | always: span dead-letter file writes that failed (one write can hold many rows) |
| `fi_collector_writer_rows_lost_total` | counter | always: span rows neither confirmed inserted nor durably dead-lettered (every row of a failed dead-letter write; may overcount rows of an unconfirmed insert that ClickHouse did store, or rows already written before a dead-letter write failed part-way) |
| `fi_collector_writer_rows_accepted_total` | counter | always: span rows acknowledged to clients and parked for the writer; rows not drained yet are in no other counter |
| `fi_collector_writer_rows_inserted_total` | counter | always: span rows whose insert ClickHouse answered with success |
| `fi_collector_writer_rows_dead_lettered_total` | counter | always: span rows written to the dead-letter file |
| `fi_collector_writer_batches_inserted_total` | counter | always: span batches whose insert completed successfully |
| `fi_collector_writer_batches_retried_total` | counter | always: span batch retry attempts |
| `fi_collector_writer_batches_failed_total` | counter | always: span batches that ended without a confirmed insert, including dead-letter write failures |
| `fi_collector_writer_queue_depth` | gauge | always: span rows accepted and still waiting in the server's pending batch |
| `fi_collector_writer_last_batch_flush_duration_seconds` | gauge | always: duration of the most recent span batch flush |
| `fi_collector_writer_ingest_lag_seconds` | gauge | always: age in seconds of the oldest pending span row while rows are queued, or the age captured when the most recent non-empty flush began; 0 when idle or empty |
| `fi_collector_auth_enabled` | gauge | always: 1 when the collector checks API keys, 0 when auth is disabled (the refusal counters below then stay 0) |
| `fi_collector_auth_http_refused_invalid_key_total` | counter | always: HTTP requests refused with 401 at initial authentication because the presented key pair was not accepted for collector ingestion (unknown key, wrong secret, deleted or disabled key, or disallowed key type such as `coding_agent`). Expiry refusals are counted separately |
| `fi_collector_auth_http_refused_expired_key_total` | counter | always: HTTP requests refused with 401 because the API key has expired |
| `fi_collector_auth_http_refused_missing_credentials_total` | counter | always: HTTP requests refused with 401 because the API key or the secret is missing. The auth middleware wraps every path, so scanners count here too |
| `fi_collector_auth_grpc_refused_invalid_key_total` | counter | always: gRPC calls refused with UNAUTHENTICATED, as for HTTP |
| `fi_collector_auth_grpc_refused_expired_key_total` | counter | always: gRPC calls refused with UNAUTHENTICATED because the API key has expired |
| `fi_collector_auth_grpc_refused_missing_credentials_total` | counter | always: gRPC calls refused with UNAUTHENTICATED because the API key or the secret is missing, whether the call was refused before it was accepted or by the auth interceptor |
| `fi_collector_usage_events_dropped_total` | counter | usage events enabled: dropped before Redis (queue full, 10,000 events already waiting, wait deadline passed, or shutting down) |
| `fi_collector_usage_events_failed_total` | counter | usage events enabled: lost after a Redis write that failed: given up at shutdown, given up because Redis refused the event three times while it took others, no room among the 10,000 that wait, or a write that is not tried again |
| `fi_collector_usage_events_kept` | gauge | usage events enabled: not taken by Redis, waiting in memory to be sent again. At most 10,000; beyond that new ones are dropped, and a collector that is killed loses them |
| `fi_collector_usage_events_written_total` | counter | usage events enabled: written to Redis |
| `fi_collector_usage_queue_depth` | gauge | usage events enabled: events waiting to be written |

Redaction counters use the `fi_collector_pii_` prefix. `scrubbed_spans_total`,
`dropped_spans_total` and `unscannable_values_total` count spans scanned,
spans rejected through partial success and values masked on scan failure.
`dropped_metadata_total` counts flattened metadata entries omitted at the
4,096-entry map limit, and `dropped_identities_total` counts attribute sets
stored without their end-user ID attributes (see the scope list above).
`fi_collector_pii_masked_values_total` breaks that last count down by `reason`:
`budget` (project's request allowance), `value_cap` (per-text candidate cap),
or `other` (all other unscannable values). No scanned text is used as a label.
`grace_passes_total` and `stale_redacts_total` count accepted project decisions,
not spans. `refusals_total` counts whole requests refused on either transport;
`never_read_refusals_total` counts the settings-related subset. When a batch has
both unread and deleted projects but no project to accept, it is retryable
(HTTP 503 with `Retry-After: 5`, or gRPC `Unavailable`), not partial success.

The `fi_collector_pii_project_` counters expose the same eight span, value,
metadata, identity, decision and refusal counts by `project_id` (there is no
project-level `never_read_refusals_total`). Project refusals count unresolved
projects in refused requests, so their sum need not equal the request total.
The label is the authenticated routing ID, not a project name or scanned
attribute. At most 4,096 buckets per process are tracked, including `other`
for overflow. The health probe still returns only the process totals.

For the settings policy and Prometheus alert rules, see
[PII redaction in the collector](#pii-redaction-in-the-collector).

The scrub walk's regression test times 100 spans with distinct 1 KiB message
arrays and a fresh cache per batch. It fails if the best of three walks takes
longer than 160 ms, a floor of about 625 KiB of message content per second,
excluding fixture construction and copying. Under the race detector it times
25 spans against the same 160 ms limit. This is a test bound, not an
end-to-end ingestion capacity measurement.

While usage events are enabled, the collector also checks those counters every
60 seconds and, only when the dropped or failed totals grew, logs one warning
with the message `usage loss` and the fields `dropped_total`, `failed_total`,
`dropped_delta`, `failed_delta` and `interval_seconds`. On shutdown the
collector takes one final reading after the usage worker drains, so a loss
during the drain is logged too.

`/healthz` reports the two writer loss counters from the table above
(`fi_collector_writer_dead_letter_write_failures_total` and
`fi_collector_writer_rows_lost_total`) under `stats` too, as
`DeadLetterWriteFailures` and `RowsLost`, next to `RowsDeadLettered`. While
either is non-zero, the `/healthz` body also carries `"degraded": true` and
`degraded_reasons`, a list of `rows_lost` and/or `dead_letter_write_failures`;
without loss both keys are absent. The counters are totals since the process
started, so the body stays degraded until the collector restarts.

Lost rows never change the `/healthz` status code, which stays 200 unless more
than half of over 100 span batches failed. `stats.BatchesFailed` includes batches
whose dead-letter writes failed, while readiness excludes those batches through
the writer health snapshot. A 503 for lost rows would take the pod out of service
while ClickHouse is down, the time rows are most likely to be lost, and the
remaining pods would refuse more data, not less. Alert on the counters instead,
with one rule per counter (the expressions are separate rules, not one query):

```yaml
- alert: FiCollectorRowsLost
  expr: increase(fi_collector_writer_rows_lost_total[5m]) > 0
- alert: FiCollectorDeadLetterWriteFailures
  expr: increase(fi_collector_writer_dead_letter_write_failures_total[5m]) > 0
```

`increase()` needs two samples of a series. A pod that is already losing rows
before its first scrape (for example, one that starts during a rollout while
ClickHouse is down) first appears with a non-zero counter, so `increase()`
reports nothing for that loss, while its `/healthz` body is degraded; the
rules above fire only if the counter grows again. Add a rule per counter on
the raw value as well; it fires for new series too, and, like the degraded
body, keeps firing until the collector restarts:

```yaml
- alert: FiCollectorRowsLostSinceStart
  expr: fi_collector_writer_rows_lost_total > 0
- alert: FiCollectorDeadLetterWriteFailuresSinceStart
  expr: fi_collector_writer_dead_letter_write_failures_total > 0
```

A `for:` clause does not close this gap for the `increase()` rules; use it,
if at all, on the raw-value rules.

### Auth refusals

The auth refusal counters cover initial authentication: the HTTP middleware,
the gRPC interceptor and the gRPC tap that rejects calls with missing
credentials. A key that cannot be checked (503 / UNAVAILABLE) is not a refusal.
The separate `/healthz` counts under `ingest.rejected` group all three HTTP
auth refusal reasons under `http/auth/401`. If credentials are revoked after
admission and in-flight reauthentication rejects the request, look there for
`http/auth/401` or `grpc/auth/Unauthenticated`. This rejection uses the sampled
`OTLP request refused` log with `reason=auth`; it does not increment the initial
auth refusal counters or produce a fingerprinted warning.

Each pod counts only its own requests, so alert on the sum across pods, with a
threshold above your current baseline (the value below is an example only):

```yaml
- alert: FiCollectorInvalidKeyRefusals
  expr: |
    sum(increase(fi_collector_auth_http_refused_invalid_key_total[1h]))
      + sum(increase(fi_collector_auth_grpc_refused_invalid_key_total[1h])) > 100
```

When initial authentication refuses a request, the middleware and interceptor
log a warning: `http auth failed` or `grpc auth failed`, with `transport`,
`reason` (`invalid_key`, `expired_key`, or `missing_credentials`), `key_fp`
(included for `missing_credentials` only if a key was presented), and
`has_project_header`. Invalid-key, expired-key, and missing-credentials
warnings are each sampled at most once a second per transport and reason;
`suppressed` counts the lines held back for that transport and reason since the
last line. Because sampling is per `(transport, reason)` rather than per key, a
noisy key can hide other keys' `key_fp` lines during the same window; the
`fi_collector_auth_*_refused_*_total` counters still count every refusal, so
the absence of a `key_fp` line does not mean that key was not refused. The gRPC
tap logs missing credentials as a sampled `OTLP request refused` with
`reason=no_credentials` and the same correlation fields. None of these logs
include the User-Agent, raw API key, secret or project header value.
`has_project_header` indicates whether `X-Project-Name` or `FI-Project-Name`
was sent; project resource attributes are not read before authentication.

`key_fp` is the first 12 hex characters of the SHA-256 of the presented API
key. It does not depend on the secret and can be logged when no secret was
sent. A matching record identifies a candidate key owner, not the sender.
Corroborate the match independently, for example with the candidate owner's
exporter logs, before attributing refused traffic to that organization.
To find candidate records, use this read-only query in each region and include
deleted rows: the collector may have rejected a key from another region or a
key that was deleted.

```sql
SELECT organization_id, workspace_id, type, enabled, deleted, expires_at
FROM accounts_orgapikey
WHERE left(encode(sha256(convert_to(api_key, 'UTF8')), 'hex'), 12) = '<key_fp>';
```

### Spans of a deleted trace

Spans still in flight when their trace is deleted are not stored, so a late
span or an exporter's retry does not bring the trace back. This holds for spans
that started before the deletion, ended less than ten minutes before it or later,
and arrive within ten minutes of it. A span without an end time counts as still
in flight. The collector counts these spans in the log line
`late spans of deleted traces not stored` (at most one a minute, with the total
since the process started); their request is still answered with success.

A trace id can be used again after a deletion. From the first batch with a span
that started after the deletion on, everything of the trace is stored, also spans
that started before it. Spans that started before the deletion and arrived in an
earlier batch are not. An import repeated on purpose is stored as well: at once
when its spans ended more than ten minutes before the deletion, otherwise when it
is sent more than ten minutes after it. Spans are also stored when the check
cannot read ClickHouse within two seconds.

### Replaying the dead-letter file

Span rows ClickHouse did not take are appended to the dead-letter file
(`FI_DEAD_LETTER_FILE`), one JSONEachRow line per row; curated rows go to the
`curated_` file beside it, each line naming its table in `_dead_letter_table`.
Replay both with `fi-dead-letter-replay`, shipped in the collector image:

```bash
# 1. Snapshot the live file. The collector starts a new file on its next
#    dead-letter write; the tool waits --settle (10s) for an in-flight one.
fi-dead-letter-replay --file /var/lib/fi-collector/dead_letter.jsonl --rotate
# 2. Preview (the default writes nothing), then apply on the snapshot.
fi-dead-letter-replay --file /var/lib/fi-collector/dead_letter.jsonl.replay-<UTC time> --apply
```

It reads `FI_CH_URL`, `FI_CH_DATABASE`, `FI_CH_USERNAME` and `FI_CH_PASSWORD`
like the collector, and:

- reads only a `.replay-<UTC time>` snapshot, never the live file;
- before inserting, looks each span up by project, trace id and span id, in
  any version (no `FINAL`, tombstones included), and inserts only the absent
  ones: the rollup views on `spans` would count a re-inserted row twice.
  Span inserts are sent once, never retried: a failed batch goes to the
  remainder, whose replay checks again;
- stamps each span it inserts with a new `_version`, the time of the replay.
  Continuous evaluation tasks and live sampling policies find new spans by
  that clock and have passed the time of the failed insert, so the replayed
  spans are evaluated like newly arrived ones. Curated rows keep theirs;
- keeps in the remainder (`trace_deleted`) the spans and `traces` rows of a
  trace whose stored spans are all tombstoned (no live span identity remains),
  so a trace a user deleted is not brought back while a trace with a moved
  span or one sent again stays live;
- refuses rows older than `--max-age` (120 days by default), which retention
  may have deleted on purpose, unless `--include-older-than-retention` is
  passed. Retention is set per organization (14 days and up): pass a lower
  `--max-age` when the rows' organizations keep spans for less;
- writes every line it did not insert (too old, malformed, refused) unchanged
  to `SNAPSHOT.remainder`, keeps its progress in `SNAPSHOT.replayed` so a
  rerun resumes, and renames a fully read snapshot `SNAPSHOT.done`. A
  snapshot that grew during the run (a collector older than this command
  still appends to the renamed file) or ends in a partial line is kept;
- never reports usage (the rows were billed when the collector drained
  them) and logs counts and line numbers only, never row content;
- batches (`--batch-rows` 1000, `--batch-bytes` 4 MiB), paces itself
  (`--rate` 1000 rows/s) and sets `GOMEMLIMIT=64MiB`.

Run it in a one-off pod that mounts the volume of a stopped collector pod, or
with `kubectl exec` in a collector pod that is not under load: it shares the
pod's memory limit. On replicated ClickHouse, point `FI_CH_URL` at one
replica, not a load balancer, so the existence check sees the run's own
inserts.

By hand, use `clickhouse-client`, passing all three settings explicitly
rather than relying on the server's or the user profile's defaults, and
reconcile the file against the table first (see below). Spans inserted this
way keep their old `_version`, so continuous evaluation tasks do not pick them
up; use the tool when they should be evaluated:

```bash
clickhouse-client --database "$FI_CH_DATABASE" \
  --input_format_skip_unknown_fields=1 \
  --input_format_null_as_default=1 \
  --type_json_skip_duplicated_paths=1 \
  -q "INSERT INTO spans FORMAT JSONEachRow" < dead_letter.jsonl
```

`type_json_skip_duplicated_paths=1` stores the first value of a path that a row
repeats in a JSON column (`resource_attrs`); without it, ClickHouse refuses the
whole insert.

A row that could not be JSON-encoded (a NaN or infinite number, an
unsupported value) is written with those values as null and an extra
`_dead_letter_reason` field naming the columns. `input_format_skip_unknown_fields=1`
makes ClickHouse skip that field instead of refusing the line, and
`input_format_null_as_default=1` stores each null as the column's default.
With `input_format_skip_unknown_fields=1`, ClickHouse also drops, without an
error, any column the target table does not have. Before replaying, check that
the table has every column the dead-letter lines carry, apart from
`_dead_letter_reason`.

Rows of an insert whose response was HTTP 200 but unconfirmed may already be
stored. Dead-letter lines carry no marker for that case, so reconcile the
whole file against the table before replaying it.

## End-to-end benchmark and current evidence

See [benchmark design and runbook](benchmark/README.rst) for safe defaults, the
OTLP/HTTP protobuf/JSON (optionally gzip) and uncompressed gRPC wire paths, per-request
outcome accounting (acknowledged, partial, whole-request rejected, ambiguous),
exact-ID ClickHouse verification that separates acknowledged-but-missing spans from
rejected ones and can resume from a checkpoint, the measured collector settings for the 15k
spans/s x 24h and 60k spans/s burst target profiles need (neither profile has been
run), direct ClickHouse and authenticated application read probes, provenance
recording, measurement limitations and an explicitly extrapolated sizing
worksheet.

The CLI is offline by default and requires `--execute` to send anything. Remote
hosts need an exact allowlist and run-ID confirmation; larger load also needs a
separate confirmation. It never starts/stops containers or inserts directly into
ClickHouse. Unit/mock tests and a small real smoke do **not** establish capacity.
The full-scale soak, burst, application read latency at that volume and measured
hardware-specific sizing remain pending until run on provisioned infrastructure.

Deploying this collector alone is not authorization to delete old ingestion or
migration services. Cutover, reconciliation, rollback and historical backfill
must be verified for each deployment separately.

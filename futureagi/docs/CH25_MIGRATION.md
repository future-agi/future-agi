# ClickHouse 25.3 + fi-collector Migration — State & Cutover

**Branch:** `feat/ch25-spans-migration`
**Last updated:** 2026-05-28

This doc captures **what's already cut over** from the legacy PeerDB-CDC
spans path to fi-collector + v2 typed-JSON, **what loopholes still remain**,
and the **cutover playbook** to fully decommission the legacy chain.

For the deeper design rationale (typed Maps, AggregatingMergeTree rollups,
storage policy), see the internal docs repo under `clickhouse-analytics/`.

---

## The two switches that control the cutover

| Switch                                  | Scope                                        | Dev/compose default | Prod default  | Effect when set                                                                                                           |
| --------------------------------------- | -------------------------------------------- | ------------------- | ------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `CH25_DROP_LEGACY_CDC_CHAIN` env var    | Boot-time schema apply + PeerDB mirror setup | **True**            | **False**     | Skip the 4 legacy DDL entries; issue `DROP IF EXISTS` for stale ones; skip the `tracer_observation_span` PeerDB connector |
| `drop_legacy_observation_span` mgmt cmd | One-shot PG table drop                       | dry-run audit       | dry-run audit | When run with `--force-drop` and the audit is clean, drops the PG `tracer_observation_span` table                         |

### `CH25_DROP_LEGACY_CDC_CHAIN`

Read at module import by `tracer/services/clickhouse/schema.py` and at
shell expand by `scripts/peerdb-setup-mirrors.sh`. Both sides honor the
same set of truthy values: `1`, `true`, `yes`, `on` (case-insensitive).

- **In docker compose:** both root compose files set it to `true`
  by default. fi-collector is the canonical writer for `spans`; the
  legacy chain is not created at all on a fresh boot.
- **In prod:** unset (defaults to `false`). The legacy `spans_mv`
  continues to write to `spans` alongside fi-collector; `spans` is
  double-written but ReplacingMergeTree dedupes on `_version`.

When the flag flips True on an existing CH instance, the boot hook in
`model_hub/apps.py:_ensure_analytics_schema()` runs
`get_legacy_chain_drop_statements()` first to clean up the stale tables
(since `CREATE IF NOT EXISTS` can't drop). The drops are MV-first so
dependency order holds, and every drop is `IF EXISTS` so reruns are
no-ops.

### `drop_legacy_observation_span` (Django mgmt command)

Audits whether the 4 PG readers have been migrated off
`tracer_observation_span`. By default it runs as a dry-run and prints a
green/red checklist. Pass `--force-drop` to actually drop the PG table;
the command refuses unless `CH25_DROP_LEGACY_CDC_CHAIN` is set AND the
audit is clean AND the operator confirms (or passes `--yes`).

Today the audit is **red** — 15 queries remain across the 4 readers.
That's the gate keeping the PG table alive for now.

---

## fi-collector — packaging and scale path

fi-collector is the OTLP gRPC receiver that writes spans directly to CH
25.3 via the v2 typed-JSON schema. It replaces the
PG → PeerDB → CH spans CDC path.

**Packaging:** ships as a top-level compose service in
`docker-compose.distributed.yml`, and inside the `app` container of the default
`docker-compose.yml`; either way it starts with the rest of the backend.
Builds from `./fi-collector/Dockerfile`; the standalone test rig at
`fi-collector/docker-compose.standalone.yml` stays useful for collector-
only testing without the rest of the stack.

**Ports** (bound to 127.0.0.1):

- `4317` — OTLP gRPC ingest (configurable via `FI_COLLECTOR_OTLP_PORT`)
- `9464` — admin /healthz + Prometheus metrics (`FI_COLLECTOR_ADMIN_PORT`)

**Required env** (already wired in compose):

- `FI_CH_URL=http://clickhouse:8123` — same ClickHouse the backend uses
- `FI_GRPC_ADDR=:4317`, `FI_ADMIN_ADDR=:9464`
- `FI_DEAD_LETTER_FILE=/var/lib/fi-collector/dead_letter.jsonl`

**Dead-letter queue:** spans the collector couldn't write (typically
transient CH unavailability) are persisted to the `fi-collector-data`
named volume so they survive container restarts and can be replayed.

**Scaling path:** when single-host throughput becomes the bottleneck,
move fi-collector to its own deployment (its own cluster, k8s
Deployment with N replicas, etc.) — **no backend code change needed**.
SDKs send to the OTLP endpoint; backend reads from CH. The compose
service is the dev/single-host shape; the scale-out is a re-deploy
concern.

**ClickHouse version floor:** the v2 typed-JSON columns
(`002_spans_v2.sql`) require CH 25.3+. The compose `clickhouse` service
was bumped from 24.10 → 25.3-alpine in the same change that wired
fi-collector. **Devs upgrading from older compose stacks: run
`docker compose down -v` to reset the CH volume.** Typed-JSON tables
can't be created on top of a 24.x data directory.

---

## TL;DR — current state

| Component                                                               | Source                                                             | Status                                          |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------ | ----------------------------------------------- |
| Voice trace list (Phase 1b attrs hydration)                             | `tracer/views/trace.py:4144`                                       | ✅ v2 `spans`                                   |
| Dashboard time-series                                                   | `query_builders/time_series.py`                                    | ✅ v2 `spans` hourly aggregate states           |
| Span attribute keys discovery                                           | `query_service.get_span_attribute_keys_ch`                         | ✅ v2 typed Maps                                |
| CDC lag health check                                                    | `services/clickhouse/client.py`                                    | ✅ no longer tracks `tracer_observation_span`   |
| PG↔CH consistency monitor                                              | `services/clickhouse/consistency.py`                               | ✅ no longer tracks `tracer_observation_span`   |
| Trace list / span list / trace detail / span graph                      | `query_builders/{trace_list,span_list,trace_detail,span_graph}.py` | ✅ v2 `spans`                                   |
| Annotations / filters / eval metrics                                    | analytics builders                                                 | ✅ v2 `spans`                                   |
| `tracer_trace`, `trace_session`, `tracer_eval_logger`, `tracer_enduser` | PeerDB CDC → CH                                                    | ⏸ **intentionally kept** (still actively used) |
| `tracer_observation_span` CDC mirror                                    | PeerDB CDC → CH                                                    | ⚠️ still flowing — see loopholes below          |

The branch's last 4 commits (`8431494b7`, `32d1b7da7`, `e8df911be`, `ff09b3e8f`)
cut the last active CH read paths against `tracer_observation_span`. As of
this commit, **no CH analytics query in `tracer/views/` or
`tracer/services/clickhouse/` reads from `tracer_observation_span`.**

---

## Remaining loopholes (in priority order)

### 1. Schema DDL still creates the legacy chain at boot (prod default)

`tracer/services/clickhouse/schema.py` keeps these in `SCHEMA_DDL_STATEMENTS`:

- `tracer_observation_span` — CDC landing table (was PeerDB target)
- `spans_mv` — MV that reads `tracer_observation_span` and writes enriched
  rows into `spans` (with `trace_dict` dictGet lookups)
- `span_metrics_hourly` — legacy aggregate table (no longer read by any
  query builder)
- `span_metrics_hourly_mv` — MV that fed the above

These run on every Django app boot via `apps.py`'s `ensure_clickhouse_schema()`.
While the PeerDB CDC stream is live they're harmless (double-write into `spans`
is dedup'd by ReplacingMergeTree on `_version`), but they're dead code once
CDC stops.

**In dev / compose:** `CH25_DROP_LEGACY_CDC_CHAIN=true` is the default —
these 4 entries are filtered out at schema apply, and stale instances get
`DROP IF EXISTS`-ed on boot.

**In prod:** the flag is unset. The legacy chain stays until ops flips
the flag and runs through the cutover playbook below.

### 2. PeerDB CDC stream for `tracer_observation_span` is still flowing

In production, PeerDB still mirrors the PG `tracer_observation_span` table to
CH. This means `spans_mv` is silently double-writing into `spans` alongside
fi-collector. ReplacingMergeTree dedup keeps results correct, but:

- We pay the CDC infra cost.
- We pay the `spans_mv` JSON-shred cost on every CDC row (the same cost that
  caused OOMs and motivated this whole migration).
- We can't drop `tracer_observation_span` from the PG → fi-collector ingest
  path until we know fi-collector is the sole CH writer.

### 3. No automated cutover health-check

There's no script that compares `spans` row counts written by `spans_mv`
(legacy path) vs fi-collector (new path) on the same time window. Before
stopping CDC, someone has to manually run a SQL comparison and trust the
result.

A safe cutover wants:

```sql
SELECT
  toStartOfHour(start_time)                AS hour,
  countIf(semconv_source = 'pg_cdc')       AS legacy_count,
  countIf(semconv_source = 'fi_collector') AS new_count,
  legacy_count - new_count                 AS gap
FROM spans
WHERE created_at >= now() - INTERVAL 24 HOUR
GROUP BY hour ORDER BY hour;
```

`semconv_source` already exists on the v2 schema (see
`v2/schema/002_spans_v2.sql:128`) — fi-collector sets it; `spans_mv` needs
to set it too if we want a clean differentiator. Today both paths leave it
empty, so this query needs `spans_mv` to be patched first.

### 4. Stale comments + EE one-shot scripts

- `trace.py:1092`, `trace.py:2996` and `v2/eval_loader.py` still mention
  the legacy `tracer_observation_span` in docstrings. Cleanup-grade.
- `ee/internal/scripts/` has several one-shot backfill scripts that query
  `tracer_observation_span` (`data_migration_span_attributes*`,
  `backfill_spans_maps`, `backfill_fi_convention_spans`). They've already
  run; keep for archival or delete after we're sure no rerun is needed.

### 5. PG `tracer_observation_span` Django model still exists

The Django model in `tracer/models/observation_span.py` is now marked
`[DEPRECATED]` in its docstring, but the table can't be dropped yet
because 4 PG readers still query it:

| Path                                                     | Queries today |
| -------------------------------------------------------- | ------------- |
| `tracer/socket.py`                                       | 5             |
| `tracer/utils/sql_queries.py`                            | 6             |
| `model_hub/utils/SQL_queries.py`                         | 3             |
| `ee/usage/management/commands/backfill_usage_summary.py` | 1             |

Run `python manage.py drop_legacy_observation_span` for the live audit
checklist. The command refuses `--force-drop` until all four show 0.

**Dev / compose:** the drop can be run safely once a future PR migrates
those readers to v2 CH `spans`. The mgmt command will then succeed.

**Prod:** runs manually after ops verifies the same audit is clean.

---

## Cutover playbook (the order matters)

1. **Patch `spans_mv` to stamp `semconv_source = 'pg_cdc'`** so we can
   differentiate legacy vs new rows in `spans`.
2. **Run the health-check** above for at least 24h. Acceptable gap depends
   on traffic; for high-volume projects, < 1% per hour is a reasonable bar.
3. **Stop the PeerDB connector** for the `tracer_observation_span` table.
   Other connectors (`tracer_trace`, `trace_session`, `tracer_eval_logger`,
   `tracer_enduser`) stay.
4. **Wait 2× the longest dashboard window** (90 days for the
   `spans_hourly_rollup` retention) before considering CDC truly retired —
   in case rollback is needed.
5. **Drop the DDL chain in one PR:**
   - Remove from `SCHEMA_DDL_STATEMENTS`:
     - `("tracer_observation_span", CDC_OBSERVATION_SPAN)`
     - `("spans_mv", SPANS_MV)`
     - `("span_metrics_hourly", SPAN_METRICS_HOURLY)`
     - `("span_metrics_hourly_mv", SPAN_METRICS_HOURLY_MV)`
   - Update `test_clickhouse.py` asserts (lines 72–73, 279, 282, 310).
   - Add a manual cleanup migration that issues `DROP TABLE` /
     `DROP VIEW` on existing CH instances (since `CREATE IF NOT EXISTS`
     in the DDL registry won't drop pre-existing tables).
6. **Tear down PeerDB infra** if `tracer_observation_span` was the last
   connector pinning the stack. (Today it isn't — the other 4 connectors
   keep PeerDB alive.)

---

## Test reference map

Unit tests pinning the migration (all under `tracer/tests/test_clickhouse.py`):

| Class                                               | Tests | Purpose                                                                                                |
| --------------------------------------------------- | ----- | ------------------------------------------------------------------------------------------------------ |
| `TestTimeSeriesQueryBuilder`                        | —     | v2 `spans` state path: paired `*State`/`*Merge` combinators, hour key expression, response contract    |
| `TestVoiceCallListPhase1bMigration`                 | 4     | Voice list Phase 1b reads `spans FINAL` not the CDC mirror; typed-Map reconstruction                   |
| `TestSchemaCreation` (~`test_clickhouse.py:72-300`) | —     | Asserts the legacy DDL still exists in the registry; **these break** when step 5 of the playbook lands |

Run them:

```bash
.venv/bin/python -m pytest tracer/tests/test_clickhouse.py \
    -m unit -q --no-header
```

E2E coverage for the fi-collector path lives in `docs/E2E_TESTS.md`.

---

## Deployment

This branch ships as a **read-path swap on top of an already-running
write-path**. It is not a write-path change — fi-collector deployment
is independent and doesn't gate this PR.

### Before changing a hosted PeerDB CDC table

The CDC definitions in `tracer/services/clickhouse/schema.py` bootstrap legacy
OSS tables; do not use them to recreate hosted tables. A Keeper path identifies
replicated storage. Changing the path in a `CREATE` statement does not migrate
an existing table. The v2 table path prefix is separate from the CDC paths.

- **US:** Read `system.tables.engine_full` on both replicas and resolve the
  shard and replica macros. Both must use the reviewed Keeper path for that
  table, have distinct replica names, and match the expected version and
  delete arguments. For example, hosted `usage_apicalllog` uses
  `/clickhouse/tables/{shard}/default/usage_apicalllog` with `_peerdb_version`
  and `_peerdb_is_deleted`. Do not infer another table's path from this example.
- **EU:** Check the table against its reviewed non-replicated engine and
  arguments; no Keeper metadata is expected.

If metadata is missing, a replica is unreachable, or a check differs from the
reviewed expectation, stop before issuing DDL and report the affected table.

### Rolling-deploy compatibility

- Old pods (pre-PR) read `tracer_observation_span` + `span_metrics_hourly`
  (still flowing via CDC). New pods read v2 `spans` + `spans_hourly_rollup`
  (also live).
- Both old and new tables/MVs are still in `SCHEMA_DDL_STATEMENTS` when
  `CH25_DROP_LEGACY_CDC_CHAIN` is unset (prod default), so a rolling
  deploy never has a window where one side is missing.
- `ensure_clickhouse_schema()` is idempotent (`CREATE IF NOT EXISTS`),
  so new pods coming up no-op on schema if it's already there.
- **No DB migrations** in this PR — no PG schema changes, no destructive
  CH DDL.

### Prerequisites (verify on the target CH cluster)

1. **CH version is 25.3.** Required by the v2 typed-JSON columns.
   Check: `SELECT version()`.
2. **`spans` is populated.** True if PeerDB CDC is still flowing OR
   fi-collector is live. Check:
   `SELECT count() FROM spans WHERE created_at >= now() - INTERVAL 1 HOUR`.
3. ~~**`spans_hourly_rollup` is backfilled for the dashboard window.**~~
   No longer a prerequisite. The unfiltered time-series reads `spans`'s own
   hourly aggregate states, which are maintained inside the table itself and
   so cover every hour the table does. The backfill note below is kept as a
   record of the CH25 cutover, not as a step to run.

#### The backfill landmine

`spans_hourly_rollup_mv` is an **incremental** MV — it catches new
inserts only. If the rollup table was added recently, older hours have
no rows, and dashboard time-series silently shows empty bars for those
windows.

Check coverage:

```sql
SELECT toStartOfDay(hour) AS day, countMerge(n) AS span_count
FROM spans_hourly_rollup
WHERE project_id = '<active project>'
  AND hour >= now() - INTERVAL 90 DAY
GROUP BY day ORDER BY day;
```

If days are missing, run the manual backfill from
`v2/schema/010_hourly_downsample.sql` (the comment block at line 28-29
shows the exact `INSERT INTO spans_hourly_rollup SELECT … FROM spans`
statement). Run **before** the new code ships.

### Validation post-deploy

In order of "fastest to catch a regression":

1. **Dashboard time-series** — pick an active project, compare last-24h
   values between a canary pod and a production pod. Within 1–2% is
   healthy.
2. **Voice list smoke** — open the voice-call list for a project with
   voice traces; confirm per-row `span_attributes` columns aren't empty
   (would mean Map reconstruction is broken or `spans` lacks attrs).
3. **`get_span_attribute_keys_ch`** — open any "add filter" dropdown
   that exposes span-attribute keys. Empty for an active project = bug.
4. **CH error rate** — watch query-failure rate for 30 min post-deploy.
   New queries (`spans FINAL`, `spans` hourly-state GROUP BY) should
   be cheaper than legacy, not more expensive.

### Rollback

Trivial because nothing was removed:

- Revert the commits and redeploy. Old code reads
  `tracer_observation_span` + `span_metrics_hourly`, still flowing.
- Or revert just one commit if a single path is misbehaving — they're
  scoped narrowly (time-series, voice-list, etc. each have their own
  commit).
- No DDL or data rollback needed.

### What does NOT happen on this deploy

To be explicit — the following are **future PR concerns**:

- ❌ Setting `CH25_DROP_LEGACY_CDC_CHAIN=true` in prod
- ❌ Stopping PeerDB CDC for `tracer_observation_span` in prod
- ❌ Dropping legacy DDL from prod CH instances
- ❌ Dropping the PG `tracer_observation_span` model
- ❌ Any fi-collector deployment change (it's a separate deployable)

Those follow the 6-step cutover playbook above after this PR has
soaked for the agreed-on window.

---

## Trajectory store rollout

Hosted production, one region at a time: EU (one node) first, then US (two
replicas). US starts after EU completes S8, or after 7 days, whichever comes
first. Each step is its own Helm revision or operator action, and each
production step needs an explicit go from the release owner.

The operator commands (all print one JSON report and exit non-zero when a
check fails):

- `python manage.py trajectory_store_preflight --snapshot <file> [--cluster <name> [--zk-table-path-prefix <prefix>]]`
  and `--postflight <file>`: read-only checks around applying 040 (every
  statement is a SELECT sent with `readonly=2`; with a cluster, every replica
  is read through `clusterAllReplicas`).
- `SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py trajectory_store_gate --status | --open --expect-collectors <n> [--cluster <name>] | --close`:
  the Redis key `fi:trajectory:dedup_allowed` that lets collectors write
  pointer rows. `--close` is the stop button: every collector writes rows
  exactly as with dedup off within 60 s, with no deploy, and rows already
  written keep hydrating. It writes Redis, so every form, `--status`
  included, runs only as a one-shot operator process with both variables
  set, like `ch25_apply_schema`; an ordinary backend or worker process
  refuses it at startup.
- `SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py trajectory_canary_report --projects <uuid,...>`:
  the hourly report (also the `trajectory-canary-report` schedule once
  `FI_TRAJECTORY_CANARY_PROJECTS` is set). It keeps the previous collector
  scrape in Redis, so by hand it too runs as a one-shot operator process.
  The response to any alert it raises is `trajectory_store_gate --close`.

The settings, all off by default (Helm values in brackets):

| Setting | Read by | Default |
| --- | --- | --- |
| `FI_TRAJECTORY_DEDUP_MODE` (`fiCollector.trajectory.dedupMode`) | collector | `off` |
| `FI_TRAJECTORY_DEDUP_PROJECTS` (`fiCollector.trajectory.canaryProjects`) | collector | empty |
| `FI_BILL_DEDUPED_BYTES` (`fiCollector.trajectory.billDedupedBytes`) | collector | unset: bill stored bytes once dedup runs; `false` bills raw (required until deduped billing is measured with more than one collector: S5, S6) |
| `FI_TRAJECTORY_MAX_REUSE_AGE` (`fiCollector.trajectory.maxReuseAge`) | collector | `24h` |
| `FI_TRAJECTORY_SEEN_REDIS` | collector | `on` (Standalone: `off`) |
| `FI_TRAJECTORY_SEEN_REDIS_MAX_MB` (`fiCollector.extraEnv`) | collector | `0`: no absolute cap; 70% of Redis `maxmemory` |
| `FI_TRAJECTORY_SEEN_REDIS_ADDR` (`fiCollector.trajectory.seenRedis.address`) | collector | unset: the store shares `FI_AUTH_REDIS_ADDR` |
| `FI_TRAJECTORY_SEEN_REDIS_PASSWORD` (a Secret: `fiCollector.trajectory.seenRedis.existingSecret`) | collector | unset |
| `FI_TRAJECTORY_SEEN_REDIS_TLS` (`fiCollector.trajectory.seenRedis.tls`) | collector | `false` |
| `FI_TRAJECTORY_SEEN_REDIS_URL` (a Secret: `config.extraEnvFrom`) | API, workers, gate | unset: the collectors' Redis (the `REDIS_URL` host, database `FI_TRAJECTORY_SEEN_REDIS_DB`, 0 by default) |
| `FI_REDIS_TLS` (set by Helm with dedup on over `redis.external.tls`) | collector | `false` |
| `FI_TRAJECTORY_STORE_READ_ENABLED` (`backend.trajectoryStore.readMode`) | API, workers, gate | unset: off, as before the store (any unrecognised value too); `auto` probes the 040 schema (S3a) |
| `FI_TRAJECTORY_READ_PROBE_CLUSTER` (`backend.trajectoryStore.probeCluster`) | API, workers, gate | empty |
| `FI_TRAJECTORY_HYDRATION_KILL` (`backend.extraEnv`) | API, workers | off |
| `FI_TRAJECTORY_CANARY_PROJECTS` (`backend.trajectoryStore.canaryReportProjects`) | workers (report) | empty: report off |
| `FI_TRAJECTORY_COLLECTOR_HEALTHZ` (set by Helm with dedup on) | workers (report) | empty |
| `FI_TRAJECTORY_CANARY_ALERT_WEBHOOK` (a secret: `secrets.extra`) | workers (report) | empty: `ERROR_LOGS_WEBHOOK` |

In a release whose collector is dormant, the chart refuses any `dedupMode`
other than `off`, as the collector does at startup. It also refuses dedup with
readers off (`readMode` empty, the default, or `false`), `canary` without
projects, and `billDedupedBytes: true` with dedup off. Keep every
`FI_TRAJECTORY_*` and `FI_BILL_DEDUPED_BYTES` key out of automatic deploys.

Until the release that removes the collector's dormant guard
(`trajectory.Config.RequireDormant`), a collector with
`FI_TRAJECTORY_DEDUP_MODE` other than `off` refuses to start: steps S5 and
later need that release.

Release N ships the store dormant, and its readers are off by default:
`FI_TRAJECTORY_STORE_READ_ENABLED` unset (or set to a value it does not
recognise) reads as `false`, as before the store existed, so readers stay
NOT_READY while `trajectory_items` is empty, which the dormant collector
guarantees. Only an explicit `auto` (or `true`) lets readers latch READY once
the 040 schema is complete. Switching readers to `auto` is its
own later step (S3a), taken per region after a gated read and a read-cost run.

**S0. Dormant store merged.** The 040 file and its update-safety rows are
reviewed; nothing is active. Rollback: a normal rollback.

**S1. Release N with every enable change, all settings at their defaults.**
Collector dedup is off, the gate key is absent and readers are off
(`FI_TRAJECTORY_STORE_READ_ENABLED` unset), so they stay NOT_READY and never
name the pointer columns. Bake 3 days. Rollback: a normal rollback; nothing
references 040 yet.

**S1a. Pre-canary checks.**

- The collector reaches Redis (TLS through `FI_REDIS_TLS` where Redis needs
  it). The hosted Redis `maxmemory` and policy leave room for the seen store
  next to billing streams and quota counters.
- The collector's Redis has a non-zero `maxmemory`, or the collector has
  `FI_TRAJECTORY_SEEN_REDIS_MAX_MB` set above 0 (`fiCollector.extraEnv`). With
  neither, the collector keeps shared dedup off at startup
  (`redis_maxmemory_unset` in its log) and S5 deduplicates nothing. Its
  `maxmemory-policy` is `noeviction` or a `volatile-*` policy: an
  `allkeys-*` policy also keeps dedup off.
- The ingest and backend users can SELECT `system.columns`, `system.tables`,
  `system.parts`, `system.mutations`, `system.replicas`, `system.disks` and
  `system.query_log`.
- The release-N validation run is green.
- The private retention code has been read: it keeps span rows in ClickHouse
  (soft delete only), so every trajectory item a span points at stays (S7).

Rollback: nothing to undo.

**S2. Freeze 040.** Its sha256 must equal the reviewed update-safety row.

**S3. Apply 040.**

Do not start S3 until the region's `schema_versions` ledger has been
backfilled. The preflight's `only_040_pending` check passes only when every
packaged schema file other than 040 is recorded there with its packaged
sha256, under the topology identity the apply uses (the check prints
`pending`, `drift` and `topology_identity`). Until the backfill is done and
reviewed, the preflight fails and 040 is not applied.

From a one-off bootstrap pod (`SERVICE_TYPE=bootstrap`,
`STARTUP_DB_MUTATION_MODE=operator`, which `ch25_apply_schema` needs; the
read-only preflight and postflight run in any backend process too):

1. `python manage.py trajectory_store_preflight --snapshot /tmp/spans-parts.json --cluster <system.clusters name>`.
   Every check must pass: ClickHouse 25.3 on every replica, Replicated
   `spans` (the report prints its Keeper prefix), 040 the only pending file
   under the printed topology, no unfinished `spans` mutation or DDL entry,
   at least 20% free disk on every replica.
2. `python manage.py ch25_apply_schema --replicated --cluster <name> --zk-table-path-prefix <prefix from the preflight> --files 040_trajectory_items.sql --allow-trajectory-store-schema`.
   Always pass `--allow-trajectory-store-schema` explicitly. With the schema
   guard in the release, an ordinary schema run skips 040 and naming it in
   `--files` without the flag is refused, so a plain apply never creates the
   store. If the command rejects the flag as unknown, the release predates
   that guard: stop and do not apply 040 from it.
3. `python manage.py trajectory_store_preflight --postflight /tmp/spans-parts.json`:
   exact columns on every replica, `ReplicatedReplacingMergeTree('<prefix>/{shard}/trajectory_items', '{replica}', persisted_at)`,
   the recorded sha256 equal to the file's, no `spans` part rewritten and no
   `spans` mutation created.

Readers are still off, so they stay NOT_READY and nothing is hydrated. Watch
trace-detail p95 and 5xx for 24 h. Rollback: nothing to undo for readers.
Never drop the table or the columns.

**S3a. Readers to `auto`.** Its own deploy change, per region, after S3.
Before it, in that region:

0. The hosted deployment renders `FI_TRAJECTORY_STORE_READ_ENABLED` and
   `FI_TRAJECTORY_READ_PROBE_CLUSTER` on the API, the workers and the operator
   one-shot (the rest of the trajectory environment can wait until S5).
1. A gated read, with the release owner's go, of:
   - the 040 state on every replica: all six pointer columns exactly as 040
     declares them and `trajectory_items` present, as the S3 postflight
     reported, and never a partial set;
   - the system-table grants of the API and worker ClickHouse users: SELECT
     on `system.columns` and `system.tables`, which the readers' probe reads;
   - the server version on every replica (25.3);
   - where `FI_TRAJECTORY_READ_PROBE_CLUSTER` will be set: that the API and
     worker ClickHouse users can run the probe's cluster statements on that
     cluster, `SELECT DISTINCT hostName() FROM clusterAllReplicas(<cluster>,
     system.one)` and the same over `system.columns`, by running them as each
     user.
2. A read-cost run: measure what readers on `auto` add to trace-detail and
   list reads in that region (the schema probe until it latches, and the
   pointer columns in span reads), and have the result reviewed.

Then set `FI_TRAJECTORY_STORE_READ_ENABLED=auto`
(`backend.trajectoryStore.readMode: auto`) on the API, the workers and the
operator one-shot that runs `trajectory_store_gate`, with
`FI_TRAJECTORY_READ_PROBE_CLUSTER` set to the region's cluster where it has
replicas. Confirm that the rendered environment of each of those processes
carries `FI_TRAJECTORY_STORE_READ_ENABLED=auto`: a process without it stays
off. Readers latch READY on their first probe; every row is still inline, so
nothing is hydrated. Watch trace-detail p95 and 5xx for 24 h. Rollback: unset
`FI_TRAJECTORY_STORE_READ_ENABLED` or set it to `false` (honoured only while
`trajectory_items` is empty), and unset `FI_TRAJECTORY_READ_PROBE_CLUSTER` if
the cluster probe is what fails: with a probe cluster set, a probe that cannot
run fails reads whatever the read flag says.

**S4. One more successful release N+1; stage the rollback floor at N**
(see "Trajectory store: the hosted rollback floor" below). Staging only
records the floor: nothing refuses a rollback below it until the hosted
deployment repository's rollback-floor change has landed and the region's
marker is set (S5). From S5 on the read state is one-way: readers stay on
while any `items_v1` row exists.

**S5. Internal canary.**

Do not start S5 until the hosted deployment repository's rollback-floor
change has landed and the floor from S4 is staged in it. S5 sets the region's
`dedup_ever` marker, and only with that change in place do the deployment
checks and the rollout executor refuse a target below the floor. Without it,
a rollback can land on an image that cannot hydrate the rows S5 writes.

Two more preconditions:

- The hosted deployment wires the trajectory environment: every
  `FI_TRAJECTORY_*` setting in the table above and `FI_BILL_DEDUPED_BYTES`
  reach the collector, the API, the workers and the operator one-shot as the
  table says. Until that is in place, the changes below have nothing to
  render through.
- Readers in the region are on `auto` (S3a).

1. A Helm revision that changes only the collector:
   `fiCollector.trajectory.dedupMode: canary`,
   `canaryProjects: <two or three internal multi-turn projects>`,
   `billDedupedBytes: false` (our own organisations; shadow billing). The
   explicit `false` stays until deduped billing has been measured with more
   than one collector (see S6). Set the
   region's `dedup_ever` marker in the same change. Helm then also sets
   `FI_TRAJECTORY_CANARY_PROJECTS`, `FI_TRAJECTORY_COLLECTOR_HEALTHZ` and
   `FI_TRAJECTORY_COLLECTOR_MIN_PODS` on the workers, which turns the hourly
   canary report on. With `redis.external.tls` the chart refuses dedup
   unless `fiCollector.trajectory.acceptCollectorRedisMetering: true`: the
   collector then gets a Redis, which also turns on its quota enforcement and
   usage metering.
2. Wait until every collector pod has written its reuse contract field
   (`trajectory_store_gate --status`, also run as the operator one-shot,
   lists them), then, as a one-shot operator process,
   `SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py trajectory_store_gate --open --expect-collectors <pods> --cluster <name>`.
   It refuses unless the readers' own probe finds the complete 040 schema on
   every replica, the read flag is not `false`, the kill switch is off, at
   least that many collectors wrote a valid contract field in the last 75
   minutes, and no legacy seen-store key exists. The read flag is the
   one-shot's own: run it with `FI_TRAJECTORY_STORE_READ_ENABLED=auto`, as
   the API has it. Unset reads as `false`, and the gate refuses with
   `read_flag_false`.
3. Bake 72 h with a clean canary report every hour. An hour in which
   nothing was deduplicated (a gate not open, no extracted span, a canary
   project without `items_v1` spans) or the billing scan fell short of the
   window also alerts and is not clean; its response is to find out why, not
   `--close`. Every alert in the report names its response.

Rollback: `trajectory_store_gate --close` (effective within 60 s), and/or
`dedupMode: off`. Existing `items_v1` rows keep hydrating.

**S6. External canary.**

Do not start S6 until the erasure paths for project scope and span scope have
shipped: no external tenant's project is deduplicated before its stored
content can be erased by project and by span. The release running at S6 (the
one that removes the collector's dormant guard, or a later one) must also carry
the re-poll billing fix, the events-mode path and a passing billing
reconciliation.

Add events-billed projects first, then storage-billed projects. Keep
`billDedupedBytes: false` set, so billing uses raw bytes, until deduped
billing has been measured with more than one collector. Only then remove it;
storage billing then uses the stored bytes (unset bills stored bytes once
dedup runs, which is why the explicit `false` is needed until then). For 7
days the report's billing section must show no event storing more than it
received and no dedup billing outside the canary organisations. Rollback:
`billDedupedBytes: false` bills raw bytes at once while dedup keeps storing;
`trajectory_store_gate --close` stops dedup.

**S7. No item deletion.** Retention is soft delete only: a soft-deleted span
stays in ClickHouse with `is_deleted = 1` and can be restored, so the
trajectory items it points at stay as well. No schedule, setting, command or
Helm value deletes or rewrites `trajectory_items` rows, and this step changes
nothing. `python manage.py trajectory_audit` reports dangling pointers and
over-age reuse; it sends SELECT statements only. Rollback: nothing to undo.

**S8. `dedupMode: on`.** Preconditions:

- The erasure paths for project scope and span scope have shipped (as for S6).
- No `on` for projects that use cluster RCA until the RCA span search no
  longer slows down when spans point into the item store. `on` covers every
  project, so while any project uses cluster RCA, S8 waits for that.
- `billDedupedBytes` stays as S6 left it: still `false` unless deduped
  billing has been measured with more than one collector.

Rollback as in S5.

**The seen store's own Redis (optional).** By default the seen store shares
the collectors' Redis (`FI_AUTH_REDIS_ADDR` on the collector, `REDIS_URL` on
the backend) with metering, the usage stream and the dedup gate key. It can
use its own Redis. Then the seen sets (`traj:seen:v2:*`), `traj:epoch`, the
reservation ledger (`traj:budget:reservations:1`, `traj:budget:initialized:1`)
and the reuse contract (`traj:contract:v2`) move there. The dedup gate key,
metering, the usage stream, the billed claims (`traj:billed:v2:*`) and the
location keys `traj:store:location` and `traj:store:last` stay on the
collectors' Redis. The collector reads `FI_TRAJECTORY_SEEN_REDIS_ADDR` only
while dedup is active, so it takes effect with the release that turns dedup on.
With dedup active, an address set while `FI_TRAJECTORY_SEEN_REDIS=off`, or an
unrecognised `FI_TRAJECTORY_SEEN_REDIS_TLS` value, stops the collector at
startup.

Prepare that Redis first. Its startup memory check needs Redis `maxmemory` or
`FI_TRAJECTORY_SEEN_REDIS_MAX_MB`, and a `noeviction` or `volatile-*` eviction
policy. With any other policy (`allkeys-*` included), or no limit to measure,
the collector keeps dedup off and logs a warning.

The store keeps a random id, `traj:store:id`, on its own Redis. At startup and
every minute each collector writes that id to its own field of the hash
`traj:store:location` on the collectors' Redis, and the last id named to
`traj:store:last`. It removes its field on shutdown. `trajectory_seen_reset`
and `trajectory_store_gate --open` and `--status` compare the id on the store's
Redis (`FI_TRAJECTORY_SEEN_REDIS_URL`, else `REDIS_URL`) with the location
fields written in the last five minutes. When none are that fresh (the
collectors are stopped), they compare with `traj:store:last`. A field that
cannot be parsed is skipped. The check answers no with one of these codes:
`seen_store_location_unreadable` (a Redis cannot be read),
`seen_store_id_unreadable` (a running collector could not read its own store
id), `seen_store_location_split` (running collectors name different stores),
`seen_store_has_no_id` (the store holds no id although collectors named one) and
`seen_store_location_mismatch` (the ids differ). The reset also refuses a
separate store that no collector has ever named
(`seen_store_location_unverified`). The reset refuses with advice for each
case, and `--open` declines by code. `--status` reports `seen_store_location`
as `verified`, `unverified` or a code.

To switch:

1. Prepare the new Redis as above.
2. Run `trajectory_store_gate --close` (as an operator one-shot, as elsewhere
   in this section).
3. In one change, set `FI_TRAJECTORY_SEEN_REDIS_ADDR` (with
   `FI_TRAJECTORY_SEEN_REDIS_PASSWORD` and `FI_TRAJECTORY_SEEN_REDIS_TLS` as
   needed) on every collector and `FI_TRAJECTORY_SEEN_REDIS_URL` on the
   backend, and roll both out. The URL must name the same host and database
   as the collectors' address: another database holds another store id, and
   the checks answer no.
4. Run `trajectory_store_gate --status` until `seen_store_location` reads
   `verified` and its contract writers are the collectors you run (each writes
   its contract field at startup).
5. Run `trajectory_store_gate --open --expect-collectors <n>`. It declines
   while the collectors name another store.

On the old Redis, nothing reads the store's earlier keys afterwards. The seen
sets expire on their own and `traj:contract:v2` within 24 hours, while
`traj:epoch` and `traj:budget:*` never expire, so delete those by hand if the
space matters. Never delete `traj:store:*`, `traj:billed:v2:*` or the gate key
on the collectors' Redis. Moving back is the same steps with the settings
unset; if ClickHouse was restored since the switch, run `trajectory_seen_reset`
on the old store before `--open`.

For restores, finish a switch-over before stopping the collectors. With them
stopped, the reset compares with the last store they named.

OSS releases: release N, which adds the named 040 upgrade, keeps
`FI_TRAJECTORY_DEDUP_MODE` at `off` in both compose files (Standalone also runs
its one collector with `FI_TRAJECTORY_SEEN_REDIS=off`) and leaves
`FI_TRAJECTORY_STORE_READ_ENABLED` unset, so readers stay off; its collector
refuses any other dedup mode. Rolling back to v1.60 or later is safe only while
no `items_v1` row exists; releases before v1.60 refuse the 040 columns and need
a restore from backup. The compose default turns on no earlier than one
release after the upgrade qualifies.

---

## Trajectory store: the hosted rollback floor

Once a region's collector has written deduplicated trajectory rows
(`FI_TRAJECTORY_DEDUP_MODE` or `FI_COMPACT_SPAN_ATTRS` was ever on), those
span rows keep a preview and a pointer into `trajectory_items`. Backend and
collector images from before the first hydration-capable release cannot read
them back. Re-inserting full span rows is not a way back either: the
AggregatingMergeTree rollups (materialized views 008, 010, 012, 016 and 021)
fire on insert and would count every re-inserted span twice. From that point
on, rollback in that region only goes forward.

The hosted deployment repository will enforce this once its rollback-floor
change lands. That change adds `deploy/trajectory-rollback-floor.json`, which
holds, per region:

- a sticky `dedup_ever` marker;
- `min_release`;
- `incapable_digests`, the covered image digests from before the floor.

The backend family and the collector render by digest, so the digest list is
what actually guards them. `min_release` guards only tag-rendered images.

The runbook that change adds beside the file
(`docs/trajectory-rollback-floor.md` in that repository) covers when each
field is set:

- The floor is staged after the first hydration-capable release and one more
  release are live (rollout step S4).
- The marker is set in the same change that first turns the collector's dedup
  env on (S5).

With that change in place, once a region's marker is set, its PR checks and
its rollout executor refuse two things: a target below the floor, and any change that lowers the file.
Before that, the staged values may still be corrected. A manual `helm rollback` is not
checked, so judge the target revision with that runbook first. To stop new
deduplicated writes, close the store gate or set the collector env to off.
Rows already written still need hydration-capable readers, so neither step is
a reason to go below the floor.

---

## What stays (intentional)

These CDC mirrors and CH dictionaries are **not** part of this migration:

- `tracer_trace` → `trace_dict` (used by `spans_mv` enrichment and the
  dashboard project-id routing query)
- `trace_session` → `trace_session_dict` (used by `eval_metrics_hourly_mv`
  for session-target eval rows where `trace_id IS NULL`)
- `tracer_eval_logger` (read directly by the voice list eval-config
  discovery query and the analytics eval-metrics path)
- `tracer_enduser` → `enduser_dict` (end-user attribute attachment)

Their CDC streams + DDL are out of scope for the spans cutover.

# Future AGI TrajectDB migration guide

This guide moves a Future AGI installation from ClickHouse, legacy vector stores, and legacy CDC delivery to TrajectDB v1.14.2. At deployment time the application uses TrajectDB exclusively. There is no application dual-read or dual-write path. Keep the legacy volumes untouched until the soak and rollback retention period ends.

## Safety contract

The migration runner is `futureagi-migrate-to-trajectdb`. It uses an `O_EXCL` lock at `migration.lock`, a mode `0600` SQLite WAL journal, and mode `0600` credential files. Mutating commands are dry-run by default. Add `--execute` only inside the approved change window. Never put a password or token on a command line.

Exit codes are stable. `0` means the phase passed, `1` is an operational error, `2` is reconciliation drift, `3` is a preflight or safety refusal, and `4` means another migration process owns the lock.

## Inventory and plan

```bash
futureagi-migrate-to-trajectdb preflight --state-dir ./migration-state
futureagi-migrate-to-trajectdb plan --state-dir ./migration-state --output ./migration-state/migration_plan.json
```

The plan is explicit for every audited object. `spans`, `traces`, and `scores` use contiguous `bulk-convert` shards. `curated_end_users` and `curated_trace_sessions` use Coordinator HTTP. All twelve broadcast dimensions must be configured before loading. The seventeen PostgreSQL-owned tables use `trajectdb pg-mirror --compat-columns peerdb --target-prefix pg_`. Ten owned vector tables use `export-vectors`, which flattens `Nested(key,value)` into promoted columns and `metadata_json`. `derived_metrics` maps the legacy deletion field to `row_deleted`. Retired tables are archived or skipped.

## OSS Compose

### Standalone

Provision a new `trajectdb-data` volume beside the existing ClickHouse volume. Keep TrajectDB internal on port `4318` to avoid the collector host-port collision.

```bash
futureagi-migrate-to-trajectdb schema --execute --topology standalone-compose
futureagi-migrate-to-trajectdb backfill --execute --topology standalone-compose
futureagi-migrate-to-trajectdb catchup --execute --topology standalone-compose
```

### Distributed or production Compose

Retain the Error Feed Kafka broker. Stage TrajectDB, the pg-mirror service, and the migration bootstrap job. PeerDB and ClickHouse remain untouched until decommissioning.

```bash
futureagi-migrate-to-trajectdb schema --execute --topology distributed-compose
futureagi-migrate-to-trajectdb backfill --execute --topology distributed-compose
```

### Self-hosted Helm

Install the TrajectDB release with a digest-pinned `ghcr.io/future-agi/trajectdb:v1.14.2` image and a separate pg-mirror deployment. Annotate the legacy ClickHouse PVC with `helm.sh/resource-policy: keep`.

```bash
futureagi-migrate-to-trajectdb plan --topology self-hosted-helm
futureagi-migrate-to-trajectdb schema --execute --topology self-hosted-helm
futureagi-migrate-to-trajectdb backfill --execute --topology self-hosted-helm
```

Set query memory to at least 1024 MiB for standalone, 2048 MiB for medium deployments, and 4096 MiB for large deployments. Budget memory for block cache, concurrent heavy queries, memtables, and ReplacingMergeTree compaction.

## Cutover window

1. Stop application writers, collectors, workers, and direct ClickHouse mutators.
2. Drain dead-letter and outbox queues. Record the PostgreSQL LSN and ClickHouse watermark.
3. Run `freeze --execute`, then the final `catchup --execute`.
4. Run every reconciliation level.

```bash
futureagi-migrate-to-trajectdb freeze --execute
futureagi-migrate-to-trajectdb catchup --execute
futureagi-migrate-to-trajectdb verify --levels V1,V2,V3,V4,V5,V6,V7
```

V1 checks exact counts by project and day. V2 checks token and cost aggregates. V3 streams client-side canonical SHA-256 row digests. Do not compare ClickHouse `cityHash64` with TrajectDB `cityHash64`, because the engines implement different hashes. V4 checks stratified deep samples. V5 runs an out-of-band query corpus. V6 invokes `pg-mirror --verify-parity-deep`. V7 checks vector IDs, float32 hashes, exact reference top-10 results, and tenant isolation.

A nonzero verification result aborts the swap. Legacy data remains authoritative and the application can be restarted on the previous release.

After a clean gate:

```bash
futureagi-migrate-to-trajectdb populate --execute
futureagi-migrate-to-trajectdb cutover --execute
futureagi-migrate-to-trajectdb smoke --execute
```

`populate` materializes derived objects and advances continuous-evaluation cursors past the initial snapshot. `cutover` records the receipt used by update crossing guards. Run smoke probes for ingest, list, detail, SQL, vectors, and tenant isolation.

## Cloud cell migration

Cloud migrations are per organization. The edge marks the cell `MIGRATING`, buffers OTLP and direct mutating routes, drains the buffer and pg-mirror, runs V1–V4 and V7, atomically flips the cell, and runs smoke probes. Any failed verification or SLO gate invokes reverse-delta rollback and flips the cell back to `LEGACY`. Keep one org in a cell migration at a time for elephant tenants.

## Rollback

Stop the TrajectDB-only release and retain `T_cut_ns` from the cutover receipt. The reverse-delta exporter reads rows where `ingested_at_ns >= T_cut_ns` and writes JSONEachRow files for the untouched legacy store. Vector `metadata_json` is unflattened to ClickHouse `Nested(key,value)`. Every export is hashed and verified in `rollback_receipt.json`.

```bash
futureagi-migrate-to-trajectdb rollback --t-cut-ns 1735689600000000000 --tables spans feedbacks --output ./rollback --execute
```

The library API requires an explicit TrajectDB reader and legacy writer adapter for live writes. Dry-run mode always produces a receipt plan without writing legacy data. Verify reverse V1 and V2 before restarting the previous application release.

## Decommissioning

Soak for the agreed period with retained backups, clean scrubs, and no rollback events. Then archive compliance data and run the final dry-run first.

```bash
futureagi-migrate-to-trajectdb decommission --topology standalone-compose
futureagi-migrate-to-trajectdb decommission --topology standalone-compose --execute
```

Remove ClickHouse, PeerDB, and retired vector sidecars only after the rollback retention period. Keep customer-owned BYO connectors and the distributed Error Feed Kafka broker.

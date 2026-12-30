# Future AGI TrajectDB migration guide

This guide moves a Future AGI installation from ClickHouse, legacy vector stores, and legacy CDC delivery to TrajectDB v1.14.2. At deployment time the application uses TrajectDB exclusively. There is no application dual-read or dual-write path. Keep the legacy volumes untouched until the soak and rollback retention period ends.

## Safety contract

The migration runner is `futureagi-migrate-to-trajectdb` (`deploy/migration/futureagi_migrate`, Python 3.11 or newer, no packages). It reads the legacy ClickHouse over its HTTP API with `readonly=2` and writes to TrajectDB over HTTP.

- **A phase does its work or fails.** Add `--dry-run` to only see what it would do. Without the stores it needs, a phase refuses.
- **Nothing is left out in silence.** A source table with rows is copied, comes from PostgreSQL, or is listed as not copied with the reason. A table or column the runner does not know stops it. `--accept-loss TABLE` leaves one out on purpose and is recorded.
- **Every phase can run again.** A row is sent only when the target has none with its key, or an older or different one. After an interruption, run the same command with the same `--state-dir`.
- One run at a time: `migration.lock` in the state directory. The journal (`migration_state.sqlite`, mode `0600`) holds progress and receipts, and no credential.

Exit codes: `0` done, `1` failed, `2` the stores differ, `3` refused or not checked, `4` another run holds the lock.

## Connections

| What | Option or variable |
| --- | --- |
| Legacy ClickHouse HTTP URL | `--source-url` or `CLICKHOUSE_URL` |
| Its database | `--source-database` or `CLICKHOUSE_DATABASE` (`default`) |
| Its user and password | `CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD` |
| TrajectDB URL | `--target-url` or `TRAJECTDB_URL` |
| Its key (admin role) | `TRAJECTDB_ADMIN_API_KEY`, else `TRAJECTDB_API_KEY` |
| PostgreSQL, for the mirror | `TRAJECTDB_PG_DSN` (`postgresql://…`) |
| Private CAs | `CLICKHOUSE_CA_CERT`, `TRAJECTDB_CA_CERT` |

`--credential-file` takes a mode `0600` JSON file with `source_user`, `source_password` and `target_api_key` instead. A URL with a password in it is refused. The commands below assume these variables are set, and `STATE=./migration-state` on a disk that survives the run.

If PostgreSQL is migrated apart, every command takes `--skip-postgres=REASON`. Without it and without `TRAJECTDB_PG_DSN`, `preflight`, `populate` and `verify` do not pass.

## 1. Prepare, while the application runs

Start TrajectDB beside the legacy stack with an empty volume: Compose `trajectdb-data`, or the chart's bundled TrajectDB. Do not start the new application release. Keep TrajectDB internal, and keep the ClickHouse volume (Helm: annotate its PVC with `helm.sh/resource-policy: keep`).

```bash
futureagi-migrate-to-trajectdb schema --state-dir $STATE
futureagi-migrate-to-trajectdb preflight --state-dir $STATE
futureagi-migrate-to-trajectdb backfill --state-dir $STATE --dry-run
```

`preflight` checks both servers and their versions, every schema object, a way for every source table, PostgreSQL (`wal_level = logical` and a primary key on every mirrored table), and, with `--target-data-dir` on the target's host, the free space. TrajectDB does not report its disk, so without that option the result says that space was not checked.

Give TrajectDB at least 1024 MiB of query memory for a standalone install, 2048 MiB for a medium one and 4096 MiB for a large one.

## 2. Copy

```bash
futureagi-migrate-to-trajectdb backfill --state-dir $STATE
```

Spans go by project and day, in batches of `--batch-rows` (2000) and at most 3.5 MB. The other tables follow their key. What changes on the way:

- A span's `prompt_tokens`, `completion_tokens` and `cost` become `input_tokens`, `output_tokens` and `cost_usd`; tags and events become lists. TrajectDB stores the total as the sum of the two, so a different total is kept in the attribute `gen_ai.usage.total_tokens`.
- An attribute named like a column that decides whose span it is (`project_id`, `is_deleted`, …) is kept as `attr.<name>`.
- Content that was stored apart (`trajectory_items`) is joined into the span again and checked against its checksum. A span whose content cannot be rebuilt stops the run, since its preview would pass for the content.
- The legacy store can show one span twice, after its type or start changed. The newest is copied, and the result counts the others.
- `traces`, `end_users` and `trace_sessions` become `curated_traces`, `curated_end_users` and `curated_trace_sessions`. Vectors keep their exact 32-bit values, and their metadata becomes `metadata_json`.
- A span with an all-zero id stops the run: TrajectDB would store it under another id. Delete it at the source.

Not copied: aggregate tables no reader uses any more, catalogs derived from the data, retired tables, other copies of PostgreSQL tables, and the 17 tables PostgreSQL owns, which the mirror brings in. `preflight` lists each with its rows and the reason. PeerDB's raw landing tables (`_peerdb_raw_*`) are not looked at.

### Very large stores

Every copy, `verify` and `cutover` first groups all spans of the source by id, to find those it shows twice. On a very large store that needs memory and time on ClickHouse: try `preflight` and a `--dry-run` on a replica first, and measure one `backfill`.

`bulk-convert` turns the spans into the storage files of new shards instead of inserting them:

```bash
futureagi-migrate-to-trajectdb backfill --state-dir $STATE --mode bulk --bulk-out-dir /big/disk/out \
  --shards 4 --cutoff-ts 2026-12-30T00:00:00Z
```

Serve the shards, then run `backfill` as above against their coordinator: it compares every span and copies the other tables. `bulk-convert` reads JSON lines, not Parquet, so the runner exports the spans first and needs the disk space for that. `--object-store s3://…` also publishes the shards. `--broadcast-tables default` converts the tables every shard needs too, and needs TrajectDB 1.14.10.

## 3. Cut over

1. Stop every writer: application, workers, collectors, and anything that writes to ClickHouse directly. Let queues and dead letters drain.
2. Prove it, copy the rest, and fill in what PostgreSQL owns:

```bash
futureagi-migrate-to-trajectdb freeze --state-dir $STATE
futureagi-migrate-to-trajectdb catchup --state-dir $STATE
futureagi-migrate-to-trajectdb populate --state-dir $STATE
```

`freeze` does not stop writers. It refuses while ClickHouse has unfinished mutations, inserts or queued writes, or while a table changes within `--quiet-seconds` (30). `catchup` copies what changed since the backfill, deletions included. It also removes a copied row that was deleted outright at the source, but never one written to TrajectDB after the first `backfill` began: that is a difference for `verify` to report. `populate` waits until the mirror has copied every table and is at most `--mirror-max-lag-ms` (1000) behind, runs `OPTIMIZE TABLE spans FINAL`, and checks the schema and a first read. With `--mirror-status-url` it waits for the mirror service that already runs. Without it, it runs the mirror itself and leaves the checkpoint at `--mirror-checkpoint`: use the service's own checkpoint file, or the service starts over.

3. Compare the stores:

```bash
futureagi-migrate-to-trajectdb verify --state-dir $STATE
```

| Level | Compares |
| --- | --- |
| V1 | live rows by project and day, and by table, also of tables the source does not have |
| V2 | tokens, cost, errors and traces by project and day |
| V3 | a SHA-256 of every row, computed here and never by a database |
| V4 | every column of sampled spans (`--sample`, 10,000) and of every other row. For tables other than spans, V3, V4 and V7 read the source as the copy does |
| V5 | the answers of both stores to the same questions |
| V6 | PostgreSQL against its mirror (`pg-mirror --verify-parity-deep`) |
| V7 | vectors byte for byte, their tenants, and exact nearest neighbours in tables of up to 200,000 vectors |

Exit code `2` means a difference; the output names rows by id and columns by name, never content. Run `catchup`, which copies the spans of the days that differ again, then `verify`. A level that compared nothing is `NOT_RUN`, and the exit code is `3`.

4. Pass the gate, then start the new release:

```bash
futureagi-migrate-to-trajectdb cutover --state-dir $STATE
```

`cutover` changes neither store. It refuses unless `freeze`, a later `catchup`, `populate` and a passed `verify` are recorded and the source has not changed since. It records the time `T_cut_ns` for a rollback. From then on `backfill` and `catchup` refuse, because they could overwrite what the application writes.

Any failure before this point leaves the legacy store as it was: start the previous release again.

## Cloud cell migration

Cloud migrations are per organization. The library (`futureagi_migrate.cloud`) orders the steps for one cell: fence, drain, verify, flip, smoke, and rollback on any failure. The edge's own fence, drain and flip are passed in by the caller. The command line works on whole stores and does not select an organization. Keep one organization in a migration at a time for elephant tenants.

## Rollback

The legacy store still has everything up to the cutover. To take back what TrajectDB received since, stop the new release and export it:

```bash
futureagi-migrate-to-trajectdb rollback --state-dir $STATE --output ./rollback --tables spans saved_tags
```

It writes one file of JSON lines per table with the rows since `T_cut_ns`, and `rollback_receipt.json` with their hashes. The rows have TrajectDB's columns, and **loading them into ClickHouse is not automated**. Until it is, treat them as an archive, and decide before the cutover how much new data a rollback may lose.

## Decommissioning

Soak for the agreed period with retained backups, clean scrubs, and no rollback events, then archive what compliance requires. The runner removes nothing; `decommission --dry-run --topology …` lists the services to take down by hand. Keep customer-owned BYO connectors and the distributed Error Feed Kafka broker.

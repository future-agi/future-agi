# Future AGI TrajectDB migration guide

This guide moves a Future AGI installation from ClickHouse, legacy vector stores, and legacy CDC delivery to TrajectDB v1.14.2. At deployment time the application uses TrajectDB exclusively. There is no application dual-read or dual-write path. Keep the legacy volumes untouched until the soak and rollback retention period ends.

## The three steps

At any moment one store takes writes: ClickHouse until step 3, TrajectDB from then on.

| Step | What happens | Who writes where |
| --- | --- | --- |
| [1. Transfer](#1-transfer-while-the-application-runs) | Start TrajectDB beside the old stack, copy everything from ClickHouse, let `pg-mirror` take its snapshot of PostgreSQL | The old release, to ClickHouse |
| [2. Verify](#2-verify-with-the-writers-stopped) | Stop the writers, copy the rest, compare both stores: V1 to V7 pass and `cutover` accepts | Nobody |
| [3. Switch](#3-switch) | Stop ClickHouse, start the new release | The new release, to TrajectDB only |

The phases run in this order:

`schema → preflight → backfill → freeze → catchup → populate → verify → cutover`

`freeze` and `catchup` refuse without a `backfill`, `populate` without a `catchup` that ran after `freeze`, and `cutover` without all of them. `catchup` and `verify` may also run earlier, to shorten the window or to see how far the copy is, but only the last ones count.

`freeze` comes before the last `catchup`, because only a copy made after the writers stopped can be complete. `populate` comes after that `catchup` and before `verify`, because it changes what `verify` compares: a `backfill`, `catchup` or `populate` cancels an earlier `verify`, and `cutover` then asks for a new one.

The downtime is step 2 and the start in step 3. It depends on what changed since the first copy and on the size of `verify`, which reads every row of both stores: time one `backfill` and one `verify` before you announce a window. Up to step 3, going back is starting the old release again.

**Do not start the new release before step 3.** It would write to TrajectDB while the old data is still missing there, and `verify` could not call the two stores equal. If it did run already, for instance because `bin/install` upgraded in place, see [The new release already ran](#the-new-release-already-ran).

## Safety contract

The migration runner is `futureagi-migrate-to-trajectdb` (`deploy/migration/futureagi_migrate`, Python 3.11 or newer, no packages). It reads the legacy ClickHouse over its HTTP API with `readonly=2` and writes to TrajectDB over HTTP.

- **A phase does its work or fails.** Add `--dry-run` to only see what it would do. Without the stores it needs, a phase refuses.
- **Nothing is left out in silence.** A source table with rows is copied, comes from PostgreSQL, or is listed as not copied with the reason. A table or column the runner does not know stops it. `--accept-loss TABLE` leaves one out on purpose and is recorded. A single row that cannot be copied is set aside by name, see [Rows that cannot be copied](#rows-that-cannot-be-copied).
- **Every phase can run again.** A row is sent only when the target has none with its key, or an older or different one. After an interruption, run the same command with the same `--state-dir`.
- One run at a time: `migration.lock` in the state directory. The lock of a run that was killed is replaced by the next run on the same host. One from another host needs `--break-lock`, because nobody can tell from here whether that run still works. The lock of a running process is never replaced. `status` and `report` need no lock: `status` shows who holds it, what is done and how many rows are set aside.
- The journal (`migration_state.sqlite`, mode `0600`) holds progress and receipts, and no credential.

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

The host that runs the commands must reach all three stores and, with `--mirror-status-url`, the mirror's port 8082. It also needs `psql` and the `trajectdb` binary of the target's version (`--trajectdb-binary`), which compare PostgreSQL with its mirror. The Compose files publish only TrajectDB (`127.0.0.1:14318`), so run the commands on the Compose network, or publish the other ports on `127.0.0.1` for the time of the migration.

## 1. Transfer, while the application runs

Start TrajectDB alone beside the legacy stack, with an empty volume: Compose `trajectdb-data` (`docker compose up -d --no-deps trajectdb` from the new release's files, with the same project name), or the chart's bundled TrajectDB. Keep TrajectDB internal, and keep the ClickHouse volume (Helm: annotate its PVC with `helm.sh/resource-policy: keep`).

```bash
futureagi-migrate-to-trajectdb schema --state-dir $STATE
futureagi-migrate-to-trajectdb preflight --state-dir $STATE
futureagi-migrate-to-trajectdb backfill --state-dir $STATE --dry-run
```

After `schema`, and not before, start the mirror as well (`docker compose up -d --no-deps trajectdb-pg-mirror`). It takes its snapshot of the 17 PostgreSQL tables now and then follows their changes, so that step 2 only waits for the last of them. Pass its status URL to `populate` and `verify` with `--mirror-status-url`. Before `schema`, the mirror would make those tables itself, with other columns than the application reads. Without a mirror service, `populate` runs one for as long as the snapshot takes.

`preflight` checks both servers and their versions, every schema object, a way for every source table, PostgreSQL (`wal_level = logical` and a primary key on every mirrored table), and, with `--target-data-dir` on the target's host, the free space. TrajectDB does not report its disk, so without that option the result says that space was not checked.

#### Memory of the target

`--max-query-memory-mb 512` on `trajectdb serve` is a **per-query** cap on
TrajectDB v1.14.2. It is not a global server limit, so concurrent readers can
use more than 512 MiB together. The 2–4 GiB profile is only for a small
single-user or development store. A multi-reader store with 500k–2M+ spans
needs 16–32 GiB of RAM headroom on v1.14.2. TrajectDB v1.14.16 is expected to
add `--max-total-query-memory-mb` for a server-wide cap.

Keep 512 MiB per query for ordinary migration and application traffic, and
raise it only with measured headroom. A higher per-query value does not protect
the host when many readers run at once. If a migration statement needs more,
run it while writers are stopped and restore the normal setting before step 3.

### Metric tables

The 15 tables of derived metrics are of two kinds.

- `derived_metric_inputs`, `derived_metric_results` and `derived_metric_commits` hold what users saved. A saved snapshot cannot be calculated again, so they are copied. `schema` adds the columns they need.
- The other 12 (`metric_*`, `list_current_*`, `derived_metric_snapshot_units`, `derived_metric_snapshot_buckets`) are working data that the metrics worker computes. They hold ClickHouse aggregate states or columns that TrajectDB does not have, so `preflight` refuses while they have rows, and names each with the reason.

`--skip-rebuildable-derived-metrics` leaves out those 12, all of them together: totals without their checkpoint would be read as complete. Pass it to every phase from `preflight` to `rollback`. It accepts no other table. **After the switch, each metric needs a new backfill from its spans, and the runner does not start it.** PostgreSQL still records the old coverage, so until then a metric can show no values for days it calls computed. A project with more spans than `METRICS_BACKFILL_MAX_SPANS` starts without history.

### Copy

```bash
futureagi-migrate-to-trajectdb backfill --state-dir $STATE
```

Spans go by project and day, in batches of `--batch-rows` (2000) and at most 3.5 MB. `--workers` (4) is the number of project days, and before that of other tables, that are copied at the same time. More workers need more of both servers: raise it only after a measured run, since 8 were slower than 4 in ours. A store with one project and few days gains little from it. After the first error no other part starts, and the next run goes on from there. What changes on the way:

- A span's `prompt_tokens`, `completion_tokens` and `cost` become `input_tokens`, `output_tokens` and `cost_usd`; tags and events become lists. TrajectDB stores the total as the sum of the two, so a different total is kept in the attribute `gen_ai.usage.total_tokens`.
- An attribute named like a column that decides whose span it is (`project_id`, `is_deleted`, …) is kept as `attr.<name>`.
- Content that was stored apart (`trajectory_items`) is joined into the span again and checked against its checksum. A span whose content cannot be rebuilt is set aside, since its preview would pass for the content.
- The legacy store can show one span twice, after its type or start changed. The newest is copied, and the result counts the others.
- `traces`, `end_users` and `trace_sessions` become `curated_traces`, `curated_end_users` and `curated_trace_sessions`. Vectors keep their exact 32-bit values, and their metadata becomes `metadata_json`.
- A span that ends before it starts, as clocks that disagree give, gets its start as its end, because TrajectDB stores no other. The end that was sent is kept in the attribute `fi.legacy`.
- `nan` and `inf` in a number attribute, which JSON cannot say, move to `fi.legacy` as text (`not_finite`). A cost of `nan` becomes 0.

Not copied: aggregate tables no reader uses any more, catalogs derived from the data, retired tables, other copies of PostgreSQL tables, and the 17 tables PostgreSQL owns, which the mirror brings in. `preflight` lists each with its rows and the reason. PeerDB's raw landing tables (`_peerdb_raw_*`) are not looked at.

### Rows that cannot be copied

Years of data hold rows that TrajectDB does not take. The runner sets such a row aside and goes on. It stays in ClickHouse, and nothing changes it there.

| Row | Why |
| --- | --- |
| Text that is not UTF-8 | TrajectDB takes JSON |
| `attributes_extra` or `metadata` that is not JSON, `tags` that is an object, a span event whose time is a number | It has no certain meaning |
| A span that starts at or before 1970-01-01, or whose id is all zeros | TrajectDB refuses the one and stores the other under another id |
| A preview whose content is gone or does not match its checksum | The preview would pass for the content |
| A second live row under a key that keeps one, such as two vectors of one feedback | One would replace the other. The one with the lower id is copied |
| Any other row that TrajectDB refuses with a 400, such as a vector of another size than its column | The reason is TrajectDB's |

`quarantine.jsonl` in the state directory (mode `0600`) lists each one: the table, its ids, the reason and the time. It never has the content, but the key of a row can be a name that a customer chose. The result of every phase counts them by table under `quarantined`.

- `--max-quarantine-rows` (1000) is the most that may be set aside in all. One more stops the run with exit code `1`, and `0` stops it at the first. A busy server, a lost connection or a limit never sets a row aside: that stops the run.
- **Read the list before `cutover`.** `cutover` accepts these rows as missing, and shows their number.
- `verify` leaves out exactly the rows on the list, each in the version it was judged in. A bad row that is not on it is a difference.
- When a copied span later gets a state that cannot be copied, its older copy is removed, since it would pass for the present one.
- To bring a row in, correct it in ClickHouse and run `catchup`. Every run judges the rows on the list again.

### Very large stores

Every copy, `verify` and `cutover` first groups all spans of the source by id, to find those it shows twice. On a very large store that needs memory and time on ClickHouse: try `preflight` and a `--dry-run` on a replica first, and measure one `backfill`.

`bulk-convert` turns the spans into the storage files of new shards instead of inserting them:

```bash
futureagi-migrate-to-trajectdb backfill --state-dir $STATE --mode bulk --bulk-out-dir /big/disk/out \
  --shards 4 --cutoff-ts 2026-12-30T00:00:00Z
```

Serve the shards, then run `backfill` as above against their coordinator: it compares every span and copies the other tables. `bulk-convert` reads JSON lines, not Parquet, so the runner exports the spans first and needs the disk space for that. `--object-store s3://…` also publishes the shards. `--broadcast-tables default` converts the tables every shard needs too, and needs TrajectDB 1.14.10.

## 2. Verify, with the writers stopped

1. Stop every writer: application, workers, collectors, and anything that writes to ClickHouse directly. Let queues and dead letters drain. ClickHouse itself keeps running: every command of this step reads it.
2. Prove it, copy the rest, and fill in what PostgreSQL owns:

```bash
futureagi-migrate-to-trajectdb freeze --state-dir $STATE
futureagi-migrate-to-trajectdb catchup --state-dir $STATE
futureagi-migrate-to-trajectdb populate --state-dir $STATE
```

`freeze` does not stop writers. It refuses while ClickHouse has unfinished mutations, inserts or queued writes, or while a table changes within `--quiet-seconds` (30). `catchup` copies what changed since the backfill, deletions included. It also removes a copied row that was deleted outright at the source, but never one written to TrajectDB after the first `backfill` began: that is a difference for `verify` to report. `populate` waits until the mirror has copied every table and has applied every change that PostgreSQL had when `populate` began. The mirror must be at most `--mirror-max-lag-ms` (1000) behind, and at most `--mirror-max-wal-lag-bytes` (1 MiB) of PostgreSQL's log may wait. The lag in time alone proves nothing: it was 0 with 605 MB of changes waiting. Then `populate` runs `OPTIMIZE TABLE … FINAL` on the 17 mirrored tables and on `spans`, and checks the schema and a first read. The one on `spans` took 11 minutes for 3 million spans. With `--mirror-status-url` it waits for the mirror service that already runs. Without it, it runs the mirror itself and leaves the checkpoint at `--mirror-checkpoint`: use the service's own checkpoint file, or the service starts over.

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
| V6 | every mirrored row against PostgreSQL, see [below](#v6-postgresql-and-its-mirror) |
| V7 | vectors byte for byte, their tenants, and exact nearest neighbours in tables of up to 200,000 vectors |

Exit code `2` means a difference; the output names rows by id and columns by name, never content. Run `catchup`, which copies the spans of the days that differ again, then `verify`. A level that compared nothing is `NOT_RUN`, and one that broke off, for instance for lack of memory, is `ERROR`. Neither says that a row differs, neither passes `cutover`, and the exit code is `3`.

#### V6, PostgreSQL and its mirror

1. `verify` first runs `OPTIMIZE TABLE pg_… FINAL` on every mirrored table. It joins the versions of each row and changes no answer. Without it, a check of a table with a long history of changes filled the server's memory. `verify --dry-run` leaves it out. Rows deleted in PostgreSQL keep their mark, so a running mirror can go on.
2. Tables of up to 50,000 rows are compared by `pg-mirror --verify-parity-deep`.
3. A larger one is compared by the runner, column by column, 2,000 keys at a time. The mirror's own check sorts the whole table for every page of 2,000 rows, 9.4 s a page at 500,000 rows. By key, 150,000 rows took 1 second in our test. A table for which the mirror gave no answer is compared the same way.

A table that neither way could compare is listed under `not_checked` with the reason.

4. Pass the gate:

```bash
futureagi-migrate-to-trajectdb cutover --state-dir $STATE
```

`cutover` changes neither store. It refuses unless `freeze`, a later `catchup` and `populate` are recorded, the last `verify` passed every level (V6 may be skipped with `--skip-postgres=REASON`), and the source has not changed since. A `verify` of only some `--levels` is not enough. It records the time `T_cut_ns` for a rollback. From then on `backfill` and `catchup` refuse, because they could overwrite what the application writes.

Any failure before this point leaves the legacy store as it was: start the previous release again.

> **Do not run `pg-mirror --verify-parity-deep --heal-drift` by hand on `usage_apicalllog`.** The check compares keys with their type. `usage_apicalllog.id` is a `bigint` in PostgreSQL, and a TrajectDB store set up by an earlier version of this schema holds it as text. There the check reports every row as missing and as extra (`[100]` against `["100"]`) although nothing is wrong, and `--heal-drift` would act on each of them. `verify` knows this case: it compares the rows of such a table by what they say, column by column, and names it under `key_type_differs` in V6. Any other difference is still drift. It refuses `--mirror-arg=--heal-drift`; to copy a table again, use `populate`.

## 3. Switch

Only after `cutover` accepted:

1. Stop ClickHouse, and PeerDB where it ran. Keep their volumes.
2. Start the new release. It writes to TrajectDB only; nothing writes to both stores.
3. Send a trace and see it in Observe, then run `futureagi-migrate-to-trajectdb smoke --state-dir $STATE`.

## The new release already ran

`bin/install` upgrades in place: the new release then writes to TrajectDB, and the old data is still in the ClickHouse volume. Nothing is lost, and the old data can still be copied:

1. Start the old ClickHouse container again if it is gone, on its old volume. Nothing writes to it any more.
2. Run `preflight`, `backfill` and `catchup` as above.

The runner sees that the tables had rows before its first copy (`target_had_rows` in the result). It then removes nothing from them that ClickHouse lacks, and where both have a row under one key and ClickHouse keeps no version, the application's row stays. `verify` reports the rows of the new release as differences, so it exits with `2` and `cutover` refuses. There is nothing left to cut over. Look at the examples of V4 (up to 20): `missing_in: source` is a row of the new release, `missing_in: target` is one that did not arrive, for which `catchup` runs again.

## Cloud cell migration

Cloud migrations are per organization. The library (`futureagi_migrate.cloud`) orders the steps for one cell: fence, drain, verify, flip, smoke, and rollback on any failure. The edge's own fence, drain and flip are passed in by the caller. The command line works on whole stores and does not select an organization. Keep one organization in a migration at a time for elephant tenants.

## Rollback

**A rollback loses what came after the cutover until someone loads it by hand.** The legacy store still has everything up to the cutover, and nothing of this tool writes to it. Decide before the cutover how much new data a rollback may lose. PostgreSQL is not rolled back: it was and is the one place of what it owns.

Stop the new release, start ClickHouse again, and export what TrajectDB received since:

```bash
futureagi-migrate-to-trajectdb rollback --state-dir $STATE --output ./rollback
```

- `<table>.jsonl` has the rows written since `T_cut_ns`, of every table the application writes, also of those that were empty before. A table that does not say when a row was written is there as a whole (`whole_tables`).
- `<table>.deleted.jsonl` has the keys of rows deleted since. TrajectDB shows no deleted row, so they are found by comparison with ClickHouse. That is why it has to run.
- `rollback_receipt.json` has the counts and the hashes. Its status is `EXPORTED_NOT_RESTORED` and `legacy_store_written` is `false`.

`--tables` exports only some. It is refused while another table changed since the cutover, unless `--accept-loss TABLE` names each one left out. The rows have TrajectDB's columns, and **loading them into ClickHouse is not automated**: the files are an archive.

## Decommissioning

Soak for the agreed period with retained backups, clean scrubs, and no rollback events, then archive what compliance requires. The runner removes nothing; `decommission --dry-run --topology …` lists the services to take down by hand. Keep customer-owned BYO connectors and the distributed Error Feed Kafka broker.

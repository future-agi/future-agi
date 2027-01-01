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

The migration runner is `futureagi-migrate-to-trajectdb` (`deploy/migration/futureagi_migrate`, Python 3.11 or newer; uses `orjson` automatically when installed with stdlib `json` fallback). It reads the legacy ClickHouse over its HTTP API with `readonly=2` and writes to TrajectDB over HTTP. One command writes to ClickHouse, `rollback-apply`, and only with `--confirm-restore`.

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

Spans go by project and day, in batches of `--batch-rows` (2000) and at most 3.5 MB. `--workers` (4) is the number of project days, and before that of other tables, that are copied at the same time. More workers need more of both servers: raise it only after a measured run, since 8 were slower than 4 in ours. A store with one project and few days gains little from it. For many millions of spans use [`--processes`](#more-processes) instead. After the first error no other part starts, and the next run goes on from there. What changes on the way:

- A span's `prompt_tokens`, `completion_tokens` and `cost` become `input_tokens`, `output_tokens` and `cost_usd`; tags and events become lists. Wrapped ClickHouse tag objects `{"values": [...]}` (including OTel protobuf `AnyValue` items such as `{"string_value": "prod"}`, `int_value`, `double_value`, `bool_value` and camelCase variants) are unwrapped into string tag arrays (unexpected non-empty tag objects yield `[]` and are preserved under `fi.legacy`), numeric span event timestamps (`timestamp`/`time` in s/ms/µs/ns) are converted to epoch nanoseconds, OTel statuses (`ok`, `error`, `unset`) are canonicalized to uppercase, and `resource_attrs['metadata']` is merged consistently with the `metadata` column. TrajectDB stores the total as the sum of the two, so a different total is kept in the attribute `gen_ai.usage.total_tokens`.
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
| `attributes_extra` or `metadata` that is not JSON, `tags` that is neither a list nor an object, a span event whose timestamp is boolean/non-finite/out-of-range | It has no certain meaning |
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

#### Which way

| | `backfill --processes N` | `bulk` |
| --- | --- | --- |
| Writes | inserts into a running TrajectDB | the storage files of new shards |
| Use it for | one server, OSS and self-hosted, up to some tens of millions of spans | a new sharded cell, shards in cold storage (`--object-store`), 100M spans and more |
| The application's new spans | the next `catchup` | `backfill` and `catchup` against the served shards |
| Extra disk | none | the export as JSON lines (~5 KB/span plain, or ~6x smaller with `--bulk-compress zstd`), and the shards |
| After an interruption | goes on; a part that broke off is compared again | resumes completed staging tasks automatically (or with `--resume`) from atomic `.tmp` checkpoints; publishing can also be repeated by itself |

#### More processes

```bash
futureagi-migrate-to-trajectdb backfill --state-dir $STATE --processes 8
```

Decoding and converting a span is CPU work, and the threads of one Python process share one CPU, so `--workers` does not speed it up. `--processes N` (or `auto`: one per CPU, at most 16; or `FUTUREAGI_MIGRATE_PROCESSES`) converts spans in processes of their own for `backfill`, `catchup` and `bulk`, and partitions both span verification and large non-span table verification for `verify`. Large non-span tables with string/UUID sorting keys (such as `property_catalog.observed_attribute_values`) split into disjoint key partitions copied and verified in parallel across `--processes` (or across `--workers` when `--processes 1`) with exact V1–V7 parity, and unchanged tables with version/timestamp watermarks are skipped in one aggregate check on `catchup`. The default is 1. The other tables still use `--workers`. A project day of more than 100,000 spans is cut into equal stretches of time, so one large project is shared as well. Only the first process writes the journal and the quarantine list, and `--max-quarantine-rows` is one limit for all.

Transient mid-stream ClickHouse read drops (socket resets, `IncompleteRead`, truncated lines, and `DB::NetException` / `Code: 159` / `209` / `210` timeouts) retry automatically from the last committed cursor in `backfill`, `catchup`, `verify`, `trajectory_items` lookups, and per-task `bulk` staging without losing committed unit progress. Span conversion runs in a single pass per span (reusing unchanged JSON text and avoiding duplicate encode/decode round-trips).

Measured on an 18-core Mac that other work kept busy (load 25), 100,000 spans of 4.9 KB, ClickHouse 25.3 and one TrajectDB 1.14.2 on the same machine:

| | 1 process | 4 processes | 8 processes |
| --- | --- | --- | --- |
| Reading, converting and writing files (the first half of `bulk`) | 11,200 spans/s | 39,400 spans/s | 68,000 spans/s |
| `backfill` into one TrajectDB, as a whole | 4,100 spans/s | 4,500 spans/s | not measured |

**The conversion scales; one TrajectDB server does not take spans faster because of it.** That server took about 5,300 spans a second here, with 4 connections or with 8, and `bulk-convert` made about 6,400. So add processes while the runner's CPU is the limit, and stop when TrajectDB's is. An earlier rehearsal on a Linux VM reached 1,184 spans/s with one process and its one CPU full: there more processes should help, up to what that server takes. It has not been measured again there.

Each process also runs a sorted `FINAL` read on ClickHouse. If that answers `Code: 241` (memory limit), use fewer processes or a lower `max_threads` for the user that reads.

#### Bulk

```bash
futureagi-migrate-to-trajectdb bulk --state-dir $STATE --processes 16 --bulk-out-dir /big/disk/out \
  --bulk-compress zstd --shards 4 --cutoff-ts 2026-12-30T00:00:00Z --object-store gs://my-bucket/trajectdb-cell-1
```

(`backfill --mode bulk` is the same.) It estimates uncompressed bytes per project-day (and per hour for heavy days so single-hour 1 MB/span spikes never OOM ClickHouse), splits heavy days by both row count and `--bulk-part-bytes` (default 256 MiB), and packs tasks and staged files within `--bulk-file-bytes` (default 512 MiB) and 500,000 rows. It exports spans as unordered JSON lines in a single pass (omitting ClickHouse `ORDER BY` to prevent wide-row sort OOMs across parallel workers, with `send_timeout=300`, `receive_timeout=300`, `max_bytes_before_external_sort=536870912`, and per-task retry on transient mid-stream drops), runs `trajectdb bulk-convert`, and compares the numbers. Each staging task writes atomically to `*.tmp` files before renaming and checkpoints its completion in the journal, so an interrupted run resumes where it left off (automatically when re-run with matching flags, or explicitly with `--resume`). Pass `--bulk-compress zstd` to write `.jsonl.zst` files natively read by `trajectdb bulk-convert` and `backfill` search-index loading. Only when every span is in a shard does it publish them, so nothing incomplete gets into the store. If publishing fails, the message has the command that repeats only that. The converter finds its credentials itself, as the workload's service account; no key goes on the command line. `--bulk-arg=OPTION` passes one more option, such as `--bulk-arg=--gcs-use-gcloud-auth` or `--bulk-arg=--segment-rows=65536`.

The marks of root spans and tags (`fi.is_root`, `fi.tags`) are in the files, and a sender's attribute with such a name is `attr.<name>`, as with `backfill`. Shards that an earlier version of this tool made lack the metadata, the resource, the extra attributes and other columns of their spans: make them again.

`--broadcast-tables default` converts the tables every shard needs too, and needs TrajectDB 1.14.10. Bulk staging also builds `span_search_index` in the same ClickHouse pass by default, and upon completion `bulk` records per-unit `spans:<project>/<day>` watermarks in the journal. Use `--no-search-index` only when the derived index is intentionally omitted. With the default `--with-search-index`, `backfill` loads the staged `search-index-*.jsonl[.zst]` files in parallel across `--processes` (resumable per file and batch) before `copy_spans()`, clears the pending receipt once every file is inserted, copies non-span tables, and skips unchanged bulk span units without re-reading them from ClickHouse (copying only units whose ClickHouse count/version mark changed or new units added since `bulk`). `verify` and `cutover` refuse while that receipt remains pending.

#### The playbook for 100 million spans

1. Rehearse on a replica or a restored backup, with the hardware of the real run. Time `bulk` or `backfill` of a few million spans, and `verify`.
2. Cloud, a new cell: `bulk --processes 16 --object-store gs://…`. Start the shards on their files, or on the store. Run `schema`, then `backfill --processes 8` against the coordinator. It copies the other tables, loads the staged `span_search_index` across `--processes`, skips unchanged bulk span units with zero ClickHouse span reads, and copies only units that changed or arrived since `bulk`.
3. OSS, one server: `schema`, `preflight`, then `backfill --processes 4`, and more while the server has CPU left.
4. Run `catchup --processes N` until it finds little, then continue with step 2 of this guide.

What to expect at the rates above, which are those of one busy Mac and no promise:

| 100M spans | Hours |
| --- | --- |
| `backfill` at 1,184 spans/s, as in the VM rehearsal with one process | 23 |
| `backfill` at 4,500 spans/s | 6 |
| `bulk`: export at 39,400 spans/s, then conversion at 6,400 | 0.7 + 4.3 |

**`verify --processes N` compares span project-days and large partitioned non-span tables (such as `observed_attribute_values`) in spawned processes**, and merges the same V1–V7 results as one process. With `--processes 1`, `--workers N` still verifies partitioned non-span tables concurrently. It reads every span of both stores while the writers are stopped. At this size it can take longer than the copy, so its time from the rehearsal decides the window.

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

The legacy store has everything up to the cutover. What came after is exported from TrajectDB and written back to ClickHouse by two commands. PostgreSQL is not rolled back: it was and is the one place of what it owns.

1. Stop the new release and every other writer. Start ClickHouse again, and **not yet the previous release**.
2. Export what TrajectDB received since (`rollback`).
3. Look at what would be written (`rollback-apply --dry-run`), then write it (`rollback-apply --confirm-restore`).
4. Start the previous release.

```bash
futureagi-migrate-to-trajectdb rollback --state-dir $STATE --output ./rollback
futureagi-migrate-to-trajectdb rollback-apply --state-dir $STATE --rollback-dir ./rollback --dry-run
futureagi-migrate-to-trajectdb rollback-apply --state-dir $STATE --rollback-dir ./rollback --confirm-restore
```

### The export

- `<table>.jsonl` has the rows written since `T_cut_ns`, of every table the application writes, also of those that were empty before. A table that does not say when a row was written is there as a whole (`whole_tables`).
- `<table>.deleted.jsonl` has the keys of rows deleted since. TrajectDB shows no deleted row, so they are found by comparison with ClickHouse. That is why it has to run.
- `rollback_receipt.json` is the manifest: the number of rows and the SHA-256 of each file, and the columns of each table. The export alone writes nothing to ClickHouse (`EXPORTED_NOT_RESTORED`).

`--tables` exports only some. It is refused while another table changed since the cutover, unless `--accept-loss TABLE` names each one left out. The export is also refused once ClickHouse was written to after the cutover, because a new row there would look like one that was deleted in TrajectDB. The rows have TrajectDB's columns. Keep the files: they are the only copy until the restore is done.

### The restore

`rollback-apply` needs ClickHouse and the files, and no TrajectDB. Its user needs `INSERT` on the legacy tables. Before the first write it

- checks the SHA-256 and the number of rows of **every** file against the manifest, and the manifest against the journal in `--state-dir`;
- checks that ClickHouse has each table with an engine and columns that can take the rows;
- converts every row. One that has no place there, such as a project that is no UUID or a number too large for its column, stops it. `--max-unrestorable-rows N` (0) leaves out up to N and names them in the result.

Any of these ends with exit code `3` and an untouched ClickHouse. Then it writes in batches of `--batch-rows`, repeats what failed for a moment (`--retries`), and reads back what it wrote. It ends well only when every row and every deletion of the manifest is accounted for. A few values only ClickHouse itself can refuse, while it writes: the command then stops with exit code `1`.

**It can run again.** It sends only what ClickHouse lacks or has in an older version, so after an interruption run the same command. A row that the previous release wrote later stays (`kept_newer`). The receipt is in the journal (`report`).

What the rows become:

- `start_ns` and `end_ns` are UTC times with six digits again, `input_tokens`, `output_tokens` and `cost_usd` are `prompt_tokens`, `completion_tokens` and `cost`, and the attributes are back in `attrs_string`, `attrs_number` and `attrs_bool`. The marks `fi.is_root` and `fi.tags` go, `attr.<name>` gets its name back, and `_version` stays the same.
- A deleted span or trace, also one erased with `PURGE TRACE`, gets a row with `is_deleted = 1` (`deleted = 1` for vectors) and the next version, under its whole sorting key.
- ClickHouse sorts spans by type, service and hour too. When one of these changed after the cutover, the old copy is marked deleted, or both would show (`replaced`). An older duplicate that ClickHouse already had of a restored span goes the same way.
- What the legacy table has no column for is kept in `attributes_extra` under `fi.trajectdb`, for instance `workspace_id`. For other tables the result counts it under `columns_without_a_place`.
- Some things TrajectDB did not keep apart, and they do not come back as they were: tags that were objects are names, a span without an end has one, and an attribute that says the same as a key of the metadata or the resource is only there.

ClickHouse has no table for a few that are new in the TrajectDB release, such as `deleted_traces` and `simulation_recording_provenance`. If they have rows, the restore names them and asks for `--accept-loss TABLE`. The same is so for a deletion in a table that has no column to mark one. With `--skip-rebuildable-derived-metrics` the 12 rebuilt metric tables are left out.

For another migration after a rollback, use a new `--state-dir` and an empty TrajectDB.

## Decommissioning

Soak for the agreed period with retained backups, clean scrubs, and no rollback events, then archive what compliance requires. The runner removes nothing; `decommission --dry-run --topology …` lists the services to take down by hand. Keep customer-owned BYO connectors and the distributed Error Feed Kafka broker.

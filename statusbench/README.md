# statusbench: TH-8459 PR #5342 status-seed bench (VM only)

This directory is committed as the top-level `statusbench/` of ONE scratch commit made directly on the PR #5342
head on public GitHub. It runs only on a disposable GCP VM. Nothing here runs on a workstation.

It measures the span-list cursor walk with a status filter, base against head:

- **head** = PR #5342 head `f2c3fefeb...` (branch `perf/span-list-status-seed`), THREE commits on base (the third is
  test-only: the chdb test fixture fix). Native
  `status` equals/in joins the ordinary CH25 span seed after the latest-state collapse
  (`post_collapse_seed_admissible`), the status lane takes the row-budgeted seed width policy
  (`FILTER_SELECTOR_SPAN_SEED_TARGET_READ_ROWS`) and issues no `population_time_discovery`.
- **base** = the PR's base, the merge-base with dev = origin/dev `5c416a54e...` (already contains #5251's carry
  change). It is passed explicitly; nothing derives it.

## SHA contract (`bootstrap.sh`, every check STOPs the run)

Arguments: `run_all.sh <scratch_sha> <head_sha> <base_sha>`, all full 40-hex shas.

1. Each argument is 40 lowercase hex; head starts with `f2c3fefeb`, base with `5c416a54e`; the three differ.
2. `git fetch --depth 8 origin <base> <head> <scratch>`: every sha fetched explicitly. BASE..SCRATCH is 4 commits
   (3 PR + 1 scratch), so depth 8 >= 4 + 2 with margin; the script re-checks `DEPTH >= count + 2` after counting.
3. `cat-file -e` for all three commits; then ancestry before any count: base is an ancestor of head, head is an
   ancestor of scratch, `merge-base(base, head) == base`.
4. `rev-list --count base..head == 3`, `head..scratch == 1`, no merge commit in base..scratch; `scratch^` equals
   the full head sha (direct parent); the chain is logged (`git log base..scratch`).
5. head..scratch changes only `statusbench/` (`git diff --name-only --no-renames`, so a rename cannot hide a path).
6. base..head (`--no-renames`) changes only `futureagi/tracer/` (the two worktrees share one `.venv` synced from head) and includes
   `query_builders/latest_filter_predicates.py`, `query_builders/span_list.py` and `v2/query_builders/span_list.py`
   (all under `futureagi/tracer/services/clickhouse/`); the list goes to `results/change-files.txt`.
7. Marker `post_collapse_seed_admissible`: present in head's `latest_filter_predicates.py` and
   `v2/query_builders/span_list.py`; `git grep` finds it nowhere under `futureagi/` in base.
8. `results/states.txt` = `base`, `head`, `scratch` lines; `results/blobs.txt` = blob ids of the three files in
   both commits. Worktrees `/srv/c/wt-base` and `/srv/c/wt-head` are re-checked at the exact shas and for the
   marker split (head >= 1, base 0) in the compiler file.
9. The boot copies of `bootstrap.sh` and `run_all.sh` (`/srv/c/lane-boot/`) must `cmp` equal to the copies in
   `scratch:statusbench/`.

Each walk then re-proves the state at runtime: view, selector and compiler modules imported from that state's
worktree; compiler marker count (head >= 1, base 0); git ref == the states.txt line; on head status-only cells
the request's builder reports `_post_collapse_status_seed_lane() is True` on every response; on base it never
does.

## How it starts

The VM boot fetch places the reviewed `bootstrap.sh` and `run_all.sh` blobs in `/srv/c/lane-boot/` and runs:

```
nohup bash /srv/c/lane-boot/run_all.sh <scratch_sha> <head_sha> <base_sha> &
```

Where `lane-boot/` comes from: the operator's one IAP SSH command fetches exactly `<scratch_sha>` from public GitHub
at depth 1, checks `rev-parse FETCH_HEAD` equals it, extracts `statusbench/bootstrap.sh` and `statusbench/run_all.sh`
with `git archive`, and checks `sha256sum lane-boot/bootstrap.sh` **and** `sha256sum lane-boot/run_all.sh` against the reviewed
values before it starts anything. That pins both boot files explicitly (`run_all.sh` runs first and calls
`bootstrap.sh`, so neither can vouch for the other). `bootstrap.sh` then hard-codes the expected sha256 of
the other 10 lane files (`EXPECTED_LANE_SHA256`) and STOPs if any differs, is missing, or if the lane holds a file not
in the list, so a scratch commit that changes a threshold, a fixture or the summarizer fails before any seed.

Markers: `/srv/c/ALL_DONE` only if every step returned 0 and the evidence `tar` returned 0, otherwise
`/srv/c/FAILED` (also for FAIL-EQUALITY, INVALID, any STOP, a wrong argument count or the deadline guard; the
arguments are read as `${1:-}` and counted after the log redirect, so a bad launch still logs). Either way `finish()` packs
`/srv/c/evidence.tgz` (results/, logs/, run_all.log) and writes `/srv/c/evidence.sha256`. Progress markers:
`BOOTSTRAP_DONE`, `DRYRUN_DONE`, `SEED_DONE`, `WALKS_DONE`. Single attempt: no step is retried.

## Run order (`run_all.sh`)

Each line is one `step` with its rc in `results/STATUS`; steps up to the seed end the run on failure (`finish`).

1. disk check (30 GiB), `bootstrap` (timeout 2700 s): apt + docker, SHA contract, checkout head, extract the lane,
   worktrees, `uv==0.11.33`, `uv sync --frozen`, compose `test-db test-redis test-clickhouse`, image digests,
   ClickHouse must be a 25.3 release (exact version recorded).
2. disk check (20 GiB), `cache_preflight` (the five `SYSTEM DROP ... CACHE` + page-cache drop, once each).
3. `rule`: `rule.txt` -> `results/RULE.txt` + `bench_run` line, before any walk (dry walks included).
4. disk check, `build_dbs` (timeout 900 s): `sb_s sb_g sb_c sb_d sb_m` via the repo's `apply_schema`, then
   `SYSTEM STOP MERGES <db>.spans`, empty check.
5. SQL dry run on the EMPTY databases (pitfall 3): `sql_dryrun_seed` (`SEED_DRYRUN=1 seed_fixtures.py`, every seed
   read once plus the eval-logger `CREATE TABLE IF NOT EXISTS`, no insert); then 14 dry walks
   `dry_<cell>_<state>` (`BENCH_DRYRUN=1 run_walk.sh <state> <cell> dry`, timeout 1800 s each: the first one also
   creates the Postgres test DB; each starts only while t <= `SEED_START_LIMIT_S`); then `summarize_dry`
   (timeout 300 s; `summarize.py --dry` must print `SUMMARIZE_DRY_OK`).
   Any ClickHouse error, non-200, non-empty or incomplete walk, attribution mismatch, missing status lane on
   head, or failed head-seed EXPLAIN stops the run. Then `DRYRUN_DONE`.
6. time check (seed must start by t = `SEED_START_LIMIT_S` = 12000 - 600 - 83 x 75 - 1200 = 3975 s, so that 84
   walks at the pessimistic 75 s each still pass the walk guard after a full-timeout seed; later = FAILED before
   the seed), disk check, `seed` (timeout 1200 s), then `SEED_DONE`.
7. Walks: 6 reps x 7 cells x 2 states = 84, `walk_<cell>_<state>_r<i>` (timeout 600 s each). In rep i, cell index j
   (S_eq=0 ... M_eq=6) runs base first when i + j is odd, head first when even (ABBA within a rep and across reps;
   3/3 per cell). Before each walk: deadline guard `SECONDS + 600 > 12000` -> `walk_deadline rc=1`, and a 5 GiB
   disk check; either stops the walks (the missing walks make the run INVALID). A failed walk is recorded and the
   lane continues. Then `WALKS_DONE`.
8. `summarize` (timeout = min(600, 12,600 - 120 - t) s, floor 30 s, so the disk check, tar and sha256 keep a
   120 s reserve before 12,600 s), lane-deadline note if past 12,600 s (3.5 h; a note only, it does not change the
   marker), `finish`.

## Files

| file | role | writes |
|---|---|---|
| `bootstrap.sh` | Step 1 (SHA contract above). | `/srv/c/repo`, `/srv/c/lane`, `/srv/c/wt-{base,head}`, `/srv/c/uvboot`, `repo/futureagi/.venv`, `results/{change-files,states,blobs,lane-sha256,images}.txt`, `logs/bootstrap.log`, `BOOTSTRAP_DONE` |
| `run_all.sh` | The lane under nohup (Run order). N=6. | `run_all.log`, `results/STATUS`, markers, `evidence.tgz`, `evidence.sha256` |
| `env.sh` | CI pytest env, `PYTHONPATH`, local hosts, `FI_SKIP_CH25_MIGRATION=1`, Redis 16379, CH25 ports 19000/18123, shipped budgets pinned: `SPAN_LIST_PAGE_WALL_MS=5000`, `FILTER_SELECTOR_QUERY_TIMEOUT_MS=2500`, `FILTER_SELECTOR_MAX_THREADS=1`, `FILTER_SELECTOR_SPAN_SEED_TARGET_READ_ROWS=500000`. | nothing |
| `cache_preflight.sh` | Step 2 (the carrybench / 10979 template). | `results/cache_drop_preflight.txt` |
| `rule.txt` | Pre-declared definitions, STOP / INVALID / FAIL-EQUALITY / SHIP clauses. | (copied) `results/RULE.txt` |
| `build_dbs.sh` | Step 4. | `logs/build_dbs.log` |
| `seed_fixtures.py` | Step 6 and the seed half of step 5. | `results/fixtures.json`, `logs/seed.log`; dry: `results/seed_dryrun.json`, `logs/seed_dryrun.log` |
| `run_walk.sh` | One walk `<base\|head> <cell> <rep>`: copies the driver into that worktree's `futureagi/tracer/tests/`, pytest with the shared venv, `PYTHONPATH=<worktree>/futureagi`, `CH25_DATABASE=CH_DATABASE=<cell db>`, `FI_SKIP_CH25_SCHEMA_APPLY=1`, removes the driver, checks the JSON is this walk and valid. | `results/walk-<cell>-<state>-<rep>.json` (+ `.partial.jsonl` while running / if killed), `results/dry-<cell>-<state>.json`, `logs/walks.log` |
| `test_zz_statusbench.py` | The driver (below). | the walk / dry JSON |
| `summarize.py` | Plain stdlib Python. FAIL-EQUALITY, INVALID, then the SHIP clauses; the seed read_rows report. | `results/summary.{json,txt}` (`summary-dry.*` with `--dry`), `logs/summarize*.log` |
| `README.md` | this file | nothing |

## Fixtures (`seed_fixtures.py`)

One project `00000000-0000-4000-8000-000000005342`, `service_name` `statusbench-svc`, `observation_type` `llm`,
every span its own root trace, `latency_ms` 1000 on every version. Rows go through
`tracer.tests._ch_seed.seed_ch_spans(..., version_from_created_at=True)` (production `adapt()` shape) into the
schema the repo's own `apply_schema` created. Merges on `spans` are stopped before any insert; older versions are
their own insert. ANCHOR is one whole second; every span is at least 18 s inside its window.

| fixture | db | window | spans | ERROR (latest) |
|---|---|---|---|---|
| S sparse (carrybench S) | `sb_s` | 7 d | 2,400 OK every 36 s over the newest 24 h, 26 ERROR evenly over it, 2 OK->ERROR flips (returned), 2 ERROR->OK flips (not returned) | 26 |
| C control (carrybench C) | `sb_c` | 7 d | the 26 ERROR + 4 flip spans of S, no OK | 26 |
| G (carrybench G) | `sb_g` | 31 d | 26 ERROR over 30 d, 50 OK neighbours each (-588 s .. +588 s) | 26 |
| D dense ERROR mix (new) | `sb_d` | 7 d | 20,000 spans one every 4.319 s over the newest 24 h, every 5th ERROR | 4,000 |
| M mixed (new) | `sb_m` | 7 d | 10,070 OK every 60 s; 120 ERROR every 180 s in the newest 6 h; none from 6 h to 79 h back (73 h); 30 ERROR evenly from 79 h to ~164 h back | 150 |

**Fixture size limit (also in rule.txt, "Reported, not gated").** D is dense in its ERROR mix, not at the IO
level: 20,000 physical rows are about 3 granules at the table's `index_granularity = 8192`, so no seed can read
anywhere near `FILTER_SELECTOR_SPAN_SEED_TARGET_READ_ROWS = 500000`. Every density probe comes back far below the
target, so the row budget never narrows a seed slice and the probe fit/refine path is not exercised. The seed
read_rows report cannot calibrate a status-specific target (expect `above_500000 0`), and D1/D2 compare
per-statement overhead on a denser ERROR mix only.

SQL proofs after the seed: latest-ERROR ids (argMax over `_version`) == the generator's set; the same set with
`latency_ms > 500`; distinct ids == logical spans; each flip id holds 2 physical rows. `fixtures.json` holds the
window, the expected ids newest first (`expected_order`, `expected_order_latency`), flips, shape and parts.

## Cells and requests (`test_zz_statusbench.py`)

`POST /tracer/observation-span/list_spans_observe/` with `project_id`, `page_size 25`, `cursor_mode true`,
`page_number 0` (continuations: `cursor` instead), `filters` JSON string built once:

| cell | db | filters (plus `created_at between` the window) |
|---|---|---|
| `S_eq` `G_eq` `C_eq` `D_eq` `M_eq` | per fixture | `status` SYSTEM_METRIC text `equals` `"ERROR"` |
| `S_in` | `sb_s` | `status` SYSTEM_METRIC text `in` `["ERROR"]` |
| `S_lat` | `sb_s` | `status` equals ERROR and `latency` SYSTEM_METRIC number `greater_than` 500 (the PR test's indexed-anchor control) |

- Walk: until `has_more` false, or 500 published rows (D only), loop guard 200; page 1 = until 25 rows (cap 40).
  Exactness of a row-capped walk also requires its first 500 ids to equal the fixture's first 500 expected ids in
  order (`expected_order`).
- Per walk: leftover project hard delete + create; target proof (CH25 config 127.0.0.1 / 19000 / 18123 / cell db,
  `getMacro('replica') == 'test-01'` through the app's native client and harness HTTP); query condition cache
  must be off; parts snapshot; one unrecorded warm-up on an empty far-past window (200 required); flip versions;
  the carrybench cache drop (five `SYSTEM DROP ... CACHE` + OS page cache); the walk; flip versions and parts again.
- Statement kinds: a wrapper on `AnalyticsQueryService.execute_ch_query` (records only) logs every app call and
  whether it ran inside `read_bounded_filter_page` (a recording wrapper on the selector the view imports at call
  time). The selector appends exactly one `FilterReadAttempt` per `execute_ch_query` call (both appends are in
  its one `execute` helper), so in-selector call i gets attempt i's kind; other calls are the view's page reads.
  The response's `system.query_log` rows (cell db, request window, `type != 'QueryStart'`) are paired with the
  calls in start order (the selector issues statements sequentially; it has no thread pool). Counts must match
  (INVALID otherwise), a `seed_density_probe` must pair with an `EXPLAIN` row and an `EXPLAIN` row only with a
  `seed_density_probe` (the span density probe is the only EXPLAIN on the span-list request path). Buckets: seed,
  seed_density_probe, population_time_discovery, classifier (`classify`), hydration (`hydrate` + view reads),
  other (raw kinds recorded).
- Per response / page1 / total: responses, rows, statements, per-kind n / server ms / read_rows / read_bytes /
  query_duration_ms, server ms (microsecond columns), read_rows, read_bytes, wall ms, metadata query_count,
  published ids, statement sha256 and kind sequences, seed read_rows list, seed text markers.
- Head r1 of each status-only cell: `EXPLAIN PLAN` of the first captured seed statement (result and read caps
  removed from its settings), through the original `execute_ch_query` on the v2 service, outside every request
  window; a builder-built seed if no seed was captured.

## Every ClickHouse statement (all against the one local test sidecar)

HTTP `127.0.0.1:18123` with `database=default` for harness reads/commands (never attributed to a walk); the app
uses its pooled native client on `127.0.0.1:19000` and the cell db.

| source | statements |
|---|---|
| `bootstrap.sh` | `SELECT version()` (docker exec clickhouse-client) |
| `cache_preflight.sh` | the five `SYSTEM DROP ... CACHE`; OS `sync; echo 3 > /proc/sys/vm/drop_caches` |
| `build_dbs.sh` | `DROP DATABASE IF EXISTS <db>`, `CREATE DATABASE <db>`, the repo's `apply_schema` DDL and catalog reads (unmodified), `SELECT count() FROM system.tables WHERE ...`, `SYSTEM STOP MERGES <db>.spans`, `SELECT count() FROM <db>.spans`, `SELECT '<db>' AS db_name, groupArray(name) AS table_names FROM system.tables WHERE ...` |
| `seed_fixtures.py` (dry and real) | per db: `SELECT count() FROM <db>.spans` (x2); clickhouse-connect setup reads; `SELECT currentDatabase()`; `CREATE TABLE IF NOT EXISTS tracer_eval_logger ...` (repo CDC DDL, single-node engine); real only: `INSERT INTO spans` x1-2 (`seed_ch_spans`); `SELECT id FROM (SELECT id, argMax(status, _version) AS s, argMax(is_deleted, _version) AS d FROM <db>.spans WHERE project_id = toUUID(...) GROUP BY id) WHERE lowerUTF8(s) = 'error' AND d = 0 ORDER BY id`; the same with `argMax(latency_ms, _version) AS l ... AND l > 500`; `SELECT count() AS n_rows, uniqExact(id) AS n_ids, min(start_time) AS oldest, max(start_time) AS newest FROM <db>.spans WHERE ...`; S/C: `SELECT id, count() AS n FROM <db>.spans WHERE id IN (...) GROUP BY id`; `SELECT count() AS part_count, sum(rows) AS part_rows, uniqExact(partition) AS partition_count FROM system.parts WHERE ...`; `SELECT count() AS n FROM system.merges WHERE ...` |
| pytest session (repo `conftest.py`, cell db) | `DROP VIEW IF EXISTS spans_mv`, `DROP VIEW IF EXISTS span_metrics_hourly_mv`, `CREATE TABLE IF NOT EXISTS model_hub_score ...`, `ALTER TABLE model_hub_score ADD COLUMN IF NOT EXISTS ...` (schema apply skipped) |
| app under test (base or head code; SELECT / EXPLAIN ESTIMATE only; native) | seeds, density probes, population/root discovery, classify, hydrate, the view's page reads: the measured statements |
| driver, native 19000, cell db | `SELECT getMacro('replica')` (target proof, before the warm-up); head r1 / dry: `EXPLAIN PLAN <seed>` |
| driver, HTTP 18123, default | `SELECT getMacro('replica')`; `SELECT value FROM system.settings WHERE name = 'use_query_condition_cache'`; `SELECT count() AS part_count, sum(rows) AS part_rows, uniqExact(partition) AS partition_count FROM system.parts WHERE ...` (before/after); `SELECT id, count() AS n FROM <db>.spans WHERE id IN (...) GROUP BY id` (before/after; S, C; dry: placeholder id); the five cache drops + page cache; per response and after the EXPLAIN: `SYSTEM FLUSH LOGS` + `SELECT type, query_kind, interface, query_duration_ms, ... AS duration_us, read_rows, read_bytes, result_rows, memory_usage, normalized_query_hash, exception_code, Settings['max_threads'] AS max_threads_setting, ... AS start_us, query FROM system.query_log WHERE ...` (no aggregate) |
| `run_all.sh`, `run_walk.sh`, `summarize.py` | none |

**Alias audit (pitfall 3).** No harness alias equals a column name of the table it reads, and no aggregate is
re-aggregated under its own alias: `s`, `d`, `l`, `n`, `n_rows`, `n_ids`, `oldest`, `newest`, `part_count`,
`part_rows`, `partition_count`, `db_name`, `table_names`, `duration_us`, `max_threads_setting`, `start_us`. The
carrybench's `replaceRegexpAll(query, ...) AS query` (alias = column) is gone: `query` is selected raw and
normalized in Python. Every one of these statements runs in the dry run on the empty schema before the seed.

Writes: only into `sb_*` (build, seed, conftest DDL), plus the server-wide `SYSTEM` cache / log commands and
`/proc/sys/vm/drop_caches` on the disposable VM. Postgres: the test DB only.

## Pitfalls (memory `vm-bench-harness-pitfalls`) and how each is handled

1. **Disk preflight too strict / guessed.** No global multiplier: each step checks the free space it needs just
   before it runs (bootstrap 30 GiB, cache preflight / build / dry run / seed 20 GiB, each walk 5 GiB, summarize
   1 GiB) on the smaller of `/srv/c` and `/var/lib` (docker). The data are tiny (about 35k spans; the carrybench
   S/C/G seed took 13 s), so the real consumers are the venv and images (about 15 GB on the carrybench VM).
2. **Fetch depth too shallow for the chain.** All three shas fetched explicitly at depth 8; the chain is 3 commits
   (2 PR + 1 scratch) and the script asserts `DEPTH >= count + 2`, logs the chain, checks ancestry before counting,
   and requires `scratch^ == head` so the scratch stays ONE commit.
3. **SQL bug after the seed.** Alias audit above, plus the on-VM dry run before the seed: every seed read, then a
   full dry walk of every cell on both trees (all driver SQL + the app's real statements + FLUSH/query_log
   attribution + EXPLAIN of the head seed), then summarize over the dry outputs. Any error stops before the seed.
   Also: every guard in run_all/bootstrap was traced by hand against the branch shape (2 PR commits on base, 1
   scratch commit on head, marker in 2 head files, 0 base files).
4. **Hosted-CI `-e` trap.** `run_all.sh` runs `set -uo pipefail` without `-e` and records every rc; only
   `bootstrap.sh`/`build_dbs.sh`/`cache_preflight.sh` use `-e` deliberately (fail at the first broken check), and
   every `grep -c` / `git grep` that may legitimately match nothing ends in `|| true`. Blob ids are recorded
   (`results/blobs.txt`), not only sha256 (`lane-sha256.txt`).

## Disk and time estimate

VM as the carrybench: n2d-standard-8, 100 GB pd, 4 h max run.

- Disk: apt about 1 GB; docker images about 2-3 GB; repo + `.venv` + uv cache about 6-10 GB; two worktrees about
  0.5 GB; ClickHouse data well under 0.5 GB (about 35k span rows plus MV targets and parts); query_log growth tens
  of MB; results about 100-400 MB of JSON (84 walks, D/M walks largest); evidence tgz under 100 MB. Peak about
  15-20 GB, under a third of the disk.
- Time: bootstrap 5-15 min (carrybench: 4 min); preflight + build about 1 min; seed dry run under 1 min; 14 dry
  walks about 20 min (the first builds the Postgres test DB, about 9 min in the carrybench; then about 45 s each);
  seed 1-3 min; 84 walks at about 45-75 s (carrybench walks took 40-48 s; D walks follow about 20 responses and M
  about 6-15) = about 65-100 min; summarize seconds. Expected total about 1.6-2.3 h. Hard bounds: the dry walks
  and the seed only start by t = 3975 s (sized so 84 walks at 75 s fit after a full 1200 s seed; a slower
  pre-walk phase ends FAILED before the seed instead of INVALID after the walks), a walk only starts if it can
  end by t = 12,000 s, and summarize's timeout is capped so the pack keeps a 120 s reserve before 12,600 s. The
  lane therefore ends by about 3.5 h unless a walk overruns its own timeout by the few seconds of work outside it
  (pre-walk steps are bounded by their timeouts; a dry walk that starts just before 3975 s can still run its
  1800 s timeout, which only delays the seed gate's FAILED).

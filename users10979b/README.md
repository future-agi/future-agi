# users10979b: TH-10979 users remap bench, PR #5363 base vs head (VM only)

This directory is committed as the top-level `users10979b/` of ONE scratch commit made directly on the PR head
(`5a38e61e9dce6abf89b356abc3bc96366317df79`, two commits on dev `4334051f944a4944ee4d2423c1e60eae39c95fbe`) on
public GitHub. It runs only on a disposable GCP VM with no external IP. Nothing here runs on a workstation. It
supersedes the earlier `users10979/` floor harness (one checkout, no code under test) with a base/head comparison.

Question: does the PR (C1's unseeded branch builds its survivor map from the remap groups the request touches) remove
the H4 cost (global `end_user_id_remap` read whole, six times) without costing the small-remap case (P5 hard gate: the
seed's extra spans scan), and is the answer unchanged on a multi-part remap (`u_us_mp`) and on the instant-eval
unpaginated path? Pre-declared rule: `rule.txt` (copied to `results/RULE.txt` before the first walk).

## SHA contract

`bootstrap.sh <scratch_sha> <head_sha> <base_sha>` hard-codes the expected HEAD and BASE full shas and STOPs on any
mismatch. It fetches all three explicitly (`git fetch --depth 8 origin BASE HEAD SCRATCH`; depth must be >= commit
count + 2 = 5), and only then runs, in this order: ancestry (BASE anc HEAD, HEAD anc SCRATCH, merge-base = BASE), the
counts (`BASE..HEAD` == 2, `HEAD..SCRATCH` == 1, no merges), `SCRATCH^ == HEAD`, `git diff --name-only --no-renames
HEAD SCRATCH` all under `users10979b/`, `BASE..HEAD` (`--no-renames`) inside `futureagi/tracer/` and without any
`/schema/` file and including `services/clickhouse/v2/id_remap_sql.py` and
`services/clickhouse/query_builders/user_list.py`, the marker `seeded_survivor_map_subquery` in head (both files) and
absent in base, and the blobs of `futureagi/pyproject.toml`, `uv.lock`, `docker-compose.test.yml` identical at base and
head (the two worktrees share ONE `.venv`, synced from head). `results/states.txt` holds `base`, `head`, `scratch`
lines; `summarize.py` requires every walk's recorded git sha to equal its arm's line.

## Pinning and how it starts

`bootstrap.sh` holds `EXPECTED_LANE_SHA256` for the ten other lane files, checked with
`sha256sum --check --strict --quiet` plus an exact file-set compare (ten pinned names + `bootstrap.sh`). The
block is filled with the real hashes before the scratch commit is made, so the reviewed commit is the one that runs;
bootstrap still STOPs (before apt) if the block is ever the placeholder `__FILL_AT_REVIEW__`.

The operator's boot command, before starting anything, checks the sha256 of BOTH `/srv/c/lane-boot/bootstrap.sh`
and `/srv/c/lane-boot/run_all.sh` against the reviewed values, then runs:

```
nohup bash /srv/c/lane-boot/run_all.sh <scratch_sha> <head_sha> <base_sha> &
```

`bootstrap.sh` cannot pin itself; it `cmp`s both lane-boot copies with the scratch commit's blobs and STOPs on a
difference (`run_all.sh` is also in the pinned block).

Markers: `/srv/c/ALL_DONE` only if every step returned 0 and the evidence `tar` returned 0; otherwise
`/srv/c/FAILED`. `finish()` packs `/srv/c/evidence.tgz` + `evidence.sha256` over `results/`, `logs/`, `run_all.log` in
both cases (a failed pack appends `pack rc=<n>` / `result FAIL` to `results/STATUS`). `summarize.py` exits 1 for
INVALID and FAIL-EQUALITY (the lane ends FAILED) and 0 for PASS and FAIL (read `results/summary.txt` `VERDICT`).

## Run order (`run_all.sh`)

Each line is one `step` with its rc in `results/STATUS`. Steps up to `seed` end the run on failure (`|| finish`).
Walk steps record a failure and the lane continues. The run prints and records its budget first (see below).
Every step is preceded by a disk check (`disk <step> avail <n>GiB need <m>GiB`, the smaller of `/srv/c` and `/var/lib`).

1. `bootstrap` (`bootstrap.sh`, 2700 s timeout): placeholder STOP, SHA contract, lane pin, base/head worktrees
   `/srv/c/wt-base`, `/srv/c/wt-head`, `uv==0.11.33`, `uv sync --frozen`, docker compose, recorded RepoDigests, STOP
   unless ClickHouse is `25.3.14.14` (the absolute thresholds P1/P3/P4 are calibrated on it).
2. `cache_preflight`: the driver's five `SYSTEM DROP ... CACHE` statements and the OS page-cache drop, once each.
3. `rule`: copies `rule.txt` to `results/RULE.txt` (plus the bench_run line and `states.txt`).
4. `build_dbs`: empty `u_empty`, `u_us`, `u_us_mp` via `apply_schema` (head checkout), `SYSTEM STOP MERGES <db>.spans`;
   in `u_us_mp` also on both remap tables.
5. `sql_dryrun_seed`, then 8 dry walks (`dry_b1_<cluster>_<arm>` x 6, `dry_ie_u_us_<arm>` x 2), then
   `summarize_selftest`, all on the EMPTY databases before the seed: every seed read, `SYSTEM STOP MERGES` and
   `OPTIMIZE` once (no insert; `results/seed_dryrun.json`); every driver statement once per cluster x arm, the app's
   real C1/C2/C3, EXPLAIN PLAN, EXPLAIN indexes, the spans probe, plus one real B1 (or ie) cold/warm request pair
   (`results/dry-<mode>-<cluster>-<arm>.json`); `summarize.py --selftest` (synthetic walks through the real
   `evaluate`, must print `SELFTEST_OK`). Any ClickHouse error stops the run.
6. `seed` (`seed_fixtures.py`, 1200 s), then `parts_gate` (`results/parts_gate.txt`: `u_us_mp` >= 20 active parts in
   both remap tables, the others exactly 1), then `SEED_DONE`.
7. `walk_<mode>_<cluster>_<fx>_<arm>_r<i>` x 84 (`run_walk.sh`, 600 s timeout each): 6 reps x (2 fixtures x 3 clusters
   x 2 arms + 2 ie). Cluster order flips each rep (odd `u_empty u_us u_us_mp`, even reversed), ref order flips each rep
   (odd base then head), both refs back to back per (fixture, cluster). A walk starts only if
   `SECONDS + 600 <= 12000` (else `walk_deadline rc=1`, the missing walks make the run INVALID). Then `WALKS_DONE`.
8. `summarize`, then `finish`.

### Budget (printed by run_all.sh, sized from the previous run's walk times)

Previous users floor run (evidence `users-unpack.bhH1`): 24 walks in 1372 s = 57 s each (55-67 s), bootstrap 379 s,
first dry walk 731 s (it builds the Postgres test DB), later dry walks 42 s, seed (two dbs) 86 s. This run:
84 walks x 80 s (pessimistic: + EXPLAIN C1 x3 and the spans probe) = 6720 s; pre-seed 700 + 90 + (60 + 731 + 7 x 60) =
2001 s; seed 200 s; summarize/pack 120 s; total about 9041 s (2.5 h) against the 12,600 s (3.5 h) lane deadline.
`SEED_START_LIMIT_S = 12000 - 600 - 83 x 80 - 1200 = 3560 s` (dry walks and the seed start only before it); the walk
guard and the summarize cap (`min(600, 12600 - 120 - t)`, floor 30) keep the pack inside the deadline.

## Files

| file | role | writes |
|---|---|---|
| `bootstrap.sh` | Step 1. | `/srv/c/repo`, `/srv/c/wt-base`, `/srv/c/wt-head`, `/srv/c/lane`, `/srv/c/uvboot`, `repo/futureagi/.venv`, `results/{states.txt,blobs.txt,change-files.txt,lane-sha256.txt,images.txt}`, `logs/bootstrap.log`, `BOOTSTRAP_DONE` |
| `env.sh` | CI pytest env, local test stack, `FI_SKIP_CH25_MIGRATION=1`, `USER_LIST_PAGE_WALL_MS=5000`. `PYTHONPATH` is overridden per walk. | nothing |
| `run_all.sh` | The lane (Run order). N=6. | `run_all.log`, `results/STATUS`, markers, `evidence.tgz`, `evidence.sha256` |
| `cache_preflight.sh` | Step 2 (`set +e`, all six statements attempted). | `results/cache_drop_preflight.txt` |
| `rule.txt` | Pre-declared definitions, STOP / INVALID / FAIL-EQUALITY / PASS rule, report list. | (copied) `results/RULE.txt` |
| `build_dbs.sh` | Step 4. | `logs/build_dbs.log` |
| `seed_fixtures.py` | Step 5 (dry) and 6. | `results/fixtures.json`, `logs/seed.log`; dry: `results/seed_dryrun.json` |
| `run_walk.sh` | One walk `<arm> <b1\|ie> <cluster> <fx> <rep>`: copies the driver into the arm's worktree, runs pytest with `CH25_DATABASE=CH_DATABASE=<cluster>`, `PYTHONPATH=<worktree>`, removes the driver, checks the JSON is this walk. Rep `dry` only with `BENCH_DRYRUN=1` and vice versa. | `results/walk-<mode>-<cluster>-<fx>-<arm>-<rep>.json` (+ `.partial.jsonl` if killed), `results/dry-<mode>-<cluster>-<arm>.json`, `logs/walks.log` |
| `test_zz_users10979b.py` | The driver. | the walk / dry JSON |
| `summarize.py` | stdlib only, no SQL. `evaluate()` holds all logic; `--selftest` runs it on synthetic walks (PASS, P5 FAIL, FAIL-EQUALITY, INVALID, wrong ref, 19 parts). | `results/summary.json`, `results/summary.txt`, `logs/summarize.log` |
| `README.md` | this file | nothing |

## Fixtures and clusters (`seed_fixtures.py`)

Same org `10979000-0000-4000-8000-0000000000aa`, projects S `...0001` / L `...0002`, same RNG seed and shapes as the
earlier floor bench (S: 10 users, 100 spans, 20 sessions, 1 batch; L: 2,000 users, 200,000 spans, 10,000 sessions, 8
batches each touching every day). Spans go through `seed_ch_spans(..., version_from_created_at=True)`, sessions through
`seed_ch_trace_sessions`, `end_users` with the real-schema column list, remap rows as `ch25_build_id_remap` writes them.

- `u_empty`: fixtures only; remap `OPTIMIZE ... FINAL` (1 part each).
- `u_us`: the fixtures + noise remap rows (282,582 end-user, 685,601 session remap rows, 500 noise projects / 100 orgs,
  every 10th noise user and 1000th noise session has a second old id); `OPTIMIZE FINAL` (1 part each).
- `u_us_mp`: the same rows (one list per remap table: fixture rows then noise rows), inserted in 20 batches (row i to
  batch `i mod 20`), `SYSTEM STOP MERGES` on both remap tables (build and seed), no OPTIMIZE; gate >= 20 active parts.
- Spans: merges stopped before any insert, never optimized; per-day layout identical in all three (gated); quiet
  period gate (6 samples 5 s apart, no merge, unchanged snapshot of every table in all dbs).

## Driver (`test_zz_users10979b.py`)

- Modes: `b1` (HTTP B1, cold + warm, as the previous harness) and `ie` (u_us S, the instant-eval unpaginated
  statement path, cold + warm, no HTTP).
- Per request: wall, rows, ids, has_more, **response sha256** (rows + metrics + has_more + cursor, floats rounded to 9
  decimals; token-free variant recorded), statements with the previous metrics (duration, read_rows, read_bytes,
  memory, SelectedParts/Marks/Rows, CPU, RealTime), per-class sums C1/C2/C3.
- After the warm request, every b1 walk: EXPLAIN PLAN of C1 x3 (EXPLAIN C1 time per ref) and the **spans probe**
  (C1 replayed with `log_processors_profiles = 1`, `system.processors_profile_log` steps by description: "C1 spans
  read_rows", labelled as processor output rows). Rep r1 adds EXPLAIN C3 x3, one plain C1 replay and `EXPLAIN indexes = 1`.
- Code-under-test proofs per walk: modules imported from the arm's worktree, worktree HEAD == `states.txt` line,
  `seeded_survivor_map_subquery` present exactly on head, C1 text has `eu_remap_seed` exactly on head.
- Query condition cache gate, target proof, cache drops, partial file, JSON-before-assert: as the previous harness.

## Every SQL statement class issued (all against the one local test sidecar)

HTTP `127.0.0.1:18123` (harness, `database=default`) and native `127.0.0.1:19000` (the app, cluster db).

| source | statements |
|---|---|
| `bootstrap.sh` | `SELECT version()` via `docker exec clickhouse-client` |
| `cache_preflight.sh` | the five `SYSTEM DROP ... CACHE`; OS `sync; echo 3 > /proc/sys/vm/drop_caches` |
| `build_dbs.sh` | `DROP DATABASE IF EXISTS`, `CREATE DATABASE`, `apply_schema` DDL/catalog reads, `SELECT count() FROM system.tables ...`, `SYSTEM STOP MERGES <db>.spans` (+ both remap tables in `u_us_mp`), `SELECT count() FROM <db>.<table>` x5, `SELECT ... groupArray(name) AS tables FROM system.tables` |
| `seed_fixtures.py` | counts per table; `SYSTEM STOP MERGES u_us_mp.<remap>` x2; `SELECT currentDatabase()`; INSERTs (real seed only; `u_us_mp` remap in 20 batches per table); `OPTIMIZE TABLE <db>.<remap> FINAL` (u_empty, u_us); `system.merges` / `system.parts` settle polls; proof SELECTs per db (spans per project, `end_users FINAL`, `trace_sessions FINAL`, remap `FINAL` count/uniqExact, parts per day / per table). The dry run runs all but the INSERTs. |
| `run_all.sh` `parts_gate` | `SELECT count() FROM system.parts WHERE database = ... AND table = ... AND active` x6 |
| pytest session (repo `conftest.py`) | `DROP VIEW IF EXISTS spans_mv`, `span_metrics_hourly_mv`; `CREATE TABLE IF NOT EXISTS model_hub_score`; `ALTER ... ADD COLUMN IF NOT EXISTS` (cluster db; none touches a measured table) |
| app under test (native, SELECT only) | b1: C1, C2, C3 per request (warm-up: C1 only); ie: one `SELECT count() AS total FROM (<candidate statement>)` |
| driver, native | `SELECT getMacro('replica')` once per walk; after the warm request: `EXPLAIN PLAN <C1>` x3 (r1: + `EXPLAIN PLAN <C3>` x3, `EXPLAIN indexes = 1 <C1>`, `<C1>` replay), `<C1>` replay with `log_processors_profiles = 1` |
| driver, HTTP | `SELECT getMacro('replica')`, `SELECT version()`, `SELECT value FROM system.settings WHERE name = 'use_query_condition_cache'`, `SELECT name, value FROM system.settings WHERE name IN (...)`, `SELECT name FROM system.columns WHERE database = 'system' AND table = 'processors_profile_log' ...`, parts snapshot, the five cache drops, per request/EXPLAIN/replay `SYSTEM FLUSH LOGS` + the `system.query_log` read (no aggregate), per probe the `system.processors_profile_log` GROUP BY read |

SQL rule: no harness statement aliases an aggregate with the name of a column referenced in the same SELECT (ClickHouse
25.3 Code 184): aggregate aliases are `n`, `n_rows`, `n_spans`, `n_traces`, `n_users`, `n_sessions`, `n_groups`,
`part_count`, `part_rows`, `n_processors`, `in_rows`, `out_rows`, `out_bytes`, `oldest`, `newest`.

## Known unverified assumptions (the dry run exists to catch them before the seed)

- `instant_eval_users._UsersView(...).statement()` and `instant_eval_users._read(sql, params, None)` exist with these
  signatures at BOTH refs; `view.in_sql` is true for the B1 date filter.
- `system.processors_profile_log` exists with `plan_step_name` / `plan_step_description` and ReadFromMergeTree steps are
  named by table; otherwise the spans probe is recorded unavailable (report only).
- The cursor token is reproducible (the summary falls back to the token-free hash if not).
- `eu_remap_seed` is the seed CTE name rendered into the head's C1 (design note section 2c, `user_list.py:1605`).

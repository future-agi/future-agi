# Scale checker: the run bundle it reads and the rules it applies

`scale_check.py` judges one scale-test run of one journey. It reads only JSON files, imports nothing
from the product, and knows no table names: those live in `finished_sets.json`, which the drain
adapter reads. Standard library only (Python 3.12 and later).

```
python3 load/scale_check/scale_check.py check RUN_DIR [--baseline-dir D] [--attempt N] [--out D]
python3 load/scale_check/scale_check.py lock RUN_DIR RUN_DIR RUN_DIR RUN_DIR RUN_DIR [--replace]
python3 load/scale_check/scale_check.py drain --journey j1 --config drain-config.json --out RUN_DIR/drain.json
python3 -I -m unittest discover -s load/scale_check -p 'test_*.py'
```

Exit codes: `0` PASS, `1` FAIL, `2` RETRY (borderline regression: run the journey once more and
check it with `--attempt 2`), `3` the bundle or arguments could not be read, `4` a baseline lock was
refused, `5` the drain adapter could not read something, `75` INTERRUPTED (see below).

## The run bundle

One folder per journey run. The load-test journeys write `load.json` and `probes.json`, the drain
adapter writes `drain.json`, the stack runner writes `run.json` and `resources.json`. Every file
carries a `schema` string; the checker refuses any other value (`bad_schema`), a missing file
(`missing_file`), JSON that does not parse (`bad_json`), a journey name it does not know
(`unknown_journey`), files for different journeys (`journey_mismatch`), and any number that is
missing, not a number, or negative (`bad_value`). `probes.json` is optional.

Journeys: `j1` … `j7` and `smoke`.

**`run.json`** (`scale-run/1`): `journey`, `mode` (`full` or `smoke`), `run_id`, `head` (commit
under test), `implementation` and `version` (labels for the baseline, for example
`python-django`), `outcome` (`completed`, `failed`, or `interrupted`), `exit_code` (75 means interrupted, and
only then; `failed` carries a non-zero exit code and optional `reason`), `intentional_failures` (work the run failed on purpose; the checker takes it off `drain.failed_count`, and nothing else does),
`phases` (timings, informational). For `failed` runs, `load.json`, `drain.json`, and `resources.json` are optional and judged when present; the verdict is always `FAIL` and `storable` is `false`.

**`load.json`** (`scale-load/1`): `phases.hold` and, when the journey has one, `phases.burst`. Each
has `requests`: one row per request name with `class` (`read`, `write`, `span_ingest`, `other`),
`count`, `p50_ms`, `p95_ms`, `p99_ms` and `failures`: `unexpected_5xx`, `unexpected_429`,
`injected`, `intentional_backpressure`, `other`. The load generator, not the checker, decides what
is "injected" (a response whose error code is one of the mock's injected-fault codes) and what is
intentional backpressure. Optional: `series` (`gateway_overhead_ms`, `relay_overhead_ms`; each
`{hold|burst: {count, p95_ms}}`, computed per request in the load generator) and `fairness`
(`normal_p95_ms`, `quiet_p95_ms`, journey 4).

**`drain.json`** (`scale-drain/1`, written by `scale_check.py drain`): `in_flight`,
`failed_count`, `reaped_count`, `total_terminal`, `drain_seconds`, and `details`: `checks`
(`{name, violations}`), `infra` (`{name, value}`), `timed_out`.

**`resources.json`** (`scale-resources/1`): per container `name`, `oom_killed`, `restart_count`,
`cgroup_oom_kill`, `memory_peak_bytes`; `host` (`oom_kill_delta`, `ram_peak_bytes`,
`ram_total_bytes`); `postgres` (`total_connections_peak`, `active_plus_idle_in_tx_peak`);
`clickhouse` (`memory_peak_bytes`, `memory_limit_bytes`, `pool_wait_timeouts`); `stack_cores`
(`max_seconds_at_or_above_95_pct_during_hold`).

**`probes.json`** (`scale-probes/1`): `journey`, `route`, `probe_count`, `main_content_p95_ms`,
`first_click_p95_ms`, `page_errors`. Record only: never changes a verdict.

## Verdicts

- **INTERRUPTED**: `run.json` says `outcome: interrupted` (a Spot preemption, exit 75). Nothing
  else is read or judged. The run is never stored as a pass, a fail or a baseline; run it again.
- **FAIL**: any gate failed.
- **RETRY**: no gate failed outright, but a latency p95 is worse than the stored baseline by more
  than 20% and at least 30 ms, and not by more than 35%. On the first attempt this asks for one
  rerun. On `--attempt 2` the same result is FAIL (confirmed). More than 35% worse is FAIL at once.
- **PASS**: everything else.

Without a stored baseline for the journey only the absolute gates run, and the report says so.

## Gates (numbers in `budgets.json`)

| Gate | Rule |
|---|---|
| `latency.<phase>.<class>` | worst p95 among that class's rows (at least 20 samples each) at or under the ceiling: read 500/1000 ms, write 1500/3000 ms (hold/burst); span ingest 500 ms; relay overhead 300 ms; gateway overhead 250 ms |
| `coverage.hold_measured`, `coverage.journey_required` | something was measured in the hold; journey 4 reports fairness, journey 6 the gateway-overhead series, journey 7 the relay-overhead series |
| `fairness.normal_vs_quiet` | normal-org p95 at most 2x the quiet reading |
| `errors.<phase>.unexpected_5xx / unexpected_429 / other` | at most 0.5% / 1.0% / 0.5% of the phase's requests; injected faults and intentional backpressure do not count |
| `drain.in_flight`, `drain.checks`, `drain.required_checks`, `drain.infra`, `drain.timed_out`, `drain.seconds` | every state column read holds only finished values; every check the journey needs is present; no infra reading above zero; the drain finished within 300 s |
| `work.submitted`, `work.failed_pct`, `work.reaped_pct` | the journey submitted work; unexpected failures at most 1.0% and sweeper-reaped or requeued work at most 0.5% of submitted work (in flight plus terminal) |
| `resources.*` | no OOM kill or restart; Postgres at most 240 connections and 180 active-plus-idle-in-transaction; ClickHouse peak at most 85% of its limit with no pool-wait timeouts; host RAM at most 85%; stack cores not at or above 95% for more than 60 s |
| `regression.<metric>` | against the stored baseline: p95 as above; peak connections at most +25%; drain time at most +30%; reaped rate at most +0.5 points. A full run that leaves out a p95 the baseline holds (a phase left out, or a class under the sample floor) fails that metric: it cannot be compared |

## Baselines

`baselines/<journey>.json`, one per journey, labelled with `implementation` and `version`. A run is
only compared with a baseline carrying the same journey and implementation (`baseline_mismatch`
otherwise). `lock` takes exactly five clean runs of one journey, implementation and version (an
interrupted run, or one failing its own gates, is refused), stores the median of each metric, and
refuses when any p95 spreads by more than 15% of its median, or when 1.25x a p95 median would be
over that class's ceiling. Runs must have different run ids and all the same mode. A baseline file
is read like a run file: labels, and finite non-negative numbers for every metric and probe, or it
is refused (`input_error`, exit 3). The file is written whole (a scrap file, then a rename) or not at
all, and only under a known journey name (the ceiling is never raised to fit; open a performance ticket instead).
An existing baseline is only replaced with `--replace`.

## Readings (the plan left these open; pinned by tests)

1. A p95 regression needs both the percentage and the 30 ms floor; a rise of 25 ms on a 100 ms
   baseline is not one.
2. Failures counted as `other` are gated with the 0.5% budget of 5xx, so a failure that is neither
   a 5xx nor a 429 cannot pass unseen.
3. Burst ceilings for relay overhead, span ingest and gateway overhead equal their hold ceilings.
4. "Submitted work" for the rate gates is `in_flight + total_terminal`.
5. The fairness reading (`normal_p95_ms` against `quiet_p95_ms`) is measured by the load generator;
   how it takes the quiet reading is its design.
6. A p95 row with fewer than 20 samples is recorded and listed, never gated; a hold with nothing
   gated is a failure.
7. `eval_explanation_summary_status` rests at `pending` after grading, because the summary runs only
   when someone asks for it. Journey 2's drain therefore treats `pending` as finished and still waits
   for `running`. (The plan listed `pending` as unfinished; that would never drain on a real run.)
8. A column that ends `PartialCompleted` (some cells errored) is terminal and counts as finished.
   Scenarios keep `PartialCompleted` as unfinished: no code path was found that ends one there.
   `Editing` and `Inactive` stay unfinished for both.
9. Journey 4 reads only the current investigation report of each trace. A report that a newer one
   replaced, or that arrived late from an expired attempt, is left `pending` or `stale` and never
   moves on, so it is not in flight; `stale` counts as finished.
10. Journey 4's failed count is jobs, one each: a job that was cancelled (retries ran out or the
    lease expired), or whose current report is a failed investigation or a failed grouping. A
    failed report that a completed one replaced is not the job's outcome.
11. The cleanup check only watches attempts that hold a sandbox (`provider_ref` set); an attempt
    superseded before it launched one has nothing to clean up.
12. Journey 3's failed count is scenarios, one each: a scenario that ended `Failed` or `Error`, or
    whose dataset holds a `Failed` column that is not deleted. Add-rows and add-columns generation
    mark the columns `Failed` and leave the scenario's own status alone, so the status alone would
    let a run in which every generation failed pass. Error cells are not read: both failure paths
    mark the columns too, and a cell scan would read every cell of every dataset on each poll.
13. Journey 1's reaped count is superseded attempts and requeued jobs. A conversation lease that
    ended is not counted: attempt cleanup ends a deleted chat's lease as `expired`, the same state
    the sweeper writes, and no code writes `released`, so the state cannot say which happened. The
    lease check still has to drain.

## What is unproven until the scale stack exists

The queries are proven against the real schema by
`futureagi/simulate/tests/test_scale_drain_sets.py`: every query runs on the real tables, and the
state checks of the J2, J3 and J4 tables are seeded with real rows, including the J4 rows the
worker leaves stale, superseded, failed and cancelled, the J3 columns generation leaves failed, and
the J1 reaped counts (superseded attempt, requeued job, ended control-chat lease). The other J1
checks and the J7 tables are only run empty.
Not yet run against a live stack: the psql runner, the Temporal, Kafka and collector readers (each needs an
entry in the drain config's `infra_commands`; an unconfigured one stops the adapter rather than
reading zero), mock-daytona's `GET /_debug/sandboxes` shape (a JSON list, or an object with `count`),
and the load generator's `load.json`. The fixtures here are constructed; replace them with recorded
bundles when real runs exist.

## Drain config

```json
{
  "psql": ["docker", "exec", "<postgres container>", "psql", "-U", "<user>", "-d", "<database>"],
  "orgs": ["<synthetic organization id>"],
  "daytona_url": "http://mock-daytona:8080",
  "infra_commands": {"kafka_lag_fi_collector": ["<command that prints the lag>"]},
  "timeout_seconds": 300
}
```

`orgs` must list at least one organization id (an empty list would read zero everywhere), and every
field is checked for its type before anything runs. Each command in `infra_commands` must print
exactly one whole number, not negative: output with a second number in it (a log line, a table with
a partition column) stops the adapter, so wrap such a command to print only the number. `psql` runs
with `-X` (no start-up file) and `ON_ERROR_STOP=1`. The mock-daytona address must be http or https,
and an answer over 1 MiB is refused. A command that cannot start, runs over 120 s, or fails, and a
web read that breaks, each stop the adapter with exit 5 and a message that names the program only,
never its arguments. The drain file's folder is created when it does not exist.

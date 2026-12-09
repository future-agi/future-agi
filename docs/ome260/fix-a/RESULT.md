# OME-260 fix A: one usage event per scenario-generation step on retry

**Branch:** `ome-260/fix-a`, cut from `f564632324d276d34d8096f5446ba4bf58389cea` (`origin/ome-146/seal-fixes-final`).
**Census:** `docs/ome260/USAGE-RETRY-CENSUS.md` on `origin/docs/ome-260-usage-retry-census` @ `03334a1d32a98ca72750cd790823635799350271`. Both SHAs matched when work began.
**Sites:** S10 (v3 graph branch), S06 (graph setup), S07 (intent extraction), S04 (script scenario). **All four are DONE.**

## What changed

`futureagi/tfc/temporal/simulate/activities.py` is the census's `A:` file and the only production file changed. `W:` (`workflows.py`) did not need a change.

- `_scenario_usage_scope()` returns the scheduled activity that is running: `(workflow_run_id, activity_id)`. Temporal keeps both the same when it runs an activity again after a failed or lost attempt. Both are new when a workflow schedules the activity again, or when a new run starts (a new generation, a reset or a rerun). The attempt number is never used. The scope is `None` outside an activity or when it cannot be read. If reading it raises, the error is logged as `scenario_usage_scope_unreadable`.
- `_scenario_usage_event_id(scope, step, *slot)` is a uuid5 in a fixed namespace, built from `["simulate_scenario_generation", run, activity, step, *slot]`. It is `None` when the scope or any part of the slot is missing.
- `_usage_event_id_kwargs(event_id)` passes `event_id` to the existing `UsageEvent(...)` only when the id is known. Otherwise the event goes out exactly as before, and the consumer gives it a fresh id. No usage is dropped. This matches the guard in `evaluations/usage_step.py`, which also falls back to a fresh event.
- A `ThreadPoolExecutor` thread does not see the Temporal activity context. So in the v3 path, `_prepare_scenario_sync` reads the scope in the activity's own thread and passes it to the pooled intent-extraction and branch helpers. The `otel_sync_to_async` thread copies contextvars, so it does see the activity context.
- `_branch_usage_slots(branches)` gives each branch a slot: its rank when the branches are sorted by their canonical JSON. A retry that lists the same branches in another order therefore gives each branch the id it had before. Only the rank goes into the id. Branch content, graph id, model, org and payload hash are never part of an id.

## Per-site table

| Site | Key used (on top of the shared `simulate_scenario_generation` prefix) | When an input is missing | RED ids (fail at f5646323, pass at tip) | Status |
|---|---|---|---|---|
| S10 · process one graph branch (`simulate_process_single_branch`) | v3 prepare: `workflow_run_id`, `activity_id` of `prepare_scenario_activity`, `"branch_metadata"`, branch rank. Direct `process_single_branch_activity`: `workflow_run_id`, `activity_id`, `"branch_metadata"` (the activity id already identifies the branch). | No readable scope: the event is still emitted, with no `event_id`, so it gets a fresh id. Covered by `test_branch_without_activity_context_still_emits`. | `simulate/tests/test_branch_metadata_usage_event_id.py::test_prepare_retry_reuses_distinct_ids_for_branch_slots`, `::test_direct_branch_retry_reuses_id_only_for_same_run_and_activity`, `::test_prepare_retry_keeps_each_branch_id_when_branches_come_back_reordered` (the verifier loop) | DONE |
| S06 · graph setup (`simulate_graph_scenario_setup`) | `workflow_run_id`, `activity_id` (v2 `setup_graph_scenario_activity` or v3 `prepare_scenario_activity`), `"graph_setup"`, `scenario_id`. Never the generated graph id. | As above. Covered by `test_graph_setup_outside_an_activity_still_emits_without_an_event_id`. | `simulate/tests/test_graph_setup_usage_event_id.py::test_graph_setup_reuses_event_id_only_for_the_same_activity`, `::test_prepare_retry_reuses_setup_event_id_when_the_graph_is_regenerated` | DONE |
| S07 · extract intents, uncached (`simulate_extract_intents`) | `workflow_run_id`, `activity_id` (v2 `extract_intents_activity` or v3 `prepare_scenario_activity`, whose scope is passed into its pool thread), `"intent_extraction"`. Never the graph id or cache key. | As above. Covered by `test_extract_intents_without_activity_still_emits`. | `simulate/tests/test_intent_extraction_usage_event_id.py::test_extract_intents_retry_reuses_id_only_within_scheduled_activity`, `::test_prepare_scenario_retry_reuses_intent_id_after_graph_changes` | DONE |
| S04 · create script scenario (`simulate_dataset_scenario` source label, unchanged) | `workflow_run_id`, `activity_id` of `create_script_scenario_activity`, `"script_scenario"`, `scenario_id`. | As above. Covered by `test_script_scenario_outside_activity_still_emits_without_an_id`. | `simulate/tests/test_script_scenario_usage_event_id.py::test_script_scenario_retry_reuses_only_its_scheduled_event_id` | DONE |

Each RED test runs the real `@activity.defn` function under `temporalio.testing.ActivityEnvironment`:

- **Same step:** attempt 1, then attempt 2, with the same workflow run and activity id. For v3 prepare, the first attempt emits and is then lost (`BaseException` after the emits) or fails after setup. The retry must emit the same non-None id.
- **New operation:** a different workflow run, or a different activity id, must get a different id.
- **Fakes:** the `ee` generator and usage modules are replaced with fakes in `sys.modules`. The consumer contract relied on is one usage event per event id.

The four "still emits" tests are guards: they pass at the base and at the tip.

## Commits (author and committer `nik13 <oss@futureagi.com>`, each pushed as made)

| SHA | Message |
|---|---|
| `dc6609fdb0e7c5c0da13fe65b362594938760d5b` | Show that a retried scenario preparation records each branch's usage again |
| `66bfb2d92cc42530c0a3f72ed0ea05e7f39f6974` | Give each processed graph branch one usage event id across activity retries |
| `2c2e8ed9c9a325f5633bceed2bd555d04627103e` | Show that a retried graph setup records its usage again |
| `8a0d3117069351f84249e70fc70c443226761ed5` | Give graph setup one usage event id across activity retries |
| `0313bec898192ae280c3025f2df381c00ddb5c40` | Show that a retried intent extraction records its usage again |
| `bdc3c7a0d895c2977b95550d43d58efa7ad1fb1d` | Give intent extraction one usage event id across activity retries |
| `0498ab654d019b5580424b214bcd212ec245a7dc` | Show that a retried script scenario creation records its usage again |
| `badd7efa176e9319da3d819f8f83a960707c68f6` | Give script scenario creation one usage event id across activity retries |
| `1e40bbf276c7e036eb6e17bf24db029cfa98e0c8` | Let the intent extraction retry test stand in for branch processing that takes the run scope |
| `d67908b84351ff5a8efb0e12698a35a6402fde02` | Show that a retry listing the same branches in another order moves branch usage ids between branches |
| `31cbd64a78960202381fbe2744c6b18a80389ebb` | Keep each graph branch's usage event id when a retry lists the branches in another order |

The shared helper is part of the first fix commit (`66bfb2d9`).

`1e40bbf2` is a test-only adjustment. The S07 v3 test replaced `_process_single_branch_sync` with a `lambda *args` stub, and that stub broke once S10 passed its keyword arguments. The S07 test was red at `0313bec8` either way.

## Proof

**Test runs.**

- Folders: `futureagi/simulate/tests` and `futureagi/tfc/temporal/simulate/tests`, which cover the touched `simulate` tests and the activities module's own folder.
- Database: the repo's test compose (`docker-compose.test.yml`, project `futureagi-test`) supplies Redis, ClickHouse and MinIO. Each of 4 file shards had its own `postgres:16-alpine`, restored from one freshly migrated test database, and the databases were restored to that state again before the tip run. Test settings choose the server from `PG_PORT`. The runs used the repo's `bin/test` environment, with `PYTHONHASHSEED=0`.
- Order: the base tree ran first, then the tip tree, one tree at a time.

| Tree | Tests | Pass | Fail/Error | Skip |
|---|---:|---:|---:|---:|
| base `f5646323` | 9,773 | 9,750 | 13 | 10 |
| tip `31cbd64a` | 9,785 | 9,765 | 10 | 10 |

- **PASS_TO_FAIL by id: EMPTY (0).**
- **Fail at both:** 10 tests fail on both trees and are unrelated to this change: `test_agent_api_key_at_rest_offline` (1), `test_ended_reason_source` (1), `test_github_app_containment_matrix` (3), `test_harness_github_app_containment` (3), and `test_llm_generation_e2e` live LLM (2).
- **FAIL_TO_PASS:** 3 tests in `test_dashboard_drop_off`. They fail or pass depending on which shard they land in, and this change does not touch that code.
- **New at tip:** 12 tests, all passing. 8 of them are the RED ids in the table: each fails at `f5646323` by assertion (not by import) and passes at the tip. The other 4 are the guards.
- **Renamed by id:** 6 ids differ only by a random UUID inside the parameter id (`test_simulation_list_pagination_bounds`). They pass on both trees.
- **Focused run:** the 12 new tests plus `test_scenario_failure_reason.py` (26 tests): 38 passed at the tip.

**gitleaks** v8.21.2 over `f564632324d276d34d8096f5446ba4bf58389cea..HEAD` (`--log-opts`): no leaks found.

## Verifier findings (one adversarial verifier per site)

Each verifier tried to make the same step record twice and to make two different operations share one id. The attacks covered attempt 3, a lost completion after the emit, overlapping attempts, pool threads, v2 and v3 entry points, and new runs or schedules. Each verifier also checked that a missing scope never drops an event.

- **S10, real, fixed.** The first fix used the branch's enumeration index as its slot. Suppose attempt 1 lists `[A, B, C]` and is lost after A emits. If attempt 2 lists `[B, A, C]`, then B reuses A's id, A gets a new id, and the consumer keeps A twice and B never. RED `test_prepare_retry_keeps_each_branch_id_when_branches_come_back_reordered` (`d67908b8`) shows it, and fix `31cbd64a` makes the slot the branch's rank in a fixed order. The verifier's own reproduction (`verify-S10-branch-identity.py`) fails without the fix and passes with it, once its stub accepts S07's keyword argument. That is the one fix loop; there was no second.
  - Not covered: a retry that regenerates the graph, so its branches really differ, is still keyed by rank. It records one event per rank, not one per branch content.
  - Not verified: whether the excluded `get_branches` returns a stable order.
- **S06, test weakness, not a defect.** In the writer's v3 test, the activity returns `FAILED` as data and the test calls attempt 2 explicitly; Temporal would not retry on that result by itself. The verifier added cases that use the unmodified adapter, with a cancellation after the emit and overlapping attempts 2 and 3, and all passed. The S10 test above also covers a real lost completion (`BaseException`) in the same activity.
- **S07: no defect.** Attempts 2 and 3 overlapped a first worker that had emitted and then failed its cache write; all three emitted one id. Another schedule or run got a new id.
- **S04: no defect.** Attempts 1 to 3 shared one id while the first worker failed its post-emit save. Another run, schedule or scenario got a distinct id.

The verifiers ran no live Temporal server. Lost completions and timeouts were simulated with `ActivityEnvironment`.

## Not changed / out of scope

- S08, S09 and the other census sites are fix parts B and C or later tiers.
- The source label `simulate_dataset_scenario` on the script path is unchanged.
- No excluded file (`ee/`, settings, `.env*`, `values*.yaml`, `openapi.py`) was opened. The consumer is relied on only for its documented contract: one usage event per event id.

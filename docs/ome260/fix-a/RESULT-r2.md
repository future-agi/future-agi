# OME-260 fix A, round 2: result

**Branch:** `ome-260/fix-a`. Round 2 started at `2f899ba13d4350725b71f14d8dff0ac10375db79` and fast-forwarded from there: no force push and no merges. BASE is `f564632324d276d34d8096f5446ba4bf58389cea`.
**Input:** the lens `REVIEW-OME260-FIXES.md` at `0066059516e5d523bbcd042199fa1650fe61c0fe`, section A. The census is `03334a1d`. The SHA256SUMS of `/srv/fleet/inputs/o260ar2/` verified OK.
**Head before this file:** `4bf0554f950a7fb6883d5a3747549ba0b3ce07c5`. The final head and the format-patch digest are in the board note `patch:ome-260/fix-a-r2`.

## Per-finding table

| Finding | Severity | Status | RED id(s) (fail where stated, pass at the tip) |
|---|---|---|---|
| A-1 · S10: a regenerated graph moves branch ids between branches | MAJOR | **CLOSED** | `futureagi/simulate/tests/test_branch_metadata_usage_event_id.py::test_regenerated_branch_membership[insert]`, `::test_regenerated_branch_membership[replace]`, `::test_partial_branch_fanout`, `::test_overlapping_regeneration_after_partial_publish` (fail at `2f899ba1`); `::test_regenerated_branch_keyed_by_hydrated_input` (fails at `629f48a9`; from the round-2 verifier) |
| A-2 · S06: the v3 setup RED never fails the activity | MAJOR | **CLOSED** | `futureagi/simulate/tests/test_graph_setup_usage_event_id.py::test_temporal_retry_after_setup_publish_reuses_setup_event_id` (fails at BASE) |
| A-3 · S07: the same gap for intent extraction | MAJOR | **CLOSED** | `futureagi/simulate/tests/test_intent_extraction_usage_event_id.py::test_temporal_retry_reuses_intent_event_id[v3]`, `::test_temporal_retry_reuses_intent_event_id[v2]` (fail at BASE) |
| A-4 · S04: the RED covers redelivery after commit, not loss between publish and save | MINOR | **CLOSED** | `futureagi/simulate/tests/test_script_scenario_usage_event_id.py::test_script_scenario_retry_reuses_event_id_when_final_save_is_interrupted` (fails at BASE) |
| A-5 · mixed-version rollout | MINOR | **CLOSED (documented)** | none: no code can close it. See `docs/ome260/fix-a/ROLLOUT.md`. |

Every RED fails by an assertion, not by an import or collection error:

| RED | Tree | Failure |
|---|---|---|
| A-1 insert | `2f899ba1` | first-wins consumer kept `[b:12, c:13, c:23]`, expected `[a:21, b:12, c:13]` |
| A-1 replace | `2f899ba1` | kept `[b:12, c:13]`; a was never recorded |
| A-1 partial fan-out | `2f899ba1` | kept `[b:12, b:22, c:23]` |
| A-1 overlap | `2f899ba1` | kept `[b:12, b:22, c:23]` |
| A-1 hydrated input | `629f48a9` | kept `['Track an order', 'Track an order']`; `Cancel an order` was dropped |
| A-2, A-3 | BASE | `assert None is not None`: the event has no id. This assertion comes after the test has seen Temporal run attempts 1 and 2. |
| A-4 | BASE | `assert 3 == 2`: the interrupted save and its retry are kept as two events |

At BASE, every A-1 RED fails with `branch event missing event_id`.

## What changed

### A-1 (S10): key each branch by the input its metadata step reads

`futureagi/tfc/temporal/simulate/activities.py`:

- **`_BranchUsageKeys` (line 4698) replaces the rank-based `_branch_usage_slots`.**
  - `_prepare_scenario_sync` makes one instance per attempt (line 5454) and passes it to every pool thread.
  - After a branch is hydrated (`get_branch_with_messages_and_prompts`) and its metadata is generated, the thread calls `claim(detailed_branch)` (line 4853).
  - The key is the sha256 of the hydrated branch's canonical JSON (`sort_keys`, compact), plus an ordinal among the branches of this attempt with the same digest. Before hashing, the attempt's own graph id is replaced by a placeholder.
  - The event id is `uuid5([..., workflow_run_id, activity_id, "branch_metadata", digest, ordinal])`. Only the digest goes into the id, never the content.
- **Why the hydrated input and not the raw branch.** The first round-2 fix (`629f48a9`) hashed the raw branch, so its key depended on node ids. The verifier showed that, on a regenerated graph, the same node ids with a new prompt reused the old id, and the consumer dropped the new work. The reverse also happened: the same input under new node ids got a new id. Keying on what the LLM step reads gives:
  - the same normalized input and ordinal on a retry → the same id, recorded once;
  - a different normalized input → a different id, recorded;
  - equal inputs within one attempt → distinct ordinals. Equal inputs are the same work, so it does not matter which one takes which ordinal, and the claim is thread-safe.
- **No path drops usage.**
  - If the input cannot be serialised, `claim` logs `branch_usage_key_unreadable` and returns `None`. The event is then sent without an `event_id` and gets a fresh id, so it is never collapsed onto a shared id.
  - With no readable activity scope, the event is sent without an `event_id`, as before.
- **The direct `process_single_branch_activity` path is unchanged.** It is keyed by its own scope only, because one activity is one branch.

### A-2, A-3, A-4: REDs that drive a real Temporal retry

Every activity handler here catches `Exception` and returns a normal FAILED result, so Temporal retries only when something escapes the handler. Each new RED works like this:

- It starts `WorkflowEnvironment.start_time_skipping` with the pinned test server (`.ci/temporal-test-server.sh`, `TEMPORAL_TEST_SERVER`).
- It runs a `Worker` with the real activity:
  - **A-2:** the production `CreateGraphScenarioWorkflow` v3 path, with the later activities stubbed under their real names.
  - **A-3 v3:** the same production workflow.
  - **A-3 v2:** a small workflow that schedules the real `extract_intents_activity` with the production `LLM_RETRY_POLICY` and timeouts.
  - **A-4:** a workflow that schedules the real `create_script_scenario_activity` with the production retry policy.
- Attempt 1 publishes. Then a `BaseException` subclass escapes after the emit:
  - **A-2:** from a later prepare step.
  - **A-3:** from the intent cache write that follows the emit.
  - **A-4:** from the scenario save that follows the emit.
- The test records `activity.info().attempt` from inside the activity and requires `[1, 2]`, with the same run and activity id. This proves that the server scheduled the retry, not the test.
- The test then requires one id across the attempts, and a different id for a new workflow run.

**Negative controls (verifiers):** with the escaping error changed to an ordinary `Exception`, each test sees only attempt 1 and fails.

The old hand-driven tests are kept, and they stay green; one was restored, see `4bf0554f`.

### A-5: rollout

`docs/ome260/fix-a/ROLLOUT.md` covers three things:

- **Unkeyed-to-keyed cutover.** A retry whose attempts run on BASE and on the new code records twice, as BASE does on any retry. Drain first.
- **Keyed-to-keyed cutover.** The round-2 verifier's "BLOCKER" is a retry across the intermediate key versions of this branch: rank `2f899ba1`, then raw digest `629f48a9`, then hydrated digest `20408287`. None of them was accepted for release; deploy only the head.
- **Rollback.** The same window in reverse.

## Verification

### Writers and adversarial verifiers (ultracode)

One workflow ran 7 sub-agents on the launch's workflow model: one writer per finding (A-1 to A-4), each in its own worktree, and one adversarial verifier per MAJOR (A-1, A-2, A-3). Each verifier tried the lens's order and at least two orders of its own.

- **A-1 verifier (on `629f48a9`): OPEN, with 2 items. Both are now handled.**
  - *Orders that passed:* the lens's insert, replace, partial fan-out and overlap orders. Identical branches growing and then shrinking (`[x,x]` → `[x,x,x]` → `[x]`, ids nested). Nested key reordering over 3 live Temporal attempts.
  - *MAJOR (real): the raw-branch key.* Same node ids with a new prompt shared an id, and the new work was dropped. **Fixed:** RED `test_regenerated_branch_keyed_by_hydrated_input` (`98e3f6d5`), fix `20408287`.
  - *"BLOCKER": rank → digest cutover.* It needs a deployed `2f899ba1`. That commit was never accepted, so this is a keyed-to-keyed variant of A-5, now documented in `ROLLOUT.md` (`2ed692d2`).
  - *Lead's own probes on the final fix* (scratch tests, deleted afterwards). All 5 passed:
    - duplicates grow and shrink with nested ids, under 8 concurrent threads;
    - the graph id inside the input is ignored, but a prompt change is not;
    - key order inside the input is ignored;
    - an unreadable input gives no key, and the event is still sent twice with no `event_id`;
    - the direct path stays scope-only.
- **A-2 verifier: CLOSED.** Orders tried:
  - the lens's order;
  - attempts 1 and 2 publish then fail inside the branch pool, and attempt 3 succeeds (3 graphs, 1 id);
  - a heartbeat timeout after the emit, while attempt 1's thread stays blocked (one id);
  - a heartbeat timeout before the publish, with attempt 2 publishing first and attempt 1 publishing late (one id);
  - a new run gets a new id.
- **A-3 verifier: CLOSED.** Orders tried:
  - the lens's order, for v3 and v2;
  - the unkeyed BASE, which fails by assertion;
  - the ordinary-`Exception` negative control, which sees attempt `[1]` only;
  - completion lost twice during payload storage (3 attempts, 1 id);
  - a heartbeat timeout after the emit;
  - a heartbeat timeout before the emit, with a late publish (one id).

### Tests

Postgres, Redis, ClickHouse and MinIO came from `futureagi/docker-compose.test.yml`. Each run used its own migrated test database (`TOX_PARALLEL_ENV` suffix). The Temporal test server was `temporal-test-server_1.40.0`, sha256-verified. Python ran with `PYTHONHASHSEED=0` and `-p no:randomly`.

The neighbour files are the five that import the simulate activities or workflows: `simulate/tests/test_activities.py`, `test_graph_scenario_workflow.py`, `test_legacy_graph_scenario.py`, `test_scenario_failure_reason.py` and `tfc/temporal/simulate/tests/test_activities.py`.

| Tree | Set | Pass | Fail |
|---|---|---:|---:|
| BASE `f5646323` | 4 touched files, copied in | 4 (the "still emits" guards) | 17 (every RED) |
| BASE `f5646323` | 5 neighbour files | 62 | 9 |
| round-1 head `2f899ba1` | 4 touched files, as they were then | 12 | 0 |
| tip `4bf0554f` | 4 touched files + 5 neighbours, one session | **92** | **0** |

- **PASS_TO_FAIL by id: EMPTY.** Every test that passes at BASE passes at the tip, and no test id from BASE is missing at the tip.
- **Every round-1 test is still green.** The 12 tests that passed at `2f899ba1` all pass at the tip.
- **The 9 `test_legacy_graph_scenario.py` failures depend on test order, not on this change.** They fail with `Database access not allowed`. That file alone passes 9/9 at both BASE and the tip. The neighbour-only session fails the same 9 at both BASE and the tip. The lens saw the same 9 failing on both trees.
- **FAIL_TO_PASS: 17 REDs** in the touched files: round 1's 8, plus round 2's 9. The 9 order-dependent legacy tests also pass in the combined tip session.
- **Every round-1 test is kept.** The A-3 writer had replaced round 1's `test_prepare_scenario_retry_reuses_intent_id_after_graph_changes` instead of keeping it. It is restored unchanged in `4bf0554f`, and it passes.
- **Go:** no Go package was touched, so `go test -race` does not apply.

### Hygiene

- **gitleaks** v8.28.0, `--redact`, over `2f899ba13d4350725b71f14d8dff0ac10375db79..HEAD`: 10 commits scanned before this file, **no leaks found**. It is re-run on the final head and recorded in the board note.
- Every commit has author and committer `nik13 <oss@futureagi.com>`. There are no trailers and no merges. Commit messages describe behaviour only. No test name or parametrize id contains charge, billing, credit, money, cost, double or paid. All values in tests are synthetic.
- No excluded path was opened (settings, `.env*`, `values*.yaml`, `ee/`, `openapi.py`). The consumer was used only through its contract: one usage event per event id.

## Commits in round 2 (each pushed as made)

| SHA | Kind | Message |
|---|---|---|
| `8c67d6cd2ff72726566f1282357c2a2b76e1463b` | doc (A-5) | Describe how a retry that crosses a deploy of the keyed usage ids records its step again, and how to drain first |
| `5a3f58d014e7398d06886f8782330d605308124a` | RED (A-1) | Show that graph regeneration moves usage event ids between branches |
| `629f48a9c778300c68d5b5e15d12c6c6ab8393de` | fix (A-1) | Keep branch usage event ids stable when a retry regenerates the graph |
| `4a64a42b6117512e3a7e6b834a619c10d6fca3ee` | RED (A-2) | Show that a Temporal retry after graph setup reuses its usage event ID |
| `7a94f1a472ab62a82164ffe4e4c36800a5a9c2d8` | RED (A-3) | Show that intent extraction keeps its event ID when Temporal retries |
| `66e59c0c3afc8aed432cce9c09859ee35a5afe6e` | RED (A-4) | Show that a script scenario retry keeps its usage event id after an interrupted save |
| `98e3f6d5bffa2748a788194d4aafa8b849f887b2` | RED (A-1, verifier) | Show that a regenerated branch with the same node ids but a new prompt reuses the earlier branch's usage event id |
| `2040828737800df11410ee2db95680682594e0d8` | fix (A-1, verifier) | Key each prepared branch's usage event id by the input its metadata step reads, so a regenerated branch with a new prompt gets its own id |
| `2ed692d2bae4b169e48bc7b76984e5d963279a11` | doc (A-5, verifier) | Describe the repeat a retry records when its attempts run on two earlier branch key versions, and that only the final key is deployed |
| `4bf0554f950a7fb6883d5a3747549ba0b3ce07c5` | test (keep round-1 RED) | Keep the check that a prepared scenario retried after its intents were extracted reuses the intent usage event id |

The A-2, A-3 and A-4 REDs are test-only: the product already behaved correctly at `2f899ba1`, as the lens found. Each fails at BASE and passes at `2f899ba1` and at the tip.

## Limits

- **OME260A-R2-1 — P3 (fi-sec), S10 branch metadata.** Only user-supplied `graph_data` lets a retry rely on the same branch identities and reuse their usage event ids. Each v3 prepare attempt calls setup at `futureagi/tfc/temporal/simulate/activities.py:5397`. With `generate_graph`, setup calls `generate_graph(save_to_db=True)` again at line 3051 instead of reusing the previous graph. The retry reruns the LLM calls; branches with changed hydrated inputs get new event ids and count as new work, just as at BASE. The key compares inputs, not graph sources: if a regenerated branch has identical hydrated input after graph-id normalization, its event id can still match (lines 4733–4750).
- **No live Temporal cluster was used.** Retries, heartbeat timeouts and lost completions ran on the Temporal Java test server (time-skipping).
- **The mixed-version window (A-5) is closed by rollout procedure, not by code.**

## Reproduce the patch

```
git fetch origin refs/heads/ome-260/fix-a
git format-patch --no-signature --no-stat --full-index --stdout f564632324d276d34d8096f5446ba4bf58389cea..origin/ome-260/fix-a > ome-260-fix-a.mbox
git format-patch --no-signature --no-stat --full-index --stdout 2f899ba13d4350725b71f14d8dff0ac10375db79..origin/ome-260/fix-a > ome-260-fix-a-r2.mbox
sha256sum ome-260-fix-a*.mbox
```

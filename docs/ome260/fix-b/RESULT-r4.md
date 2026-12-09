# OME-260 fix B, round 4: R2-3 integration and r3's twelve open orders

| | |
|---|---|
| Branch | `ome-260/fix-b` (fast-forward only, each commit pushed as made) |
| Start head (checked) | `a1b806fae47f8943b4b7b98cba4e3f22841ec91c` (code `7882ca24`) = PREV |
| Code tip | `99936f8e9f730059fb0458f6194aad273beb8e21` |
| Inputs | `/srv/fleet/inputs/o260br4/SHA256SUMS` checked OK |
| Verdict | **INCOMPLETE.** R2-3 is integrated. 10 of the 12 orders are CLOSED with a RED (a, b, c, d, e, f, g, h, i, l), and k is CLOSED for its in-process order. j does not reproduce. The one verifier loop that fit in the time found 4 new classes: 3 by more than one verifier, one of them a rollout over-count. Their RED-first fixes exist on hand-off branches, but none passed the full gate before the cutoff, so all 4 are **OPEN** on this branch (listed below). |

## Per-order table

All RED paths are under `futureagi/simulate/tests/`. Each RED failed at its fix commit's parent with the line shown, and passes at the tip.

| Id | Order | Status | RED id | Failure at the parent | Fix commit |
|---|---|---|---|---|---|
| R2-3 | SDK sends on an ongoing prompt run are recorded (integration of `scratch/o260br3-c`) | **CLOSED** | `test_prompt_chat_sdk_send_usage.py::test_sdk_send_on_ongoing_prompt_run_records_one_event`, plus the coexistence case `::test_terminal_sdk_receipt_settles_separately_from_prompt_journal` | With the hand-off tests on the `a1b806fa` code, all 15 failed: `assert len(events) == 1` (got 0). The coexistence case got one (24, 2) event, not (7, 1) and (17, 1) | `a9a28396` |
| a | The sweep freezes usage before the prompt-model reply is registered (API cancel, sweep, release the reply) | **CLOSED** | `test_prompt_chat_generation_recovery.py::test_api_cancel_sweep_waits_for_inflight_prompt_model_reply` (reply-arrives and reply-lost variants) | `:72 assert (early, later) == ([], [expected])`: early `[1.0]` instead of `[]` | `e8b17af9` |
| b | Run readability splits one legacy call-ID-only dispatch into two event IDs | **CLOSED** | `test_prompt_chat_legacy_identity.py::test_legacy_dispatch_retains_identity_when_an_overlapping_delivery_can_read_run` | `:54 assert [(10.0, 2), (10.0, 2)] == [(10.0, 2)]` | `fcca31a8` |
| c | A retry across the rollout omits turns stored before journal support (recovery/sweep path) | **CLOSED** | `test_prompt_chat_rollout.py::test_sweep_recovers_turns_stored_before_journal_rollout` | `:100`: the sweep sent nothing instead of (15.0, 2), then (10.0, 2) instead of (24.0, 3) | `eed7dcb8` |
| d | A claimless retry can settle twice when run readability changes | **CLOSED** | `test_prompt_chat_legacy_identity.py::test_claimless_retry_recovers_original_event_when_run_becomes_unreadable` | `:80`: the original ID plus a fresh unkeyed ID, each (10.0, 2) | `fcca31a8` |
| e | A stale opening can freeze an opening-only receipt after run adoption | **CLOSED** | `test_prompt_chat_delivery_overlap.py::test_stale_opening_cannot_freeze_after_run_adoption` | `:122`: the stale delivery sent (1.0, 1) instead of leaving settlement to the adopted run (10.0, 2) | `939cd5bf` |
| f | Pending-send tracking starts too late: delivery 2 is blocked in prompt generation while delivery 3 finalizes | **CLOSED** | `test_prompt_chat_delivery_overlap.py::test_finalizer_waits_for_overlapping_prompt_model_reply` | `:77`: delivery 3 sent (10.0, 2) early; expected no early receipt and one (19.0, 3) event | `e8b17af9` |
| g | A rollout retry ignores earlier turns stored before journal support (normal retry path) | **CLOSED** | `test_prompt_chat_rollout.py::test_normal_retry_includes_turns_stored_before_journal_rollout` | `:111`: the retry sent (10.0, 2), not (24.0, 3) | `eed7dcb8` |
| h | A completed send loses its retry identity when the cursor advances | **CLOSED** | `test_prompt_chat_sdk_send_usage.py::test_sdk_send_key_replays_original_after_another_send` | `:590`: three event IDs instead of two | `96c3f9b2` |
| i | Independent identical sends merge into one event | **CLOSED** | `test_prompt_chat_sdk_send_usage.py::test_sdk_distinct_send_keys_record_identical_payloads_separately` | `:605 assert 1 == 2` distinct event IDs | `96c3f9b2` |
| j | Nonterminal storage completing during an outage strands the receipt | **OPEN (not reproduced)** | Regression test only, not a RED: `test_prompt_chat_sdk_send_usage.py::test_sdk_nonterminal_storage_during_outage_is_replayed_by_sweep` | None. The exact order passes at `a9a28396`, at `eed7dcb8`, and with the `96c3f9b2` source reverted. Verifier v3 tried more variants and all held: an outage over both the request and storage flushes, a sweep contending for the row lock during storage, and worker death after storage | none needed |
| k | Terminal provider work can persist before any receipt exists | **CLOSED for the in-process order; remote window OPEN** | `test_prompt_chat_sdk_send_usage.py::test_sdk_terminal_provider_outcome_commits_with_receipt` | `:732 assert [(r["amount"], r["state"]) ...] == [(17, "pending")]` (got `[]`) | `96c3f9b2` |
| l | A terminal receipt can commit with no recovery delivery queued | **CLOSED** | `test_prompt_chat_sdk_send_usage.py::test_sdk_sweep_resumes_terminal_handoff_without_delivery` | `:775`: status `analyzing`, not `completed`, in both the pending and sent cases | `96c3f9b2` |
| proof | A new migration let a pre-existing migration round-trip test drop its table for later tests in the same database | **CLOSED** | Order: `test_harness_versioning_upgrade_migration.py`, then `test_prompt_chat_usage.py::test_superseded_delivery_flushes_its_pending_receipt` | `relation "simulate_sdkpromptchatsend" does not exist` (1 failed, 2 passed). After the fix, 5 passed | `99936f8e` |

**Next step for j.** No defect was shown. If fi-sec has a concrete interleaving, add it as a RED. The regression test stays.

**Next step for k (remote window).** The window is a worker loss after the remote provider commits but before its reply reaches the app. Closing it needs two things on the provider side: an idempotency key per send, and a way to replay or look up the committed outcome. Then the sweep can recover the exact usage without resending. A client-side key alone is not enough. The existing xfail `test_prompt_chat_receipt_recovery.py::test_loss_between_provider_answer_and_record` covers the same limit.

**Scope notes.**
- h and i rely on the SDK client sending one canonical `Idempotency-Key` per logical send, and the same key and body on a retry. Without the header, clients keep the legacy matching, which cannot tell identical independent sends from retries.
- g3 added migration `simulate/migrations/0113_sdk_prompt_chat_send.py`. `makemigrations simulate --check` reports no changes.
- Order ownership was assigned by mechanism, and every order still has its own RED. Lane g1 had a, b and d: the run-readability identity. Lane g2 had c, e, f and g: the journal and rollout. Lane g3 had h to l. a and f share one fix (`e8b17af9`), which reserves the turn before model generation.

## What changed (`a1b806fa..99936f8e`)

| SHA | Subject |
|---|---|
| `a9a28396` | Record and replay per-send receipts for SDK prompt chats |
| `fcca31a8` | Keep call-ID-only prompt chat deliveries on one receipt |
| `e8b17af9` | Reserve prompt chat turns before generating model replies |
| `939cd5bf` | Fence prompt chat opening settlement to the adopted run |
| `eed7dcb8` | Preserve pre-journal prompt chat turns during retries |
| `96c3f9b2` | Persist and recover SDK prompt chat sends as durable operations |
| `99936f8e` | Restore every simulate migration after the harness versioning round trip test |

- **R2-3 integration.** The three hand-off commits went in as one commit, so the intermediate cache-based retry identity was never deployed.
  - SDK sends get durable per-send receipts.
  - Prompt-run turns still settle from the R2-2 journal, exactly as at `a1b806fa`.
  - The R2-1 acknowledged publisher and the B5 sweep are unchanged. The hand-off branch had its own version of `usage_publish.py`; it was not taken.
- **Kept CLOSED, unchanged in design:** R2-1 acknowledged publication, the R2-2 per-turn journal for fi-sec's order, the B5 sweep, the P3 reason words, and the JWT workspace principal. Every r3 test file stays green (counts below).

## Adversarial verification (loop 1 of at most 2)

One verifier ran per group: v1 for R2-1/B5, v2 for R2-2 and v3 for R2-3. Each one:
- ran every RED a to l at `96c3f9b2`;
- checked that each RED in its own group reproduces the exact order;
- reran that order with an independent reproduction;
- reverted only the fix's source and confirmed the RED fails;
- added two orders of its own.

| Verifier | REDs a–l at tip | Own-group orders | Own orders | Regression files |
|---|---|---|---|---|
| v1 (a, b, d) | all pass | a, b, d: exact order yes, independent repro HOLDS, each fails with its fix reverted | 2, both BROKEN (new classes 1 and 2) | 109 passed, 1 xfailed |
| v2 (c, e, f, g) | all pass | c, e, f, g: exact order yes, independent repro HOLDS, each fails with its fix reverted | 2, both BROKEN (the same two classes as v1, found independently) | 109 passed, 1 xfailed |
| v3 (h–l) | all pass | h, i, k, l: exact order yes, HOLDS, each fails with its fix reverted. j: HOLDS, no failing variant found | 2, both BROKEN (new classes 3 and 4) | 109 passed, 1 xfailed |

**New classes, OPEN on this branch.** Each has a RED-first fix on a hand-off branch, cut from `96c3f9b2`. The listed tests pass on those branches, but **the full required gate did not finish before the cutoff, so nothing was pushed to `ome-260/fix-b`**.
1. **The sweep never finds a cancelled pre-journal transcript without a new delivery.**
   - Order: a pre-upgrade worker commits 15 tokens over 2 turns, the call is cancelled through the API before any post-upgrade delivery, then two sweeps run. Both scan 0 rows, so no event is ever sent.
   - REDs: `test_prompt_chat_rollout.py::test_sweep_recovers_cancelled_transcript_without_first_new_delivery` (`scratch/o260br4-f1` `0831f3db`) and `::test_cancelled_rollout_prefix_recovers_without_redelivery` (`scratch/o260br4-f2` `3e2a02a0`).
   - Next step: choose one of the two fixes, rebase it onto `99936f8e`, and run the gate plus the whole folder. The f2 fix also covers both rerun endpoints. Neither can tell an owed event from an already-published unkeyed one when an old transcript has no readable run.
2. **The sweep freezes a receipt before a live worker returns after its reservation expires.**
   - Order: the model reply is blocked, the call is cancelled through the API, the sweep runs once before expiry and once after, then the reply is released. The event is frozen at (1, 1), and the late 9-token turn is never counted.
   - REDs: `test_prompt_chat_generation_recovery.py::test_sweep_includes_live_prompt_reply_after_reservation_expires` (f1 `7160175f`, renewable heartbeat on the PostgreSQL clock) and `test_prompt_chat_receipt_recovery.py::test_live_model_reply_can_finish_after_reservation_deadline` (f2, PostgreSQL advisory guard).
   - Next step: pick one fix and run the gate. For the f2 guard, check pool capacity, since it takes one extra connection per in-flight turn.
3. **Cancellation drops a successful remote terminal SDK result that reaches the app.**
   - Expected [(9, 1)], got [].
   - RED: `test_prompt_chat_sdk_send_usage.py::test_sdk_remote_terminal_result_remains_owed_after_api_cancel` (`scratch/o260br4-f3` `b31200b9`).
   - Next step: rebase and run the gate.
4. **The legacy rollout backfill counts an independently receipted SDK turn again** (over-count).
   - The legacy receipt was (38, 3), where (15, 2) was expected next to the SDK receipt (23, 1).
   - RED: `test_prompt_chat_rollout.py::test_rollout_retry_excludes_sdk_turn_with_its_own_receipt` (f3 `c7bc40e0`, adds migration `0114_chat_message_sdk_prompt_receipt`, which marks SDK transcript rows when they are stored).
   - Next step: rebase after class 3 and run the gate. Rows stored before `0114` have no provenance mark and cannot be classified from totals.

A second loop was not started: integrating these four, running the gate and running the whole-folder proof would not fit before the deadline.

## Proof

- **Environment.**
  - Services: `futureagi/docker-compose.test.yml` (PostgreSQL 16, Redis, ClickHouse, MinIO).
  - Databases: cloned from one migrated template, one per lane and shard.
  - PostgreSQL limits raised to `max_locks_per_transaction=1024` and `max_connections=300`, because parallel TransactionTestCase teardowns exhausted the default lock table.
- **Changed source files.** All are under `futureagi/simulate/`: `migrations/0113_sdk_prompt_chat_send.py`, `models/chat_simulator.py`, `services/{chat_service_manager,chat_sim,sdk_prompt_chat_send,test_executor}.py`, `services/futureagi_chat/service.py`, `tasks/{chat_sim,prompt_chat_usage}.py` and `views/{chat_simulation,run_test}.py`. Their only test folder is **`futureagi/simulate/tests/`**, run whole. The changed sources are not in `sdk/` or `tfc/`; the r3 files there were run as targeted checks.
- **`simulate/tests` at PREV `a1b806fa`:** 9797 ids: 9768 passed, 18 failed or errored, 11 skipped (xfail counted as skipped).
- **`simulate/tests` at tip `99936f8e`:** 9830 ids: 9808 passed, 11 failed or errored, 11 skipped (8 file shards: 1074, 2095, 1096, 1162, 1077, 1235, 754 and 1315 passed). The 33 ids new in the head all pass.
- **PASS_TO_FAIL by id: EMPTY (0), and 0 passing ids went missing.** Test ids are compared with random UUIDs in parametrized ids normalized. FAIL_TO_PASS is 7: 6 in `test_harness_versioning_backfill_check.py` and 1 in `test_scenario_column_reconciliation.py`. They are unrelated to this change and were failing at PREV in this environment. All 11 tip failures were also failing at PREV.****
- **The interim tip `96c3f9b2` was also run whole.** It had 3 PASS_TO_FAIL in `test_prompt_chat_usage.py`, all caused by the migration round-trip test dropping the new table. That is the `proof` row above, fixed RED-first in `99936f8e`. The interim run had no other PASS_TO_FAIL.
- **Targeted r3 files at the tip.** Every lane ran these before each push, with no failures:
  - `simulate/tests/test_prompt_chat_{usage,receipt_recovery,activity_retry,sdk_send_usage}.py` and `test_prompt_simulation_rerun_dispatch.py`;
  - `sdk/tests/test_protect_minted_check_id.py` and `test_protect_check_event_identity.py`;
  - `tfc/temporal/schedules/tests/test_register_schedules.py`.
  - Last count: 162 passed plus 1 pre-existing xfail, including the new r4 files.
- **gitleaks v8.28.0** over `a1b806fa..HEAD`: 8 commits scanned (the 7 code and test commits plus this RESULT commit), **no leaks found**.

## Hygiene and deviations

- Author and committer are `nik13 <oss@futureagi.com>` on every commit. No AI trailers, no merges, no force pushes.
- No new test name, and no new file name, contains a forbidden word. Synthetic values only.
- No settings, `.env*`, `values*.yaml`, `openapi.py` or `ee/` file was opened.
  - The main session printed the test database names once through `django.setup()`. It printed only the `NAME` and `TEST.NAME` values, not the settings files.
  - Tracebacks in the test logs show `ee/` frame paths; they were not opened.
- `simulate/tests/test_harness_versioning_upgrade_migration.py` is an existing test. It now restores the app's leaf migrations instead of a fixed `0111`, so any later migration keeps its tables for the tests that follow it.
- Method: Opus 5.5 main session. Workflow sub-agents used gpt-6.2-sol: 1 integration writer, 3 group writers, 3 verifiers and 3 fix writers.

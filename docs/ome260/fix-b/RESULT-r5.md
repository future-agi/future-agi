# OME-260 fix B, round 5: usage from the transcript seed is counted once, the VAPI resend window, UPDATE_SAFETY for 0113

| | |
|---|---|
| Branch | `ome-260/fix-b`: fast-forward only, each commit pushed as it was made |
| Start head (checked) | `33dbf5ec63085785ce1c247aa00c35456e8a6d8f` (code `99936f8e`) |
| PREV for the whole-folder proof | `a1b806fae47f8943b4b7b98cba4e3f22841ec91c` |
| Code tip | `c427b6710f895f8b49ed143691e069a6f4ccc161` (tree identical to `1f6190a8`; F7 was integrated as `6995cf80` and reverted by `c427b671`) |
| Inputs | `/srv/fleet/inputs/o260br5/SHA256SUMS` checked OK: `FISEC-READ.md` `e0ce0cd9`, task `ccd5ed72` |
| Verdict | **Items 1 to 5 DONE**: F1 closed with REDs in both directions, the k finish path, j closed, the F6 KI, and the 0113 UPDATE_SAFETY with the Q0 list. **P3s: F3 and F4 DONE; F5 documented; F7 NOT DONE** (integrated, then reverted after the verifier found that it can leave a call in analysis). The verifier found **one double-count class**, A9: it is reachable only from rows this unshipped branch wrote before `0114`, and is disclosed. It also found under-counts on the conservative side and unkeyed duplicate provider calls; all are listed as OPEN below with next steps. |

## Items

All RED paths are under `futureagi/simulate/tests/`. Each RED failed at `33dbf5ec` and passes at the tip; the commands and lines are in the Proof section.

| # | Item | Status | Commit | RED id(s) | Failure at `33dbf5ec` |
|---|---|---|---|---|---|
| 1 | **F1 (P2).** SDK sends that already have their own receipt are left out of the turn-0 seed | **DONE** | `5c8a3256` | `test_prompt_chat_rollout.py::test_rollout_retry_excludes_sdk_turn_with_its_own_receipt[keyed,cursor,legacy-queue]`; `::test_transcript_fallback_counts_only_turns_without_sdk_receipts[keyed,cursor]`; `test_prompt_chat_sdk_send_usage.py::test_sdk_sweep_resumes_terminal_handoff_without_delivery[{pending,sent}-{keyed,unkeyed,cursor}]` | rollout `:218` and fallback `:238`: the workflow receipt was **(38, 3)**, not (15, 2), next to the SDK receipt (23, 1), so the SDK send's 23 tokens were billed twice. Terminal sweep `:786`: the transcript fallback still counted the SDK rows, `(17, 1) != (0, 0)` |
| 1g | Guard: un-receipted pre-journal turns are still counted once | **DONE** | `5c8a3256` | The same mixed-transcript tests: un-receipted rows give exactly one workflow event (15, 2), and a second sweep republishes nothing. The r4 rollout tests (`test_normal_retry_includes_turns_stored_before_journal_rollout`, `test_sweep_recovers_turns_stored_before_journal_rollout`) are unchanged and pass | n/a (guard) |
| 2 | **k remote window (P3, VAPI).** A keyed retry never resends after the 1800 s lease ends | **DONE** (finish path; no vendor key pass-through) | `a49bbf07` | `test_prompt_chat_sdk_send_usage.py::test_sdk_remote_send_reports_unknown_without_resending_after_lease_ends`, control `::test_sdk_native_send_can_retry_after_lease_ends` | `:719 assert provider.send_message.call_count == 1, "An expired remote send was repeated"`: `assert 2 == 1`. The native control passed at base |
| 3 | **j** | **CLOSED: no defect** | none | Regression test unchanged: `test_prompt_chat_sdk_send_usage.py::test_sdk_nonterminal_storage_during_outage_is_replayed_by_sweep` | n/a |
| 4 | **F6:** KI line naming the transcript copy in `SDKPromptChatSend.response` | **DONE** (docs only, below) | this RESULT | n/a | n/a |
| 5 | **UPDATE_SAFETY for `simulate/0113_sdk_prompt_chat_send`**, plus the Q0 field list | **DONE**; reviewer and review are placeholders for the owner | `264d403d` | `test_migration_update_safety.py::test_sdk_send_migration_declares_ddl_without_changing_history` | `:175 assert declaration is not None, "SDK prompt chat send migration must declare UPDATE_SAFETY"` |
| 6a | **F3:** a remote terminal SDK result that arrives after an API cancel is still counted | **DONE** | `6982d66c` | `test_prompt_chat_sdk_send_usage.py::test_sdk_remote_terminal_result_remains_owed_after_api_cancel[sweep,retry,without-key]` | `:855`: `assert [] == [(9, 1)]` |
| 6b | **F4 class 1:** the sweep finds a cancelled pre-journal transcript without a new delivery (and both rerun endpoints keep the old attempt) | **DONE** | `dc6f89f9` | `test_prompt_chat_rollout.py::test_sweep_recovers_cancelled_transcript_without_first_new_delivery[{sweep,rerun}-first-{one-call,whole-execution}]` | `:143` and `:147`: both sweeps scanned 0 rows and sent nothing; expected one stable-ID (15, 2) event |
| 6c | **F4 class 2:** a live prompt reply renews its reservation, so the sweep does not freeze early | **DONE** | `1f6190a8` | `test_prompt_chat_generation_recovery.py::test_sweep_includes_live_prompt_reply_after_reservation_expires` (plus `::test_blocked_prompt_reply_renews_its_liveness_lease` and `::test_sweep_recovers_after_abandoned_send_liveness_expires`) | `:113`: the event was frozen at (1, 1) instead of (10, 2) |
| 5/F5 | **F5:** a down/up of 0113 loses replay state | **Documented** in the 0113 declaration's mitigation (reverse only when no keyed send is inside its lease or retry window). No code change | `264d403d` | n/a | n/a |
| 6d | **F7:** an unreplayable SDK handoff is rescanned forever | **NOT DONE (reverted, OPEN)** | `6995cf80`, reverted by `c427b671` | Hand-off: `scratch/o260br5-f7` `85382763` with REDs `test_prompt_chat_sdk_send_usage.py::test_sdk_sweep_stops_replaying_unusable_handoff[...]` and `::test_sdk_sweep_publishes_pending_receipt_after_handoff_abandonment` | `:809`: scans `[1,1,1,1,1]` expected `[1,1,1,0,0]`. **Why reverted:** the verifier's A12 showed that the 3-attempt bound also abandons a handoff after 3 *transient* storage failures. The call then stays ANALYZING forever: the sweep stops selecting it and the timeout monitor skips it because `completed_at` is set. That trades a P3 rescan cost for a stuck call, against B1. At `c427b671` A12 is BLOCKED. Next step: bound only non-transient failures, or move the call to a terminal state when the handoff is abandoned |
| 7 | This file | **DONE** | RESULT commit | | |

### 1. F1: how each token is counted once

- **Provenance at storage.** The new column `ChatMessageModel.has_sdk_prompt_receipt` comes from migration `0114_chat_message_sdk_prompt_receipt`. It is a plain `AddField` of `BooleanField(default=False, db_default=False)` on `simulate_chat_message`.
- **When a row is marked.** `store_chat_messages` marks a row only when it is stored for an SDK send whose per-send receipt exists. Three storage paths can do that:
  - a live SDK write, which checks the receipt on the locked call;
  - a pre-upgrade queued SDK job, which carries the SDK-only `flush_pending_usage` flag (its producer sets that flag only after the receipt commits);
  - a terminal replay of an SDK handoff, matched either by the explicit `sdk` marker or by the legacy cursor (`sdk_prompt_chat_send.py:84`).
- **Never marked:** prompt-run (workflow) rows, opening rows and ingestion rows.
- **Where marked rows are excluded:** `seed_pre_journal_transcript` and the transcript fallback in `PromptChatUsage.totals()` both leave them out.
- **Storage call sites audited:**
  - `services/chat_sim.py`: synchronous, queued, and the fallback after an enqueue failure;
  - `tasks/chat_sim.py`: terminal replay. It is reached from workflow finalization, workflow recovery, and the scheduled SDK sweep (`tasks/prompt_chat_usage.py`).
- **Both directions (B2).** The SDK receipt is never dropped. The tests check one SDK event (23, 1) and one workflow event (15, 2), with no third event after another sweep.
- **Limit (disclosed).** Rows written before `0114` carry no provenance mark. At PREV `a1b806fa` an SDK prompt-chat send recorded no usage at all (r4's R2-3 RED got 0 events there), and per-send receipts exist only on this branch since `a9a28396`, which fi-sec records as not an ancestor of FA FINAL. So a row written before `0114` by code without per-send receipts is un-receipted, and the seed correctly counts it once. The only rows that cannot be classified are those an SDK send stored with its own receipt while running the unshipped `a9a28396..264d403d` code without `0114`.

### 2. k remote window: the finish path (B1)

- **No VAPI pass-through.** The Idempotency-Key is not passed to VAPI, because support could not be cited:
  - `simulate/services/vapi_chat/service.py:193-215` (`VapiChatService.send_message`) passes only `chat_session_id` and `messages` to the wrapped client;
  - that client lives under `ee/`, which this round may not open;
  - no VAPI SDK package is installed in the backend environment.
- **What happens instead.** `reserve_send` (`services/sdk_prompt_chat_send.py`) refuses to re-lease an expired keyed send that has no stored response when the provider's outcome is not atomic with the local transaction (anything except the native FUTUREAGI `persist_outcome` path). It raises `SDKPromptChatSendOutcomeUnknown`, which the view returns as **HTTP 409 `send_outcome_unknown`** with the message "The outcome for this Idempotency-Key is unknown. Check the transcript and use a new Idempotency-Key if you still need to send the message."
  - The provider is not called.
  - The check runs before `can_start`, so the answer stays the same after the call closes.
- **Not stuck.** The test shows that a new key on the same call makes exactly one provider call and one receipt, and that the sweep still finalizes the call with the unresolved row present.
- **Native sends are unchanged.** They commit the session update and the receipt together, so re-leasing after the lease ends stays safe; the control test covers it.
- **Usage of the unknown send (disclosed).** If VAPI committed the message before the worker died, nothing local records its usage, so it is not billed (an under-count). A resend would double-send. The r4 xfail `test_prompt_chat_receipt_recovery.py::test_loss_between_provider_answer_and_record` still marks that limit.

### 5. UPDATE_SAFETY for 0113 and the Q0 census

- **What changed.** The module-level literal `UPDATE_SAFETY` dict was the only addition. Removing it leaves the same `ast.dump()` as `33dbf5ec` (the test pins this), so the gate's declaration-only history exemption (1) applies.
- **Risk detection.** The gate (`scripts/check_update_safety.py` `operation_risks`) detects **no risk** for a `CreateModel` of a new table. A declaration's `risk_classes` must be non-empty, so it declares what the DDL really does: `["constraint", "index"]` on `postgres:simulate_sdkpromptchatsend` and `postgres:simulate_call_execution`. The FK DDL locks the registered high-volume table `simulate_call_execution`.
- **Placeholders.** `reviewer` and `review` keep the repo's placeholder values (`<actual-github-login>`, `<actual-PR-review-discussion-permalink>`) for the owner. `validate_declaration` rejects them until real values are filled in, as intended.
- **Reverse (F5).** The mitigation states it: reverse drops the replay state. After a down/up, a retry with an already-completed key counts as a new send, so it can be sent and billed again. Reverse only when no keyed send is inside its 1800 s lease or retry window.
- **0114** is an `AddField` with a constant `db_default` on `simulate_chat_message`. That table is not registered, so the gate detects no risk and no declaration is required. None was added.

**Q0: fields of `simulate_sdkpromptchatsend` (0113)**

| Field | Django | PostgreSQL | Null | Unique / index | Notes |
|---|---|---|---|---|---|
| `id` | `UUIDField(primary_key=True, default=uuid4, editable=False)` | `uuid` | NOT NULL | PK (unique backing index) | Default supplied by Django, no SQL default |
| `operation_digest` | `CharField(max_length=64, unique=True)` | `varchar(64)` | NOT NULL | UNIQUE (backing index) plus a `varchar_pattern_ops` index | HMAC of call, attempt, session and Idempotency-Key |
| `payload_digest` | `CharField(max_length=64)` | `varchar(64)` | NOT NULL | none | HMAC of messages and metrics |
| `lease_expires_at` | `DateTimeField()` | `timestamptz` | NOT NULL | none | now + 1800 s |
| `response` | `JSONField(null=True)` | `jsonb` | NULL | none | Replay response, including the full message history (see F6) |
| `call_execution` | `ForeignKey(CallExecution, on_delete=CASCADE)` | `call_execution_id uuid` | NOT NULL | index | FK to `simulate_call_execution.id`, DEFERRABLE INITIALLY DEFERRED. The cascade is enforced by Django, not by SQL `ON DELETE` |

## j: closed, no defect

fi-sec's read of r4 (`FISEC-READ.md`) finds no defect in j, by construction: the receipt is committed `pending` under the call-row lock before storage starts, and the sweep replays it. r4 could not reproduce it either, at `a9a28396`, at `eed7dcb8`, or with the `96c3f9b2` source reverted. j is **CLOSED as no defect**. Its regression test is unchanged at the tip: `test_prompt_chat_sdk_send_usage.py::test_sdk_nonterminal_storage_during_outage_is_replayed_by_sweep`.

## F6: KI line for release-lead

> **KI (OME-260 B, F6):** `SDKPromptChatSend.response` (table `simulate_sdkpromptchatsend`, migration `0113`) stores a copy of the conversation transcript for every SDK prompt-chat send that carries an `Idempotency-Key`: the full `message_history` up to that turn, plus the turn's input and output messages. **No retention applies today.** A row lives as long as its call execution row. Only two paths remove it: a prompt rerun, which deletes it together with the chat messages (`views/run_test.py` `_clear_prompt_chat_messages`), or a hard delete of the call execution (Django cascade). A soft-deleted call keeps it. Transcript deletion paths that remove only `ChatMessageModel` rows (for example the hosted-harness transcript replacement in `services/hosted_harness_ingestion.py`) do not remove this copy. No retention code was added in this round. Retention needs an owner decision: purge alongside the transcript, or clear `response` after the retry window.

## Adversarial verification

One independent verifier (gpt-6.2-sol) tried to get usage recorded twice, or zero times, for one send. It combined SDK sends (keyed and unkeyed, native and remote) with the transcript seed, same-key retries, the sweep, API cancel, reruns and worker stops.
- **Launches.** The first launch was cut off by the model provider's content filter after writing 12 scenarios. It was relaunched with neutral wording, continued from those scenarios, and finished with 22.
- **Where it ran.** At `6995cf80`. I then re-ran the same 22 scenarios myself at the final code tip `c427b671`: **11 BLOCKED, 11 ALLOWED** (`11 failed, 11 passed`).
- **Scenario file.** Committed with this RESULT as `docs/ome260/fix-b/r5-billing-scenarios.py.txt`. It is not collected as a test.

| Id | Order | Test id (`r5-billing-scenarios.py.txt`) | At `6995cf80` | At `c427b671` | Class |
|---|---|---|---|---|---|
| A1 | Keyed native SDK send → storage → rollout retry seeds → cancel → sweep. | `test_a1_native_sdk_then_rollout_retry` | BLOCKED | BLOCKED | counted exactly once |
| A2 | Remote terminal send → worker stops at queue submission → sweep replays handoff → closed workflow retry → sweep. | `test_a2_terminal_remote_handoff_swept_then_closed_retry` | ALLOWED | ALLOWED | under-count: legacy prefix (15, 2) not recovered when the call already has an SDK receipt |
| A3 | Keyed native send → seed → same-key retry → independent identical payload with a new key → cancel → sweep. | `test_a3_same_key_after_seed_then_distinct_key` | BLOCKED | BLOCKED | counted exactly once |
| A4-native | Unkeyed native send → seed → identical retry within the 900-second cursor window → cancel → sweep. | `test_a4_unkeyed_retry_after_seed[native]` | ALLOWED | ALLOWED | duplicate provider call, unkeyed legacy matching; billing (17, 1) once |
| A4-remote | Unkeyed remote send → seed → identical retry within the 900-second cursor window → cancel → sweep. | `test_a4_unkeyed_retry_after_seed[remote]` | ALLOWED | ALLOWED | duplicate provider call, unkeyed legacy matching; billing (9, 1) once |
| A5 | Seed → remote accepts old keyed send → worker stops before receipt commit → lease expires → same-key retries → new terminal key → sweep. | `test_a5_remote_unknown_then_independent_key` | ALLOWED | ALLOWED | under-count: remote provider committed, reply never persisted (known limit, existing xfail) |
| A6 | Keyed native SDK send on mixed legacy transcript → cancel → rerun one call → sweep. | `test_a6_a7_rerun_sdk_mixed_prefix[one-call]` | ALLOWED | ALLOWED | under-count: legacy prefix not preserved before rerun when an SDK receipt exists |
| A7 | Unkeyed remote SDK send on mixed legacy transcript → cancel → rerun whole execution → sweep. | `test_a6_a7_rerun_sdk_mixed_prefix[whole-execution]` | ALLOWED | ALLOWED | under-count: same as A6, whole-execution rerun |
| A8-seed-first | Unkeyed native send with publication unavailable → seed → older queued flush_pending_usage job without receipt_key → cancel → sweep. | `test_a8_legacy_queued_write_at_seed_boundary[seed-first]` | BLOCKED | BLOCKED | counted exactly once |
| A8-store-first | Unkeyed native send with publication unavailable → older queued flush_pending_usage job without receipt_key → seed → cancel → sweep. | `test_a8_legacy_queued_write_at_seed_boundary[store-first]` | BLOCKED | BLOCKED | counted exactly once |
| A9 | Already billed native SDK send with transcript rows carrying the pre-0114 default → rollout retry seeds → cancel → sweep. | `test_a9_pre_0114_sdk_rows_then_rollout_retry` | ALLOWED | ALLOWED | **double count**: SDK rows already receipted but stored without the 0114 mark (only this unshipped branch's code before 0114 writes such rows; disclosed limit) |
| A10 | API cancel during a remote send → result reaches app before first seed sweep → sweep. | `test_a10_a11_cancel_remote_result_with_legacy_prefix[result-before-seed]` | ALLOWED | ALLOWED | under-count: late remote SDK receipt excludes the call from legacy recovery |
| A11 | API cancel during a remote send → sweep seeds while reply is outstanding → remote reply returns → sweep. | `test_a10_a11_cancel_remote_result_with_legacy_prefix[seed-before-result]` | BLOCKED | BLOCKED | counted exactly once |
| A12 | Worker stops before remote send → expired key returns unknown → fresh terminal key → original storage job absent → three transient sweep storage failures → storage recovers → sweep and timeout monitor. | `test_a12_remote_handoff_transient_outage_beyond_replay_limit` | ALLOWED | BLOCKED | liveness only at 6995cf80 (F7 bound); BLOCKED at c427b671 after the F7 revert |
| A13 | Remote terminal send commits and closes session → worker stops before the app receives the reply → lease expires → timeout and sweep → same-key retry. | `test_a13_remote_unknown_terminal_ages_out_without_resend` | ALLOWED | ALLOWED | under-count: remote commit, reply lost; the call FAILED via timeout, no resend (known limit) |
| A14-keyed | Seed → keyed remote send commits → cancel and rerun before its result reaches the app → result arrives → sweep. | `test_a14_remote_result_after_cancel_and_rerun[keyed]` | ALLOWED | ALLOWED | under-count: rerun deleted the send row before the late remote result arrived |
| A14-unkeyed | Seed → unkeyed remote send commits → cancel and rerun before its result reaches the app → result arrives → sweep. | `test_a14_remote_result_after_cancel_and_rerun[unkeyed]` | BLOCKED | BLOCKED | counted exactly once |
| A15 | Native SDK send and storage during publication outage → cancel while SDK receipt is pending → sweep without redelivery. | `test_a15_sweep_mixed_cancelled_prefix_with_pending_sdk_receipt` | ALLOWED | ALLOWED | under-count: pending SDK receipt blocks the legacy seed during the sweep |
| A16 | Worker stops after keyed remote reservation but before provider send → expired-key retry → new terminal key → sweep. | `test_a16_worker_stops_after_reservation_before_remote_send` | BLOCKED | BLOCKED | counted exactly once |
| A17 | Seed → native terminal outcome commits atomically → worker stops before publication or storage dispatch → sweep → same-key retry. | `test_a17_native_terminal_commit_then_worker_stops_before_publish_or_queue` | BLOCKED | BLOCKED | counted exactly once |
| A18 | Old remote reply delayed past lease → expired-key retry → fresh terminal send and sweep complete → original reply arrives → sweep. | `test_a18_expired_remote_result_returns_after_new_key_and_sweep` | BLOCKED | BLOCKED | counted exactly once |
| A19 | Seed → remote terminal send → queued storage commits transcript → worker stops before handoff cleanup → sweep → same-key retry. | `test_a19_terminal_storage_worker_stops_after_transcript_commit` | BLOCKED | BLOCKED | counted exactly once |

**Reading of the ALLOWED rows.**
- **Double count, one scenario: A9.** It needs SDK rows that already carry a per-send receipt but were stored without the `0114` mark. Only this branch's own code from `a9a28396` up to `0114` writes such rows. fi-sec records that code as not in FA FINAL, so no shipped release produces them. This is the limit disclosed in item 1. It is closed if `0114` deploys together with the per-send receipts, as it does on this branch.
- **Under-counts, the conservative side.**
  - **A2, A6, A7, A10, A15:** the legacy pre-journal prefix is not recovered when the call also has an SDK receipt. The legacy recovery (F4 class 1) deliberately skips calls with usage records, because before `0114` it could not tell receipted rows apart. With the `0114` mark, the next round can lift that guard and seed only unmarked rows. That needs its own RED, and there was no time for it in this round.
  - **A5, A13:** a remote provider committed but its reply never reached the app. This is the known limit marked by the xfail `test_loss_between_provider_answer_and_record`, and it is the price of B1: there is no resend.
  - **A14-keyed:** a rerun deletes the keyed send row before a late remote result arrives.
- **Duplicate provider calls: A4.** These are unkeyed sends within the legacy 900 s window, which cannot be told apart from independent identical sends (r4 scope note). Billing is still once. Keyed sends never resend (A3, A16, A18).
- **B1 (remote window).**
  - An expired keyed retry returned 409 `send_outcome_unknown` with no provider call in every scenario (A5, A13, A16, A18).
  - A new key finishes the call (A16, A18).
  - A13 reached FAILED through the timeout monitor, so the call is not stuck.
  - The one stuck case, A12, came from F7 and is gone at `c427b671`.

## OPEN after this round (next steps)

1. **F7**: reverted. Hand-off branch `scratch/o260br5-f7` (`85382763`). Bound only non-transient replay failures, or finish the call when its handoff is abandoned, with RED A12 added next to the F7 REDs.
2. **Legacy prefix next to SDK receipts** (A2, A6, A7, A10, A15; under-count). Now that `0114` marks receipted rows, the legacy recovery and rerun preservation can seed calls that also have SDK receipts, using only unmarked rows. Needs its own REDs, taken from the scenario file.
3. **A9** (double count, unshipped-only). Deploy `0114` with the per-send receipts it guards, as on this branch. Any environment that ran `a9a28396..264d403d` without `0114` needs a one-off review of its SDK rows. There is no automatic backfill, because those rows cannot be told apart.
4. **A14-keyed** (under-count). A rerun deletes the keyed send row while a remote result is still in flight. Either keep the row, or record the late result against the detached attempt.
5. **Remote lost reply** (A5, A13; known limit, existing xfail). This needs provider-side idempotency and an outcome lookup. Never resend (B1).
6. **Unkeyed duplicate provider calls** (A4). Clients should send `Idempotency-Key`. The unkeyed legacy matching stays as documented in r4.

## Proof

- **Environment.** The repo's test services (`bin/test` compose project: PostgreSQL 16, Redis, ClickHouse, MinIO). Every lane and shard ran on its own database (`TOX_PARALLEL_ENV` suffix), cloned from one migrated template. PostgreSQL limits were raised as in r4.
- **REDs at `33dbf5ec`.** I ran this myself, separately from the lanes' own checks. A worktree at `33dbf5ec` was given the tip's four test files (`test_prompt_chat_rollout.py`, `test_prompt_chat_sdk_send_usage.py`, `test_prompt_chat_generation_recovery.py`, `test_migration_update_safety.py`), and the 14 RED/guard test functions above were run: **28 failed, 2 passed**.
  - The 2 that passed are the controls: `test_sdk_native_send_can_retry_after_lease_ends` and `test_sdk_sweep_retries_storage_after_transient_error`.
  - Every RED failed on its behavioural assertion, as listed in the items table: (38, 3) not (15, 2); `(17, 1) != (0, 0)`; `2 == 1` provider calls; `[] == [(9, 1)]`; scans `0` instead of a (15, 2) event; frozen at (1, 1) not (10, 2); `[1,1,1,1,1]`; no UPDATE_SAFETY.
  - Two F4 class-2 support tests (`test_blocked_prompt_reply_renews_its_liveness_lease`, `test_sweep_recovers_after_abandoned_send_liveness_expires`) fail at base with `AttributeError`, because the liveness helper does not exist there. They are supporting tests, not REDs.
- **Targeted set** (`test_prompt_chat_{usage,receipt_recovery,activity_retry,sdk_send_usage,rollout,generation_recovery,delivery_overlap,legacy_identity}.py`, `test_prompt_simulation_rerun_dispatch.py`, `test_migration_update_safety.py`):
  - at `264d403d` (items 1 to 5): **145 passed, 1 xfailed** (the pre-existing `test_loss_between_provider_answer_and_record`);
  - at `6995cf80` (with F7): **161 passed, 1 xfailed**. All REDs pass.
  - The final tip `c427b671` has the same tree as `1f6190a8`, and its whole-folder run below includes all of these files.
- **Whole folder `futureagi/simulate/tests/`, by id.** This is the only test folder of the changed sources, and it covers every file touched by OME-260 B. Run in 4 file shards. Parametrized UUIDs are normalized in ids.
  - **PREV `a1b806fa`: 9797 ids**: 9768 passed, 18 failed or errored, 11 skipped. Identical to r4's PREV.
  - **Final code tip `c427b671`, run with PREV's exact file-to-shard composition** (the 5 test files added since PREV were spread over the 4 shards): **9852 ids**: 9823 passed, 18 failed or errored, 11 skipped. Shard summaries: 1907, 3263, 2633 and 2020 passed.
  - **PASS_TO_FAIL by id: EMPTY (0).** Passing ids missing at the tip: 0. FAIL_TO_PASS: 0. The 55 ids new since PREV all pass. All 18 tip failures were also failing at PREV and are unrelated to this change. Among them are two `test_prompt_simulation_rerun_dispatch.py` monitor cases that fail in whole-folder runs at PREV too; they pass in the targeted set.
  - **Earlier whole-folder run at `6995cf80` (with F7), with a re-balanced file split:** 9858 ids, 9826 passed, and 3 PASS_TO_FAIL, all in `test_dashboard_drop_off.py` (`fixture 'test_execution' not found`).
    - The cause is shard composition, not code. That file gets its fixtures through `pytest_plugins = ["simulate.tests.test_analytics_functional"]`, and the plugin fails to register when `test_analytics_functional.py` is collected in the same session. The new split put the two files together; PREV's split had kept them apart.
    - Reproduced at PREV `a1b806fa` by running the two files together: the same 3 errors.
    - Alone, the file passes at both PREV and the tip (3 passed each).
    - The final run above uses PREV's composition and is clean.
- **Migrations.**
  - `migrate --plan` (local migration mode, read-only plan) ends simulate at `0113_sdk_prompt_chat_send`, then `0114_chat_message_sdk_prompt_receipt`.
  - `MigrationLoader` leaf nodes for simulate: **one** (`0114`). No app has more than one leaf.
  - `makemigrations simulate --check --dry-run`: no changes.
- **gitleaks v8.28.0, config-free.** Scanned a `--no-checkout` clone, so the repo's `.gitleaks.toml` and its allowlists were not loaded and only the built-in rules applied. Range `33dbf5ec..` the branch head that includes this RESULT commit: 9 commits scanned (the 7 code and test commits, the F7 revert, and this RESULT), **no leaks found**. The 7 code commits were also scanned on their own before the RESULT was written, with the same result.
- **Banned test-title words:** 0 (see Hygiene).

## Hygiene and deviations

- Author and committer are `nik13 <oss@futureagi.com>` on every commit. No AI trailers, no merges, no force pushes. Each commit was pushed to `ome-260/fix-b` as it was made.
- New test names: 14 new `test_` functions. Banned test-title words: **0**. The words checked, as tokens or substrings of tokens: red, green, fix, fixed, bug, regression, ome, fisec, lens, verifier, finding, round, p1, p2, p3, todo, hack, xfail. Synthetic values only.
- **Existing tests touched, with nothing weakened:**
  - `test_prompt_chat_sdk_send_usage.py::test_sdk_sweep_resumes_terminal_handoff_without_delivery` gained `keyed` and `cursor` cases and one stricter assertion (`totals() == (0, 0)`). Its original pending/sent unkeyed cases and all its assertions stay.
  - F7 had moved that setup into a shared fixture; the F7 revert restored the F1 version.
- **Integration.** Each lane was cut from `33dbf5ec` and cherry-picked in item order. Three conflicts were resolved by hand, and the resolved tip passed the full targeted set below:
  - `test_executor.py`: the seed keeps both F4's workspace-independent `no_workspace_objects` query and F1's `has_sdk_prompt_receipt=False` filter;
  - `tasks/prompt_chat_usage.py`: F4's `legacy` selection was kept next to F7's handoff attempt limit (the limit later left with the F7 revert);
  - test files: tests appended on both sides were all kept.
- **Excluded files.** No settings, `.env*`, `values*.yaml`, compose, `openapi.py`, `.github/` or `ee/` file was opened or read.
  - One early `grep -rli vapi` from the repo root in the main session traversed those directories and printed matching **file names** only (`tfc/settings/settings.py`, three `ee/voice/tests/` names). No contents were read.
  - The test services were started with the repo's `bin/test` compose invocation without opening the compose file.
- **PostgreSQL.** The test container's `max_locks_per_transaction` was raised to 1024 and `max_connections` to 300 with `ALTER SYSTEM` in the container, as in r4. These are database settings, not host kernel settings. No privileged container was used.
- **Method.**
  - Main session: Opus 5.5.
  - Workflow sub-agents on gpt-6.2-sol, at most 4 concurrent after the operator's 11:18Z hold, and never more than the later caps of 6 and 8: 6 lane writers, 1 verifier (first launch stopped by the provider's content filter), and 1 relaunched verifier.
  - The first 6-lane launch was stopped about 3 minutes in, when the cap dropped to 4, and relaunched with a pool of 4. Its partial edits were discarded.

# OME-260 fix B, round 2: fenced prompt chat attempts, server-minted Protect usage IDs

| | |
|---|---|
| Branch | `ome-260/fix-b` (fast-forward only, every commit pushed as made) |
| Start head (checked) | `128745b29c62980fd2c6c3baec06abbf535aa100` |
| BASE | `f564632324d276d34d8096f5446ba4bf58389cea` |
| Code tip (proof ran here) | `532efdcf99edd9063a48178c135444f2bb329a49` |
| Review closed | `origin/ome-260/lens` @ `0066059516e5d523bbcd042199fa1650fe61c0fe`, section B |
| Census | `03334a1d` (`docs/ome260/USAGE-RETRY-CENSUS.md`) |
| Inputs | `/srv/fleet/inputs/o260br2/SHA256SUMS` checked OK |

The usage consumer is in excluded code. This round relies only on its documented contract: **one usage event per event ID**. An event without `event_id` gets a fresh ID.

## Per-finding table

| Finding | Sev | Status | RED id(s) (RED commit) | Fix commit(s) |
|---|---|---|---|---|
| B-1 rerun erases old attempt's terminal usage | BLOCKER | **CLOSED** | `simulate/tests/test_prompt_chat_usage.py::test_terminal_turn_settles_before_rerun_handoff` (`cd77bcb6`); outage follow-ups `::test_superseded_delivery_flushes_its_pending_receipt`, `::test_stale_finalizer_usage_survives_an_outage_and_old_redelivery` (`a8319b31`) | `bb046996`, `98b6dd9d` |
| B-2 late session init overwrites the new claim / reopens a completed attempt | BLOCKER | **CLOSED** | `::test_late_provider_session_cannot_replace_rerun_claim`, `::test_late_provider_session_cannot_reopen_completed_attempt_with_unreadable_run` (`df71f656`); `::test_late_opening_uses_an_already_frozen_terminal_amount` (`a8319b31`) | `7498c73d`, `98b6dd9d` |
| B-3 late finalizer discards a valid rerun | BLOCKER | **CLOSED** | `::test_empty_output_late_finalizer_preserves_new_claim` (`df71f656`); `::test_stale_finalizer_usage_survives_an_outage_and_old_redelivery` (`a8319b31`) | `7498c73d`, `98b6dd9d` |
| B-4 client header collapses independent Protect checks | BLOCKER | **CLOSED** | `sdk/tests/test_protect_minted_check_id.py::test_separate_requests_preserve_distinct_receipts[modified-template]`, `[modified-config-only]`, `::test_reused_hint_by_different_api_keys_has_distinct_receipts`, `::test_ignored_hint_keeps_checks_independent[malformed\|over-long]`, `::test_same_hint_is_reused_only_within_the_retry_window`, `::test_unavailable_hint_cache_keeps_checks_independent[add\|get]` (`835120e0`); `::test_pair_auth_explicit_workspaces_use_distinct_receipts[workspace_header\|workspace_query]`, `::test_mint_error_keeps_checks_successful_with_fresh_receipts[digest\|event-hmac]` (`b41747fa`) | `7141a380`, `bdd12f43` |
| B-5 pair-auth retry changes ID after a workspace switch | MAJOR | **CLOSED** | `sdk/tests/test_protect_minted_check_id.py::test_pair_auth_retry_after_publish_and_workspace_switch_reuses_receipt` (`3a305440`) | `7141a380` (the principal leaves out the mutable saved workspace), `bdd12f43` |
| B-6 retry cannot settle a terminal turn interrupted before publish | MAJOR | **CLOSED** | `::test_same_claim_redelivery_finishes_terminal_turn_interrupted_before_storage` (`90d9db41`); `::test_terminal_recovery_survives_changed_run_readability[becomes-readable\|becomes-unreadable]`, `::test_locked_ongoing_recheck_recovers_a_concurrent_terminal_commit` (`a8319b31`) | `136cf4f2`, `98b6dd9d` |
| B-7 stop during the terminal turn drops completed provider work | MAJOR | **CLOSED** | `::test_cancelled_terminal_turn_includes_completed_provider_work` (`cd77bcb6`); `::test_stopped_terminal_turn_is_replayed_after_a_publisher_outage` (`a8319b31`) | `bb046996`, `98b6dd9d` |
| B-8 storage rollback under-counts the fallback event | MAJOR | **CLOSED** | `::test_terminal_usage_survives_storage_rollback_at_legacy_adapter` (real PostgreSQL CHECK violation) (`cd77bcb6`) | `bb046996` |
| B-9 exhausted publisher retries treated as settled | MAJOR | **CLOSED** | `::test_exhausted_publish_retries_leave_frozen_usage_for_the_next_delivery[same-claim\|rerun]` (`90d9db41`); `::test_provider_failure_after_a_completed_turn_freezes_usage`, `::test_late_provider_exception_keeps_the_successful_retry_and_its_own_usage` (`a8319b31`) | `136cf4f2`, `98b6dd9d` |
| B-10 C01 retry RED bypasses the worker retry boundary | MAJOR (test) | **CLOSED** | `simulate/tests/test_prompt_chat_activity_retry.py::test_registered_prompt_chat_retry_keeps_one_event_and_rerun_gets_another` (`5d4a0b03`). It drives the dispatcher payload and the registered `temporal_activity` wrapper, not `_original_func`. BASE: `assert 2 == 1` | test only |
| B-11 M02 annotation RED never fails an activity attempt | MINOR (test) | **CLOSED** | `model_hub/tests/test_auto_annotation_activity_retry.py::test_activity_retries_after_publishing_a_row_before_final_status` (`0128bb98`). It drives the registered wrapper with worker loss after a publish. BASE: the replayed row is accepted 2×, expected 1× | test only (no product defect) |

Every RED reproduces the review's failing order. Each one failed at the tip it was written against, for the reason the review gives. That evidence is under "RED evidence" below. Every RED passes at `532efdcf`.

## What changed

### C01, prompt chat (`simulate/tasks/chat_sim.py`, `simulate/services/chat_sim.py`, `simulate/services/test_executor.py`, `simulate/views/run_test.py`)

- **Attempt token (fi-sec B2).** The dispatcher mints `secrets.token_hex(32)` per claim. That is a 256-bit server-random token, replacing uuid4.
  - The token is compared on the **locked** row on every write the attempt makes: session init, the ANALYZING commit, terminal store, finalizer, failure marking, eval-dispatch failure, and terminal recovery.
  - Writes merge only their own keys into the locked row's `call_metadata`. A stale in-memory copy is never saved wholesale.
  - Status never returns to ONGOING. A stale write is refused and logged as `prompt_chat_stale_write_refused` with a value-free reason (list below).
- **Attempt tally.** The in-process attempt counts the tokens and turns of the provider work it completed. Each turn is counted as soon as the provider answers, before storage.
  - Settlement uses that tally. Persisted rows are summed only for a delayed delivery that has no in-process tally.
  - So a rerun's row deletion (B-1), a stop that refuses the store (B-7) or a storage rollback (B-8) can no longer shrink the usage.
- **Settle refused work, never discard it.** When a row write is refused, the attempt still settles its **own** event: its own `step_event_id(call, own run, "text_call")` with its tally. It never writes the call's state.
  - A terminal turn that the provider completed also makes the legacy adapter call once, as BASE did.
- **Append-only durable receipts (fi-sec B2).** `call_metadata["prompt_chat_usage_receipts"][<event key>] = {run, amount, turns, state}`.
  - Every settlement path first appends a `pending` receipt under a row lock. The paths are: terminal store, finalizer, and the refused, stopped, failed, superseded and late-opening fallbacks.
  - This append touches only the ledger, so it is allowed even when the claim has moved on.
  - An existing receipt is reused as it is, so a smaller late tally can never replace a frozen terminal amount.
  - A receipt is marked `sent` only after the publisher acknowledges it. Receipts are never removed or decremented. The prompt rerun reset and the dispatcher carry the ledger over.
  - A missing run gets no keyed ID. Its receipt stores the publisher-generated ID on first construction, so a lost acknowledgement cannot create a second fresh event.
- **Recovery.**
  - Every `run_single_prompt_chat` delivery first flushes **all** pending receipts, before any claim gate. If the flush fails again, the delivery raises and Temporal retries it, so the failure is visible.
  - An ANALYZING row with a frozen terminal payload is recovered when the **claim token** matches. This holds even when the workflow run ID becomes readable or unreadable between deliveries, and when an overlapping retry crosses the commit.
- **Compensation.** No path deletes or rewrites committed usage. A correction would be a new event with a new ID.
- A real new dispatch (rerun = new claim + new workflow run) still gets a new ID. A dispatch without a workflow run still sends no `event_id`, so it gets a fresh one.

### E03, Protect (`sdk/views/evaluations.py`, `sdk/utils/evaluations.py`)

**Header handling (fi-sec B4).**
- `X-Guardrail-Check-Id` is only an idempotency **hint**.
- It is accepted only as a canonical UUID string of exactly 36 characters. Anything longer is ignored with `hint_too_long`; anything else with `hint_malformed`. An ignored hint is treated as no hint.
- The raw hint is never stored or logged. Only HMAC outputs leave the minting function. The cache key is `protect-hint:<HMAC>`.

**The server mints the ID.** The gateway client is unchanged: it still sends one UUIDv4 hint per check across its HTTP attempts. The SDK endpoint computes:
- `key = HMAC-SHA256(settings.SECRET_KEY, "sdk-protect-usage-id:v1")`.
- `fingerprint = HMAC(key, "hint" ‖ principal ‖ hint ‖ digest)`. Every field is length-prefixed.
- `principal` = auth kind, org, user and API-key id, plus:
  - for the verified signed envelope: its `via` and its verified workspace claim;
  - for pair auth with an unpinned key: the workspace the request **explicitly** names (`X-Workspace-Id` header or `workspace_id` query). A pinned key already names its scope. The mutable saved default workspace is left out on purpose.
- `digest` = SHA-256 of the canonical JSON of the **resolved, accepted** check:
  - eval template id, its `updated_at` and a digest of its config;
  - the inputs after template resolution;
  - config overrides;
  - the `protect_flash` flag.

**Retry window.**
- `cache.add("protect-hint:" + fingerprint, fresh nonce, 900 s)`. The ID is `HMAC(key, "event" ‖ fingerprint ‖ nonce)`, fed to `step_event_id` as `evaluated` and `run`, with the resolved template as `evaluator`.
- A retry inside 15 minutes reads the same nonce and gets the same ID. A reuse after the window gets a new ID, so identical content is not free forever.
- A cache error, or any minting error, falls back to the fresh per-POST ID (`hint_cache_unavailable`, `hint_mint_failed`). The check itself never fails because of minting.

**Same hint with different content: a NEW ID, not a 409.**

**Guarantees:**

| Request | Result |
|---|---|
| Same principal, same hint, same content, inside the window | one ID (a retry) |
| Same hint, different content | a new ID |
| Same hint from another principal | a different ID |
| No hint | a fresh ID per check |

**Publisher.** A failed emit is retried once with the same event object, so the same ID. If the retry also fails, it logs `publish_failed`. The guardrail verdict and HTTP status are unchanged.

**Contract check (fi-sec B4).** The consumer keeps one event per event ID. Each accepted check gets exactly one minted ID, and only a real retry of the same check reproduces it. So:
- a real retry is recorded once;
- independent checks are never merged: different content, principal, explicit workspace or window each give a different ID;
- no path drops the event: an unusable hint or a minting failure gives a fresh ID.

No assumption about the excluded consumer goes beyond that contract.

## Refusal reason words (fi-sec B3)

All are value-free: no ids, tokens or amounts.

| Word | Log event | Meaning |
|---|---|---|
| `claim_superseded` | `prompt_chat_stale_write_refused` | the locked row has a newer claim token |
| `status_closed` | `prompt_chat_stale_write_refused` | the row is no longer in a status this write may change |
| `run_mismatch` | `prompt_chat_stale_write_refused` | the row's dispatch run is not this attempt's |
| `session_mismatch` | `prompt_chat_stale_write_refused` | the provider session is not this attempt's |
| `status_ongoing` | prompt rerun view (`simulate/views/run_test.py`) | rerun refused while the call is still ongoing |
| `receipt_frozen` | `prompt_chat_usage_tally_ignored` | a frozen receipt already exists; a later tally is not applied |
| `publish_failed` | `text_call_usage_emit_failed` (C01), Protect emit failure (E03) | both sends failed; the receipt stays pending (C01) |
| `call_missing` | `prompt_chat_delivery_refused` | the delivery's call row no longer exists |
| `hint_malformed` | `protect_usage_hint_ignored` | hint is not a canonical UUID |
| `hint_too_long` | `protect_usage_hint_ignored` | hint longer than 36 characters |
| `hint_cache_unavailable` | `protect_usage_hint_ignored` | retry-window cache failed, so a fresh ID is used |
| `hint_mint_failed` | `protect_usage_hint_ignored` | minting raised, so a fresh ID is used |

## RED evidence (failing before the fix)

- **B-2/B-3** at `128745b2` (3 failed):
  - late session: `claim_replaced=True, old_return=True, new_return=False, all_events=[10.0]`;
  - reopen with an unreadable run: `sends=2, distinct=2`;
  - late empty finalizer: `claim_replaced=True, new_return=False, all_events=[0.0]`.
- **B-1/B-7/B-8** at `7498c73d` (3 failed):
  - B-1: `old_return=False, old_events=0, old_legacy=0, new_return=True, all_events=[10.0]`;
  - B-7: `([1.0], 0)`, expected `([10.0], 1)`;
  - B-8: a PostgreSQL CHECK violation gave `(1, [1.0])`, expected `(1, [10.0])`.
- **B-6/B-9** at `bb046996` (3 failed):
  - B-6: `retry=False, events=[]`;
  - B-9: `failed_sends=2, failed_visibly=False, retry=False`, and no accepted event.
- **Fix-round C01 REDs** at `bdd12f43` (9 failed):
  - the late opening won with 1.0 over the frozen 10.0;
  - stopped, failed and superseded deliveries were never replayed after an outage;
  - a change in run readability, and the locked overlap, both refused recovery.
- **B-4** at `128745b2`: `distinct_evaluations=True, sends=2, distinct=1` (expected 2). The config-only edit and different API keys also gave 1 ID. The cache-failure cases reused 1 ID.
- **Fix-round E03 REDs** at `3a305440` (8 failed):
  - explicit workspaces A and B shared one ID;
  - minting faults returned HTTP 500;
  - the publisher was tried only once.
- **B-5:** the lens demonstrated it at `128745b2` (`sends=2, distinct=2`). The RED was written after `7141a380` and passed there, because the new principal already leaves out the saved workspace. It is kept as regression coverage and passes at the tip.
- **B-10 and B-11:** each fails at BASE (above) and passes at the tip.

## Adversarial verification (one verifier per BLOCKER/MAJOR, one fix round)

There were ten verifiers (B-1 to B-10), each in its own scratch worktree with scratch tests that were deleted afterwards. Each tried the lens order and at least two orders of its own.

- **The lens's exact order HOLDS for all ten.** Every shipped RED drives the named boundary.
- Their own orders broke these paths at `136cf4f2`, all fixed in RED `a8319b31` and fixes `98b6dd9d` and `bdd12f43`:
  - **C01:** refused, stopped and failed paths published from memory with no durable receipt, so a publisher outage lost them. Covers the extra orders for B-1, B-2, B-3, B-7 and B-9.
  - **C01:** a late opening could send a smaller tally under a pending terminal receipt's ID (B-2).
  - **C01:** recovery was gated on an exact run match or the ONGOING recheck (B-6, B-8, B-9).
  - **C01:** a late provider exception wrote FAILED without checking ownership. That was the B-10 verifier's order 3. Its orders 1 and 2 ran against `5d4a0b03`, before the C01 fixes, and are covered by `136cf4f2`.
  - **E03:** the pair-auth principal left out an explicitly selected workspace, so independent checks in workspaces A and B merged (B-4, B-5).
  - **E03:** a publisher failure was swallowed with no second send (pre-existing at BASE).
- As the task directs, there was **no second verification round**. The fix round is covered by its REDs and the proof run below.

## Not fixed, and not usage-identity defects

- `eval_started` is committed before the evaluation enqueue. A worker lost in that gap leaves evaluation undispatched. This is pre-existing and affects evaluation dispatch, not usage.
- A transient terminal-storage rollback is not retried for the message rows. The usage is still settled once from the frozen tally.
- **OPEN (narrow, not re-verified):** an overlapping **same-claim** redelivery while the first attempt is still running can replace that attempt's provider session (the B-2 verifier's order 2; it needs a heartbeat-timeout overlap of one dispatch). Both passes share one claim and run, so they share one usage key and one frozen receipt. That bounds the usage to one event, but no RED pins this order.
- **E03 publisher exhaustion:** when both emits fail, the event is logged (`publish_failed`) and the guardrail answer is unchanged. Making the check fail on a usage-pipeline outage would change the runtime guardrail contract. This path is the same as at BASE.

## Proof

**Environment.** Postgres, Redis, ClickHouse and MinIO came from `futureagi/docker-compose.test.yml`. Python deps came from `uv sync --frozen` with every extra except `ml`, which fails to build `hdbscan` on this VM and is not used by these tests. Each lane and each xdist worker had its own Postgres test DB, cloned from one migrated template.

**Python test set.**
- Every existing test file that refers to a changed module: `simulate.tasks.chat_sim`, `simulate.services.chat_sim`, `_deduct_call_cost`, `run_single_prompt_chat`, the dispatcher, `PromptChatUsage`, `auto_annotate`, `sdk.utils.evaluations`, `sdk.views.evaluations`, `_run_protect`, the `/sdk/api/v1/eval/` route, `simulate.views.run_test`, and the prompt rerun/reset helpers. That is 101 files.
- Plus all 8 touched test files, 103 files in total.
- `simulate/tests/test_simulation_list_pagination_bounds.py` ran separately without xdist on both sides. Its parametrize ids contain random UUIDs, so xdist cannot split it. That is also why 6 of its ids cannot be matched by name; the file is 33/33 passed on both sides.

| Run | Tree | Result |
|---|---|---|
| BASE, existing files (base versions) | `f5646323` | 4518 passed, 42 failed, 29 skipped |
| BASE, the 8 touched test files (tip versions copied in) | `f5646323` | 31 passed, **59 failed** (the REDs) |
| TIP, the same 103 files + pagination file | `532efdcf` | 4589 passed, 42 failed, 29 skipped (`4555 passed, 42 failed, 22 skipped, 7 xfailed, 1 xpassed` + `33 passed`) |
| TIP, the 8 touched test files only | `532efdcf` | **90/90 passed** |

- **PASS_TO_FAIL by id: EMPTY (0)**, for both the base-version and the tip-version comparison.
- **FAIL_TO_PASS: 59.** They are the REDs of the touched files: `test_prompt_chat_usage` 34, `test_protect_minted_check_id` 13, `test_prompt_simulation_rerun_dispatch` 6, `test_protect_check_event_identity` 2, and one each from the activity-retry, workspace-retry and annotation files.
- **Failing at both BASE and TIP (42, all pre-existing):**
  - `model_hub/tests/test_choice_score_override.py`: 12
  - `tfc/tests/test_tenant_scope_production_path.py`: 14
  - `tfc/tests/test_page_cap_manual_round3.py`: 7
  - `tfc/tests/test_former_member_tenant_scope.py`: 4
  - `model_hub/tests/test_choice_score_override_live_paths.py`: 3
  - `model_hub/tests/test_team_a_annotations_full_matrix.py::TestAutomationRules::test_evaluate_rule_picks_up_traces`: 1
  - `simulate/tests/test_ended_reason_source.py::test_an_annotation_queue_item_sends_no_source_or_secret`: 1

**One P2F pair appeared and was fixed.** The tip run at `98b6dd9d` showed 2 P2F:
- `simulate/tests/test_ended_reason_source.py::test_every_end_reason_write_records_a_source_our_code_chose`: a failure write passed its end-reason source as a variable.
- `simulate/tests/test_hosted_child_r3.py::HostedRerunR3Tests::test_native_history_stays_native_and_enabled_hosted_stays_hosted`: the rerun view read `run_test.source_type` from a test double that has no such field.

Commit `532efdcf` fixed both. Both existing tests are their REDs: they passed at BASE and failed at `98b6dd9d`. The final run above is at `532efdcf`.

**Go.** No Go file changed in this round. For `agentcc-gateway/internal/guardrails/futureagi` in `golang:1.26`, `go vet` passed and `go test -race -count=1` was `ok` at the tip. The E03 writers also ran both after each E03 commit.

**gitleaks v8.28.0** (`gitleaks git --redact --log-opts=128745b29c62980fd2c6c3baec06abbf535aa100..<head>`): 16 code commits scanned, **no leaks found**. It runs again over the final range, including this file; that result is in the task result.

**Hygiene.**
- All commits are by `nik13 <oss@futureagi.com>` as both author and committer, with no trailers and no merges. Each was pushed as made, as a fast-forward.
- No commit message contains charge, billing, money or paid.
- No new or changed test name contains charge, billing, credit, money, cost, double or paid.
- Synthetic values only.
- No settings, `.env*`, `values*.yaml`, `ee/` or `openapi.py` file was read or edited. Product code still imports from `ee` at runtime, as before.

## Commits (`128745b2..532efdcf`, in order)

| SHA | Subject |
|---|---|
| `df71f65678d0bd09a51036710c8cb9476885b8d1` | Cover late prompt chat session and finalizer writes |
| `835120e026196ed608f93d3f46114be7271749eb` | Exercise Protect receipts across template edits and request retries |
| `0128bb987b84597a3871ebd95251dccebdbea64e` | Cover auto-annotation retries after a worker publishes a row and is lost |
| `5d4a0b039fcce918f00ea0bfaddc659fdc3b3605` | Exercise prompt chat receipts across registered activity retries and reruns |
| `7141a38085ae495b5a801546eab6f1280c664c12` | Mint Protect usage IDs from resolved checks within a retry window |
| `7498c73d43140d081fe1aa2bf7f0880e44b7b10f` | Fence prompt chat session and finalizer writes to the current claim |
| `3a3054409c9a083c1294904cd9eb1dbfc1123fbf` | Cover Protect pair retries after a saved workspace switch |
| `cd77bcb6fb61ed52629cf27fa9246766ade49e6f` | Cover terminal prompt usage across rerun, stop and storage rollback |
| `bb04699687b6f4cf301b2be76d3d2b4f644f58e3` | Settle prompt chat provider work independently of message storage |
| `90d9db418285ccc264211af73d2e3d775a614043` | Cover interrupted terminal turns and exhausted publisher retries |
| `136cf4f219a1d8cb64e49a6bbcaede57aeb3fd92` | Persist terminal prompt chat receipts and resume interrupted deliveries |
| `b41747fa5ce531ebd49382382b52e3cf06275f96` | Exercise Protect workspace selection and receipt fallback |
| `bdd12f43295dc3194f5b470a9f665bab0d731e69` | Scope Protect receipts to explicit workspaces and retry publishing |
| `a8319b3199be93dc9353c058376942b159a491f4` | Cover prompt chat receipt replay across delivery handoffs |
| `98b6dd9dab1db3d062ba0828a23523fcaf2841a1` | Replay frozen prompt chat usage across delivery handoffs |
| `532efdcf99edd9063a48178c135444f2bb329a49` | Record each refused prompt chat end reason with a fixed source and allow rerun scopes without a source type |

## Hand-off

- Branch `ome-260/fix-b`. Code head `532efdcf99edd9063a48178c135444f2bb329a49`; this RESULT is the next commit.
- format-patch of the code commits: `/srv/fleet/outputs/o260br2/ome-260-fix-b-r2-code.mbox`, 16 patches, SHA-256 `8a9da7affca64ffa26ad21b9ec045fc77e9b85a9e10fd2eb8f2778426f5a1ced`. To reproduce:
  `git format-patch --no-signature --no-stat --full-index --stdout 128745b29c62980fd2c6c3baec06abbf535aa100..532efdcf99edd9063a48178c135444f2bb329a49`
- Method: Opus 5.5 was the main model. Workflow sub-agents used the launch's workflow model (gpt-6.2-sol):
  - 7 writers in round 1, in lanes: C01 sequential B-2+B-3 → B-1+B-7+B-8 → B-9+B-6; B-10; E03 B-4 → B-5; M02 B-11;
  - 10 adversarial verifiers, one per BLOCKER/MAJOR;
  - 2 fix-round writers.

  Findings that share one code path shared a writer, so their edits to the same functions could not conflict.


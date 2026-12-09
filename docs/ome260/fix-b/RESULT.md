# OME-260 fix B: one usage event per prompt-chat call, auto-annotation row and Protect check

Branch `ome-260/fix-b`, cut from `f564632324d276d34d8096f5446ba4bf58389cea` (`origin/ome-146/seal-fixes-final`).
Census: `docs/ome260/USAGE-RETRY-CENSUS.md` at `03334a1d32a98ca72750cd790823635799350271`. Both SHAs were checked before starting.

The usage consumer is in excluded code. These fixes rely only on its documented contract: one usage event per event ID. Every key is built with
`evaluations.usage_step.step_event_id`. When an identity part is missing, the event is still sent without an `event_id`, so it gets a fresh ID.
No usage is dropped.

## Per-site table

| Site | Key used | When an input is missing | RED ids | Status |
|---|---|---|---|---|
| C01 · prompt-chat completion (`TEXT_CALL`) | `step_event_id(evaluated=CallExecution.id, run=<Temporal workflow run ID of the dispatch>, evaluator="text_call")`. The trailing emit in `run_single_prompt_chat` is gone, so `TestExecutor._deduct_call_cost` is the only `TEXT_CALL` writer for a prompt chat. The dispatch run ID is saved on the call (`call_metadata.prompt_chat_usage_run_id`), so the finalizer for that attempt reuses it. A fresh claim token is persisted when the dispatcher claims the call. A stale retry or a stale terminal delivery from an earlier attempt is rejected before it can write under a newer rerun's ID. The claim token and session check ownership; they are not part of the key. | Without a workflow run ID, or when no ID can be derived, the single writer sends the event without `event_id`, so it gets a fresh ID. A dispatch without a run ID clears the previous attempt's saved ID instead of reusing it. If the publisher raises, the writer retries once with the same `UsageEvent` object, which keeps a generated ID too. | `simulate/tests/test_prompt_chat_usage.py`: `test_a_prompt_chat_exit_records_its_text_usage_once[simulator, max-turns, empty, stopped, error, store-error]`, `test_a_prompt_chat_retry_reuses_its_event_id_but_a_rerun_gets_a_new_one`, `test_a_second_prompt_chat_finalizer_reuses_the_attempt_event_id`, `test_a_prompt_chat_without_a_workflow_run_still_records_fresh_usage`, `test_a_retry_of_a_finished_dispatch_cannot_take_a_new_claim`, `test_a_terminal_delivery_does_not_inherit_a_new_run_id`, `test_a_prompt_chat_recovers_from_a_transient_publish_failure[known, missing]` | DONE |
| M02 · categorical auto-annotation row (`AUTO_ANNOTATION`) | `step_event_id(evaluated=row.id, run=<Temporal workflow run ID>, evaluator=("auto_annotation", annotation.id, annotation_label.id))`. The workflow run ID stays the same across the drop-in TaskRunner's activity attempts and changes on a new dispatch. The separate per-input legacy writer (L12, `:270–295`) is unchanged. | Outside an activity, or when no ID can be derived, the event is sent without `event_id` and gets a fresh ID. A test covers this. | `model_hub/tests/test_auto_annotation_event_ids.py::test_annotation_retry_reuses_each_row_event_id` | DONE |
| E03 · Protect check (gateway → `/sdk/api/v1/eval/`) | Gateway: `callAPI` creates one UUIDv4 check ID per invocation and sends it as `X-Guardrail-Check-Id` on every HTTP attempt. Signed attempts still sign the unchanged body with a fresh nonce. Python: `evaluated` = `run` = (`sdk-protect-http`, canonical check UUID, authenticated org ID, user ID, workspace scope, SHA-256 of the canonical validated inputs + config overrides + Protect Flash flag). `evaluator` = the resolved eval template ID. For signed gateway requests the workspace scope is the verified envelope claim (`-` when unpinned); otherwise it is the resolved workspace. The digest only stops one check ID from being reused for different arguments. It is never the key alone. The response `eval_id` and logs keep a fresh UUID per POST. | A missing, malformed or non-canonical header, or a missing scoped identity, falls back to the fresh per-POST SDK UUID, so separate POSTs are not merged. When no ID can be derived, the event is sent without `event_id`. The L49 legacy deduction is unchanged. | Python: `sdk/tests/test_protect_check_event_identity.py::test_protect_http_retry_reuses_the_event_id_but_not_the_response_id`, `sdk/tests/test_protect_gateway_workspace_retry.py::test_unpinned_gateway_retry_keeps_its_event_id_after_workspace_switch`. Go: `internal/guardrails/futureagi` `TestProtectCheckIDPersistsAcrossAttemptsOnly` | DONE |

## Commits (each pushed right after it was made)

In order on `ome-260/fix-b`, author and committer `nik13 <oss@futureagi.com>`:

| SHA | Site | Kind | Subject |
|---|---|---|---|
| `25b63f3d26c4950a055350e0d4f1fda1f2a0794b` | C01 | RED | Cover prompt chat usage across completions, retries and reruns |
| `7db0617ca7e0d4e9f086e2884a94fc6b3cdd12f5` | C01 | fix | Record one text usage event per prompt chat attempt |
| `e8009b6d7b23fe7d58b8055b36a12379574f69a1` | C01 | RED (verifier loop) | Cover prompt chat claim handoffs and publisher retries |
| `a95c0061b3b453c237a009debc07b0b939b2115d` | C01 | fix (verifier loop) | Keep prompt chat work with its dispatch and retry failed sends |
| `397d4550231e714b2426af31caa4f1d769651db3` | M02 | RED | Verify annotation retries reuse each row event ID |
| `0aabe964ca4fdc2e272d2947c5bfb0101d73d9e6` | M02 | fix | Reuse each annotation row event ID on activity retry |
| `faba438a7565f9509b0554bacaef0088adcbaf43` | E03 | RED | Cover Protect event identity across HTTP retries |
| `70749b4df8765af59b2ffb4befeb468fb992a660` | E03 | fix | Reuse one Protect event identity across gateway retries |
| `952d2df8b66c4e2e68168e689d602deb67c948c9` | E03 | RED (verifier loop) | Cover Protect retries after a workspace switch |
| `7ab339ff1389efa18e08bb9740735ce385d40efb` | E03 | fix (verifier loop) | Keep signed Protect retries on the same event across workspace switches |
| `c1af0cce4f7db1e45d8ef58f12fbc96d5f0a5a55` | C01 | fix (P2F from the proof run) | Write a refused prompt chat's end reason with a fixed source at each call |

The last commit has no new RED commit. Its RED is the existing static scan `simulate/tests/test_ended_reason_source.py::test_every_end_reason_write_records_a_source_our_code_chose`. That test passed at base and failed at `7ab339ff`, because the claim-checked usage refusal wrote `set_ended_reason(call_execution, *refusal)` without a literal source. Behaviour is unchanged.

## Proof

**Python (Postgres, Redis, ClickHouse and MinIO from `futureagi/docker-compose.test.yml`; `pytest -n 6 --reuse-db`; one tree at a time).**

- **Test set.** The touched app folders (`simulate/tests`, `model_hub/tests`, `sdk/tests`) hold about 16,000 tests. Running all of them on both trees did not fit the 140-minute limit on this VM, so the full folders were **not** run. The run set is every test file in those folders that refers to a changed module:
  - `simulate.tasks.chat_sim`, `simulate.services.chat_sim`, `_deduct_call_cost` or `run_single_prompt_chat`;
  - `auto_annotate`, `AutoAnnotation` or `generate_annotations`;
  - `sdk.utils.evaluations`, `sdk.views.evaluations`, `_run_protect` or the `/sdk/api/v1/eval/` route.

  That is 74 existing files plus the 4 new RED files. The base run used base code with the 4 new test files copied in.
- **Base `f5646323`:** 2951 passed, 34 failed, 22 skipped, 6 xfailed, 1 xpassed.
- **Tip `c1af0cce`** (the last code commit; this RESULT.md commit is docs only): 2967 passed, 18 failed, 22 skipped, 6 xfailed, 1 xpassed.
- **PASS_TO_FAIL by id: EMPTY (0).** Every test id is present in both runs.
- **FAIL at base → PASS at tip:** exactly the 16 new RED ids listed in the table, 13 for C01, 1 for M02 and 2 for E03.
- **Still failing at both base and tip (18, already failing before this change):**
  - `model_hub/tests/test_choice_score_override.py`: 12
  - `model_hub/tests/test_choice_score_override_live_paths.py`: 3
  - `model_hub/tests/test_team_a_annotations_full_matrix.py::TestAutomationRules::test_evaluate_rule_picks_up_traces`
  - `sdk/tests/test_async_evaluation_organization.py::test_evaluation_organization_quota_is_enforced`
  - `simulate/tests/test_ended_reason_source.py::test_an_annotation_queue_item_sends_no_source_or_secret`
- **One P2F appeared and was fixed.** An intermediate tip run at `7ab339ff` showed one P2F, `simulate/tests/test_ended_reason_source.py::test_every_end_reason_write_records_a_source_our_code_chose`. Commit `c1af0cce` fixed it, and it passes at the final tip.

**Go (`agentcc-gateway`; `go vet` and `go test -race -count=1 ./internal/guardrails/futureagi/` in a `golang:1.26` container, because the VM has no cgo toolchain).**

- Base: ok.
- Base plus the new test file: `TestProtectCheckIDPersistsAcrossAttemptsOnly` FAILS.
- Tip: ok, vet clean.

**gitleaks 8.28.0** over `f5646323..HEAD` (`gitleaks git --log-opts=f5646323..HEAD`): 11 code commits scanned, **no leaks found**. It runs again over the final range including this file.

## Adversarial verification (one verifier per site, one fix loop)

- **C01: 3 confirmed, all fixed** (RED `e8009b6d`, fix `a95c0061`):
  1. An old Temporal retry of a finished dispatch could take over a newer rerun's claim. Its conversation would then be recorded under the old attempt's ID, and the rerun would record nothing. The fix persists a claim token per dispatch and rejects mismatched claims.
  2. A delayed terminal-message delivery from an earlier attempt could record under the rerun's ID. The fix carries the originating claim, run and session in the terminal payload and checks them under a row lock.
  3. The first fix marked the event as sent before the publisher returned. A transient publisher failure would then lose completed usage. The fix retries once with the same event object.

  The verifier also mapped every exit:
  - Simulator end settles in terminal-message storage.
  - Max-turn and empty-response exits settle in `finalize_chat_execution`.
  - Stopped runs, caught errors and terminal-store failures reach the same single writer through a fallback.
  - Entry refusals, initiation failures and exceptions that escape before the conversation returns still record nothing, as before the fix.
- **M02: no findings.** Probes went through the real drop-in activity wrapper:
  - interruption after the first publish, with telemetry on and off;
  - overlapping attempts;
  - missing identity, and derivation failure.

  In every probe the same run, annotation, label and row reused one ID, and a missing identity fell back to a fresh ID.
- **E03: 1 confirmed, fixed** (RED `952d2df8`, fix `7ab339ff`). In an unpinned signed check, the user's default workspace could change between attempts. That gave one check two event IDs. The key now uses the verified envelope workspace claim. Execution and authorization still use the resolved workspace.

## Scope and exclusions

- Changed files:
  - `simulate/tasks/chat_sim.py`
  - `simulate/services/chat_sim.py`
  - `simulate/services/test_executor.py`
  - `model_hub/utils/auto_annotate.py`
  - `sdk/views/evaluations.py`
  - `sdk/utils/evaluations.py`
  - `agentcc-gateway/internal/guardrails/futureagi/eval_api.go`
  - their tests: four new Python test files, one new Go test file, and `simulate/tests/test_prompt_simulation_rerun_dispatch.py`, updated for the claim token
- No settings, `.env`, `values*.yaml`, `ee/` or `openapi.py` file was edited.
- One accidental read happened early in the coordinator's survey. A recursive grep for `_deduct_call_cost` whose `ee/` exclusion did not match printed one result line from `ee/voice/temporal/activities/voice_large.py`: the signature `async def deduct_call_cost(input: DeductCostInput)`. Nothing from it was used. Every later search excluded `ee/` and `settings/`.

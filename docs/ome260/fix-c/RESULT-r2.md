# OME-260 fix C, round 2: submission identity, durable import slots, stable re-POST IDs

Branch `ome-260/fix-c`. Started from `4e15f599586ce3ead3409f552baa621fc34b7b92` (head verified before any work), fast-forward only, every commit pushed right after it was made. BASE `f564632324d276d34d8096f5446ba4bf58389cea`. Inputs: `/srv/fleet/inputs/o260cr2/` (SHA256SUMS OK). Read first: `REVIEW-OME260-FIXES.md` @ `0066059516e5d523bbcd042199fa1650fe61c0fe` (section C) and the census @ `03334a1d`. The usage consumer is excluded code; this work relies only on its documented contract of one usage event per event ID.

Method (ultracode): Opus 5.5 main agent; workflow sub-agents on the launch's workflow model. One writer per finding cluster, each in its own worktree (T01; B02 trace; B02 file/HF; T09 chunk; T09 request). One adversarial verifier per BLOCKER/MAJOR (C-1 … C-9), each in a scratch worktree, replaying the lens's order plus two orders of its own. Verifier findings went to one fix loop per cluster. The main agent integrated the clusters by fast-forward / cherry-pick (author and committer preserved) and pushed each commit.

## Per-finding table

| Finding | Severity | Status | RED id(s) | Verifier (lens order + own orders) |
|---|---|---|---|---|
| C-1 T01 identical exports share one ID | BLOCKER | **CLOSED** | `fi-collector/pkg/server` `TestIndependentExportsRecordDistinctUsageEvents`, `TestInvalidExportSubmissionRecordsFreshUsageEvents`, `TestIndependentExportsWithSharedTracePreserveUsageTotal`, `TestIndependentExportsWithOneTraceAdmittedRecordFreshEvents` | The first candidate broke: a trace shared by two projects was counted twice, and the Nil UUID was accepted as an ID. Fix loop: RED `20a7252b` → FIX `cbbfcdfc`, plus the fix in `95e25c9d`. |
| C-3 T01 admission drift rekeys a redelivery | MAJOR | **CLOSED** | `TestExportRedeliveryRetainsUsageIDsWhenAnotherProjectIsAdmitted`, `TestExportRedeliveryRetainsSharedTraceUsageAcrossAdmissionDrift`, `TestExportRedeliveryRetainsUsageWhenProjectGainsItsAlias` | The first candidate broke: a project whose accepted set grew via an alias was rekeyed, and shared traces were inflated. The fix keys per submitted destination name and resolved project. Fixed before the first commit landed (`95e25c9d`). |
| C-2 B02 trace image ID after rollback | BLOCKER | **CLOSED** | `tracer/tests/test_span_image_upload_replay.py::test_rest_span_replay_reuses_image_event_after_project_rollback`, `::test_rest_new_destination_does_not_reuse_rolled_back_workspace_event`, `::test_rest_distinct_hex_text_span_ids_keep_independent_image_events` | The lens order and a protobuf worker COPY-failure order both held. The verifier then broke the key two ways: same-named projects in two workspaces shared an ID, and case-distinct REST hex span IDs were merged. Fix loop: RED `cb06e465` → FIX `ad8eeb83` (resolved workspace in the key; REST IDs kept verbatim). |
| C-8 B02 trace REDs never roll back and resubmit | MAJOR (test) | **CLOSED** | same REST RED: real endpoint, real Postgres trigger, 503 ×2 then 201 | Verifier confirmed the RED drives the real REST route and the trigger; the same two key problems as C-2 were fixed in `ad8eeb83`. |
| C-10 equivalent OTLP span-ID encodings | MINOR | **CLOSED** | `::test_worker_replay_reuses_image_event_for_protobuf_and_legacy_json`, `::test_rest_image_events_distinguish_case_sensitive_span_ids` | Real worker body with protobuf and legacy-JSON payloads: one ID (verified). Normalisation applies to the OTLP path only, after `ad8eeb83`. |
| C-6 HF replay writes a second image and cell | MAJOR | **CLOSED** for the lens order; **OPEN** residuals | `model_hub/tests/test_image_upload_worker_redrive.py::test_huggingface_redrive_keeps_the_committed_image_after_the_split_changes` | Held: the lens order, a real Temporal retry, a new import of the same bytes, and missing row identity. Broke (no fix landed in time; the fix-loop RED `74a8d24f` was not integrated): (a) two attempts that overlap before either commits store two objects under one ID; (b) a failure between publish and cell insert leaves no receipt; (c) a publisher rejection after the put becomes a cell error and the activity completes. |
| C-11 IMAGES restage A→B→A aliases | MINOR | **CLOSED** | `::test_images_restage_gets_new_slot_events_but_same_revision_reuses_them` | (no verifier required for a MINOR) |
| C-4 T09 re-POST rekeys committed chunks | MAJOR | **CLOSED** | `tracer/tests/test_dataset_import_request_replay.py::test_append_recovers_after_a_committed_chunk_and_failed_response`, `::test_same_key_with_a_different_body_does_not_dispatch`, `::test_new_dataset_replay_reuses_the_target_and_chunk_ids`, `::test_selection_and_chunk_boundaries_are_frozen_at_admission`, `::test_noncanonical_key_is_rejected_before_dispatch[empty,invalid,compact,uppercase]` | The first verifier died. The replacement ran on the integrated tip against real Postgres and ClickHouse, and all six orders held: the lens order; a publish rejection, then two concurrent same-key re-POSTs; a `select_all` new-dataset replay after a new span arrived; no key; different keys; two users with the same key. It also found two integration defects of mine, both now fixed: the 0160 migration was not re-chained (`c258f3f9`), and the RED test double expected 7 arguments (`14fe39f9`). |
| C-5 T09 no receipt or outbox | MAJOR | **CLOSED** (drain not scheduled) | `tracer/tests/test_dataset_import_chunk_runtime.py::test_rejected_publish_is_recovered_on_chunk_redelivery`, `::test_stale_pending_chunk_receipt_is_drained_once`, `::test_pending_chunk_can_publish_after_destination_is_soft_deleted[…]` | Under load the verifier's migration timed out before its tests ran; it worked from the source. It found that a soft-deleted dataset stranded a pending event, fixed by RED `d7812971` → FIX `5c1cb02a`. **Residual:** `publish_pending_import_chunk_receipts` has no schedule wired, so a rejected publish without redelivery waits until something calls the drain. |
| C-7 `[activity-retry]` RED bypasses Temporal | MAJOR (test) | **CLOSED** | `::test_temporal_retries_a_chunk_after_its_rows_and_event_commit` (time-skipping server, real Worker, drop-in `TaskRunnerWorkflow`, ≤3 attempts) | Holds: 14 committed tests and 3 independent probes passed. The failure is injected through the activity's own `close_old_connections` after commit, and the Temporal client is stubbed only for the outer submission. |
| C-9 7-argument payload strands BASE workers | MAJOR (rollout) | **CLOSED** (stranding); rollout residual | `::test_head_producer_payload_runs_on_the_legacy_chunk_worker` | Verified: through real Temporal, a pinned BASE activity body ran the new six-argument payload; restoring the old producer reproduced `TypeError`. **Residual:** a chunk committed by a BASE worker carries no receipt, so a later redrive on a new worker writes again under a new ID. Rollout: apply migrations 0159/0160, drain or upgrade the `tasks_l` pollers, then enable the new producer. Already-queued round-1 7-argument work needs workers that accept it (the head worker does). |
| C-12 malformed one-element chunk pair raises | MINOR | **CLOSED** | `::test_invalid_chunk_identity_writes_and_emits_fresh_events[short,index-type,invalid-uuid,negative,string,bool,id-type]` | — |


## Design

- **T01 (collector).** A client mints a submission UUID per export operation and keeps it across its transport retries: HTTP `FI-Submission-Id` (alias `X-FI-Submission-Id`), gRPC metadata `fi-submission-id`. It is read and validated before preparation; only a canonical, non-nil UUID counts, otherwise it is treated as absent. With it, usage is emitted per submitted destination (resolved project ID + submitted destination name), keyed `sha256(org, workspace, submission UUID, project, destination name, sorted accepted (trace, span) of that destination)`. A different submission therefore never shares an ID, even for identical content (C-1); a redelivery that admits another project or alias adds a new ID for the new part and keeps the existing IDs (C-3). Per-destination byte amounts partition the pre-privacy admitted protobuf size exactly, and a trace shared by several destinations contributes one events-mode unit, so totals equal the single-event amounts. Without a submission UUID the collector behaves as BASE did: a single usable trace keeps the T02 trace key, and every other export gets a fresh ID. Content alone never keys an event.
- **B02 trace media.** The image event key is the submitted attachment slot: org, project name and type as submitted, canonical trace UUID, canonical span ID, flattened attribute key. It no longer depends on a project row UUID that the request's rollback can erase (C-2). Protobuf-decoded and legacy-JSON hex span IDs are normalised (C-10).
- **B02 file import / Hugging Face.** A Hugging Face redelivery reuses a slot whose passing cell is already committed: no second object, cell or event (C-6). A multi-image slot's key includes the persisted staging revision, so restaging A→B→A gives three IDs, while a retry of one staged revision keeps its IDs (C-11).
- **T09 chunk.** `DatasetImportChunkReceipt` (unique operation ID + chunk index, migration `0159`) is claimed first, in the same transaction as the rows and cells. A duplicate delivery returns the committed counts without writing again. The receipt doubles as the usage outbox: it is marked published only after the publisher returns normally, an unpublished receipt is republished under its original event ID on redelivery, and `publish_pending_import_chunk_receipts` drains stale ones (C-5). The identity travels inside a copy of the first column mapping, so the activity still takes six positional arguments and BASE workers run the new payload (C-9). A malformed identity is treated as absent (C-12). A RED drives a real Temporal worker and the drop-in runner workflow with retries (C-7).
- **T09 request.** `Idempotency-Key` (canonical UUID) admits an asynchronous Observe import durably before dispatch: `DatasetImportRequest` (migration `0160`, chained after `0159`) freezes the dataset, the resolved span list, the column mapping and the chunk size, and its ID is the operation ID. A re-POST with the same org, user, key and body replays the same dataset, chunks and IDs; a different body returns 422 without dispatching; a malformed key returns 400. Without a key, every request is a new operation, as before (C-4).

## Commits (oldest first, after `4e15f599`)

Author and committer of every commit: `nik13 <oss@futureagi.com>`. No trailers, no merges, nothing force-pushed, and each commit was pushed to `origin/ome-260/fix-c` right after it was made. The writers committed RED → FIX in their own worktrees; the main agent fast-forwarded (T01) or cherry-picked them, keeping the author.

| Commit | Subject |
|---|---|
| `a78e1d8ad85d3059976ca9a0cba3887d6752d56f` | Exercise independent exports and usage across project admission changes |
| `95e25c9df12b17238fbc9ca69b474f4568fbd77d` | Keep submission usage stable across transport retries and project admission |
| `20a7252babc8561cc07f448a09b62272bf8d8e59` | Exercise independent partial exports that admit only one trace |
| `cbbfcdfc4af39a3059ed35c304e2b9384b8bcb95` | Record fresh usage for unidentified multi-trace exports after partial admission |
| `8a60bee1a7f17ee3ebbfd1225ca56eb6ca41ab27` | Test image event reuse when REST span creation rolls back |
| `0c390b95d046e8e4a9b79d98a13ea8e13631ccf6` | Keep trace image event IDs stable when project creation rolls back |
| `4809593fc0974df99d71e8c4e27bf4c39a33dc5f` | Test image event reuse for protobuf and legacy JSON spans |
| `d184581dc8c5fcfc74c2e01263bfe5a4526d0643` | Normalize equivalent hexadecimal span IDs for trace image events |
| `8d68a2737a2d7f8f1784827ef6861ad77dab1246` | Test that malformed chunk identities still write rows and emit fresh events |
| `18229e725c4a60f36f3dce8a741ff9ff37280609` | Treat malformed import chunk identities as absent |
| `9efa66fda708dc6e35736780f2cd8e8c9da7c501` | Test that the producer payload runs on the legacy chunk worker |
| `0c73811d2d0267b61eae5e1e0d5b17d1589a0205` | Send import chunk identities in a legacy-compatible activity payload |
| `d9ffbd28dadc5138ce951984ffdb429be989c336` | Test chunk recovery after publish rejection and real activity retry |
| `a3b03e324c034a7e27874fa157e52b7562575344` | Commit one durable import chunk result with its pending usage event |
| `58f508c06a43efe28da71dfba2a29b4c962c305f` | Reproduce dataset import retries after a partially committed request |
| `9ed63bdf302c1ded043ccb568d7e0ed63a6892f9` | Reuse the accepted dataset import and chunk IDs when a keyed request is retried |
| `808b31952b1a5a79d45bbe3677fe13698f131b0b` | Read keyed dataset imports and their inline chunks on the primary |
| `38f927ca4a4ead10ecb006ed7e9c29fc97763cd4` | Keep replay test spans available while other tests reset their tables |
| `b91e2a3e81c7673429067b030dd30efa90529758` | Test image import redelivery after a committed cell and changed Hub bytes |
| `1c99734c554b49703ca3c6ea2cd177f5bccaf07a` | Reuse committed Hugging Face image cells on import redelivery |
| `340e3771fe2897f7541e84b867930e47bf21832d` | Test repeated image sources across multi-image restaging and retries |
| `53d9971a56c56773495c5b4d230ef23497e5a571` | Include the staged cell revision in each multi-image upload event ID |
| `14fe39f97455a3fecdb26ec7cdb58a77e4e87f78` | Read the chunk identity from the legacy-compatible payload in request replay tests |
| `c258f3f9d3568a72c541723c5ac51c0bdac96e08` | Apply the dataset import request migration after the chunk receipt migration |
| `cb06e4656dded0cf3ce6d02fc0fec1dd336c82df` | Test independent REST image uploads across workspaces and case-sensitive spans |
| `ad8eeb83abed7317d4bce8a7f94142753d153d7d` | Scope trace image events to their resolved workspace and preserve REST span IDs |
| `d78129716e7725736c44d2f76439fc3e97853a95` | Exercise pending chunk recovery after deleting the destination |
| `5c1cb02a9b29ebe69686bf7dd79c25870cf02080` | Publish pending chunk receipts after destination soft deletion |

This RESULT file is committed on top of the commits above; the final head is in the task report.

Integration defects found and fixed in this round (stated plainly):
- When I re-chained migration `0160` after `0159`, I edited it but did not stage it. `9ed63bdf` … `14fe39f9` therefore had two tracer migration leaves. Fixed in `c258f3f9`; `manage.py makemigrations --check --dry-run` reports `No changes detected` at the tip.
- The T09-request RED test double expected the round-1 7-argument payload. After integrating with the 6-argument compatible payload, 4 cases failed. `14fe39f9` makes the double read the identity from the payload (names and assertions unchanged); all 10 then passed.

## Amended round-1 REDs (inputs only; names and assertions kept)

- `TestAcceptedMultiTraceExportReusesUsageEventIDOnRetry`: both attempts now carry one `FI-Submission-Id`, and the original batch uses one project. It encoded the content-only design the lens rejected, so a redelivery without a submission identity now correctly gets a fresh ID.
- `test_span_redelivery_reuses_each_image_slot_event_across_conversion_paths`: the other-project input now also has a distinct submitted project name.
- `test_huggingface_image_retry_reuses_the_event_for_the_import_row_and_column`: the first mock write is now not durable on replay. `test_media_batch_retry_reuses_each_slot_event_until_the_source_changes[images-2]` holds the staging revision fixed for its final comparison.
- `test_dataset_import_usage_replay.py` (both params): the first publish records the sent event and then raises an acknowledgement timeout, and seeded ClickHouse with real Postgres replaces the transaction and row-write stubs.

## Proof

Environment: `futureagi/docker-compose.test.yml` (Postgres 16, Redis, ClickHouse 25.3, MinIO), a uv venv from `uv.lock` (all extras except `ml`), an isolated test DB per run (`DBSUFFIX` + `TOX_PARALLEL_ENV`), Go via `golang:1.26` in Docker, and gitleaks v8.28.0. The VM was shared by up to 8 concurrent pytest processes (load ≈ 8 on 8 CPUs), so creating a fresh test DB took 12–20 minutes.

- **RED → FIX.** Each writer ran its REDs at the RED commit, where they fail in the lens order, and at the FIX commit, where they pass. Their summaries:
  - T01: 8, 10 and 4 failing subtests at RED, all passing at FIX.
  - C-2: REST rollback test fails with two IDs at RED.
  - C-4, C-5, C-7, C-9, C-12: each fails at RED for the stated reason.
  - C-6, C-11: each fails at RED.
- **Python: touched test files at BASE vs tip.** Of the touched test files, only `tracer/tests/test_dataset_import_source_context.py` exists at BASE. At BASE it gave **11 passed / 0 failed**; at the tip the same 11 ids pass.
  - Tip, all 7 touched files, at `c258f3f9`: **50 passed, 1 failed**. The failure was `test_temporal_retries_a_chunk_after_its_rows_and_event_commit` (`SpansUnavailableForExport`).
  - Final head: `test_dataset_import_chunk_runtime.py` + `test_span_image_upload_replay.py` gave **20 passed, 1 failed, 1 error**.
    - This time the Temporal RED passed. The failure (`test_invalid_chunk_identity…[short]`) and the error (`…soft_deleted[redelivery-then-drain]`) both logged `dataset_chunk_ch_spans_missing`: seeded ClickHouse spans vanished.
    - Every failing id differs between runs, and each passed in another tip run. They are interference on the shared ClickHouse sidecar from other agents' concurrent test runs, which reset tables. This is the same effect the T09 writer recorded in `38f927ca`. Rerun in isolation at the final head, the whole `test_invalid_chunk_identity…` parametrization (7) and `test_pending_chunk_can_publish_after_destination_is_soft_deleted` (2) gave **9 passed, 0 failed**.
  - **PASS_TO_FAIL by id (Python, touched files): EMPTY.** All 11 BASE-passing ids pass at the tip.
- **Go (`fi-collector`).** `go vet ./pkg/auth/ ./pkg/server/`: clean at the tip. `go test -race -count=1 ./pkg/auth/ ./pkg/server/`: `ok` at BASE, and `ok` at the tip with 1946 test passes and 0 failures. **Go PASS_TO_FAIL: EMPTY.** The writer's full `./...` race run had 3 timing failures in `pkg/privacy` and `pkg/ingestbench` under parallel load; both passed in focused serial reruns.
- **Neighbours (not part of PASS_TO_FAIL).**
  - The BASE run of 21 neighbouring files gave 235 passed and 190 errors, all Postgres `out of shared memory` (`max_locks_per_transaction`) caused by concurrent agents. A clean full-neighbour comparison is **not established**.
  - The writers' tip runs of their neighbour files (t09c 458/7/14, b02t 973/4/17, t09r 242/1/2) attribute their failures to the same lock exhaustion, or to failures that also occur at round-1/BASE: `CustomEvalConfig` missing and the `project-A` UUID fixture.
- **gitleaks** (`--redact`, `git --log-opts=4e15f599586ce3ead3409f552baa621fc34b7b92..HEAD`): **no leaks found**. Run on 23 commits, and again on the final head before the report.
- **Naming and hygiene.** No round-2 commit message contains charge, billing, money or paid. No new or changed Python or Go test name or parametrize id contains charge, billing, credit, money, cost, double or paid.

## Residuals and rollout notes

- **T01:** clients must mint and keep a submission UUID to opt into retry-stable usage IDs. No exporter in this repo sends one yet: the gateway's OTLP exporter re-batches failed spans, so a per-batch token would not survive its retries. Without a UUID, a redelivery records again, as at BASE, and never drops.
- **C-6 residuals:** the three orders listed in the table are OPEN.
- **C-5:** the drain is not scheduled.
- **C-9:** the rollout order is given in the table.
- **Trace media:** in-flight uploads keyed under round-1 IDs rekey once across the deploy.
- **Rules note:** early in the session one shell `grep` of mine over `futureagi/` listed a single filename under the excluded `ee/` directory. Its contents were never opened, and the path was dropped at once. Every later search, the main agent's and the sub-agents', excluded `ee/` and settings paths. Tests patch the publisher by import path only, as existing tests do.
- **Agent failures:** the T01 writer at first left its work uncommitted; its fix loop committed it. Two verifiers (C-2, C-4) died and were relaunched against the integrated tip.


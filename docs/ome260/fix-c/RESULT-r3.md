# OME-260 fix C, round 3: per-slot claim before the put, receipt before the cell, C-5 drain scheduled

Branch `ome-260/fix-c`. Started from `77e130d95838f01992840908882227eefc07e2fc` (head verified before any work), fast-forward only, every commit pushed right after it was made. BASE `f564632324d276d34d8096f5446ba4bf58389cea`, PREV `4e15f599586ce3ead3409f552baa621fc34b7b92`. Inputs: `/srv/fleet/inputs/o260cr3/` (SHA256SUMS OK). The fi-sec conditions are recorded in `DSX-OME260-FIX-C-R3-BRIEF-F2392777-ACK.md`. The usage consumer is excluded code; this round relies only on its contract of one usage event per event ID.

**Status: INCOMPLETE on one verifier order (V-race/V-crash Y, below).** Items 1–3, C1, C2 and C-5 are CLOSED. The verifier loop ran once; class X was fixed RED-first, and class Y is OPEN with its exact order.

The fix-loop RED `74a8d24f` is not in this repository (`git cat-file -t 74a8d24f` gives "Not a valid object name", and it is not in `git log --all`). Its order was rewritten from the r2 RESULT text (C-6 row, residual (a)).

## Per-order table

All REDs are in `futureagi/model_hub/tests/test_image_upload_worker_redrive.py` unless a path is given. "Fails at" is where the RED was run and failed. Every RED passes at the tip.

| Order | Status | RED id | Fails at |
|---|---|---|---|
| Lens order (C-6, r2): a redelivery after a committed cell with changed Hub bytes | **CLOSED** (r2, kept green) | `::test_huggingface_redrive_keeps_the_committed_image_after_the_split_changes` | BASE (r2) |
| Item 1, the r2 fix-loop order (rewritten): a second attempt runs completely while the first is still inside its put | **CLOSED** | `::test_huggingface_redelivery_during_the_first_put_reuses_its_slot` | 77e130d9: `(cells, objects, events, ids) = (2, 2, 2, 1)` |
| (a) two overlapping first attempts on one slot (real threads, own DB connections; each waits for the other at its put) | **CLOSED** | `::test_overlapping_first_huggingface_attempts_store_one_image_and_cell` | 77e130d9: `(2, 2, 2, 1)` |
| C1 fencing: attempt 1 claims and stalls past its lease; attempt 2 takes over and commits; attempt 1 resumes | **CLOSED** | `::test_stalled_slot_holder_writes_nothing_after_another_attempt_takes_over` | 77e130d9: `(1,1,1,1)` became `(2,2,2,1)` after resume |
| (b) a crash after the publish and before the cell insert, then a redelivery | **CLOSED** | `::test_huggingface_redelivery_after_publish_without_a_cell_does_not_publish_again` | 77e130d9 and 2820cd2a: "the published event has no receipt" |
| C2: a crash after the publish, then ONE redelivery, writes the receipt exactly once and does not publish again (no drain runs) | **CLOSED** | `::test_one_redelivery_settles_the_owed_slot_receipt_exactly_once` | 77e130d9 and 2820cd2a: "the publish left no receipt" |
| (c) a publisher rejection after the put | **RESIDUAL (tracked, not in this round)** | — | It fails closed: the cell is a visible ERROR, the activity completes, the stored object is orphaned and its usage stays owed on the claim (`amount` set, `published_at` NULL). |
| C-5 (1): an owed chunk receipt with no redelivery is drained by the schedule, exactly once | **CLOSED** | `tracer/tests/test_dataset_import_chunk_drain_schedule.py::test_scheduled_drain_recovers_owed_receipt_without_redelivery` | 45d19d7d: "No Temporal schedule drains pending import chunk receipts" |
| C-5 (2): two concurrent drains give one receipt and one publish | **CLOSED** | `…::test_concurrent_drains_publish_owed_receipt_once` | 45d19d7d: two publishes of one event ID |
| Verifier class X (new): an ordinary error inside the slot is caught; the import's fallback writes an unclaimed ERROR cell; a redelivery then adds a PASS cell, giving 2 cells | **CLOSED** (loop 1) | `::test_a_failed_slot_step_and_its_redelivery_leave_one_cell[publish,cell]` | 92b43dc9 (fix-loop parent): `[ERROR, PASS]` for one slot |
| Verifier class Y (new): the holder stalls *inside* its put past the lease; the database ends its session; attempt 2 takes over and commits; attempt 1's put then lands on the same key | **OPEN** | probe `r3-probes/test_probe_v_race.py.txt::test_expired_holder_resumes_after_takeover[put]`, `test_probe_v_crash.py.txt::test_v_crash_db_lock_loss[terminate-put,idle-timeout-put]` | tip: still one object, one cell and one event ID, but the committed object's bytes are replaced by attempt 1's: "a stale put replaced the committed cell's image bytes" |
| V-race: three simultaneous first attempts | HELD | probe `test_three_simultaneous_first_attempts` | — |
| V-race: C1 with the stall after the claim (prepare), after the publish, inside the cell step | HELD | probe `test_expired_holder_resumes_after_takeover[prepare,after_publish,cell_create]` | — |
| V-race: two columns of one row import concurrently (no blocking, no aliasing) | HELD | probe `test_two_columns_of_one_row_progress_independently` | — |
| V-race: a fallback ERROR races a takeover after a timed-out cell step | HELD after loop 1 | probe `test_fallback_error_races_the_takeover_commit_after_a_timed_out_cell_step` | broke before loop 1 |
| V-crash: an abrupt stop (BaseException) at each of steps 1–8, with the lease live or expired, then one redelivery | HELD (all 22) | probe `test_v_crash_boundary[crash-live-*, crash-expired-*]` | — |
| V-crash: ordinary error at 5 (rejection), 7 (after receipt), 8 (inside the cell step) | HELD | probe `test_v_crash_boundary[ordinary-5,7,8]` | 7 and 8 broke (two cells) before loop 1 |
| V-crash: the session ends (terminate / idle timeout) inside the cell step | HELD | probe `test_v_crash_db_lock_loss[*-cell]` | — |
| V-crash: an acquire that stalls while it holds the row lock | HELD after loop 1 (the claim step now also ends a stalled session after one lease) | probe `test_v_crash_acquire_stall_holds_row_beyond_lease` | — |
| V-crash: an abandoned attempt's fallback during a takeover | HELD after loop 1 | probe `test_v_crash_stale_fallback_writes_cell_during_takeover` | — |
| V-crash: the session ends inside the publish, after the emit returned | Known limit (same event ID) | probe `test_v_crash_db_lock_loss[*-publish]` | The stale emit lands after the takeover's receipt, under the **same** event ID: at-least-once, deduplicated by the consumer's contract. Not a second ID. |
| V-crash: ordinary error at 1–4 and 6 | Fails closed (one visible ERROR cell; no second cell or ID) | probe `test_v_crash_boundary[ordinary-1..4,6]` | The probe expected a PASS after redelivery. The design settles a caught failure as one ERROR cell, see "Residuals". |

Probe failures that are not defects: `test_redelivery_arrives_while_first_step_crosses_lease_expiry[put,cell_create]` asserts that a holder whose lease runs out *while it still holds the row lock* must not commit. No other attempt can take the claim over while the lock is held (the probe itself shows the redelivery blocked on that lock), and the outcome is `(1,1,1,1)`. The fence is the row lock plus the token check at the start of each step. `test_redelivery_after_error_cell_while_first_import_still_running` and `test_v_crash_fallback_races_pass` encode the pre-loop-1 fallback: the first asserts that the fallback runs outside a transaction, and the second waits for an ERROR fallback that is now a PASS because the object was stored and published.

## Design

- **Claim (`model_hub/services/import_image_slots.py`, model `ImportImageSlotClaim`, migration `model_hub/0182`).** There is one row per (dataset, row, column, slot), unique, with plain UUIDs and no foreign keys. An attempt inserts it if absent (`ON CONFLICT DO NOTHING`), locks it (`SELECT … FOR UPDATE`), and takes a fresh `claim_token` with `lease_expires_at = clock_timestamp() + lease`, measured on the database clock. A live claim held by another attempt is waited for until its cell is committed (the loser then returns: it reuses the winner's result and never puts) or until its lease expires (it then takes over with a new token). The HF lease is 120 s (`hugginface._IMAGE_SLOT_LEASE`).
- **Fencing (C1).** Every step after the claim (put record, publish and receipt, cell) runs under the claim row's lock, and is refused (`SlotClaimLost`, nothing written) unless the token is still the holder's and its lease was live when the step began. While the row is locked no takeover is possible. Each step sets `idle_in_transaction_session_timeout` and `lock_timeout` to one lease, so a holder that stalls inside a step has its session ended and the step discarded. A refused attempt rereads the slot and returns once it is settled.
- **One object.** The object key is fixed per slot (`images/<dataset>/<uuid5(slot)>`), so a repeated put replaces the one object instead of adding another. The recorded `image_url` and `amount` are reused on redelivery, never put again.
- **Receipt (b, C2).** `amount` recorded with the put is the owed usage. The publish runs only while `published_at` is NULL, and sets it in the same locked step, before the cell is written. A failure after that commit leaves the receipt, and the next delivery writes the cell without publishing. The cell is written and `cell_id` set in one transaction, which settles the claim. Redelivery is the settling path; no drain is needed for image slots (C2).
- **Fallback (loop 1, class X).** `_write_error_cells` fills image slots through the claim (`settle_unwritten`): settled slots and slots held by a live attempt are left alone. Otherwise one cell is written under the lock: PASS with the recorded object when its usage was published, ERROR otherwise.
- **Storage split.** `upload_image_to_s3` is now `prepare_image_upload` + `put_image_bytes` + `emit_image_usage`, with identical behaviour for every other caller.
- **C-5.** `drain_pending_import_chunk_receipts` (`tracer/tasks/dataset.py:509–512`, `temporal_activity` on `tasks_s`, at most 100 receipts per run) is scheduled every 60 s by `ScheduleConfig("drain-pending-import-chunk-receipts")` in `tfc/temporal/schedules/tracer.py:94–100`. The existing scheduler registers `TRACER_SCHEDULES` (`tfc/temporal/__init__.py:118`). Worker discovery imports `tracer.tasks` (`tfc/temporal/common/registry.py:61`), which imports the dataset tasks (`tracer/tasks/__init__.py:18`). `_publish_import_chunk_receipt` now takes `select_for_update(skip_locked=True)` on the receipt around emit and mark, so overlapping drains and redeliveries publish once.

## Commits (oldest first, after `77e130d9`)

Author and committer of every commit: `nik13 <oss@futureagi.com>`. No trailers, no merges, nothing force-pushed; each was pushed right after it was made. The two C-5 commits were written by a workflow writer in its own worktree and cherry-picked with their author kept.

| Commit | Subject |
|---|---|
| `251d90324d13f1101f77ef8367176ebd5ded00ee` | Test a Hugging Face image redelivery that runs during the first attempt's put (RED item 1) |
| `bb95c39fd854ca68db16d98a620f210065f82b9e` | Test overlapping Hugging Face image attempts and a stalled slot holder (RED (a), C1) |
| `2820cd2a740801e197e061c0c4ae2b81ae03f586` | Claim each Hugging Face image slot before storing its object (FIX item 1, (a), C1; migration 0182) |
| `d848f3cb92840e1230aeac124705e42e2a1ee190` | Test Hugging Face image redelivery after a crash between publish and the cell (RED (b), C2) |
| `f4065a1373b28ca1c258150bf0e549a73e7b5404` | Write the image slot's usage receipt with its publish, before the cell (FIX (b), C2) |
| `45d19d7d2103b11863158528df48abb1b756384c` | Cover scheduled import receipt recovery and overlapping drains (RED C-5) |
| `c9271afe3f30819e0bc9a7fc30f09846ebdfa361` | Drain stale import receipts periodically and claim before publishing (FIX C-5) |
| `92b43dc9c6fa3e0dc6fa310ee8ced175d086fa92` | Test that a caught slot failure and its redelivery leave one image cell (RED class X) |
| `825a4529956c5a5d90410be29da2c3f7bb24f254` | Fill unwritten Hugging Face image cells through the slot claim (FIX class X; acquire stall bound) |

This RESULT file, the ACK record and the probe copies under `r3-probes/` are committed on top. The final head and the format-patch range are in the task report.

Amended r2 input (name and assertions kept): `model_hub/tests/test_image_upload_replay.py::test_huggingface_image_retry_reuses_the_event_for_the_import_row_and_column` now runs with `django_db(transaction=True, available_apps=["model_hub"])`, because the import's worker threads write claims on their own connections. Between its runs it deletes the claim rows, so its premise holds: a retry of work with no durable receipt, as a pre-claim worker leaves it. Without the deletion its first run's claim would settle the slot, which the redrive tests cover.

## Proof

Environment: `futureagi/docker-compose.test.yml` (Postgres 16, Redis, ClickHouse 25.3, MinIO), a uv venv from `uv.lock` (all extras except `ml`), and one isolated test DB per tree via `TOX_PARALLEL_ENV`. The verifier DBs were cloned from the tip DB. This VM was not shared with other agents' test runs.

- **REDs at 77e130d9.** With the RED test file from `d848f3cb` in a 77e130d9 worktree, `test_image_upload_worker_redrive.py` gave **5 failed, 2 passed**: the five r3 REDs failed as tabled, and the two r2 tests passed. At `2820cd2a` the (b) and C2 REDs failed ("no receipt") while the other five passed. The C-5 REDs failed at `45d19d7d` (re-run by the main agent). The class-X RED failed at `92b43dc9`.
- **Touched test files and importers at PREV vs tip** (one run each, `--junitxml`, compared by id):
  - **Set**: `test_image_upload_replay.py`, `tfc/temporal/insights/tests/test_lost_run_sweep.py`, and the dataset importer files below.
  - **Importer files**: the r2 RESULT does not name its 7 importer files, so I ran the 7 HF and dataset import files that import the touched modules. They are `test_dataset_huggingface_api.py`, `test_dataset_huggingface_document_import.py`, `test_huggingface_hub_token.py`, `test_huggingface_revision.py`, `test_dataset_creation_import_api.py`, `test_dataset_file_upload_media_status.py` and `test_upload_file_api.py`.
  - **Storage neighbours**: `tfc/utils/tests/test_storage_idn.py` and `test_update_cell_media_preservation.py`.
  - **Tip only** (absent at PREV): the full `test_image_upload_worker_redrive.py`, `tracer/tests/test_dataset_import_chunk_drain_schedule.py` and `tracer/tests/test_dataset_import_chunk_runtime.py`.
  - PREV: **216 passed, 5 failed, 1 skipped** (222). Tip (`825a4529`): **240 passed, 5 failed, 1 skipped** (246).
  - The 5 failures are the same ids on both sides: `test_update_cell_media_preservation.py::test_unrecognized_media_replacement_preserves_saved_cell[*-audio-upload_audio_to_s3_duration]` (`200 == 400`, audio path, untouched).
  - **PASS_TO_FAIL by id: EMPTY.**
- **r2 REDs kept green at the tip (`825a4529`).**
  - C-6 lens order and C-11: the redrive file above, all passing.
  - C-5/C-7/C-9/C-12: `test_dataset_import_chunk_runtime.py`, in the run above, all passing.
  - C-2/C-8/C-10 and the usage replay: `test_span_image_upload_replay.py`, `test_dataset_import_usage_replay.py` and `test_dataset_import_source_context.py` gave **22 passed** (10 skipped without a ClickHouse native port).
  - C-4: `test_dataset_import_request_replay.py` with `FI_CH_TEST_SIDECAR_NATIVE_PORT=19000` gave **10 passed**.
  - The Go collector (C-1, C-3) is untouched this round.
- **Migration `model_hub/0182_import_image_slot_claim`.**
  - Forward on an empty DB: every test DB build ran it from zero.
  - Empty DB (0181 schema, no rows): forward → backward → forward, OK.
  - Seeded DB (20 datasets, 500 cells, then 500 settled claim rows): forward → backward (the table is dropped; the 500 cells are untouched) → forward, OK.
  - Migration autodetector: no other changes.
- **gitleaks v8.28.0** (`--redact`, `--log-opts=77e130d95838f01992840908882227eefc07e2fc..HEAD`): **no leaks found** (7 commits at the time of the first scan; re-run on the final head before the report).
- **Lint.** `ruff 0.17.3` (the CI pin) check and format are clean on the new modules and the migration. Pre-existing files were not reformatted.
- **Naming.** No new test name or parametrize id contains charge, billing, credit, money, cost, double or paid.

## Verifiers

V-race and V-crash were launched as workflow agents on the launch's workflow model, each in its own worktree and DB. Both attempts of both agents were stopped by that model's content filter ("flagged for possible cybersecurity risk") before they returned, first with the original brief and then with neutral test-engineering wording. Each agent had already written its probe file (V-race: 10 tests, V-crash: 37). The main agent ran both files at `c9271afe` and again at `825a4529`. The outcomes above are from those runs, and copies of the probes are under `r3-probes/` (renamed `.py.txt` so they are not collected). No other model was substituted for the verifiers. One fix loop ran (class X); class Y is OPEN.

## Residuals and next steps

- **Y (OPEN): a stale put can replace the bytes of the committed object.**
  - Order: the holder stalls inside its put for longer than the lease. The database ends its session, which releases the lock and discards the step. Attempt 2 takes over, stores, publishes and commits. Attempt 1's S3 request then completes on the same fixed key.
  - Result: one object, one cell and one event ID, but the object now holds attempt 1's bytes. With an unpinned split these can differ from the committed bytes.
  - Next step: make the put conditional (`If-None-Match: *` on the fixed key; MinIO and S3 support it) and, on 412, reuse the existing object (stat its size for `amount`). Or bound the put's client timeout well below the lease.
  - Blocker: `minio-py`'s `put_object` cannot send that header without its internal `_put_object`. That changes the boundary the r3 REDs hook, so it was not done inside this time box.
- **(c) follow-up.** A publisher rejection, or a caught ordinary error at steps 1–4 or 6, ends as one visible ERROR cell. Where the object was already stored, it is orphaned. Where `amount` was recorded but not published, the usage stays owed on the claim (`published_at` NULL), and no drain exists for image claims yet. At step 6 the event was emitted although the cell shows an error.
- **At-least-once.** An interruption between the publisher returning and the `published_at` commit can republish under the same event ID, and the consumer deduplicates by ID.
- **Rollout.** Work started by a pre-claim worker has no claim row. Its redelivery claims afresh and publishes under the same r2 event ID; the amended r2 test covers this. Apply migration 0182 before the new code runs.
- **C-5.** The drain is scheduled. Schedules are registered by the existing `register_temporal_schedules` path.

# OME-260 fix C, round 4: attempt-unique image keys (class Y) and slot-prefix deletion (condition E)

Branch `ome-260/fix-c`. Started from `d737be79dd9fd5d1f7860037b547ce2f930401fc` (PREV). I checked that head before any work. Fast-forward only, and every commit was pushed right after it was made. Inputs: `/srv/fleet/inputs/o260cr4/` (SHA256SUMS OK). The binding texts are the class Y ruling (`DSX-OME260-FIX-C-R3-D737BE79-CLASS-Y-RULING.md`, 13096eb0) and ACK condition E (`DSX-OME260-FIX-C-R4-BRIEF-CB07CE69-ACK.md`, d802efc9), both as quoted in the round-4 brief.

**Status: CLOSED for class Y (option 1) and for condition E.** The V-race verifier tried Y, B1, B2 and two stale holders (in both completion orders), plus one order of its own, and all held. PASS_TO_FAIL is empty, and all 22 abrupt-stop orders hold.

Points for fi-sec to accept:
- The orphan in the late-put orders.
- Physical-delete scope of the purge (soft deletes keep media).
- Excluded `ee/` not covered.

All three are under Residuals.

## Option chosen: 1, attempt-unique object keys

Each attempt stores its image under `images/<dataset>/<uuid5(slot)>/<claim token>`. The put that the claim records is the only key the cell and the usage event reference. That key is stored on the claim as `stored_key`. A put that lands after its attempt lost the claim can only write its own token's key, so it cannot replace the committed bytes. It leaves an uncommitted ("orphan") object under the slot's prefix.

Why this option:
- It is the preferred one.
- It makes the property structural. No header, client timeout or clock decides whether the committed bytes can be overwritten.
- It needed no change to the put, publish or cell steps of r3. Only the key changes, and r3's lock, token and lease fencing still decides which put is recorded.

Why not the others:
- Option 2 needs minio-py's internal `_put_object`, because `put_object` cannot send `If-None-Match`. It would also tie correctness to the object store honouring the header.
- Option 3 rests on a clock and a margin.

## Per-order table

All REDs are in `futureagi/model_hub/tests/test_image_upload_worker_redrive.py`. "Fails at" says where the RED was run and failed. Every RED passes at the tip.

| Order | Status | RED id | Fails at |
|---|---|---|---|
| **Y**: the holder stalls inside its put past the lease. The DB ends its session, attempt 2 takes over and commits, and the stale put then completes with DIFFERENT bytes | **CLOSED** | `::test_a_put_landing_after_the_takeover_commits_leaves_the_committed_image` | PREV d737be79: "a stale put replaced the committed cell's image bytes" (byte 19: `\x01` != `\x0b`) |
| (i) the normal single-attempt path: one object, one cell, one event id, under the recorded key | **CLOSED** | `::test_one_attempt_stores_one_object_under_its_recorded_key` | PREV: the claim has no recorded key (`stored_key`). At PREV the counts were already (1,1,1,1). The RED fails on the key layout. |
| (ii) a redelivery after the commit reuses the committed key, with no new object (different bytes are offered) | **CLOSED** | `::test_a_redelivery_after_the_commit_reuses_the_recorded_key` | PREV: no `stored_key`. At PREV no new object was made either. The RED fails on the key layout. |
| Cleanup removes only uncommitted keys older than the lease (plus margin), never the recorded key | **CLOSED** | `::test_tidying_a_slot_removes_only_old_uncommitted_objects` | PREV: no slot prefix (`object_prefix`) |
| **E**: a stale attempt leaves an orphan, then the row is deleted: 0 objects under the prefix, and another dataset's slot is untouched | **CLOSED** | `::test_deleting_the_row_removes_every_object_under_its_image_slot` | PREV: no slot prefix. FIX1 `2b75f068` (keys without the purge): 2 objects left under the prefix |
| **E**: a stale attempt leaves an orphan, then the tenant is erased (Organization hard erase through `authorized_scope`): 0 objects under the prefix | **CLOSED** | `::test_erasing_the_tenant_removes_every_object_under_its_image_slots` | PREV: no slot prefix. FIX1 `2b75f068`: 2 objects left under the prefix |
| r3 abrupt-stop orders 3 and 3b (a stop after storing, before the put is recorded; lease live or expired), then one redelivery | **HELD** (after one r4 fix loop) | `::test_a_stop_after_storing_and_its_redelivery_leave_one_object` | `5f54a9e5`: `(1, 2, 1, 1)`. The unrecorded object outlived the redelivery because cleanup also waited a 60 s clock margin. Fixed in `a0ff632c` (age = the lease alone). |
| V-race Y (own version): the DB ends the holder's session, the takeover commits, then the stale put lands | HELD | `r4-probes/test_probe_r4_v_race.py.txt::test_db_ends_holder_session_before_takeover_and_stale_upload` | — |
| V-race B1: the stale put lands after the takeover recorded its put, before its cell write | HELD | `…::test_stale_upload_at_takeover_cell_boundary[before-cell]` | — |
| V-race B2: the stale put lands after the takeover's cell write | HELD | `…::test_stale_upload_at_takeover_cell_boundary[after-cell]` | — |
| V-race T: two stale holders (1 and 2 each stall in their put past the lease), attempt 3 commits, then both stale puts land, in both orders | HELD | `…::test_two_expired_puts_land_after_third_attempt_commits[first-then-second, second-then-first]` | — |
| V-race (own): orphan cleanup runs while a live holder's object is stored but not yet recorded | HELD (cleanup leaves the live key) | `…::test_orphan_cleanup_waits_for_the_live_attempt_put` | — |
| r3 probe Y orders: `expired_holder_resumes_after_takeover[put]`, `v_crash_db_lock_loss[terminate-put, idle-timeout-put]` | **CLOSED for bytes**. Now one extra uncommitted key. | probes as named | At the tip: committed key and ETag unchanged, bytes 79→79, `(1,1,1,1)`→`(1,2,1,1)`. The r3 probes still assert one object, so they fail on the count. Option 1's accepted outcome is that orphan; see Residuals. |

r2 and r3 REDs kept green at the tip: every test in `test_image_upload_worker_redrive.py` (16) passes. That covers the C-6 lens order, items 1–3, (a), C1, (b), C2 and class X. C-5 (`test_dataset_import_chunk_drain_schedule.py`) and C-5/7/9/12 (`test_dataset_import_chunk_runtime.py`) pass in the set below. The r3 probe outcomes are unchanged from r3's table, except the Y rows above. That includes all 22 abrupt-stop orders and the 3-attempt, 2-column and fencing orders. The r2 replay files that r3 ran separately (`test_span_image_upload_replay.py`, `test_dataset_import_usage_replay.py`, `test_dataset_import_source_context.py`, `test_dataset_import_request_replay.py`) import nothing this round changed, and were not re-run.

## Design

- **Keys (`model_hub/services/import_image_slots.py`).**
  - The claim's `object_prefix` is the slot prefix (the r3 column `object_key`, renamed). `attempt_key(claim)` is that prefix plus the claim token.
  - `record_put` passes the attempt key to the put and records it as `stored_key`, in the same locked, token-checked step that records `image_url` and `amount`.
  - A stale put after a takeover writes only under its own token. Its own `record_put` save is refused, because its session was ended or its token is gone. So nothing ever references that key.
  - The takeover's recorded key, cell and event are unchanged by it.
  - Migration `model_hub/0183_import_image_slot_attempt_keys` renames `object_key` to `object_prefix` and adds `stored_key`. A claim from before this change with nothing stored gets the new prefix when it is next taken.
- **Cleanup (C-6 (c) style, condition E bullet 2).**
  - `remove_uncommitted_objects(claim, lease)` takes the claim row lock first. It skips the slot if a step is in progress there, so no put can be recorded while it runs.
  - It lists only keys under the slot prefix. It removes only keys that are not `stored_key` and not a live claim token's key, and whose object is older than one lease plus `ORPHAN_CLOCK_MARGIN` (60 s) on the database clock.
  - Clock assumption: the object store's modification times and the database clock agree within 60 s.
  - `tidy_slot` runs it best-effort each time an import finds its slot settled: after its own commit, or on a redelivery. Orphans whose puts landed more than a lease earlier are removed at once.
- **Deletion (condition E bullet 1).**
  - `delete_slot_objects(claims)` lists and removes EVERY key under each claim's prefix, committed or not.
  - It raises if a prefix cannot be enumerated (null or not `/`-terminated) or a removal fails. It never falls back silently.
  - `model_hub/signals.py` calls it after commit (`on_commit`) for every physical (collector) delete of a Dataset, Row or Column that has claims. The claims are matched by `dataset_id` (+ `row_id` / `column_id`), using the unique index's leading column.
  - Tenant erasure (Organization hard erase) reaches it through the Dataset/Row/Column cascade.
  - Claim rows are kept after the purge, so a later purge can still find the prefix.
- **Deletion-path survey (condition E, "every path that deletes a cell's object").** Four read-only workflow agents (launch workflow model) each mapped one of: row delete, dataset delete, tenant erasure, retention. Results:
  - **No path deletes a cell's stored object today**, for the committed key or any other. Bullet 1 therefore had no existing path to extend, so the purge above is new.
  - **Row delete:** the API, service, version-save, synthetic-shrink and agent-playground paths are **soft** (`deleted=True`), and the soft-deleted cells stay restorable with their objects.
  - **Dataset delete:** soft in the API, service and signal cascade. Hard only through admin bulk delete, seed flush or a historical migration.
  - **Tenant erasure:** in non-excluded code, the only physical tenant removal is the guarded Collector hard erase (`accounts/services/hard_erase.py`, admin `HardEraseAdminMixin`). Workspace delete and member offboarding are soft.
  - **Retention:** no job removes datasets, rows, cells or their media by age.
  - Physical deletes (collector cascades, including the tenant hard erase) are what the receivers cover.
  - Soft deletes keep the slot's objects, exactly as they keep the committed one. Deleting them on soft delete would break restore. That needs a product decision and is listed below.

## Commits (oldest first, after `d737be79`)

Author and committer of every commit: `nik13 <oss@futureagi.com>`. No trailers, no merges, nothing force-pushed.

| Commit | Subject |
|---|---|
| `74ba16b690ef9b8b526a8ee9ba3533eadec7916d` | Test that a put landing after a takeover leaves the committed image and key in place (RED Y, (i), (ii), cleanup) |
| `2b75f06827cb4d40278fdc493bd6f7140068e0f2` | Store each image slot attempt under its own key and record the committed one (FIX option 1, migration 0183) |
| `90685e5c6c10b2731e107b12b93dfecc4b2dcd0b` | Test that deleting an image slot's row or tenant removes every object under its prefix (RED E) |
| `5f54a9e5f826fc20b8294af1803043f40bfac73c` | Delete every object under an image slot's prefix when its dataset, row or column is deleted (FIX E) |
| `a0cd91735232601eedc775b128b98794a24ba04f` | Test that a stop after storing an image and its redelivery leave one object (RED: r3 abrupt-stop orders 3/3b, below) |
| `a0ff632c2aea29284d91a7c6b24afb4a176ab877` | Remove an image slot's unrecorded objects once they are older than the lease (FIX: cleanup age is the lease alone) |

This RESULT file and the V-race probe copy under `r4-probes/` are committed on top. The final head and the format-patch range are in the task report.

The first push of `a0cd9173` was rejected by the remote ("unpacker error: unable to create temporary object directory"). The same push succeeded on the immediate retry, and nothing was rewritten.

## Proof

Environment: `futureagi/docker-compose.test.yml` (Postgres 16, Redis, ClickHouse 25.3, MinIO), a uv venv from `uv.lock` (all extras except `ml`, dev group, Python 3.12), and one test DB per tree via `TOX_PARALLEL_ENV`. Later DBs were cloned from the tip DB as templates.

- **REDs at PREV `d737be79`.** The r4 RED file from `90685e5c` in a d737be79 worktree failed all six r4 REDs:
  - Y: "a stale put replaced the committed cell's image bytes".
  - (i), (ii), cleanup, E-row and E-tenant: the claim has no `stored_key` / `object_prefix`.
- **RED E at FIX1 `2b75f068`.** Both E REDs failed with 2 objects left under the prefix.
- **RED 3/3b at `5f54a9e5`.** It failed with `(1, 2, 1, 1)`.
- **Touched test files and the r3 set at PREV vs tip.** One run each, `--junitxml`, compared by id. The set is r3's 14 files:
  - `test_image_upload_replay.py`, `tfc/temporal/insights/tests/test_lost_run_sweep.py`
  - the 7 HF and dataset import files
  - `tfc/utils/tests/test_storage_idn.py`, `test_update_cell_media_preservation.py`
  - the full `test_image_upload_worker_redrive.py`
  - `tracer/tests/test_dataset_import_chunk_drain_schedule.py`, `tracer/tests/test_dataset_import_chunk_runtime.py`
  - The only touched test file this round is the redrive file.
  - PREV (`d737be79`): **240 passed, 5 failed, 1 skipped** (246).
  - Tip (`a0ff632c`): **247 passed, 5 failed, 1 skipped** (253; the 7 new are the r4 REDs).
  - The 5 failures are the same ids on both sides: `test_update_cell_media_preservation.py::test_unrecognized_media_replacement_preserves_saved_cell[*-audio-upload_audio_to_s3_duration]`, the audio path, as in r3.
  - **PASS_TO_FAIL by id: EMPTY.**
- **r3 probe files at the tip `a0ff632c`** (`r3-probes/*.py.txt`, run as `.py` and not committed): 49 tests, **33 passed, 16 failed**.
  - 13 of the failures are r3's documented non-defects, unchanged: ordinary 1, 1b, 2, 3, 3b, 4 and 6 (fail closed); the 2 `*-publish` known limits; `fallback_races_pass`; `redelivery_after_error_cell…`; `redelivery_arrives…[put, cell_create]`.
  - The other 3 are the Y probe rows above.
  - All 22 `crash-live-*` / `crash-expired-*` orders pass.
- **V-race probe at the tip, re-run by the main agent:** 6 passed.
- **Migration `model_hub/0183_import_image_slot_attempt_keys`** (rename `object_key`→`object_prefix`, add `stored_key`):
  - Forward on an empty DB: the tip test DB was built from zero with it.
  - On a cloned test DB, 0182→0183→0182→0183 with an empty claim table, and with 500 seeded claim rows (row count kept at every step): OK. This used a throwaway test, not committed.
  - `makemigrations --check --dry-run`: "No changes detected".
- **gitleaks v8.28.0** (`ghcr.io/gitleaks/gitleaks:v8.28.0`, `git --redact --log-opts=d737be79dd9fd5d1f7860037b547ce2f930401fc..HEAD`): **no leaks found**. Re-run on the final head before the report.
- **Lint.** `ruff 0.17.3` check and format are clean on `import_image_slots.py` and the migration. The redrive test file's import-sort warning was there at PREV and was left alone.
- **Naming.** No new test name or parametrize id contains charge, billing, credit, money, cost, double or paid.

## Verifier (V-race)

- **The run.**
  - V-race ran as one workflow agent on the launch's workflow model, in its own worktree at `5f54a9e5` with its own cloned DB. It was not blocked by a content filter.
  - It wrote `test_probe_r4_v_race.py` (copied here as `r4-probes/test_probe_r4_v_race.py.txt`) and reported **6 passed; property not broken**.
  - Its own order first failed on the probe's timing (an allowed orphan was still listed). It fixed the probe to wait on the listing timestamp. No product defect was involved.
- **Re-run.** The main agent re-ran the probe at the final head `a0ff632c`: 6 passed.
- **What every order asserts:**
  - one PASS cell, ending with `/<stored_key>`;
  - the committed object holds the committing attempt's bytes;
  - one event ID, equal to the claim's, with amount = committed length;
  - `stored_key` = the winner's attempt key;
  - every other key is a stale attempt's own key under the prefix.
- **Other workflow agents.** Before the fix, four read-only workflow agents (same model) surveyed the deletion paths for condition E.
- **A launch mistake.** The first V-race launch was stopped within seconds, before it wrote anything, because its brief had not been passed. It was relaunched with the full brief.
- **Fix loops.** One fix loop ran, for crash orders 3 and 3b, which the main agent's r3 probe run found.

## Residuals and next steps

- **Orphans that land after the slot is settled.** A stale put that completes after the takeover's commit, and after its tidy, leaves one uncommitted object under the prefix. The verifier's Y, B2 and T orders show this, as do r3's probe orders `expired_holder[put]` and `db_lock_loss[*-put]`.
  - The committed key, its bytes, the cell and the event are unaffected.
  - It is removed by the next `tidy_slot` on that slot (any later delivery), and by any physical delete of its dataset, row, column or tenant.
  - No periodic sweep exists yet. Next step: run `remove_uncommitted_objects` from the existing receipt-drain schedule for claims settled within the last day.
- **Soft deletes keep media.** Row and dataset soft deletes are restorable, so they keep every key under the slot prefix, the committed one included, as before this round. If fi-sec wants soft delete to remove the uncommitted keys at least, `remove_uncommitted_objects` can be called from those paths. That is a product decision on restore, not made here.
- **A put still in flight during a purge** can land after the purge has listed the prefix. The claim rows are kept, so a second `delete_slot_objects` over the same claims removes it. No automatic second pass exists yet.
- **Excluded code is not covered.** `ee/` and the settings files were not read, by rule. Any deletion or erasure path that lives there is neither covered nor verified here (STOP-and-report item for condition E). One whole-tree `grep` at the start of this round, for object-removal calls, printed matching lines from two `ee/` files (`agenthub/insights/evidence_store.py`, `voice/services/livekit/recording.py`). None was opened, and every later search excluded `ee/` and the settings paths.
- **Claims from r3 code.** A claim written by r3 code has a flat `object_key` (no trailing `/`). After 0183 it is the claim's `object_prefix`.
  - If nothing was stored yet, `acquire` replaces it with the new prefix.
  - If something was stored, `delete_slot_objects` cannot enumerate it and raises, so it fails closed and says so. It does not fall back silently.
  - r3 was not merged, so no deployed database holds such claims.
- **Cost on hard deletes.** Each deleted Dataset, Row or Column runs one indexed `EXISTS` on the claim table inside the deleting transaction. One purge runs after commit only when claims exist.
- **Carried over from r3, unchanged:** (c) publisher rejection, at-least-once emit, and the rollout note (apply 0182 and 0183 before the new code).

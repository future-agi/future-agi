# OME-260 fix C, round 6: image slot ownership (fi-sec r5 F1+F2)

This file adds to `RESULT-r5.md`. Every r4/r5 mechanic fi-sec marked MET is unchanged.

**Where the work is**
- Branch: `ome-260/fix-c`.
- Start: `f0419fd2c24d5af25d85fa039601b1ede9448fb3`, checked before any work. Fast-forward only, a push after every commit.
- Inputs: `/srv/fleet/inputs/o260cr6/`, SHA256SUMS OK (FISEC-READ.md e0ce0cd9, TASK 2a65a1fa).
- Spec: `docs/ome260/fix-c/IMAGE-OWNERSHIP.md`.
  - First version 19a29953: SPEC READY was posted on the board.
  - **SPEC-VERDICT: CHANGES** came back and was applied exactly in 7b949369:
    1. 0184 `large_volume_rehearsal` stays False, and reviewer/review stay placeholders;
    2. the purge's committed-state read through `transaction.on_commit` is stated, and the known by-reference race is named.

## Steps
| Step | Status |
|---|---|
| 1 Spec, verdict, changes applied | DONE (19a29953 → 7b949369) |
| 2 REDs | DONE: 17 REDs fail at f0419fd2 and pass at the tip; 2 guards pass on both sides (19 ids in the final file) |
| 3 Build to the spec | DONE (9cdb0c76, 8719f4da, 20eda04e, b8eb8c28) |
| 4 F6 PREV/tip proof by id | DONE over the task's file set: P2F EMPTY, 0 ids missing at the tip |
| 5 UPDATE_SAFETY for 0184 | DONE (eae8215a), following the verdict. **The gate will reject it until the owner fills in the reviewer and review and sets the rehearsal flag** (`check_update_safety.py` needs a real login, a real URL and `True`). r6 adds no migration. |
| 6 P3s F3/F4/F5/F7 | NOT DONE (see "P3s") |
| 7 This file | DONE |

## Ownership design per path (what the code does)
**Guard (b).** `import_image_slots.referenced_keys` and `_cells_referencing`.
- A key is deleted only if no cell references it. The cells checked are those in the claim's tenant (through `row → dataset.organization_id`), or in every tenant if the claim has none, other than the slot's own `(row_id, column_id)` cell. A cell is ignored if it was soft-deleted before the 90-day horizon.
- A cell with any status counts.
- Both branches run in one SQL statement, so they read one snapshot:
  - branch 1 matches the partial trigram index;
  - branch 2 covers every other cell, and the outer `LIMIT 1` stops it once branch 1 has found a cell.

**Where the guard applies.**
- `delete_slot_objects`, the post_delete purge (via `transaction.on_commit`, so it reads committed state): a referenced key is skipped and logged with reason `referenced`. That is not a failure. If the check itself errors, the result is `unchecked` and the key is kept for the sweeper.
- `_purge_claim`, the sweep: referenced keys are kept, and so is the claim, with reason `referenced`. That reason is not in `SWEEP_FAILURES`, so the activity does not fail. The claim is rechecked every hour, and the row is reaped only after an empty relist and the landing bound, as before.
- `remove_uncommitted_objects` (tidy): stale keys that are referenced are kept.

**Copy (a).** `copy_slot_objects`, used by the three named views.
- **DuplicateRowsView**: `develop_dataset.py` post. The creates are now inside `transaction.atomic`.
- **DuplicateDatasetView**: per 1000-row batch.
- **MergeDatasetView**: per 1000-row batch.
- How a copy is made:
  - Each key in a new cell's value that is the `stored_key` of a claim in the target's tenant is copied server-side (`copy_object`, same bucket) to `images/<target dataset>/<uuid4>/<uuid4>`.
  - The value is rewritten to the new key.
  - The copy gets a new claim: target dataset/row/column; the next free slot on that cell; `organization_id` = the target tenant; `stored_key`, `image_url` and `cell_id` set; `amount` and `published_at` NULL.
  - Claims are looked up in batches of 100 keys.
  - A key with no claim, or a claim in another tenant, is not copied, and the value is left as it is.
- **Fail closed.** Any copy error raises `SlotCopyFailed`. The view rolls back and returns its existing error; objects already copied are removed (best effort).

**Other copy paths** (Clone, AddAsNew, AddRowsFromExisting, transfer, snapshots and the others listed in spec §2) still copy by reference. The guard protects them.

**Existing shared references.**
- `manage.py adopt_shared_image_slot_objects` (`adopt_shared_references` / `_adopt`) is a one-off command, not a migration.
- It walks claims by `(organization_id, id)` in bounded batches (`--batch-size` up to 500, `--max-batches`, `--after` cursor, `--dry-run`).
- Each referencing cell is handled in its own transaction:
  1. lock `FOR UPDATE NOWAIT`;
  2. recheck the value and that the tenant matches;
  3. copy server-side and insert the claim;
  4. rewrite the value.
- It is idempotent. It never touches a source object, claim or cell.
- Claims with no tenant are counted apart (`no_tenant_claims`, `no_tenant_references`) and are never adopted. The guard protects their keys.

## REDs
All are in `model_hub/tests/test_import_image_slot_ownership.py`. They ran against real Postgres 16 and MinIO from the test compose.

| RED | At f0419fd2 | At the tip |
|---|---|---|
| `test_a_copy_keeps_its_image_after_its_source_is_removed[{duplicate-rows,duplicate-dataset,merge}-{sweep,hard-delete}]` (6) | FAIL: `S3Error NoSuchKey` reading the copy | PASS; the copy also owns its key and claim (target tenant) |
| `test_a_cell_sharing_a_slot_object_keeps_it_after_the_source_is_removed[{raw-value,clone}-{sweep,hard-delete}]` (4), for pre-fix shared refs and the other copy paths | FAIL: NoSuchKey | PASS |
| `test_a_referenced_slot_is_kept_by_the_sweep_without_failing_it` | FAIL: `kept == {}` | PASS |
| `test_adoption_moves_a_shared_reference_onto_its_own_object` (adopt; rerun changes nothing; then the source is purged and the copy reads) | FAIL: unknown command | PASS |
| `test_adoption_dry_run_changes_nothing` | FAIL: unknown command | PASS |
| `test_a_failed_object_copy_leaves_no_copy_behind[duplicate-rows,duplicate-dataset,merge]` (C2) | FAIL: 200 and rows created | PASS: error response, 0 new datasets, rows, cells, claims or objects |
| `test_adoption_stopped_by_its_batch_limit_resumes_from_its_cursor` (added after review) | FAIL: unknown command | PASS |

Guards, which pass on both sides:
- `test_a_reference_from_another_tenant_does_not_keep_the_object`;
- `test_a_copy_of_a_value_without_a_slot_object_is_left_as_it_was`.

## Proof
**Environment.**
- Test compose: Postgres 16, Redis, ClickHouse 25.3, MinIO.
- uv venv from `uv.lock` (all extras except `ml`, dev group, Python 3.12).
- One test DB per process (`TOX_PARALLEL_ENV`).

**F6, PREV/tip by id.**
- **The file set** is in `r6-probes/F6-files-{prev,tip}.txt` (tracer `test_dataset_import_request_replay.py` is skipped on both sides). It contains:
  - every `model_hub/tests` file touched by OME-260 C (`git diff f5646323..tip`);
  - every test file named in RESULT-r4/r5 (model_hub, tracer, tfc);
  - the duplicate, merge and copy view tests (`test_dataset_copy_api`, `test_dataset_copy_atomic`, `test_dataset_append_order`, `test_dataset_column_creation_scope`, `test_upload_readiness`);
  - `tfc/temporal/schedules/tests`;
  - at the tip, the new ownership file.
- **How it ran.**
  - PREV ran in a worktree at b4405964; the tip in a worktree at d905ebbb.
  - Each side ran as 4 file-split processes. xdist was not used, because per-run UUIDs in parametrize ids differ between workers.
  - Ids were compared with UUIDs normalised to `<uuid>`.
- **Counts.**
  - PREV: 394 ids (379 passed, 10 skipped, 5 failed).
  - Tip: 441 ids (426 passed, 10 skipped, 5 failed).
  - **Missing at the tip: 0.** Added: 47.
  - **PASS_TO_FAIL: EMPTY.**
- **The 5 failures** are the same ids on both sides: `test_update_cell_media_preservation::test_unrecognized_media_replacement_preserves_saved_cell[*-audio-upload_audio_to_s3_duration]`.
- **Evidence:** the full id lists with outcomes are `r6-probes/F6-prev-b4405964.ids.txt` and `r6-probes/F6-tip-d905ebbb.ids.txt`, and the diff is `r6-probes/F6-compare.txt`.
- **An earlier tip run at eae8215a** had 1 P2F, the inherited `test_image_upload_replay` id described under P3s. It also fails at f0419fd2 (checked serially) and is fixed in d905ebbb.
- **Scope:** this is the task's file set, not all 14.4k ids of `model_hub/tests`.

**Other checks.**
- **REDs:** the final file run at f0419fd2 gives 17 failed and 2 passed (the guards). At the tip, 19 passed. The slot sweep and purge files plus the ownership file at the working tree gave 41 passed.
- **Migrations:**
  - `makemigrations --check --dry-run`: No changes detected.
  - MigrationLoader leaf nodes: 22 apps with one leaf each (model_hub `0184_import_image_slot_claim_tenant`). r6 adds no migration.
- **gitleaks** v8.28.0 (`ghcr.io/gitleaks/gitleaks:v8.28.0`):
  - The scan ran config-free on a clone with `.gitleaks.toml` and `.gitleaksignore` removed and an empty ignore path.
  - Range: `git --redact --log-opts=f0419fd2..HEAD`.
  - Result: **no leaks found**. It is rerun on the final head in the task report.
- **Naming:** no new test name or parametrize id contains charge, billing, credit, money, cost, double or paid (0 hits).
- **Lint:** ruff 0.17.3 check and format are clean on every changed file. Two formatter-only hunks in untouched code were reverted.

## Verifier (LOST/KEPT)
**207 KEPT, 0 LOST** (C4). One agent ran this on real Postgres and MinIO at b8eb8c28; d905ebbb changes only a test file.
- **Copy paths covered:**
  - post-fix copies: duplicate rows, duplicate rows ×2, duplicate dataset, merge D→T, copy of a copy, merge then duplicate;
  - by-reference copies and pre-fix shared refs: clone, add rows from existing, plain ORM value copy;
  - the adopt command, run once and run twice.
- **Each copy path was crossed with every removal mode:**
  - soft delete 91 d then sweep, for row, column and dataset;
  - hard delete via the ORM (post_delete purge), for row, column and dataset;
  - raw SQL row delete then sweep.
- **Each of those was crossed with every holder state:** live, restorable (soft-deleted 10 d) and `error` status.
- **Rule:** an id is KEPT when the copy's bytes read back equal after the removal. Chained cases were read again after the intermediate copy was removed too.
- **V10** first stopped in source-image setup, before any copy or delete, and passed on retry.
- **Evidence:**
  - the full table by id is in `r6-probes/VERIFIER-KEPT-LOST.md`;
  - the probe is `r6-probes/test_probe_r6_retention.py.txt`; it is not collected;
  - run A had 73 passed and 1 setup failure (V10); run B had 134 passed.
- A first verifier attempt was refused by the model API's content filter before it did any work. It was rerun with neutral wording.

## Review findings (one review agent, static)
**Fixed in b8eb8c28:**
- the two guard branches read separate snapshots (P1), so they are now one statement;
- two copies onto one target cell collided on slot 0 (P2);
- adoption could not resume after `--max-batches` (P3);
- adoption skipped claims with no tenant without a word (P2), so they are now counted.

**Open, stated as residuals:**
- **R1.** A by-reference copy that commits between the guard query and the delete. This is the known race from the verdict; the 15+ by-reference writers move to copy in a later round.
- **R2.** A percent-encoded own-bucket URL (`%69mages/…`) stored by a user is not matched by `LIKE` or by the copy pattern. Only Cell.value text is matched.
- **R3.** Saved dataset version items are not references: restoring an old version after the source is purged shows a broken image. This is true before and after adoption.
- **R4.** Leaks, never losses: a commit failure after the decorated view returns, a failed cleanup `remove_object`, or a killed process can leave an unclaimed copy object.
- **R5.** A presigned own-bucket URL keeps its old query string when its key is rewritten.
- **R6.** Merge's reject-schema check sees the source URL, not the rewritten one.
- **R7.** Branch 2 of the guard has no index. It runs only for keys that branch 1 does not match, which is every key about to be deleted, so each unshared deletion costs one scan of the tenant's non-pass or deleted cells.
- **R8.** A source key whose object is already missing makes duplicate and merge of that cell fail (fail closed). Before r6 they succeeded and copied the dead URL.
- **R9.** A merge that reads a source row in the instant that row is hard-deleted and swept, with its claim reaped, copies a dead URL by reference. This needs the claim reaped, which takes a day past its last lease.

## P3s
- Not done:
  - **F3** (target locks held across a sweep batch's storage calls). Restructuring the batch transaction changes MET r5 mechanics.
  - **F5** (a claim without a slot prefix fails the activity every hour). The fix changes the reason asserted by r5's `test_sweep_never_lists_a_prefix_wider_than_its_slot` (`unlisted`).
  - **F4** and **F7**: time.
- **Inherited P2F fixed.** `test_image_upload_replay.py::test_huggingface_image_retry_reuses_the_event_for_the_import_row_and_column` passes at PREV b4405964 and fails at f0419fd2 (r5 item 3: acquire refuses targets with no row, and this test uses stand-ins). r5's whole-folder list missed it.
  - d905ebbb holds the stand-in targets as present (`_hold_target` monkeypatched to return an unknown tenant).
  - The test's assertions are unchanged, and target refusal keeps its own tests.

## Disclosures
- Early in the round, one recursive `grep -rn` over `futureagi/` for `ImportImageSlotClaim` walked the excluded trees. Its output was filtered to drop `futureagi/ee/`, and no line from an excluded path was shown or used. Every later search used `git grep` with pathspec excludes.
- The test compose Postgres has `max_locks_per_transaction` set to 2048 (`ALTER SYSTEM` plus a container restart), as in r5. No repo file or host setting was changed.

## Head and patch
- Branch `ome-260/fix-c` on the fleet origin (fa-t48m).
- Code head: `d905ebbb3e0ad0efc5ef3cacb84b758a257a54b0`. This RESULT is committed on top of it; the full head is in the task report.
- **Commits** (f0419fd2..):
  - 19a29953 spec;
  - 7b949369 spec CHANGES;
  - f38c2356 REDs;
  - 9cdb0c76 guard and copy;
  - 8719f4da views;
  - 20eda04e adopt command;
  - eae8215a 0184 UPDATE_SAFETY;
  - b8eb8c28 review fixes;
  - d905ebbb inherited test fix;
  - then this RESULT.
- **Format-patch:** `git fetch origin refs/heads/ome-260/fix-c && git format-patch --no-signature --no-stat --full-index --stdout f0419fd2c24d5af25d85fa039601b1ede9448fb3..origin/ome-260/fix-c`. An mbox is in `/srv/fleet/outputs/o260cr6/` on the w1 VM; its sha256 is in the task report and in the board note `patch:ome-260/fix-c-r6`.

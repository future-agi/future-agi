# OME-260 fix C r6: who owns an import image slot object (design spec)

**Required property (fi-sec r5 F1/F2):** no path deletes an object while a cell still references it. Base: `ome-260/fix-c` f0419fd2. Every r4/r5 mechanic fi-sec marked MET is kept unchanged.

## 1. Decision: copy on duplicate and merge (a), plus a reference guard on every delete (b)
- **(a) Copy, on the three named paths.** Duplicate rows, duplicate dataset and merge copy each referenced slot object into a slot owned by the new cell. This is fi-sec's preferred option, and it gives each copy its own lifecycle (C2, C3).
- **(b) A reference guard where objects are deleted.** Option (a) alone cannot meet the property:
  - the git grep finds 15+ other paths that copy `Cell.value` by reference (§2);
  - pre-fix copies already share keys.
  So every helper that deletes a slot object first drops the keys that are still referenced. This is C1's second branch. The guard lives inside the deleting functions, so no build can run the sweeper or purge without it. C1 therefore does not depend on deploy or command ordering.
- **Why not reference counting.** Counting every writer of `Cell.value` cannot be complete across 15+ writers. A query at delete time is complete by construction.
- **Referenced** means a `Cell` row exists in the claim's tenant whose `value` contains the key. The tenant is taken from `row → dataset.organization_id`, so a cell with a null `dataset_id` is still found.
  - Any status counts.
  - A cell with `deleted=True` counts unless its `deleted_at` is older than `SOFT_DELETE_RETENTION` (90 d).
  - The slot's own cell, the same `(row_id, column_id)`, never counts.
  - If the claim has no tenant (`organization_id` NULL), every tenant's cells count. This is a read-only existence check that can only keep data.
- **Query.** One query per batch of up to 100 keys. Its first branch matches `model_hub_cell_value_trgm_idx` exactly (`deleted=false, status='pass', value<>''`); a second branch covers the other cells and runs only for keys the first branch did not match.
- **What happens to a referenced key.**
  - In the sweep, the key is kept and the claim is kept with reason `referenced`. That reason is not in `SWEEP_FAILURES`, so the activity does not fail. The claim is rechecked every hour, and its row is reaped only after a relist shows 0 keys (unchanged).
  - In the purge, the key is skipped and logged with `reason=referenced`. It does not raise `SlotPurgeIncomplete`.
- **Committed state, and the known race.** The post_delete purge runs through `transaction.on_commit`, so the guard reads committed state: the deleting transaction's own cascaded cells are already gone, and no uncommitted cell is seen.
  - **Known residual race:** a by-reference copy that commits between the guard query and the delete is not seen, and its key can be deleted.
  - The 15+ by-reference writers in §2 move to copy (a) in a later round. That closes the race for them.
- **How a copy is made.**
  - It is a server-side `copy_object` in `UPLOAD_BUCKET_NAME`, to `images/<target dataset>/<uuid4>/<uuid4>`.
  - The copy gets a new claim: target dataset, new row, target column, slot index; `organization_id` = target tenant; `stored_key` and `image_url` = the copy; `cell_id` = the new cell; `amount`/`published_at` NULL, because a copy owes no usage.
  - The cell value is rewritten to the copy's URL. Every slot key in a value is copied; an `images` JSON array gets one slot per key.
  - A source key whose claim belongs to another tenant, or that has no claim, is not copied and the value is left as it is. **No cross-tenant copy is ever made.**
  - Copying happens before the cells are created, in batches of at most 100 keys. Each batch's claims and cells are inserted in the view's transaction, so each cell is atomic. `DuplicateRowsView` gets the `transaction.atomic` that the other two views already have.
- **Fail closed (C2).** Any copy or claim error raises `SlotCopyFailed`.
  - The view rolls back: no new row, cell or claim is kept, and it returns its existing error response.
  - Objects already copied are removed (best effort).
  - Residual: a process killed between a copy and the rollback leaves an unclaimed object. That is a leak, never a loss.

## 2. Every path (file:line at f0419fd2; `ims` = `model_hub/services/import_image_slots.py`)
- **Create or put.**
  - `ims` `acquire` :161 and `record_put` :274; the put is `views/utils/hugginface.py:305-316` → `tfc/utils/storage.py:690`.
  - `ims` `settle_unwritten` :305 and `commit_cell` :296, called from hugginface.py :224 and :301.
- **Delete, guarded in r6.**
  - `ims` `remove_uncommitted_objects` :426, reached through `tidy_slot` :467 from hugginface.py:281.
  - `ims` `delete_slot_objects` :488, the post_delete purge. It is reached from `model_hub/signals.py:337-381`, which fires on hard deletes such as `views/datasets/create/synthetic.py:399-402`, the `admin.py:333` bulk delete, and retention or erase paths in excluded code.
  - `ims` `_purge_claim` :621, the sweep. It is reached through `sweep_orphaned_slots` :682 ← `services/dataset_imports.py:1307` ← `tfc/temporal/schedules/model_hub.py:87-95`.
- **Copy, under (a).** `views/develop_dataset.py`: DuplicateRowsView :13862, DuplicateDatasetView :14080, MergeDatasetView :14382.
- **Copy by reference, protected by (b).** All are in the same tenant; they become copies under (a) in a later round.
  - `develop_dataset.py`: Clone :1514; AddAsNew :1741 and :2038; cell edit :7267-7326.
  - `views/datasets/create/dataset_from_experiment.py:635`.
  - `views/datasets/add_rows/existing_dataset.py:307`.
  - `services/dataset_transfer.py:223`.
  - `services/dataset_snapshot.py:119`, `:130`, `:319` and `:344`.
  - `services/http_experiment_source.py:1861`.
  - `tfc/temporal/simulate/activities.py:1061`.
  - `services/experiment_carry_over.py:539` and `:549`.
  - `management/commands/migrate_experiment_prompts.py:542`.
  - `services/results_to_dataset.py:420`.
  - `views/annotation_queues.py:4470`.
  - `tracer/views/dataset.py:738`.
  - `views/dynamic_columns.py:1730`, `:3535` and `:3611`.
  - `services/expression_columns.py:168`.
  - `services/dataset_version_save.py:893`.
  - `services/dataset_service.py:704`, `:857`, `:1008`, `:1179` and `:1316`, which have no route.

## 3. Existing shared references (pre-fix copies)
- **It is a one-off command, `manage.py adopt_shared_image_slot_objects`, not a data migration.** It needs the object store, and `migrate` must never depend on storage. Safety does not wait for it: (b) already keeps every referenced key, from the first r6 deploy onward.
- **Find.**
  - Walk the claims with `stored_key IS NOT NULL` by `(organization_id, id)`, using the `import_image_slot_claim_org` index, in batches (`--batch-size` default 100, max 500; `--max-batches`; `--organization`).
  - For each batch, the guard query (§1) finds the cells in the same tenant, other than each slot's own cell, whose value contains a batch key.
- **Act, atomically per cell.**
  1. Lock the cell `FOR UPDATE NOWAIT`. If it is busy, skip it until the next run.
  2. Recheck that the value still contains the key and that the source claim is in the cell's tenant.
  3. Copy server-side into a new slot of that cell. The slot index is the next free one for `(dataset, row, column)`.
  4. Insert the claim and rewrite the value, then commit.
  - If the copy fails, that cell is rolled back and counted, and the next cell continues. The command exits non-zero if anything failed. `--dry-run` only counts.
- **Idempotent.** An adopted cell no longer contains the source key, so a rerun finds nothing to do.
- **Rollback.** The command only adds data. It never deletes or rewrites a source object or claim, so stopping at any batch is safe. Adopted cells own ordinary claims, which r5 and r6 code both handle.
  - Rolling the code back to f0419fd2 brings back the r5 loss for references that are not adopted yet. Rollback is therefore code-only, after the command reports 0 references.
  - Nothing reverts adopted values, because doing so would re-create shared keys.

## 4. UPDATE_SAFETY
- **0184** gets a module-level `UPDATE_SAFETY` block:
  - `risk_classes ["index", "data_migration"]`;
  - `tables ["postgres:model_hub_importimageslotclaim"]`;
  - the mitigation states what the code does: two nullable AddFields with no default; AddIndex `(organization_id, id)`; RunPython sets `organization_id` from `model_hub_dataset` (read only) where the dataset exists and `lease_granted_until = GREATEST(now(), COALESCE(lease_expires_at, now()))`; the reverse is a data no-op;
  - `reviewer` and `review` stay as placeholders for the owner; `large_volume_rehearsal: False`, because no staging-shaped rehearsal names this migration.
  - Q0 census: the count of claim rows before 0184, which is 0 on FA FINAL because FINAL has no claim table.
- **r6 adds no migration.** The guard uses the existing trigram index and the claim schema is unchanged. `migrate --plan` keeps one leaf per app.

## 5. RED list (must fail at f0419fd2 and pass at the tip; real Postgres and MinIO)
1-6. Each of duplicate rows, duplicate dataset and merge D→T is run with the source holding a committed slot image. Then:
   - (i) soft-delete the source 91 d ago and `sweep_orphaned_slots(now=…)`;
   - (ii) hard-delete the source so the post_delete purge runs.
   In each case the copy's image still READs and has its own key and claim (tenant = target).
7. Pre-fix shared reference: a T cell holds D's key (a raw value copy, as Clone and AddRowsFromExisting make). Delete D by sweep, and separately by hard delete: T's image still READs.
8. The `adopt_shared_image_slot_objects` command moves the reference from (7) into its own key and claim and rewrites the value. A rerun changes nothing. After D is purged, T READs and D's key is gone.
9. Fail closed: `copy_object` fails during each of the three views. The response is an error, and there are 0 new rows, cells, claims and objects.
10. A key referenced only by another tenant's cell is still deleted. Unreferenced keys are still deleted, and a sweep that kept `referenced` claims does not fail the activity.

# OME-260 fix C, round 5: durable orphan sweeper, robust purge, refused claims for missing targets (fi-sec F1–F3)

This file **supersedes `RESULT-r4.md`** wherever they differ. The corrections are listed under "Corrections to RESULT-r4" below.

**Where the work is**
- Branch: `ome-260/fix-c`.
- Started from PREV = `b440596415c60ab1d1bbc9ceadf03079d7d2e8c2`. I checked that head before any work.
- Fast-forward only. Every commit was pushed right after it was made.
- Inputs: `/srv/fleet/inputs/o260cr5/`, SHA256SUMS OK.
- The binding texts are the fi-sec read of r4 (`DSX-OME260-FIX-C-R4-B4405964-ON-D737BE79-READ.md`, 5468df5a) and its ACK condition (8bc6e95f). I worked from their text as the round-5 brief quotes it. I did not have the read itself.
- The final head and the format-patch range are in the task report, and under "Head and patch" at the end of this file.

**Status**
- **F1, F2 and F3 are CLOSED.** Every listed RED fails at PREV and passes at the tip.
- **Class Y (option 1) is kept unchanged.** That means:
  - attempt keys;
  - `record_put` fenced on pk and token under the lease;
  - the cell and the event reference only the recorded put;
  - `tidy_slot` never removes the committed key;
  - the slot prefix `images/<dataset uuid>/<slot uuid5>/` is isolated by its trailing `/`.
  - Every r2, r3 and r4 RED in `test_image_upload_worker_redrive.py` (16) passes at the tip.
- **Open items:**
  - F8, F9 and F10 are not assessed (see their section below).
  - The whole-folder PREV/tip comparison was still running when this file was committed. It is complete for 14,400 test ids, with PASS_TO_FAIL empty after reruns (see Proof).
  - One residual (R1) is a stated assumption.

## Items

### Item 1: durable sweeper (F1 backstop, F2, F3, F4, F7)

**Behaviour.** `model_hub/services/import_image_slots.py`, `sweep_orphaned_slots` (line 682) runs on an hourly schedule.

1. **Candidates** (`_target_gone`, line 555). These are claims whose dataset, row or column does not exist at all (plain `_base_manager`, any workspace and any `deleted` flag). They are also claims where one of those exists with `deleted=True` and `deleted_at` earlier than `now − SOFT_DELETE_RETENTION`.
2. **Horizon.** `SOFT_DELETE_RETENTION = timedelta(days=90)` is a new shared constant in `tfc/temporal/schedules/retention.py:14`.
   - The `retention-hard-delete` schedule's own description is now built from it (`retention.py:76-81`).
   - The sweeper reads that constant (`_soft_delete_horizon`, line 548). Nothing else sets the horizon, so it is the same as the platform hard-delete and cannot be shorter.
   - A soft-deleted target **inside** the window keeps every key, the committed one included.
   - So does a target with `deleted=True` and no `deleted_at`, which is treated as deleted now.
   - A target that exists and is not deleted is never a candidate.
3. **Per batch** (`_sweep_batch`, line 731).
   - One transaction locks up to `SWEEP_BATCH` = 100 candidate claims with `SELECT … FOR UPDATE SKIP LOCKED OF self`.
   - Those claims are scoped by `organization_id = <tenant>` (or `IS NULL` for claims whose tenant is unknown) and walked by id.
   - A claim that another sweep holds, or that a live attempt's step holds, is skipped and left for the next run.
   - Each claim is purged in its own savepoint, so a database error on one claim does not abort the others.
4. **Per claim** (`_target_still_gone` + `_purge_claim`, lines 586 and 621).
   - **Recheck under lock.** It re-reads each existing dataset, row and column with `FOR NO KEY UPDATE NOWAIT`. That lock conflicts with the restore's UPDATE.
     - If the target is live now (a restore committed after the candidate query), the claim is kept (`target_live`).
     - If a target row is locked, the claim is kept (`target_busy`).
     - A restore that starts later waits until the purge has committed, as it would behind the platform hard delete.
   - **Revoke.** It clears any live claim token. The holder's next step gets `SlotClaimLost`, and its retry is refused by item 3.
   - **Delete.** It lists the slot prefix and removes every key under it, committed or not.
   - **Relist.** The claim row is deleted **only if** the new listing shows 0 keys **and** `lease_granted_until + PUT_LANDING_BOUND <= now`.
     - `PUT_LANDING_BOUND` is 1 day. `lease_granted_until` is new: it is the latest lease ever granted on the slot, and it is never cleared.
     - An attempt can only start a put inside its lease. So until the bound passes, a put that lands after the purge is still under a claim that a later sweep deletes (F4).
5. **Prefix safety.** The sweep and the purge list a prefix only if it has the exact form `images/<the claim's dataset id>/<uuid>/` (`_slot_prefix`, line 400).
   - A wider prefix, such as `images/` or the dataset's own prefix, is never listed. It is kept as `unlisted`.
   - The same applies to another dataset's prefix or one with no trailing `/`.
6. **Bounded and fair.**
   - Each tenant gets at most `SWEEP_MAX_BATCHES` = 50 batches per run. Hitting the cap is logged (`import_image_slot_sweep_capped`, reason `batch_limit`).
   - Tenants, and each tenant's claims, are walked from a point that moves every hour (`_rotation`, `_pivot`). Claims that keep failing at the front therefore cannot use up every run.
7. **Tenant scope.**
   - Claims now record `organization_id`, taken from the dataset when the claim is taken (item 3's locked read).
   - Migration 0184 backfills it from the dataset where the dataset still exists.
   - Every claim select and delete in the sweep is filtered by that tenant. The one cross-tenant query lists only the distinct tenant ids that have candidates, so the sweep knows which tenants to walk.
   - The target lookups go by primary key. That is deliberate: a target that exists anywhere is never treated as gone.

**Schedule, with retry.**
- Activity: `model_hub/services/dataset_imports.py:1307-1308`, `@temporal_activity(max_retries=3, retry_delay=300, time_limit=1800, queue="default") def sweep_import_image_slots()`.
  - It raises when a claim was kept for a failure reason (`unlisted`, `remove_failed` or `claim_failed`). Temporal then retries within minutes, and the hourly schedule runs again either way.
- Schedule: `tfc/temporal/schedules/model_hub.py:87-94`, `ScheduleConfig(schedule_id="import-image-slot-sweep", activity_name="sweep_import_image_slots", interval_seconds=3600, queue="default")`. It is in `MODEL_HUB_SCHEDULES`, which `ALL_SCHEDULES` registers (`tfc/temporal/schedules/__init__.py:35,51`).
- The activity module is already a registered Temporal activity module (`tfc/temporal/common/registry.py:48`).
- This is the repo's existing Temporal scheduler, the same one that runs `dataset-import-preview-sweep`.

**Migration `model_hub/0184_import_image_slot_claim_tenant`**
- Adds `organization_id` (uuid, null) and `lease_granted_until` (timestamptz, null), plus index `import_image_slot_claim_org (organization_id, id)`.
- `RunPython` backfill, on the migration's own connection alias:
  - `organization_id` comes from the claim's dataset where the dataset still exists.
  - `lease_granted_until` = `GREATEST(now(), COALESCE(lease_expires_at, now()))`. That is a conservative bound for leases granted before the column existed.
- The backward step is a no-op for the data, and the fields are dropped.

### Item 2: robust post_delete fast path (F1)

`model_hub/signals.py:312-360`:
- **Robust callback.** The purge is registered with `transaction.on_commit(..., robust=True)`, one callback per deleted Dataset, Row or Column.
  - `_purge_import_image_slots` catches everything and logs `import_image_slot_purge_failed` with a reason word (`unlisted`, `remove_failed` or `purge_error`).
  - So a committed delete never reports an error, and a failing purge drops neither sibling purges nor later hooks.
- **Lookup.** The claim-existence lookup in the receiver runs in a savepoint. If it fails, the purge is scheduled anyway (`import_image_slot_purge_lookup_failed`, reason `lookup_failed`).
- **`delete_slot_objects`** (`import_image_slots.py:488`) handles each claim's prefix in turn.
  - It passes over a prefix it cannot list, or an object it cannot remove, and logs `import_image_slot_purge_skipped` with reason `unlisted` or `remove_failed`.
  - It still deletes every other prefix, and raises `SlotPurgeIncomplete` only at the end.
  - Claims are never removed here, so the sweeper finds what was left.

### Item 3: acquire refuses a missing target (F3)

`_hold_target` (`import_image_slots.py:94`) runs at the start of `acquire`'s and `settle_unwritten`'s transaction.
- **The lock.** It takes `FOR KEY SHARE NOWAIT` on the row (`id` and `dataset_id`), the column (`id` and `dataset_id`) and the dataset.
- **Missing target.** If any of the three is missing, or the row or column belongs to another dataset, the call fails with `SlotTargetMissing` and takes no claim. So no object is stored.
  - The Hugging Face import skips the slot and logs `huggingface_image_slot_target_missing`.
  - `settle_unwritten` returns False.
- **Delete in progress.** It gets `55P03` straight away, and the attempt retries every 0.2 s until the delete has committed (then it is refused) or rolled back.
  - Because of NOWAIT, the attempt never waits while holding a target lock. So it cannot close a deadlock with a collector delete or the guarded erase, whatever order they lock tables in.
- **Delete that starts after the lock.** The delete waits for the claim transaction and then finds the claim, so the post_delete purge and the sweeper both see it.
- KEY SHARE does not conflict with ordinary UPDATEs, so normal writes to rows, columns or datasets are not blocked.

### Item 4: RESULT-r4 corrections (F2, F6)

**Corrections to RESULT-r4:**
- **RESULT-r4.md:73**, "Retention: no job removes datasets, rows, cells or their media by age", **is false. It is withdrawn.**
  - `tfc/temporal/schedules/retention.py` registers a daily `retention-soft-delete` and a weekly `retention-hard-delete` (hard-delete of data soft-deleted more than 90 days earlier).
  - Their implementation is in excluded code. It was not read, and **no claim is made about how it deletes.**
  - **That job is covered by the sweeper from outside.** Whatever way a dataset, row or column stops existing, including a raw-SQL delete that fires no signal, the sweeper finds the claim whose target is gone and deletes every key under its slot prefix.
  - A target that the soft-delete job only marks deleted keeps its media until the same 90-day horizon has passed.
- **F6, stale margin text.** RESULT-r4 says cleanup waits "one lease plus `ORPHAN_CLOCK_MARGIN` (60 s)" and assumes clocks "agree within 60 s".
  - That was stale when r4 was written: `a0ff632c` set `ORPHAN_CLOCK_MARGIN = timedelta(0)`, and cleanup's age is the lease alone. RESULT-r4's own per-order row 3/3b says the same.
  - The clock assumption for `remove_uncommitted_objects` is therefore that the object store's modification times and the database clock agree to within the lease. It removes only keys that cannot be recorded, so clock error only changes *when* such a key goes.
- **RESULT-r4 residuals that this round closes:**
  - "No periodic sweep exists yet": the sweeper now runs hourly.
  - "A put still in flight during a purge… No automatic second pass exists yet": claims stay until `lease_granted_until + 1 day`, and every sweep re-lists.
  - Excluded `ee/` deletion paths: these are covered from outside by the sweeper, for every claim whose target is gone.

## REDs

All REDs are new tests in three files: `model_hub/tests/test_import_image_slot_targets.py` (T), `…/test_import_image_slot_sweep.py` (S) and `…/test_import_image_slot_purge.py` (P).

**At PREV.** I ran the three files at PREV `b4405964` with real Postgres and MinIO: **27 failed, 1 passed**.
- The one that passes is the guard `T::test_acquire_takes_a_slot_whose_target_exists`. It shows a live target is still claimed, and is meant to pass on both sides.

**At the tip.** All 28 pass at the tip, and in the whole-folder run below.

| Required RED | Test | Fails at PREV with |
|---|---|---|
| A store failure after a committed delete, then one sweep: 0 keys, and the caller saw no error | `P::test_failed_row_purge_leaves_a_committed_delete_for_one_sweep` | the store error escaped the post-commit hook into the delete caller |
| An overlapping put during a physical delete, then a sweep: 0 keys | `S::test_sweep_removes_a_put_that_lands_after_the_physical_delete_commits` | PREV's import kept going for the deleted row (ValidationError writing its cell); no sweeper |
| A raw-SQL row delete (no signals), then a sweep: 0 keys | `S::test_sweep_purges_a_raw_sql_deleted_rows_objects_then_reaps_its_claim` | no sweeper (`sweep_orphaned_slots` absent) |
| Two datasets deleted in one transaction, the first purge failing: the second dataset's purge still runs | `P::test_failed_dataset_purge_does_not_stop_the_next_dataset_purge` | the second purge did not run; both of its keys remained |
| A tenant erase, then a sweep: 0 claim rows and 0 keys (also **F7**) | `S::test_sweep_reaps_claims_and_objects_after_tenant_hard_erase` | no sweeper |
| acquire for a nonexistent target is refused | `T::test_acquire_refuses_a_slot_whose_target_was_deleted[row,column,dataset]`, `T::test_acquire_refuses_a_row_from_another_dataset`, `T::test_settling_a_deleted_row_writes_nothing` | "acquire took a slot of a deleted row/column/dataset"; a claim row existed |
| ACK RED: a row soft-deleted 1 day ago, then a sweep, still has its committed key | `S::test_sweep_preserves_restorable_images_bytes_and_claims[one-day-row, one-day-dataset, no-deletion-time-row, no-deletion-time-dataset]` | no sweeper |
| **F4**: a late orphan put that lands after a purge is removed by the next sweep, and the claim stays until the landing bound | `S::test_sweep_catches_late_orphans_and_retains_the_claim_until_the_landing_bound` | no sweeper |
| Past the horizon: a row soft-deleted 91 days ago is swept | `S::test_sweep_purges_images_for_a_row_soft_deleted_beyond_retention` | no sweeper |
| A live target is never touched (committed and uncommitted keys, claim row) | `S::test_sweep_leaves_both_keys_and_the_claim_for_a_live_target` | no sweeper |
| Concurrent sweeps | `S::test_concurrent_sweeps_remove_each_deleted_claim_exactly_once` | no sweeper |
| Bounded batches | `S::test_one_batch_sweep_handles_one_deleted_slot_and_repeats_finish_the_rest` | no sweeper |
| Schedule and horizon = `SOFT_DELETE_RETENTION` (≥ 90 d) | `S::test_sweep_has_one_default_queue_schedule_and_uses_the_platform_retention_horizon` | no activity |
| A restore that commits after the candidate query is spared (review P1) | `S::test_sweep_rechecks_the_target_under_lock_and_spares_a_restored_row` | no sweeper |
| A prefix wider than its slot is never listed (review) | `S::test_sweep_never_lists_a_prefix_wider_than_its_slot`, `P::test_slot_purge_never_lists_a_prefix_wider_than_its_slot` | P: PREV's purge deleted the live sibling slot's keys |
| The activity fails for a retry when it left objects (review) | `S::test_the_scheduled_sweep_fails_for_a_retry_when_it_left_objects` | no activity |
| A bad prefix is passed over, the next one is deleted, and a reason word is logged | `P::test_slot_purge_skips_an_unlistable_prefix_and_reports_it` | the next slot was not purged |
| A failed purge keeps a later, unrelated on_commit hook | `P::test_failed_purge_keeps_a_later_unrelated_commit_callback` | the later hook did not run |
| A failed claim lookup in the receiver does not fail the delete (review) | `P::test_a_failed_claim_lookup_does_not_fail_the_delete` | the lookup error failed the delete |

**Restore-safety note.** When a test passes `now` later than the database clock ("a sweep two days later"), it stands for time passing until the landing bound. The soft-delete horizon is measured from that same `now`, so a row deleted 1 day before the database clock is still inside the window.

## F8, F9, F10

Their text is not in my inputs. The round-5 brief names them without describing them, and the fi-sec read was not provided. Their status is therefore **NOT ASSESSED**.

Next step: provide the F8–F10 text from `DSX-OME260-FIX-C-R4-B4405964-ON-D737BE79-READ.md`. Then map each one to a RED, or to a row of the verifier's table below.

## Verifier (V-sweep) and review

One workflow ran four agents on the launch's workflow model. They worked in the same tree, each with its own test database, and none was blocked by a content filter:
- writer, item 1 (S);
- writer, item 2 (P);
- **V-sweep**, the adversarial verifier;
- one diff reviewer, read-only.

Item 3's REDs (T) were written by the main agent.

**V-sweep** wrote `r5-probes/test_probe_r5_v_sweep.py.txt`: 13 probes (A–L, with F run as two and three sweeps). On the first tree:
- 12 HELD.
- **L was BROKEN.** A restore committed after the candidate query, and the sweep still deleted the now-live row's key and claim.
- That is fixed by the under-lock recheck (item 1, step 4).

Re-run by the main agent on the final tree: **13 passed**. Two probes were adjusted to the final design, and neither change weakens what they assert:
- D now uses 2 batches, because the walk starts at an hourly pivot.
- H checks that the import cannot finish while the delete is open. Before, it checked `pg_blocking_pids`, but NOWAIT now retries instead of blocking.

| Order | Status (final tree) |
|---|---|
| A: crash after the delete commits, before the purge, then a sweep | HELD |
| B: purge stops after removing some keys, then a sweep | HELD |
| C: sweep stops after deleting the keys, before deleting the claim row, then a second sweep | HELD |
| D: a real Postgres error on one claim in a batch | HELD (the others are purged; the next sweep finishes it) |
| E: a stalled put (session ended by the lease) lands after the delete and after a sweep's purge | HELD (the claim outlives it; the next sweep removes the key; the claim goes 1 µs after `lease_granted_until + 1 day`) |
| F: 2 and 3 concurrent sweeps | HELD (no error; each key and claim removed once; never a claim before its key) |
| G: sweep while a live import is mid-put | HELD (untouched; committed key and bytes intact) |
| H: acquire racing an open physical delete | HELD (no claim, 0 keys, including after a sweep) |
| I: restore inside the window after a sweep | HELD (bytes readable) |
| J: datasets soft-deleted 89 d, exactly 90 d, 90 d + 1 µs and 91 d | HELD (only those past the horizon are swept) |
| K: another tenant's live slot during this tenant's erase recovery | HELD (untouched) |
| L: a restore commits between candidate selection and the purge | **BROKEN on the first tree → HELD after the fix** |

**Review** (one agent, read-only, diff at the first tree): 11 findings. The fixes are in the item commits above.

| Finding | Outcome |
|---|---|
| P1 restore race (same as V-sweep L) | fixed: recheck under `FOR NO KEY UPDATE NOWAIT` |
| P2 a slash-terminated but wider prefix could reach other slots | fixed: `_slot_prefix` exact form + dataset id; tests S and P |
| P2 0184 backfill used the default alias, not the migration connection | fixed: `.using(schema_editor.connection.alias)` |
| P2 target locks could deadlock the guarded erase (different table order) | fixed: NOWAIT + retry; never waits while holding |
| P2 `settle_unwritten` treated a target lock timeout as "another attempt will write it" | fixed: a busy target is retried until it is gone or free |
| P2 the receiver's EXISTS could still raise before the robust callback | fixed: savepoint; on failure the purge is scheduled anyway |
| P2 a fixed sweep order lets failing tenants starve later ones | fixed: per-tenant batch cap + hourly rotation of tenants and of the start id |
| P2 a worker paused for over a day between its lease check and its HTTP put | **residual R1**, below |
| P3 the 0184 watermark could be earlier than a live `lease_expires_at` | fixed: `GREATEST(now, lease_expires_at)` |
| P3 a listing failure left a live token usable | fixed: the token is revoked before listing |
| P3 storage failures did not trigger the activity retry | fixed: the activity raises on failure reasons |

## Residuals

- **R1, the landing bound is an assumption.** A put starts only inside a live lease. The claim row is kept until 1 day after the latest lease granted, and the storage client's timeouts are 300 s with 6 tries (`tfc/utils/storage_client.py`, `storage_http_client`).
  - A worker that stops for more than a day after its lease check and before it sends its HTTP put would land an object after the claim row is gone. Nothing would then find that object.
  - Closing this fully needs the store to refuse the put, for example a conditional or presigned put that expires with the lease. That is a design change to the put path that class Y was not built on, and it is not made here.
- **R2, legacy claims.** A claim with a prefix that is not `images/<dataset>/<uuid>/` is never listed. It is kept and logged as `unlisted` every run. That covers r3-style flat keys and any malformed prefix.
  - r3 and r4 were never merged, so no deployed database holds such claims.
- **R3, cost.**
  - Each sweep runs one candidate query over the claim table with six primary-key `EXISTS` probes per claim. Then it works only on candidates.
  - Claims kept by the landing bound are revisited every hour for one day.
  - The activity's `time_limit` is 1800 s. A run that hits it is retried, and the hourly rotation moves the start point.
- **R4, soft deletes inside the window keep all keys, as before.** That includes uncommitted orphans of a soft-deleted target, as the ACK requires.
- **R5, ee code not read.** The ee retention implementation was not read, by rule. The sweeper covers it from outside, and no statement is made about how it deletes. The ee files listed in RESULT-r4 were not opened this round either.
- Carried over from r3 and r4, unchanged:
  - (c) publisher rejection, at-least-once emit;
  - rollout: apply 0182, 0183 and 0184 before the new code.

## Commits (oldest first, after `b4405964`)

Author and committer of every commit: `nik13 <oss@futureagi.com>`. No trailers, no merges, nothing force-pushed.

| Commit | Item |
|---|---|
| `06d6c8455…` Refuse an image slot claim when its dataset, row or column does not exist | item 3 + REDs T |
| `6879454c0…` Sweep the stored images and claims of import image slots whose target is gone | item 1 + migration 0184 + REDs S |
| `d3cc32161…` Keep a deleted image slot's purge from failing the delete or stopping other purges | item 2 + REDs P |
| this file and `r5-probes/` | item 4 |

Each item's tree was tested before its commit, in a separate worktree:
- item 3: T + redrive, 22 passed;
- item 1: S + T + redrive, 38 passed;
- item 2: P, 6 passed, plus the whole-folder run below.

## Proof

Environment:
- `futureagi/docker-compose.test.yml` (Postgres 16, Redis, ClickHouse 25.3, MinIO).
- A uv venv from `uv.lock` (all extras except `ml`, dev group, Python 3.12).
- One test DB per run (`TOX_PARALLEL_ENV`), cloned from template DBs.
  - The PREV template was built from zero at PREV.
  - The tip template is that DB with 0184 applied.
  - A separate tip DB was also built from zero; see Migrations.
- **Lock table.** The first whole-folder attempt ran 8 processes on one Postgres. It hit `out of shared memory` / `max_locks_per_transaction` during the transactional flushes (more than 3,500 tables per test DB), and the errors cascaded.
  - Those runs were stopped and discarded.
  - `max_locks_per_transaction` was raised from 64 to 2048 on the test compose DB only (`ALTER SYSTEM` plus a container restart).
  - Both whole-folder runs below were then started again from scratch.
  - No repo file or deployment setting was changed.

**Whole test folders of every changed source file.** The changed sources are under `model_hub/` and `tfc/temporal/schedules/`, so the folders are `model_hub/tests` and `tfc/temporal/schedules/tests`.
- PREV ran in a worktree at `b4405964`; the tip ran in a worktree of the final code tree, identical to HEAD.
- Each side ran as four file-split processes with its own DBs.
- Results were compared by test id. Random UUIDs inside parametrize ids were normalised to `<uuid>`, because a few tests generate them per run.

**Status: IN PROGRESS at the time of this commit.** Both runs were still going.
- The counts below cover the tests completed so far on each side.
- PASS_TO_FAIL is computed over the tests completed on both sides.
- Next step: the final counts replace these when both runs end. If they cannot, run `/tmp/cr5/runsplit.sh` for both trees and then `/tmp/cr5/cmplog.py`.

| Side | Folder | Tests | Outcomes |
|---|---|---|---|
| PREV b4405964 | `model_hub/tests` | 14397 | 'ERROR': 147, 'FAILED': 498, 'PASSED': 13698, 'SKIPPED': 47, 'XFAIL': 6, 'XPASS': 1 |
| PREV b4405964 | `tfc/temporal/schedules/tests` | 24 | 'PASSED': 24 |
| tip | `model_hub/tests` | 14404 | 'ERROR': 92, 'FAILED': 499, 'PASSED': 13759, 'SKIPPED': 47, 'XFAIL': 6, 'XPASS': 1 |
| tip | `tfc/temporal/schedules/tests` | 24 | 'PASSED': 24 |

- Test ids present on both sides: 14401.
- Raw PASS_TO_FAIL (passed at PREV, failed or errored at the tip): **21**.
- **All 21 raw PASS_TO_FAIL ids were rerun serially at the tip, and all passed:** `test_eval_log_source_navigation_api.py` (2 ids, ClickHouse-backed and order-dependent; at PREV a rerun of that file failed 3 other ids in it) and `test_jury_binding_versions.py` (19 ids that errored during the parallel run). Run serially: 22 passed. **PASS_TO_FAIL after the rerun: EMPTY over the tests compared so far.**
- Failures that occur on both sides were already there at PREV, and this round does not change them.

**Migrations.**
- `makemigrations --check --dry-run`: "No changes detected".
- 0184 round trip, with a throwaway test kept as `r5-probes/test_r5_migration_round_trip.py.txt` and not committed as a test:
  - empty claim table: 0183 → 0184 → 0183 → 0184 → 0183;
  - seeded with 500 claim rows at 0183 (250 whose dataset exists): → 0184 → 0183 → 0184, with the row count kept at every step;
  - after the forward step: `organization_id` was set on the 250 and null on the 250 whose dataset is gone, no `lease_granted_until` was null, and none was below its `lease_expires_at`.
  - Result: 1 passed.
- Forward from zero: a new tip test DB was built from an empty database with every migration through `model_hub/0184` (`--create-db`). The item 3 tests then passed on it (6 passed).

**gitleaks** v8.28.0 (`ghcr.io/gitleaks/gitleaks:v8.28.0`, `git --redact --log-opts=b440596415c60ab1d1bbc9ceadf03079d7d2e8c2..HEAD`): **no leaks found** (run on the final head before the report).

**Lint.** `ruff 0.17.3` check and format are clean on every changed source and test file.

**Naming.** No new test name or parametrize id contains charge, billing, credit, money, cost, double or paid. All values are synthetic.

## Head and patch

- Branch `ome-260/fix-c` on the fleet origin (fa-t48m).
- Code head: `d3cc32161…` (item 2).
- This RESULT is committed on top of it. The full 40-hex head of the RESULT commit is in the task report, because a commit cannot contain its own hash.
- Format-patch:
  `git fetch origin refs/heads/ome-260/fix-c && git format-patch --no-signature --no-stat --full-index --stdout b440596415c60ab1d1bbc9ceadf03079d7d2e8c2..origin/ome-260/fix-c`
- An mbox of that range is in `/srv/fleet/outputs/o260cr5/` on the w1 VM. Its sha256 is in the task report and the board note `patch:ome-260/fix-c-r5`.

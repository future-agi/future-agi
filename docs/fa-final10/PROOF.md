# FA FINAL10 composition proof

- Composed head proven: `fa/final10` = `5b5eeb7725af90117ea67b740633e98dbeb46fb3` (F10), from bundle `fa-final10-5b5eeb77.bundle` (SHA256SUMS verified).
- Base arm: F7 = `158d0600c1c86b5d432725fad7c3a31c8637274a`, an ancestor of F10. F7..F10: 105 commits, 83 files.
- `fa/final10-proven`: F10 + one fix commit `7bde229b8901797fc37ed8d3a602fd94e30c8011` (test-only filing, see below) + this document.

## 1. Migrations

All checks ran on F10 against an empty PostgreSQL 16 database, with ClickHouse 25.3 carrying `futureagi/.ci/clickhouse-storage-policy.xml`.

| check | result |
|---|---|
| `manage.py makemigrations --check --dry-run` | exit 0, "No changes detected", before the migrate and again after the full migrate had completed. |
| Leaves (`MigrationLoader.graph.leaf_nodes()`, `detect_conflicts()`) | 22 apps, exactly ONE leaf each, conflicts `{}`. The leaves are model_hub `0184_import_image_slot_claim_tenant`, tracer `0160_dataset_import_request`, accounts `0051_orgapikey_scope_evaluations_run` and simulate `0112_merge_public_v1591`. At F7 every app also has one leaf (model_hub `0181_version_evaluations`, tracer `0158_merge_public_v1591`). |
| `manage.py migrate --plan` (empty DB) | exit 0, 990 migrations. The order is accounts 0051 … model_hub 0181 → 0182 → 0183 → 0184 … tracer 0158 → 0159 → 0160. |
| full `manage.py migrate` from empty | All 990 applied (`-v 2` log), including model_hub 0182/0183/0184 and tracer 0159/0160. 990 rows in `django_migrations` afterwards. (An earlier attempt was killed by me and is discarded.) |
| `manage.py migrate --check` after it | exit 0 |

**Merge migrations added: none.** OME-260 C's model_hub 0182–0184 sit on top of F7's 0181. Its tracer 0159/0160 sit on top of F7's 0158 (plus model_hub 0181 and accounts 0051). That leaves no second leaf to merge.

`scripts/check_update_safety.py --static`:
- **F10 vs F7:** exit 1, on model_hub 0184 only. Its UPDATE_SAFETY has a placeholder reviewer and review, and `large_volume_rehearsal=False`. OME-260 C left this on purpose for the owner (docs/ome260/fix-c/RESULT-r6.md, row 5).
- **F7 vs FINAL:** also exit 1 ("existing migration changed"), from the OME-194 fill. That is the open item in #19267.

Neither is a composition defect.

## 2. Tests, one file per run, F7 vs tip

Environment:
- PostgreSQL 16 with one container per runner slot (selected by `PG_PORT`), Redis 7, and ClickHouse 25.3 (`CH_PORT`, `CH25_HTTP_PORT`).
- S3/MinIO is `moto_server`, because no MinIO image or binary could be downloaded on this VM. It is reached through `S3_ENDPOINT` and `MINIO_ENDPOINT`.
- Node 22.18.0 and Vitest 3.2.3, with the frozen yarn lock and scripts disabled.
- Every file ran in its own pytest or vitest process. Backend runs had a 600 s cap (1500 s in the first pass) and frontend runs a 600 s cap.
- The VM was CPU-saturated: load 12–17 on 8 cores.

Counts are total/passed/failed (failed includes errors)/skipped.

| suite | files in list | F7 | tip | files NOT RUN on an arm (coverage gap) | P2F by id | ids missing at tip | failures in files added in range |
|---|---|---|---|---|---|---|---|
| backend pytest, core (touched by F7..F10 + migration/inventory/census guards) | 25 | 9 run: 174/173/1/0, load-fail 0, timeout 0 | 25 run: 327/326/1/0, load-fail 0, timeout 0 | 0 | 0 | 0 | 0 |
| backend pytest, extended (tests importing changed modules) | 153 | 80 run: 2010/2003/6/1, load-fail 0, timeout 6 | 68 run: 1517/1512/4/1, load-fail 0, timeout 5 | 88 | 0 | 0 | 0 |
| frontend vitest, core (touched tests, task-compare, tests reaching workspaceModel.js) | 52 | 50 run: 482/475/6/1, load-fail 0, timeout 0 | 52 run: 495/492/2/1, load-fail 0, timeout 0 | 0 | 1 | 0 | 0 |
| frontend vitest, extended (launch, gateway/mcp, experiment-detail) | 434 | 279 run: 2701/2695/6/0, load-fail 0, timeout 0 | 278 run: 2685/2679/6/0, load-fail 0, timeout 0 | 156 | 0 | 0 | 0 |

Notes:
- **Core suites are complete on both arms.** Every in-range file that is absent at F7 is ABSENT there, and its tip result is shown.
- **Extended suites are partial.** They are my additions beyond the task's minimum, and the 150-minute limit stopped them. The NOT RUN column counts their files; per-file tables are in `perfile-*.md`.
- **Frontend changes in the range:** the only non-test file is `frontend/src/sections/task-compare/workspaceModel.js`. git grep shows it is imported only by task-compare and by `develop-detail/ExperimentTabClassic/OtherExperimentsGroup.jsx`. Every test that reaches those modules is in the core frontend suite: 16 tests outside the named folders, plus the 8 test files of `develop-detail/ExperimentTabClassic/__tests__`, which render `OtherExperimentsGroup`.
- **Proof-count rule:**
  - No core suite file has 0 tests or a collect error.
  - Timeouts (600 s cap, CPU-starved) are counted as FAIL, never as "NEW 0". On both arms: `accounts/tests/test_demo_seed_recovery.py`, `accounts/tests/test_upgrade_gives_an_organization_its_default_workspace.py`, `accounts/tests/test_upgrade_gives_signed_in_people_an_organization_membership.py`, `tracer/tests/test_monitor_provider_threshold_conversion.py` and `tracer/tests/test_replica_recalculate_task_result.py`. On F7 only, with the tip NOT RUN: `agentcc/tests/test_auto_reload_intent_migration.py`. All are extended-suite files and none are touched by the range.
  - Drift:
    - No file run on both arms has a total more than 10% below F7.
    - The one suite-level drop, backend extended (2010 → 1517, −24.5%), is coverage only: different files reached each arm before the cutoff. The 65 files run on both arms report 1,496 tests on each arm.
  - "load-fail" in the table counts only non-timeout load failures. Timed-out files are listed separately, also count as FAIL runs, and are not included in the failed-test numbers.

### P2F by id at the tip

- fe-core: frontend/src/sections/task-compare/__tests__/r5r-mixed-compare-lanes.test.jsx :: can hide and restore a lane in sdk compare -> failed

- **`frontend/.../task-compare/__tests__/r5r-mixed-compare-lanes.test.jsx :: can hide and restore a lane in sdk compare`** is the one raw P2F by id. I class it as **unstable on both arms, not attributable to the composition**:
  - On a rerun of that file on each arm, F7 also failed this id ("Unable to find role=button 'Actions for Run 2'").
  - The tip rerun failed it again at a later assertion, plus the exec-lane variant.
  - Each arm failed 2 of 7, and the set of failing ids changes between runs.
  - The test file is unchanged in F7..F10; the only changed module on its path is `workspaceModel.js` (OME-990's partial label).
  - **Open item:** a quiet-host rerun at both arms is needed before this can be called a flake with certainty.
- **Fixed P2F (composition):** `futureagi/tracer/tests/test_simulation_reader_inventory.py`. It is FINAL's span-reader inventory guard and is unchanged in F7..F10.
  - At F7 it passes 25/25. At F10 `5b5eeb77` it failed 23/2:
    - `test_no_postgres_row_names_a_hidden_project_after_a_simulated_run`: the new plain project id `tracer.DatasetImportRequest.project_id` is not pinned in `SOFT_PROJECT_COLUMNS`.
    - `test_every_spans_reading_function_is_filed`: four OME-260 C functions in `model_hub/services/import_image_slots.py` match the guard's `FROM {...}` template regex: `_adopt`, `_cells_referencing`, `_hold_target` and `_target_still_gone`.
  - The cause is that OME-260 C's new code arrived under FINAL's guard. It is a filing gap, not a behaviour conflict.
  - Commit `7bde229b` files the four functions as NO_SPAN_TABLE. Their templates are over model_hub Dataset/Row/Column/Cell/ImportImageSlotClaim. It also pins `DatasetImportRequest.project_id`, which is written only by the authorized import view through `Project.no_workspace_objects`, a manager that excludes the hidden simulation project.
  - One proposer and two independent adversarial verifiers (classification, mechanics) agreed, with refuted=false from both.
  - At `7bde229b` the file passes 25/25, and that result is the tip row above. The 5b5eeb77 run is kept in the proof scratch.
- **`futureagi/accounts/tests/test_hard_erase_sql_source.py::SQLSourceGuard::test_repository_has_zero_unclassified_candidates`** fails on **both** arms (F→F, not P2F).
  - F7 lists 7 unclassified sites: agentcc `test_migration_0056_reads_back.py` and `tests/qual_fa_migrations/test_step4_refusal.py`.
  - The tip adds 3 more from OME-260 C alone: `model_hub/services/import_image_slots.py:1157` and `model_hub/tests/test_import_image_slot_sweep.py:88/:92`, all "dynamic mutation target is unresolved".
  - A verifier confirmed each site fails the F7 scanner in the commit that adds it, so the cause is not the composition. Reported for OME-260 C, not fixed here.

## 3. Static checks

- **compileall:** 45 changed .py files, exit 0, 0 errors (bytecode written outside the repo).
- **eslint:** run with the repo config on the 5 changed frontend files.
  - Tip: 0 errors, 0 warnings.
  - F7: 0 errors on the 3 pre-existing files.
- **gitleaks:** version 8.30.1, release checksum verified=true.
  - It ran config-free on a bare clone over 158d0600..5b5eeb77, because the repo tracks `.gitleaks.toml`: 105 commits, **0 leaks**.
  - The fix and doc commits on `fa/final10-proven` add no secrets. A second identical scan over 158d0600..eecb18bf (107 commits) found 0 leaks.
- **Identity:** 158d0600..5b5eeb77 has 105 commits. 0 have an author or committer other than `nik13 <oss@futureagi.com>`, and 0 carry trailers. The two commits on `fa/final10-proven` are nik13 as both author and committer, with no trailers.

## 4. Composition review (3 lenses, findings adversarially verified)

- **Shared files:** F7..F10 has 58 paths outside docs/. The lens checked 57 of them; the 58th is the generated `api_contracts/gateway/agentcc-admin.schema.json`, which only one commit touches. Every path is touched by exactly ONE composed item, so no file has hunks from two items.
- **Models and migrations:** the new schema matches the models and extends F7's leaves. Exports, signal registrations and the adoption command's imports resolve.
- **Runtime wiring:** the new Temporal schedules resolve to registered activities on the intended queues. Classic and native Task Compare lanes keep their distinct verdicts, and the chunk payload is wire-compatible.
- **Verified findings with caused_by_composition=false**, reported for OME-260 C and not fixed here:
  1. The 0184 gate placeholders (known, above).
  2. The hard-erase census sites (above).
  3. A late Hugging Face upload for a live slot can leave an orphan object key.
  4. A publisher exception for a newly stored image settles its claim as ERROR, leaving the receipt unpublished and not retried.
  5. A fi-collector retry after a billing-mode change can record a separate trace charge.

**No behaviour conflict between composed items was found.**

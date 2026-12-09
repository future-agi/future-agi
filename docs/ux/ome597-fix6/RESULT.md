# OME-597 fix 6: lens 5's 6 MAJORs

Branch `ome-597/runner-upload`, fast-forward from fix 5 `cf76ade7671d469cb7597ea8e992b24547b3d9c6` (PREV). The review is `fecc742235c47b938e96684a6659400b6956fd90:REVIEW-OME597-FIX5.md` (CHANGES_REQUIRED, 6 MAJOR). Code head: `829e24679d476fe171416e8c3bc7880bc3ae43f0`. This file is the commit after it.

- **Generators:** `frontend/src/sections/common/RunSources/snippets/{python,typescript,harness}.js`. The harness keeps reusing the shared Python blocks; fix 6 adds `PY_INPUT_IDENTITY` (shared snapshot comparison) and one shared page reader `read_items_page` for version items and run items. The rendered harness fixture `futureagi/model_hub/tests/fixtures/your_code_runner_harness.py` was regenerated in every commit that changed it (`harnessE2eFixture.test.js` checks it byte for byte).
- **Contract:** `docs/ux/ome597-fix5/CONTRACT.md` amended in `9ac7a815`: (a) the read side, (b) the harness input identity and plan completeness, (c) the row-number rule, (d) Python and the harness non-finite rule.
- **Method:** 4 lanes in their own worktrees (gpt-6.2-sol), each RED first, one commit per finding; then one adversarial verifier per lane (lens orders plus its own orders, RED overlay on PREV, weakening audit); then one bounded fix-up per lane for what the verifier reproduced. The lead cherry-picked every lane commit onto the branch (author and committer nik13), resolved the overlaps (one shared page validator; the harness uses the row-number rule; fixture regenerated) and pushed after every commit.

## Findings

| Finding                                                        | Status                                                 | Commits                                        | RED (new test file: PREV → tip, total/passed/failed)                                                                                                                                 |
| -------------------------------------------------------------- | ------------------------------------------------------ | ---------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **L5-MJ-1** harness files a try for an edited live row         | **FIXED**                                              | `280bbaf1`, `27de099a`                         | `runnerLens5Harness` MJ-1: 10/3/7 → 10/10/0; fix-up 4 more REDs (another version id, malformed version header, unchanged sparse native row, absent vs explicit null)                 |
| **L5-MJ-2** harness records a partial plan                     | **FIXED**                                              | `4a367d7c`, `a9868ebf`, `2b8ccb2f` (test data) | MJ-2: 11/4/7 → 11/11/0; fix-up 5 more REDs (truncated, omitted, duplicate, fractional plan entries; truncated pinned page under a shared label)                                      |
| **L5-MJ-3** harness `--rows failed` keyed by example only      | **FIXED**                                              | `ea36289c`, `84443294`                         | MJ-3: 6/1/5 → 6/6/0; fix-up 7 more REDs (a retried terminal try goes to a fresh run pinned to the same version, foreign later history page, fresh-run acknowledgement)               |
| **L5-MJ-4** Python non-finite scores/outputs                   | **FIXED**                                              | `7c6194b5`, `472a24c3`                         | `runnerLens5NonFinite`: 13/1/12 → 13/13/0; fix-up 22/13/9 → 22/22/0 (Decimal incl. sNaN, `array`, `dict.items()`, malformed cost, finite dict subclass control, 3 harness CLI cases) |
| **L5-MJ-5** column `n` with 0/blank over-selects               | **FIXED**                                              | `d9a590e9`, `4b456f56`                         | `runnerLens5RowNumbers`: 46/20/26 → 46/46/0; fix-up 58/52/6 → 58/58/0 (4,301-digit integers, complete piped TS refusal)                                                              |
| **L5-MJ-6** version-items pages and run-items entries trusted  | **FIXED**                                              | `87dce771`, `72be5dde`                         | `runnerLens5Reads`: 51/6/45 → 51/51/0; fix-up 84/54/30 → 84/84/0 (strict UTF-8, version id binding, UUID example ids, trial range)                                                   |
| L5-NT-4 harness pinned reader `KeyError`                       | **FIXED** (by MJ-6)                                    | `87dce771`                                     | in `runnerLens5Reads`                                                                                                                                                                |
| L5-MN-7 (third bullet) nested `-inf` aborts the harness upload | **FIXED** (by MJ-4)                                    | `7c6194b5`                                     | `runnerUploadI23` assertions now require the failed try, the other tries, record and receipt                                                                                         |
| L5-MN-6 CONTRACT incomplete                                    | **PARTLY**                                             | `9ac7a815`                                     | read side, input identity, row numbers and non-finite rule added; capture-create/run-read success rules still not written                                                            |
| L5-NT-5 no page cap                                            | **KNOWN LIMIT**                                        | —                                              | next step: a shared forward-progress rule (stop when a page repeats or offset passes a server-reported total) with a repeated-page test per runner                                   |
| L5-MN-1..5, MN-7 (1, 2), MN-8..10, NT-1..3                     | **KNOWN LIMIT** (not in this round's scope: MINOR/NIT) | —                                              | as lens 5 states each fix                                                                                                                                                            |

Verifier verdicts (one round, on the lane commits): every lane came back PARTLY with exact orders; all reproduced orders were fixed in the one fix-up pass and are in the RED counts above. The fix-up commits were not re-verified by a second adversarial round (one verification round per change). Each verifier confirmed the RED overlay (new test file fails on PREV generators, passes at the lane tip) and found no test weakening.

### Known limits introduced or left by fix 6

1. **Harness refuses runs pinned to other version formats.** The harness cannot capture, so it applies the same input rule as Python's `matches_input`: only `external-runner-v1` (with `column_order`) and `dataset-rows-v1` versions can prove an unchanged input. A run pinned to a `native-snapshot-v1`, `http-append-v1` or metadata-less version is refused before any write with `row … changed since run … was planned; start a new run`. Fail-closed, never a wrong filing. The Django e2e fixture's pinned version (`test_your_code_runner_harness_e2e.py`, made with `create_dataset_version`) now carries `{"capture": "external-runner-v1", "column_order": [...]}` for that reason. Next step: have the run-create path pin a `dataset-rows-v1` save or a capture, or teach `matches_saved_input` the native/http formats.
2. **Harness `--rows failed` now records into a fresh run** pinned to the same version with exactly the failed pairs (Django refuses to overwrite a terminal item, 409). Tested against a loopback that enforces Django's terminal-write rule, not against live Django. Next step: a two-trial case in `test_your_code_runner_harness_e2e.py` with failed/completed history.
3. **Explicit `--rows` with no planned match:** the harness refuses (`--rows did not match planned live rows: "…"`, exit 1, MJ-2's prescribed rule), while Python and TS keep "No rows to run", exit 0.
4. **Duplicate row numbers** are refused only when `--rows` is a list; absent/`all`/`failed`/`new` never select by number and are not refused.
5. **TS on Node < 21** (L5-MN-2) unchanged.

## Tests

### RunSources vitest (docker `node:22.18.0` + Python 3.11.2 + requests 2.28.1, `--network none`, one file per `vitest run`, 4 at a time)

| Arm                                            | Files | Tests | Passed | Failed | Skipped | Load/collect errors |
| ---------------------------------------------- | ----- | ----- | ------ | ------ | ------- | ------------------- |
| PREV `cf76ade7`                                | 75    | 1206  | 1204   | 0      | 2       | 0                   |
| TIP `829e24679d476fe171416e8c3bc7880bc3ae43f0` | 79    | 1411  | 1409   | 0      | 2       | 0                   |

- The 2 skips are the `FI_REPO_SCANS` opt-ins in `cliName.test.js` at both arms. No file has 0 tests; no file's count drifts below PREV (all 75 PREV files keep their counts).
- **PASS_TO_FAIL by id (file + full name): EMPTY.** No PREV id fails at the tip.
- 7 PREV ids are renamed, each because the behaviour it pinned is what a lens 5 MAJOR fixed; the replacement asserts the new rule and passes:
  - `runnerUploadI23` > `{Python,Harness} non-finite refusal controls does not upload a non-finite {array,nested object}` (4) → `{Python,Harness} non-finite output uploads a failed try instead of a non-finite …`: the other tries, record and receipt are now required (MJ-4, contract (d)).
  - `runnerFix5Loop1` > `Agent Harness shared live row selects only {failed,new} examples on a shared live row` (2) → `… selects only {failed,new} pairs on a shared live row` (MJ-3, pair-keyed history).
  - `harnessRunner.i4` > `matches failed history by the pinned example instead of the live row id` → `matches the failed try by pinned example and trial rather than live row id`: PREV expected trials 1 **and** 3 to be retried when only trial 1 had failed, which is MJ-3 itself; the tip asserts exactly trial 1, in a fresh run.
- 205 new tests, in 4 new files (total/passed/failed):

| File                                                | PREV   | TIP     |
| --------------------------------------------------- | ------ | ------- |
| `__tests__/runnerLens5Harness.execution.test.js`    | absent | 41/41/0 |
| `__tests__/runnerLens5NonFinite.execution.test.js`  | absent | 22/22/0 |
| `__tests__/runnerLens5Reads.execution.test.js`      | absent | 84/84/0 |
| `__tests__/runnerLens5RowNumbers.execution.test.js` | absent | 58/58/0 |

- An intermediate full run at `2b8ccb2f` had PASS_TO_FAIL = 5 (`snippets.test.js` > `snippets · TypeScript <5 entries> run_and_upload.ts`: a `Set<string>` read as a placeholder, then a 90-character line) and 1 new-test failure (a fake run reply without `plan_size`). `b854f36d` and `829e2467` fixed them; the table above is the run after.

### Django runner tests (`bin/test --no-services --create-db --migrations`; Postgres 16.16, Redis 7, ClickHouse 25.3 sidecar with `.ci/clickhouse-test-config.xml`; services share one container network namespace, no host namespace)

| Test id                                                                                        | PREV `cf76ade7` | TIP          |
| ---------------------------------------------------------------------------------------------- | --------------- | ------------ |
| `test_your_code_runner_upload.py::test_runner_requests_finish_a_run_listed_in_the_experiment`  | pass            | pass         |
| `…::test_another_organizations_key_sees_none_of_the_runner_requests`                           | pass            | pass         |
| `…::test_old_experiment_results_path_is_not_a_registered_route`                                | pass            | pass         |
| `test_your_code_runner_snapshot.py::test_runner_snapshot_of_one_row_is_not_the_latest_version` | pass            | pass         |
| `test_your_code_runner_harness_e2e.py::test_generated_harness_records_every_planned_try`       | pass            | pass (3.7 s) |

- PREV: 5 total / 5 passed / 0 failed (872 s). TIP: 5 / 5 / 0 (960 s). **PASS_TO_FAIL: EMPTY.**
- The tip run used the tree at `2b8ccb2f`; the two later commits change only `snippets/typescript.js` and one vitest file, so the Django inputs (generated harness fixture, backend) are identical at the code head.
- The harness e2e runs the regenerated harness program against Django's live server over real HTTP (real table, run, version-items, results and record routes). It exercises the new version-id binding, `plan_size` completeness, strict page reader and input-identity check on the real reply shapes. Its pinned version now carries `external-runner-v1` metadata (known limit 1).

### eslint

`eslint --max-warnings=0` on all 17 changed frontend files at the code head: exit 0, no output.

### Commits and gitleaks

```
git rev-list --count cf76ade7..829e2467                    -> 16
git rev-list --merges --count cf76ade7..829e2467           -> 0
git merge-base --is-ancestor cf76ade7 829e2467             -> true (fast-forward)
author|committer on all 16                                 -> nik13 <oss@futureagi.com>
%(trailers:only) on each                                   -> empty
git format-patch --stdout cf76ade7..829e2467 | wc -c       -> 274967
  sha256 1df7ac042a68a0854ecbfc32c676ec2eba54eeb15ef70973945b4c06114f2701
git diff --stat cf76ade7 829e2467 -- futureagi             -> 2 files (harness fixture, harness e2e test)
gitleaks 8.30.1 git --redact --log-opts=cf76ade7..<this commit>, docker --network none, repo read-only -> see the task result
```

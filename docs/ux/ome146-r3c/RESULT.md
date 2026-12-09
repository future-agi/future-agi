# OME-146 fix round 3, part C: rows 37, 38 and item 6

Branch `ome-146/seal-fixes-r3c`, started from 28872a99 (r2b, which has the row 35
Define Alert fix). RED proofs were run against f5646323 (fin2), and the "1440
unchanged" checks also compare against f5646323. The head sha and the commit list
are in the final report (task #17404), because a file cannot name the commit that
contains it.

## Rows

| Row | Status | Where | Test (RED at f5646323, GREEN at tip) | Shots |
|-----|--------|-------|--------------------------------------|-------|
| 37d Extract JSON Key | FIXED | `frontend/src/sections/develop-detail/AddColumn/ExtractJsonKey/ExtractJsonKey.jsx:311` (root sx `RIGHT_DRAWER_CONTENT_FITS_PHONE`), helper `frontend/src/utils/drawerLayer.js:35` | `AddColumn/__tests__/ExtractJsonKey.phone-width.test.jsx` (2 tests: form, loading skeleton) | 37d-extract-json-key-{390,1440}-light.png |
| 37c Execute code | FIXED (drawer layer) | `AddColumn/ExecuteCode/ExecuteCode.jsx:73` | `AddColumn/__tests__/ExecuteCode.phone-width.test.jsx` | 37c-execute-code-* |
| 37a Run prompt | FIXED | `RunPrompt/RunPrompt.jsx:2423` | `RunPrompt/__tests__/run-prompt-phone-width.test.jsx` | 37a-run-prompt-* |
| 37b Run evaluation | FIXED | `Evaluation/RunEvaluation.jsx:232` (paper `rightDrawerPaperWidth()`), `:58-60` (the list pane fills the drawer on a phone) | `Evaluation/__tests__/RunEvaluation.phone-width.test.jsx` | 37b-run-evaluation-*, 37b2-run-evaluation-create-eval-* |
| 37/38 compare Run evaluation | FIXED | `Evaluation/RunCompareEvaluation.jsx:299`, `:122-124` | `Evaluation/__tests__/RunCompareEvaluation.phone-width.test.jsx` | 38d2-compare-run-evaluation-drawer-* |
| 38c compare base columns (BaseColumnsDrawer) | FIXED | `develop-detail/BaseColumnsDrawer.jsx:99` (`rightDrawerPaperWidth("35%")`) | `develop-detail/__tests__/BaseColumnsDrawer.phone-width.test.jsx` | 38c-compare-base-columns-* |
| shared helper | NEW | `frontend/src/utils/drawerLayer.js:22` `rightDrawerPaperWidth`, `:35` `RIGHT_DRAWER_CONTENT_FITS_PHONE` | `utils/__tests__/rightDrawerPaperWidth.test.js` (2 tests) | - |
| 37e Run annotations | ALREADY FIXED by fin2, no change | f5646323 `Annotations/RunAnnotations.jsx` paper `min(640px, 100vw)` | fin2's `Annotations/__tests__/RunAnnotations.phone-layer.test.jsx` (no duplicate test added) | 37e-run-annotations-* |
| Evaluations drawer (common/EvaluationDrawer) | ALREADY FITS at f5646323, no change | paper `width: 640` + `maxWidth: 100vw`, temporary drawer (no border) | none added; measured | 37f-evaluations-drawer-* |
| Run experiment | ALREADY FITS at f5646323, no change | `Experiment/RunExperiment.jsx` paper `PICKER_DRAWER_WIDTH` + `maxWidth: 100vw` | fin2's `Experiment/__tests__/drawerPhoneLayer.test.jsx` | none (see limits) |
| 38d compare datasets "Run evaluation" entry | FIXED | `DevelopBar/DevelopBar.jsx:113-115, 131-137, 205` (renders `rightSection` on the tab row when compare + Data tab), `DevelopBarRightSection/CompareDataRightSection.jsx:174-192, 259` | `develop-detail/__tests__/compare-run-evaluation-entry.test.jsx` (13 tests: 9 RED at base; the 4 guard cases pass at both trees, as a guard should) | 38d-compare-data-evaluate-*, 38d1-compare-evaluate-opens-run-evaluation-* |
| Item 6 fixtures (36, 37c, 37e) | DONE | `e2e/WALK-FIXTURES.md`, `e2e/lib/code-column-fixture.ts`, `e2e/harness/code-column-fixture.spec.ts` | spec 5 tests: RED at f5646323 (module missing), 5 passed offline at tip | - |

### Root causes
- 37 (Extract JSON Key, Execute code, Run prompt): the right-anchored paper had no width of its own and sized to its content plus MUI's 1px left border. At 5a1ff720 the content was 550 px, so the paper was 551 px at x=-161. fin2 set the content to `min(550px, 100vw)`, but that still left the paper at 391 px and x=-1. Fix: on xs only, the drawer root sets the paper to `max-width: 100vw` and drops the left border. From sm up the width is unchanged and the 1px border stays.
- Run evaluation / compare Run evaluation: the paper sized to a list pane that is 35vw wide, so it was 137 px at 390. Fix: the paper is `100vw` on xs and stays `auto` from sm up. On xs the list pane grows to fill it.
- Compare base columns: paper `35%`, so it was 137 px at 390. Fix: `{ xs: 100vw, sm: 35% }`.
- 38d: `DevelopDetailView` built the compare toolbar (`CompareDataRightSection`, which holds Evaluate) and passed it to `DevelopBar` as `rightSection`. `DevelopBar` discarded it (prop renamed `_rightSection`, render commented out), and `DevelopDetailView`'s own render of it is gated on `!isCompareDataset`. So Evaluate was mounted nowhere at any width. Nothing hid it, no z-order issue, nothing disabled it. Fix: `DevelopBar` renders `rightSection` on the compare Data tab only, and it wraps onto its own line on a phone. `DevelopDetailView` itself is unchanged.

### Item 6 decisions (kept from round 2, re-checked against this tree)
- 36 Connectors: stack profile. The existing `mcp` gateway profile (`E2E_GATEWAY_PROFILE=mcp`, `bin/e2e build standalone`, `bin/e2e build mcpmock`, `bin/e2e up`) gives the fixture app "E2E Echo". The exact steps are in `e2e/WALK-FIXTURES.md`. No product setting changes, no secrets.
- 37c Execute code: a deliberate product decision (`EXECUTE_CODE_COLUMN_OFFERED = false`), so the drawer has no live entry point. The fixture `seedCodeColumn` turns one plain column of an `e2e-` dataset into a code column, so the walk can shoot the disabled "Configure Dynamic Column" door and its tooltip.
- 37e Run annotations: a retired surface with no entry point (nothing imports `AnnotationsTab`). It is not wired back. The walk re-scopes this row to Data tab > select rows > Add to queue.
- Catalog: `node scripts/flow-catalog.mjs --check` prints "FLOWS.md is current". The new harness spec does not change the FLOWS catalog, and `e2e/FLOWS.md` is untouched.

## Browser measurement (Chromium, component harness, both trees)
Paper rect at 390 (x, width):

| Screen | f5646323 | tip |
|--------|----------|-----|
| Extract JSON Key | -1, 391 | 0, 390 |
| Execute code | -1, 391 | 0, 390 |
| Run prompt | -1, 391 | 0, 390 |
| Run evaluation | 252.5, 137.5 | 0, 390 |
| compare Run evaluation | 252.5, 137.5 | 0, 390 |
| compare base columns | 253.5, 136.5 | 0, 390 |
| Run annotations | 0, 390 | 0, 390 |
| Evaluations drawer | 0, 390 | 0, 390 |
| compare Data toolbar | absent | tabs y 0-32, toolbar x 16-310 y 40-70 (own line), Evaluate x 182-273; click opens the Run evaluation paper at x 0, w 390 |

At 1440, every paper rect is identical on f5646323 and on the tip: Extract JSON Key and Execute code 889/551, Run prompt 789/651, Run evaluation and compare Run evaluation 935/505, base columns 936/504, Run annotations and the Evaluations drawer 800/640, Run experiment 633.6/806.4. On both trees the document never scrolls sideways, and no text or control sits outside 0..390 at 390. The compare toolbar at 1440 shares the tab row (x 1094-1424). The DevelopBar on the single-dataset Data tab and on the compare Summary tab has the same rects on both trees at 390 and 1440.

## Known limits / NOT FIXED (outside my files)
- Extract JSON Key, after "Test" succeeds: the 450 px "Test output" pane (`frontend/src/sections/develop-detail/AddColumn/PreviewAddColumn.jsx:59`, `width: "450px"`, a shared file that is not mine) sits beside the form inside the 390 px paper. The paper stays at x=0, and the pane scrolls inside the paper. Next step: `width: { xs: "100%", sm: "450px" }` there, with the form stacked under it on xs.
- Run evaluation "+ Create eval" on a phone: the paper stays at x 0, w 390, but the preset list (60vw) and the drawer's list pane share the width, so the text in the list pane wraps narrow (shot 37b2). The list's tab counters scroll inside the tabs strip. The sub-pane widths are in `EvaluationTypes` / `ConfiguredEvaluationType` (not my files).
- Run experiment at 390: the component harness did not mount the phone sheet (no paper within 30 s on either tree), so it was not measured at 390. It is unchanged from f5646323 (`maxWidth: 100vw` on a borderless temporary paper), and fin2's `drawerPhoneLayer.test.jsx` pins it.

## Proof (f5646323 vs tip; vitest one file per run, 2 at a time, 300 s each)
Folders: `utils/__tests__`, `common/EvaluationDrawer`, `develop-detail/__tests__`, and `develop-detail/{AddColumn, Annotations, DevelopBar, DevelopBarRightSection, Evaluation, Experiment, RunPrompt}`. Skipped by name (known pre-existing harness hang, OME-890): `RunExperiment.promptPrefillReadiness` and `runExperiment.snakeCase`.
- f5646323: 298 files; 2960 passed, 1 skipped, 1 failed (`Experiment/__tests__/http-generated-contracts.test.js` COR-05, Swagger byte hash, pre-existing).
- tip: 306 files (the 8 new test files added); 2982 passed, 1 skipped, 1 failed (the same COR-05 test). Compared by test id: PASS_TO_FAIL 0; no base test missing at the tip; 22 new tests, all passing.
- At both trees, `DevelopBarRightSection/__tests__/selection-bar-real-actions.test.jsx` exits with code 1 although all 4 of its tests pass. The cause is pre-existing and the same at both trees.
- Each new test file fails at f5646323 on its assertion (the paper's x is -1, or its width is `35%` or undefined instead of `100vw`, or there is no "Evaluate" button). The item 6 spec fails at f5646323 because its module is missing.
- ESLint (`frontend/.eslintrc.cjs`) on the 17 touched frontend files: 0 errors (2 warnings, both on lines this branch did not change: `RunEvaluation.jsx:37` and `CompareDataRightSection.jsx:60`, react-hooks/exhaustive-deps). Prettier: clean on all touched frontend and e2e files. Conflict markers: none. Banned test-title words: 0.
- gitleaks 8.21.2 `28872a99..HEAD`: no leaks.

## How the work was done
- Workflow agents (all claude-opus-5-5, high effort; none on Sonnet): 6 started.
  - These 3 finished: the harness builder, the row 38 writer, and the item 6 writer.
  - These 3 died on 429 rate limits:
    - the row 37 writer, after its edits but before committing;
    - the row 38 verifier;
    - the item 6 verifier.
  - The supervisor then said not to start Workflow runs. So the lead did the rest in-session: finished and committed row 37, ran every RED proof again at f5646323, ran every browser measurement, ran the item 6 spec offline, and did the refutation checks.

# OME-146 fix A proof (ome-146/fix-a-r1)

Arms: BASE = 44d1a2269028e7a60c72f80dc188eba9261b088f (ome-146/prewalk-r1, clean worktree), TIP = ome-146/fix-a-r1 at the head named in the RESULT. Items and their "was" scores come from the pre-walk RESULT (RESULT-o146pre-19722-r2.md, "Known limits").

For each kept item, a focused vitest failed on 44d1a226 code and passes at the item commit. An independent adversarial verifier then checked the fix (RED at base, GREEN at the commit, regressions, pinned behaviour, rules). A BLOCK got one repair round and a fresh verifier.

## Items

| item                               | area (pre-walk score)                  | commit on ome-146/fix-a-r1 | RED test (fails at 44d1a226)                                                                                | verifier verdict                            | browser score |
| ---------------------------------- | -------------------------------------- | -------------------------- | ----------------------------------------------------------------------------------------------------------- | ------------------------------------------- | ------------- |
| 1. Classic Side by side            | compare (2), MIXED one-lane counts (3) | 0731ad86                   | `task-compare/__tests__/classic-mixed-workspace.test.jsx` (6 tests; 5 fail at base)                         | BLOCK, then PASS after re-scope (see notes) | vitest only   |
| 5. Compare Summary/SDK/exec        | compare (3, 1440)                      | 0cafbc45                   | `Analysis/__tests__/ExperimentAnalysisView.desktopNamesFailures.test.jsx` (5 tests, all fail at base)       | BLOCK, then PASS after one repair           | vitest only   |
| 9b. Summary "Error 409" with Retry | incomplete evidence                    | NOT DONE: KNOWN LIMIT      | none                                                                                                        | PASS on the known-limit claim               | n/a           |
| 6. Side by side exec               | compare (3, 1440/390)                  | aa467a16                   | `task-compare/__tests__/ome146-no-trace-reason-once.test.jsx` (3 of 6 fail at base)                         | PASS                                        | vitest only   |
| 7. Side by side SDK phone          | compare (3, 390)                       | 980f6259                   | `task-compare/__tests__/ome146-phone-active-lane-height.test.jsx` (phone case fails at base)                | PASS                                        | vitest only   |
| 8. All evaluations phone           | step 38 (3, 390)                       | 31790c36                   | `EvaluationDrawer/__tests__/saved-evals-phone-row.test.jsx` (5 tests, all fail at base)                     | BLOCK, then PASS after one repair           | vitest only   |
| 2. Run prompt 03                   | run-prompt 03 (2)                      | 92bfa2a3                   | `createPrompt/__tests__/WorkbenchProvider.save-and-run.test.jsx`: 6 new slow-draft cases (all fail at base) | BLOCK, then PASS after one repair           | vitest only   |
| 4. Run prompt 02                   | run-prompt 02 (3)                      | 01a239aa                   | `Playground/__tests__/VariableValuesInline.copy.test.jsx`: 2 new cases (fail at base)                       | PASS                                        | vitest only   |
| 3. Run prompt 01                   | run-prompt 01 (3, 390)                 | 5d2bda5a                   | `createPrompt/__tests__/Playground.phone-stack.test.jsx` (the 390 case fails at base)                       | PASS                                        | vitest only   |

## Item notes

- **1 (Classic).** This applies the pre-walk patch `classic-mixed-workspace.patch` (sha256 c286a55c…, checked against SHA256SUMS). A row whose label or title is its own id, a UUID or a legacy id now shows the task name, or "Task". With no loadable lanes the body is a plain empty state. With fewer than 2 lanes, including MIXED with one visible lane, there is no step match count.
  - **First verdict, BLOCK:** in the settled all-Classic case where the task row request returns 404, no title renders. `TopBar.jsx:227` renders `tc-task-title` only when a row exists.
  - **Why the lead re-scoped:** that state shows no title at 44d1a226 too, so it is not a regression. Closing it needs `TopBar.jsx`, which is not an owned file. A stand-in row would make ExpectedCard treat empty data as real, so it is not an option.
  - **Second verdict, PASS:** a fresh verifier checked only the in-scope behaviour and regressions. RED at the parent, 6/6 at the commit. r5o, r5p, r5q, r5r and legacyCompare were green.
  - **KNOWN LIMIT:** the 404 no-row title. Next step: in `TopBar.jsx`, render "Task" with the same `tc-task-title` markup when there is no row and noExample is set, keep row=null for ExpectedCard, and add a 404 case to `classic-mixed-workspace.test.jsx`.
- **5 (Compare Summary).** On desktop the run-name cell uses `WRAP_RUN_NAME` and keeps one text node, which `ExperimentAnalysisView.names.test.jsx:224` pins (`getByText('Run A-gpt-4o-mini (#1)')`). So the full name wraps instead of ellipsizing, and the `title` attribute is kept. Observed failures lists only groups with `failed_trials > 0`, and the "failed evaluations as recorded" line shows only when one exists.
  - **First verdict, BLOCK:** the server caps groups at 50, zero-failure groups included, so the view could still say "Showing the first 50 of 52 failure groups." with nothing listed.
  - **Repair:** the capped note now reads "Showing the failed groups among the first 50 of N evaluation groups." or "No failures in the first 50 of N evaluation groups.", with 2 new tests.
  - **Re-verify, PASS:** a 12-case matrix and 38/38 on the pinned files.
- **9b. KNOWN LIMIT (SPEC).** `docs/ux/ome146-design/SPEC.md:304` (§3 A3 states, matching 409 / Compare Summary) says: "Preserve 'Error 409'/request ID when present. Primary: 'Retry', same `useRunAnalysis` key and `refetch` …". Line 47 (L-02 FIXED: "Summary shows an inline error panel with Retry and no toast") and journey rows a3/a4 (lines 545–546) also require Retry. L-40 keeps the refusal observable. So hiding the status code and Retry is not allowed. The verifier confirmed the claim.
- **6.** In `LaneHeader.jsx`, a no-trace reason that already starts with "No trace" is shown once, on desktop and on phone. Other reasons keep the "No trace · " prefix, which the ome146-phone-steps pin requires. In `storyGrid.js`, `whyLine` says "Every run passed." when no lane took a step.
- **7.** In `LanesGrid.jsx` on phones, inert (off-screen) lane cells in the header and step rows collapse to zero height, padding and border. `StepsView.jsx` gives each difference gutter the same lane-page attributes. Desktop and tablet are unchanged. `r5r-mixed-compare-lanes` "can hide and restore a lane in exec compare" flaked once under load (load average around 20). It passed 20/20 alone at both arms and in the final sweep.
- **8.** The xs row wraps, and the full name shows with `whiteSpace: normal` and `overflowWrap: anywhere`.
  - **First verdict, BLOCK:** the name reserved a flat 64 px, but the drawer's 44 px checkbox plus the 16 px icon plus the gaps need 72 px. That gave an extra first line.
  - **Repair:** reserve `calc(100% - 74px)` with a checkbox and `calc(100% - 24px)` without one.
  - **Re-verify:** PASS.
- **2.** `saveAndRun` in `WorkbenchProvider.jsx` awaits the pending draftCreation promise before `runPromptTemplate`. The button is not disabled, and the pre-walk's d9bd22fb approach is not reused. If creating the draft fails, no run is sent, and the existing save-error path reports it. The regressions use a draft slower than 4 s for both the header Run and the `SingleResult.jsx` rerun caller. They also cover a newly added compare column.
  - **First verdict, BLOCK:** pending draft entries were keyed by column index. Removing a preceding column could leave a stale pending entry, so Run hung.
  - **Repair:** pending drafts now move with their column, and a History replace drops them. 2 more tests were added.
  - **Re-verify:** PASS, 34/34.
- **4.** `VariableValuesInline.jsx` keeps the unsaved row drafts in a stable parent Map. "Missing" uses the draft for row 1 and keeps the values from later rows in `variableData`. Filling a value now updates "1 without a value" at once.
- **3.** Precheck at 44d1a226: `WorkbenchProvider.model-filter.test.jsx` is 2/1/1. "browses without saving, then saves a selection (draft=false)" fails at :210 with `expected [] to have a length of 1 but got +0`, because there is no `run_template/` request.
  - **Test update:** for a committed prompt, the case now asserts that the `add-new-draft/` payload carries the selected model: `new_prompts[0].prompt_config[0].configuration`, with model synthetic-image, output_format image and the original tools. The draft=true `run_template/` check is unchanged.
  - **Product:** `Playground.jsx` stacks the prompt over the output below the theme's md breakpoint. The desktop resizable split is unchanged.
- **F3 browser re-walk: NOT REACHED (KNOWN LIMIT).** It would have needed F1 and F2 done with 30+ minutes left, and that point was not reached. Also, on this VM `docker build` of fi-collector and agentcc-gateway fails with `failed to parse platform : "" is an invalid OS component`, because the Dockerfiles use `$BUILDPLATFORM` and need BuildKit. The backend image `futureagi/future-agi:e2esa` did build. Resume from ome-146/fix-a-r1:
  - `export DOCKER_BUILDKIT=1`
  - `docker build -t futureagi/frontend:e2esa frontend && docker build --build-arg BASE_TAG=e2esa -t futureagi/frontend:e2esa -f e2e/stack/frontend/Dockerfile .`
  - `docker build -t futureagi/fi-collector:e2esa fi-collector && docker build -t futureagi/agentcc-gateway:e2esa agentcc-gateway`. If the backend image is absent, also run the two backend builds from `bin/e2e build standalone`.
  - `bin/e2e build standalone-app`
  - `E2E_STACK=standalone bin/e2e compose up -d --no-build --wait app postgres clickhouse mock-llm webhook-sink smtp-sink`
  - `cd e2e && E2E_ARM=tip npx playwright test --project=experiments-serial flows/ome146-pre/run-prompt.spec.ts flows/experiments/ome146-compare-managed.spec.ts flows/experiments/ome146-finish-b-managed.spec.ts` (OME146_FINISH_B_WIDTHS=1440,390). Then score items 1–8 at 1440 and 390, light, against the pre-walk scoring in docs/ux/ome146-pre/WALK.md, with shots in docs/ux/ome-146/fix-a-r1/.

## Hook checks (by name, on every changed file at the tip)

Checked 19 files: check-staged-safety passed 19, failed 0; lint-staged-frontend (eslint + prettier) passed 19, failed 0. Prettier left every file unchanged. Warnings are existing react-refresh/only-export-components or react-hooks/exhaustive-deps kinds; 0 errors.

| file                                                                                                                              | check-staged-safety | lint-staged-frontend | eslint warnings |
| --------------------------------------------------------------------------------------------------------------------------------- | ------------------- | -------------------- | --------------- |
| frontend/src/sections/common/EvaluationDrawer/SavedEvalsList.jsx                                                                  | pass                | pass                 | 4               |
| frontend/src/sections/common/EvaluationDrawer/**tests**/saved-evals-phone-row.test.jsx                                            | pass                | pass                 | 0               |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/ExperimentAnalysisView.jsx                                     | pass                | pass                 | 0               |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.desktopNamesFailures.test.jsx | pass                | pass                 | 0               |
| frontend/src/sections/task-compare/LaneHeader.jsx                                                                                 | pass                | pass                 | 4               |
| frontend/src/sections/task-compare/LanesGrid.jsx                                                                                  | pass                | pass                 | 6               |
| frontend/src/sections/task-compare/StepsView.jsx                                                                                  | pass                | pass                 | 3               |
| frontend/src/sections/task-compare/TaskCompareWorkspace.jsx                                                                       | pass                | pass                 | 0               |
| frontend/src/sections/task-compare/**tests**/classic-mixed-workspace.test.jsx                                                     | pass                | pass                 | 0               |
| frontend/src/sections/task-compare/**tests**/ome146-no-trace-reason-once.test.jsx                                                 | pass                | pass                 | 0               |
| frontend/src/sections/task-compare/**tests**/ome146-phone-active-lane-height.test.jsx                                             | pass                | pass                 | 0               |
| frontend/src/sections/task-compare/storyGrid.js                                                                                   | pass                | pass                 | 0               |
| frontend/src/sections/workbench/createPrompt/Playground.jsx                                                                       | pass                | pass                 | 0               |
| frontend/src/sections/workbench/createPrompt/Playground/VariableValuesInline.jsx                                                  | pass                | pass                 | 0               |
| frontend/src/sections/workbench/createPrompt/Playground/**tests**/VariableValuesInline.copy.test.jsx                              | pass                | pass                 | 0               |
| frontend/src/sections/workbench/createPrompt/WorkbenchProvider.jsx                                                                | pass                | pass                 | 2               |
| frontend/src/sections/workbench/createPrompt/**tests**/Playground.phone-stack.test.jsx                                            | pass                | pass                 | 0               |
| frontend/src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.model-filter.test.jsx                                    | pass                | pass                 | 0               |
| frontend/src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.save-and-run.test.jsx                                    | pass                | pass                 | 0               |

gitleaks 8.21.2 (container, config-free: only .git mounted, so no repo .gitleaks.toml / .gitleaksignore), `gitleaks git --log-opts=44d1a226..<tip>`: 8 commits scanned, no leaks found.

Banned words (charge|billing|credit|money|cost|double|paid) in added test titles: 0 hits.

## Per-suite totals

| suite (folder)                                            | base files / tests total/passed/failed | tip files / tests total/passed/failed |
| --------------------------------------------------------- | -------------------------------------- | ------------------------------------- |
| src/sections/common/EvaluationDrawer                      | 19 files, 100/100/0                    | 20 files, 105/105/0                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis | 29 files, 188/187/1                    | 30 files, 193/192/1                   |
| src/sections/task-compare                                 | 26 files, 142/142/0                    | 29 files, 156/156/0                   |
| src/sections/workbench/createPrompt/Playground            | 3 files, 20/20/0                       | 3 files, 22/22/0                      |
| src/sections/workbench/createPrompt                       | 14 files, 91/90/1                      | 15 files, 99/99/0                     |
| **all**                                                   | 91 files, 541/539/2                    | 97 files, 575/574/1                   |

NEW failures: EMPTY. Count drift >10% below base: none. No file had 0 tests or a load error at either arm. New files (absent at base, green at tip): 6.

## vitest per file (one file per run, `npx vitest run <file> --reporter=json`)

Folders: every folder (and its `__tests__`) holding a changed file. Counts are total/passed/failed.

| file                                                                                                                     | base t/p/f | tip t/p/f | note                              |
| ------------------------------------------------------------------------------------------------------------------------ | ---------- | --------- | --------------------------------- |
| src/sections/common/EvaluationDrawer/DuplicateEvals.test.jsx                                                             | 5/5/0      | 5/5/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/ConfirmRunEvaluations.test.jsx                                            | 3/3/0      | 3/3/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/CustomEvalsPlayground.test.jsx                                            | 3/3/0      | 3/3/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/DuplicateEvals.test.jsx                                                   | 5/5/0      | 5/5/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/EvaluationDrawer.decision-bindings.test.jsx                               | 4/4/0      | 4/4/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/EvaluationDrawer.phone-layer.test.jsx                                     | 7/7/0      | 7/7/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/SavedEvalsList.test.jsx                                                   | 19/19/0    | 19/19/0   |                                   |
| src/sections/common/EvaluationDrawer/**tests**/classic-edit-answer.test.jsx                                              | 3/3/0      | 3/3/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/classic-no-rescore.test.jsx                                               | 2/2/0      | 2/2/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/classic-run-refusal.real.test.jsx                                         | 3/3/0      | 3/3/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/classic-run-together.real.test.jsx                                        | 4/4/0      | 4/4/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/editAnswer.test.js                                                        | 5/5/0      | 5/5/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/ho-d11-saved-eval-line.test.js                                            | 5/5/0      | 5/5/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/l5-saved-evals-gates.test.jsx                                             | 5/5/0      | 5/5/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/mapping-preview.test.jsx                                                  | 8/8/0      | 8/8/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/qa5-evaluation-read-error.test.jsx                                        | 2/2/0      | 2/2/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/saved-eval-scoring-save.test.jsx                                          | 11/11/0    | 11/11/0   |                                   |
| src/sections/common/EvaluationDrawer/**tests**/saved-evals-phone-row.test.jsx                                            | absent     | 5/5/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/saved-evals-version-notice.test.jsx                                       | 3/3/0      | 3/3/0     |                                   |
| src/sections/common/EvaluationDrawer/**tests**/w1-rerun-confirm-first.test.jsx                                           | 3/3/0      | 3/3/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.classification.test.jsx       | 5/5/0      | 5/5/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.copy.test.jsx                 | 5/5/0      | 5/5/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.deadEnds.test.jsx             | 3/3/0      | 3/3/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.design.test.jsx               | 9/9/0      | 9/9/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.desktopNamesFailures.test.jsx | absent     | 5/5/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.fabOnPhone.test.jsx           | 2/2/0      | 2/2/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.failureMessage.test.jsx       | 9/9/0      | 9/9/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.hideEmpty.test.jsx            | 3/3/0      | 3/3/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.names.test.jsx                | 8/8/0      | 8/8/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.ops.test.jsx                  | 10/10/0    | 10/10/0   |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.round2.test.jsx               | 10/9/1     | 10/9/1    | fails at both arms (pre-existing) |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.round3.banner.test.jsx        | 6/6/0      | 6/6/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.round3.copy.test.jsx          | 6/6/0      | 6/6/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.round3.states.test.jsx        | 8/8/0      | 8/8/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.round3.units.test.jsx         | 7/7/0      | 7/7/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.round4.test.jsx               | 16/16/0    | 16/16/0   |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.round5.test.jsx               | 11/11/0    | 11/11/0   |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.round6.test.jsx               | 7/7/0      | 7/7/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/ExperimentAnalysisView.sharedEvaluations.test.jsx    | 4/4/0      | 4/4/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/SummaryVerdicts.oneVerdict.test.jsx                  | 1/1/0      | 1/1/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/allRunsModel.pricePrecision.test.js                  | 2/2/0      | 2/2/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/allRunsModel.test.js                                 | 3/3/0      | 3/3/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/compareWith-g6.test.js                               | 3/3/0      | 3/3/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/failsOnCards.nothingCounted.test.jsx                 | 4/4/0      | 4/4/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/failsOnModel.nothingCounted.test.js                  | 3/3/0      | 3/3/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/failsOnModel.test.js                                 | 1/1/0      | 1/1/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/fr-summary-winner-door.test.jsx                      | 23/23/0    | 23/23/0   |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/sectionSummaries.test.js                             | 9/9/0      | 9/9/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/summary-notices-pickers-format.test.jsx              | 6/6/0      | 6/6/0     |                                   |
| src/sections/experiment-detail/ExperimentSummary/Analysis/**tests**/summaryStyles.contrast.test.js                       | 4/4/0      | 4/4/0     |                                   |
| src/sections/task-compare/**tests**/canonicalRunIds.test.js                                                              | 3/3/0      | 3/3/0     |                                   |
| src/sections/task-compare/**tests**/classic-mixed-workspace.test.jsx                                                     | absent     | 6/6/0     |                                   |
| src/sections/task-compare/**tests**/fixStepHrefCause.test.js                                                             | 1/1/0      | 1/1/0     |                                   |
| src/sections/task-compare/**tests**/itR1G4.test.js                                                                       | 8/8/0      | 8/8/0     |                                   |
| src/sections/task-compare/**tests**/itR4G4.test.js                                                                       | 4/4/0      | 4/4/0     |                                   |
| src/sections/task-compare/**tests**/itR5G4.test.js                                                                       | 6/6/0      | 6/6/0     |                                   |
| src/sections/task-compare/**tests**/laneEvidence.test.jsx                                                                | 2/2/0      | 2/2/0     |                                   |
| src/sections/task-compare/**tests**/legacyCompare.test.jsx                                                               | 4/4/0      | 4/4/0     |                                   |
| src/sections/task-compare/**tests**/legacyLanes.test.js                                                                  | 3/3/0      | 3/3/0     |                                   |
| src/sections/task-compare/**tests**/ome146-no-trace-reason-once.test.jsx                                                 | absent     | 6/6/0     |                                   |
| src/sections/task-compare/**tests**/ome146-phone-active-lane-height.test.jsx                                             | absent     | 2/2/0     |                                   |
| src/sections/task-compare/**tests**/ome146-phone-steps.test.jsx                                                          | 14/14/0    | 14/14/0   |                                   |
| src/sections/task-compare/**tests**/ome146-recorded-call.test.jsx                                                        | 6/6/0      | 6/6/0     |                                   |
| src/sections/task-compare/**tests**/r4Trajectory.test.js                                                                 | 5/5/0      | 5/5/0     |                                   |
| src/sections/task-compare/**tests**/r5n-back-without-runs.test.jsx                                                       | 3/3/0      | 3/3/0     |                                   |
| src/sections/task-compare/**tests**/r5o-header-wrap.test.jsx                                                             | 2/2/0      | 2/2/0     |                                   |
| src/sections/task-compare/**tests**/r5o-legacy-lanes-state.test.jsx                                                      | 4/4/0      | 4/4/0     |                                   |
| src/sections/task-compare/**tests**/r5p-legacy-lane-picker.test.jsx                                                      | 3/3/0      | 3/3/0     |                                   |
| src/sections/task-compare/**tests**/r5p-no-example-row.test.jsx                                                          | 3/3/0      | 3/3/0     |                                   |
| src/sections/task-compare/**tests**/r5q-exec-analysis-409.test.jsx                                                       | 16/16/0    | 16/16/0   |                                   |
| src/sections/task-compare/**tests**/r5q-expected-card-fit.test.jsx                                                       | 6/6/0      | 6/6/0     |                                   |
| src/sections/task-compare/**tests**/r5q-legacy-lanes-line.test.jsx                                                       | 7/7/0      | 7/7/0     |                                   |
| src/sections/task-compare/**tests**/r5r-mixed-compare-lanes.test.jsx                                                     | 20/20/0    | 20/20/0   |                                   |
| src/sections/task-compare/**tests**/r5r-ran-not-scored.test.jsx                                                          | 11/11/0    | 11/11/0   |                                   |
| src/sections/task-compare/**tests**/r5r-same-payload-same-label.test.jsx                                                 | 3/3/0      | 3/3/0     |                                   |
| src/sections/task-compare/**tests**/reviewOwnership.test.jsx                                                             | 3/3/0      | 3/3/0     |                                   |
| src/sections/task-compare/**tests**/stepsMatchText.test.js                                                               | 3/3/0      | 3/3/0     |                                   |
| src/sections/task-compare/**tests**/traceScope.test.jsx                                                                  | 1/1/0      | 1/1/0     |                                   |
| src/sections/task-compare/**tests**/w5-b-setup-tab.test.jsx                                                              | 1/1/0      | 1/1/0     |                                   |
| src/sections/workbench/createPrompt/Playground/ModelContainer.test.jsx                                                   | 3/3/0      | 3/3/0     |                                   |
| src/sections/workbench/createPrompt/Playground/**tests**/SpanRerunCompare.test.jsx                                       | 16/16/0    | 16/16/0   |                                   |
| src/sections/workbench/createPrompt/Playground/**tests**/VariableValuesInline.copy.test.jsx                              | 1/1/0      | 3/3/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/Playground.phone-stack.test.jsx                                            | absent     | 2/2/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/VersionHistoryDrawer.empty-draft.test.jsx                                  | 2/2/0      | 2/2/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.committed-edit-draft.test.jsx                            | 4/4/0      | 4/4/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.compare-copy.test.jsx                                    | 1/1/0      | 1/1/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.http-fallback-refusal.test.jsx                           | 3/3/0      | 3/3/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.model-filter.test.jsx                                    | 2/1/1      | 2/2/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.rerun-compare-lifecycle.test.jsx                         | 5/5/0      | 5/5/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.run-anyway.test.jsx                                      | 3/3/0      | 3/3/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.run-token-split.test.jsx                                 | 2/2/0      | 2/2/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.save-and-run.test.jsx                                    | 28/28/0    | 34/34/0   |                                   |
| src/sections/workbench/createPrompt/**tests**/WorkbenchProvider.simulation-tab.test.jsx                                  | 2/2/0      | 2/2/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/l7b-imports-review-prefill.test.js                                         | 10/10/0    | 10/10/0   |                                   |
| src/sections/workbench/createPrompt/**tests**/normalizeMessagesForLoad.test.js                                           | 11/11/0    | 11/11/0   |                                   |
| src/sections/workbench/createPrompt/**tests**/workbenchTab.test.js                                                       | 5/5/0      | 5/5/0     |                                   |
| src/sections/workbench/createPrompt/**tests**/ws-close-codes.test.js                                                     | 13/13/0    | 13/13/0   |                                   |

NEW failures: EMPTY
Count drift >10%: none

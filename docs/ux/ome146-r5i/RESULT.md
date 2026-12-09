# OME-146 r5I: Compare opens a tab that works for the selection (row 24)

Branch `ome-146/seal-fixes-r5i`, base `ca4b07e6a8cc844b1be4168f1cc61e9aa286eba6`.
Head: the commit that adds this file (on top of the code commits below); the exact 40-hex head is in the board task result.

## Commits (author and committer nik13 <oss@futureagi.com>)

| # | sha | item | behaviour |
|---|-----|------|-----------|
| 1 | d3c05801 | 1 (24b/c/e) | Compare opens the Summary when the Data tab can't line the selected runs up |
| 2 | 3441ca10 | 2 (24b) | Compare's hint names the tab Compare opens: Data, Matrix or Summary |
| 3 | b1d1e2b0 | 3 (24f) | The compare header offers only the runs the Matrix includes |
| 4 | 6ea2cfcc | 3 (24f, follow-up after review) | A cand= naming a run the Matrix leaves out follows the header's candidate; the What changed strip keeps every run as a baseline choice |
| 5 | 9e5798a5 | 4 (24f @390) | Matrix at 390: two run columns fit beside a narrower task column; more runs scroll inside the grid box |
| 6 | 5eff4be7 | 1 (follow-up) | compareSelection keeps its old shape unless the baseline's record adds to it (fixes 2 leaderboardModel.test.js cases the proof run caught) |
| 7 | e34f54b1 | 4 (follow-up after review) | at 390 the Success subtitle hides so the legend stays tappable; "Compare these two" wraps inside the task column instead of covering the first run header |


## Files touched

- frontend/src/sections/develop-detail/ExperimentTab/leaderboardModel.js
- frontend/src/sections/develop-detail/ExperimentTab/SelectionBar.jsx
- frontend/src/sections/develop-detail/ExperimentTab/ExperimentTabHeader.jsx, RunRowMenu.jsx, LeaderboardGrid.jsx (each only passes `allRuns` to compareSelection, so a single run against the baseline is checked with the baseline's record)
- frontend/src/sections/experiment-detail/CompareWrapperView.jsx
- frontend/src/sections/experiment-detail/matrix/MatrixGrid.jsx, matrix/MatrixView.jsx, matrix/MatrixHeader.jsx
- tests: ExperimentTab/__tests__/r5i-compare-opens-a-working-tab.test.jsx, r5i-compare-hint-names-opened-tab.test.jsx, experiment-detail/__tests__/r5i-compare-picker-left-out.test.jsx, matrix/__tests__/r5i-matrix-phone-scroll.test.jsx
- ExperimentTab/__tests__/r5a-compare-opens-summary.test.jsx: ONE assertion changed. Its case "leaves Data alone for two runs of one kind set up differently" (expects `data` for #1 two-evals + #4 three-evals) is exactly the 24c shape that this task says must open the Summary. It now reads "opens Summary for two runs of one kind set up differently" and expects `summary`. The other 11 r5a cases are unchanged and green.
- Not touched: common/Runs/runKind.js, any backend file, sections/projects/**, develop-detail/DataTab/**.

## The 409 rule

- `futureagi/model_hub/services/results_selection.py:833-841` (`_select_population`): every run in the read must match the first run on `dataset_version_id`, the immutable plan (`_planned`) and the evaluator signature (`comparison_signature`), else `ResultsReadError("Runs require the same immutable version, trial plan and evaluator bindings; mixed comparison is not supported.")` -> 409. With `shared_evaluators=True` (line 827-830) the signature is first cut to shared evaluators; the Data read does not do that.
- The client already receives a digest of exactly those three in each run record: `futureagi/model_hub/services/results_catalog.py:671-681` (`comparison_group = _digest({dataset_version_id, plan, bindings: comparison_signature(run)})`, null when the plan is unavailable), serialized at `futureagi/model_hub/serializers/results_runs.py:66`.
- Client mirror: `compareOpeningTab` (leaderboardModel.js) now runs `comparableRunIds` (the Matrix's rule) for the Data tab too; any run outside the baseline's `comparison_group` means the Data read would be refused, so Compare opens `summary`. Unknown groups (field absent) and runs with no record stay on Data (only the server can tell). A null group (plan unavailable) stands alone, as the server also refuses it.

## RED proof (new tests run at ca4b07e6, one file per run)

- r5i-compare-opens-a-working-tab: 6 failed / 6 passed at base (fails: 2 same-kind runs with different evaluators -> expected summary got data; null group; compareUrl #1+#3; single run vs baseline in another group; SelectionBar #1+#3; SelectionBar single). 12/12 at tip.
- r5i-compare-hint-names-opened-tab: 4 failed / 3 passed at base (Data hint x2 - base says "in the Summary" while opening Data; Summary for the lb-seed pair and single, which opened Data at base). 7/7 at tip.
- r5i-compare-picker-left-out: 2 failed / 2 passed at base ("#3" listed as a candidate on the Matrix; aria-label "Candidate #3" when cand=r3 is left out). 5/5 at tip (adds: cand= rewritten to #4 with runs= kept).
- r5i-matrix-phone-scroll: 3 failed / 1 passed at base (`overflowX` not auto; 524 > 372 for 2 runs; 112 < 132 px visible per run column). 4/4 at tip.
- r5A tests at tip: r5a-compare-opens-summary 12/12 (one assertion intentionally reversed, above), r5a-selection-bar-phone 3/3, r5a-matrix-empty-gutter 3/3.

## Real browser (Playwright Chromium 390x844 and 1440x900)

There is no backend stack or docker on this VM, so the check ran the real frontend (Vite dev server) with every API call answered by Playwright route mocks shaped like lb-seed: 5 prompt runs, #1/#2 with 2 evaluators (one comparison_group), #3/#4/#5 with 3 evaluators (another), 2 experiments. The mocked results endpoint returns the server's 409 for any read whose runs don't share one comparison_group (the rule above). Unmocked calls: 0; page errors: 0. Before = ca4b07e6 source, after = 9e5798a5.

| step | viewport | before: tab / 409 / error snackbars / hint | after: tab / 409 / error snackbars / hint | header pickers (after) |
|------|----------|------|------|------|
| 24a-e: #1 + #3 (same kind, 2 vs 3 evaluators) | 390 | data / yes / 1 / "...in the Summary" | summary / no / 0 / "How the selected runs score, in the Summary" | Baseline #1, Candidate #3 |
| 24a-e: #1 + #3 | 1440 | data / yes / 1 / "...in the Summary" | summary / no / 0 / same | Baseline #1, Candidate #3 |
| single: #4 vs pinned baseline #1 | 390 | data / yes / 1 / "This run vs the baseline, in the Summary" | summary / no / 0 / same | Baseline #1, Candidate #4 |
| single | 1440 | data / yes / 1 | summary / no / 0 | Baseline #1, Candidate #4 |
| 24f: #1, #3, #4, baseline #3 | 390 | matrix / no / 0; Matrix scrollWidth 524 vs clientWidth 372 (a run column clipped) | matrix / no / 0; Matrix scrollWidth 372 vs clientWidth 372; document 390 vs 390 | Baseline #3, Candidate #4; Matrix: "Showing #3 and #4. #1 is left out..." |
| 24f | 1440 | matrix; Matrix 1222/1222; document 1440/1440 | matrix; 1222/1222; 1440/1440 (unchanged) | Baseline #3, Candidate #4 |

Notes, stated plainly:
- The harness asserts the base-era expectation "the Matrix overflows at 390" for 24f; on the tip that assertion fails because the grid now fits (372/372), which is the fix. All numbers above were captured before it stopped.
- The browser 24f shape had cand=#4 already, so it did not show the "Candidate #3" picker defect; that defect and its fix are covered by r5i-compare-picker-left-out (vitest render of CompareWrapperView), not by the browser.
- The Data hint wording ("The selected runs row by row, in Data") is covered by vitest; the browser steps above all open Summary or Matrix.
- Mock-backed: backend auth, scoring and live updates are not exercised.

Shots: see STEPS.md (before-*/after-* for 24ab, 24f, single at 390 and 1440).

## Proof

- vitest, one file per run, 300 s timeout, ExperimentTab/** + experiment-detail/** (299 files at the tip, 295 at base). INCOMPLETE: the VM ran at load 20-28 (8 CPUs) with the workflow lanes, so per-file runs took ~60-80 s each and the 75-minute limit ended the runs. Covered: 125 files at base, 30 files at the tip (the tip order put first the 48 files that import a changed module: leaderboardModel, SelectionBar, CompareWrapperView, MatrixView, MatrixGrid, ExperimentTabHeader, RunRowMenu, LeaderboardGrid).
- Over the 29 files run at both: base 177 passed, tip 177 passed. PASS_TO_FAIL by id: EMPTY (0). Tip failures: 0.
- The proof run caught 2 PASS_TO_FAIL in leaderboardModel.test.js (toEqual on compareSelection's shape) at 9e5798a5; fixed in commit 6, re-run 21/21.
- Also run at the tip one file per run (outside the counted set): r5i-* 4 files all green, r5a-* 3 files green, leaderboardModel 21/21, compare-mixed-runs-selection 9/9, run-row-menu-compare-with 2/2, results-owner-doors 7/7, w11-compare-matrix 8/8; the Matrix lane ran 19 matrix/** files (118 tests) green at 400f5ff5.
- Not covered: the remaining ~170 tip files.

- eslint on every changed file: 0 errors (warnings equal to base: 3 react-refresh / unused-var warnings pre-existing in RunRowMenu, SelectionBar, MatrixView, MatrixGrid).
- prettier --check: clean on every changed file.
- Banned test-title words (charge|billing|credit|money|cost|double|paid) in titles of changed test files: 0.
- gitleaks 8.21.2 `gitleaks git --log-opts=ca4b07e6..HEAD`: 5 commits scanned, no leaks found (re-run over the final range in the task result).

## Review

Workflow lanes (gpt-6.2-sol builders/verifiers; the Matrix layout lane on claude-opus-5-5 as UX work) built items 3 and 4; items 1-2 were done inline. The item-4 verifier found 2 regressions at 390 (legend clipped, "Compare these two" overlapping the first run header); both fixed in e34f54b1 (CSS only; not re-measured in the browser). The item-3 verifier found 3 problems (Test a fix and the Matrix could still read a left-out cand=; the What changed strip lost a valid baseline choice); all three were fixed in 6ea2cfcc.

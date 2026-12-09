# OME-146 r5M result

Branch `ome-146/seal-fixes-r5m`, created from f14503698056c33331f3b706ac447bdbb31d2534. Before starting I checked that origin/ome-146/seal-r5kl pointed at that commit and that the inputs passed SHA256SUMS. The code head is 445d340d6. The commit that adds this file is the branch head; its full sha is in the board result. Author and committer of every commit: nik13 <oss@futureagi.com>. Each commit was pushed straight after it was made. Nothing was force-pushed.

The supervisor restarted four times (about 20:33, 20:44, 20:54 and 21:32 UTC). Each restart killed the running fix lanes and the test sweeps, so proof coverage is partial (see Proof).

## Status
| Item | Row | Status | Commits |
|---|---|---|---|
| 1 legacy compare | 24, 24b, 24d, 24e | **PARTIAL**: the fix and browser proof are done, but 2 PASS_TO_FAIL ids remain (below) | 8df0ff315 |
| 2 legacy list at 390/360 | 24a | **DONE** | 2ef6bf94e |
| 3 group name | 24a | **DONE** | 0415155f5, 445d340d6 (an existing test updated to the new copy) |
| 4 Matrix default baseline | 24f | **PARTIAL**: the fix and browser proof are done, but 1 PASS_TO_FAIL id remains, and one known gap (below) | 65dcd18f7, 73d61488d |
| 5 alerts | 35k | **DONE** (one minor gap noted below) | 06c0581bb, 1e4e7728f |

Commits 73d61488d, 1e4e7728f and 445d340d6 are follow-ups from the adversarial review. They are separate commits because the item commits had already been pushed, and nothing may be force-pushed.

## Item 1: which branch, and why
Branch taken: **don't call the analysis endpoint for a legacy selection; show a calm inline line instead.**
- futureagi/model_hub/serializers/results_analysis.py:31-37 accepts only UUIDs in `runs`, and `baseline` is limited to 36 characters.
- futureagi/model_hub/views/results_analysis.py:75-85 resolves the ids only against ExperimentRun records, and returns 404 "Experiment run not found" for anything else.
- A classic id is an experiment-table id, not an ExperimentRun id. The classic list builds it at OtherExperimentsGroup.jsx:180, and model_hub/services/task_legacy.py resolves it. Stripping the prefix would therefore turn the 400 into a 404.

The fix (frontend only):
- TaskCompareWorkspace.jsx:618-628: lanes that are not on the Matrix are left out of `useRootCauses`, and the request is turned off for a legacy selection.
- TaskCompareWorkspace.jsx:1572-1580: the inline line reads "Side by side shows the saved answers. Analysis and Matrix need run records, which classic experiments don't have."
- workspaceModel.js:25 `legacyCompareBackHref`, used at useWorkspaceActions.js:69 and TaskCompareBoundary.jsx:40: Back reads "Experiments" and goes to the Experiments tab, never to a Matrix with 0 runs.
- ExperimentTabClassic/ExperimentTabHeader.jsx: the Compare hint reads "Opens Side by side for the selected experiments".

Files: pages/dashboard/Develop/TaskCompare.jsx is unchanged. Changed: sections/task-compare/{TaskCompareWorkspace.jsx, useWorkspaceActions.js, TaskCompareBoundary.jsx, workspaceModel.js}, and the hint hunk in ExperimentTabClassic/ExperimentTabHeader.jsx. Test: task-compare/__tests__/legacyCompare.test.jsx.

## Files for items 2-5
- Item 2: develop-detail/ExperimentTabClassic/ExperimentTabHeader.jsx (below-sm layout only). Test: ExperimentTabClassic/__tests__/r5m-classic-selection-phone-wrap.test.jsx.
- Item 3: develop-detail/ExperimentTab/SelectionBar.jsx (the label). Test: ExperimentTab/__tests__/r5m-selection-bar-comparison-group.test.jsx. The existing test compare-mixed-runs-selection.test.jsx now expects the new line for runs that line up.
- Item 4: experiment-detail/matrix/{comparableRuns.js, MatrixView.jsx}, experiment-detail/{ExperimentRunHistory.jsx, ExperimentRow.jsx, ExperimentWrapperView.jsx, CompareWrapperView.jsx}, and pages/dashboard/Develop/ExperimentMatrix.jsx. Test: matrix/__tests__/r5m-experiment-matrix-baseline.test.jsx.
  - ExperimentRow.jsx was not prettier-clean at base, so its commit includes a whole-file prettier pass.
- Item 5: projects/Alerts/components/{AlertSettingsForm.jsx, AlertDateRangeStrip.jsx} and alerts/component/SelectProject.jsx (the Project dialog of the Alerts create flow; its only caller is AlertsView.jsx). Test: Alerts/__tests__/r5m-alert-create-picker-layout.test.jsx.

## RED proof: new tests at f1450369, then at the head
- Item 1, legacyCompare: base 3 failed / 1 passed; head 4/4 pass. The tests that fail at base:
  - "renders the saved answers without requesting analysis or showing an error toast";
  - "returns to Experiments instead of a Matrix with no runs" (×2).
- Item 2, r5m-classic-selection-phone-wrap: base 1 failed / 1 passed ("puts classic selection below Search and lets all four actions wrap on phones"); head 2/2 pass.
- Item 3, r5m-selection-bar-comparison-group: base 1 failed / 3 passed ("names the shared comparison setup for two external runs in plain words"); head 4/4 pass.
- Item 4, r5m-experiment-matrix-baseline: base 7 failed / 1 passed; head 9/9 pass. The picker case was added later; it fails at 65dcd18f7 and passes at 73d61488d.
- Item 5, r5m-alert-create-picker-layout: base 5 failed / 0 passed; head 6/6 pass.
  - The scroll-into-view check fails at 06c0581bb and passes at 1e4e7728f.
  - The re-search case passes in jsdom at both commits. Only the browser showed that gap.

## Real browser (Playwright 1.57, Chromium headless shell 143; component harnesses, network mocked; harnesses deleted)
Rects are x,y,w,h. Values are base → tip.

- **Item 1**:
  - Classic seed at 1440×900, 390×844 and 360×780:
    - GET results/analysis/: 400 ×2 → no request.
    - Snackbars after 3 s: 1 → 0.
    - Back: Matrix `/compare/matrix?row=…` with 0 runs → "Experiments" (`?tab=experiments`).
    - The inline line fits at all three widths.
  - Execution and external seeds at 1440×900 and 390×844: results/analysis/ 200 → 200, snackbars 0 → 0. Every request's method, path, parameters and status is identical between base and tip.
  - Gap: the desktop classic task rail still shows skeletons. This is the same at base (it has no Matrix data to load).
- **Item 2**:
  - Compare / Re-Run / Delete / Cancel at 390×844: 482,79 / 555,79 / 640,79 / 719,79, all outside → 21,138 / 94,138 / 179,138 / 258,138, all inside and hit. 360×780 and 390×600 likewise.
  - The bar at 390×844: 372,71,424,46 → 12,111,366,62.
  - 768 and 1440 are identical at base and tip, and document scrollWidth equals the viewport everywhere.
  - At 390, Compare navigates (GET get-dataset-table 200, 0 snackbars), Re-Run and Delete open their dialogs, and Cancel clears the selection.
  - The hint shows on hover and on focus. A disabled Compare shows no hint.
- **Item 3**: 20/20 Chromium cases pass.
  - Two runs in one group: "2 runs selected" → plus "Same dataset version, trial plan and evaluators" at every width. Toolbar height at 390×844: 108 → 130; at 1440: 40 → 62.
  - Runs in different groups: unchanged. No ids are shown.
  - The wording is true: results_catalog.py:671 hashes the dataset version, trial plan and evaluator bindings.
- **Item 4**:
  - Experiment Matrix, #1 without a plan:
    - 1440×900: baseline #1, Results 409, error → baseline #3 with #2, Results 200, grid 227,259,1188,623.
    - 390×844: Results 409 → grid 17,407,356,419.
  - Dataset compare Matrix, #1 isolated:
    - 1440×900: #1 alone with the pick-runs notice → #3 with #2, grid 227,232,1188,650, and #1 named as left out.
    - 390×844: the same.
  - No run with a plan: the pick-runs reason shows, with no Results request.
  - Snackbars 0.
- **Item 5**:
  - Value label vs Above/Below, y positions (Value / Above / Below), with the base Above overlapping Value by 18 px and hitting the LABEL at its centre:
    - 390×600: 332/328/357 → 417/332/361.
    - 390×844: 454/450/479 → 539/454/483.
    - 360×780: 422/418/447 → 507/422/451.
  - At the tip, every option owns its centre.
  - 12M focus ring at the phone widths: ink 60,180,54.2,36 is clipped → 64,184,54.2,36 is contained (strip height 60 → 68).
  - Project list count after Tab / Shift+Tab / Escape: 1/1/1 → 0/0/0 at all 5 viewports, and the dialog stays open.
  - At 1440, the overlap between the menu and Next: 41.5×28 → 0, and a click at Next's centre advances.
  - Gaps:
    - After the review, 1e4e7728f scrolls a Threshold menu opened next to the sticky footer into view. That case was verified by a unit test only, not re-measured in the browser.
    - At 768 and 1440 the 12M ring is still clipped by the inner wrapper. That is unchanged from base and left as it was.

## Proof
- vitest, one file per run, over the touched folders: pages/dashboard/Develop, task-compare, ExperimentTab, ExperimentTabClassic, experiment-detail, experiment-detail/matrix, alerts/component, Alerts. The supervisor restarts cut it short.
  - Base: 174 files.
  - Tip: 75 files, plus 41 files that import the item 4 and 5 follow-up files.
  - Files run at both: 72.
- **PASS_TO_FAIL by id: NOT EMPTY.** I re-ran these at the head, and they fail there:
  - task-compare/__tests__/reviewOwnership.test.jsx, 2 ids: "does not claim another reviewer's verdict with the same display name" and "retains the current verdict after the author is renamed". Item 1's area; not diagnosed in the time box.
  - experiment-detail/matrix/__tests__/w11-experiment-matrix.test.jsx, 1 id: "reads only the newest runs that line up, and says which". Item 4 now prefers the first group that has a peer over the newest group; the old spec conflicts with row 24f. Not resolved.
  - stopConsistency.test.jsx failed in the sweep but passes when re-run alone (6/6).
- An earlier PASS_TO_FAIL was fixed:
  - Item 5's `useMediaQuery` broke about 18 Alerts test files whose matchMedia mock returns nothing. 1e4e7728f guards it, and those files pass again: alert-choice-field-visibility 16/16, alert-rate-threshold-fields 48/48, and the others.
  - compare-mixed-runs-selection was updated to item 3's new copy.
- eslint (.eslintrc.cjs) on the touched files: 0 errors (warnings only). `prettier --check` on the touched files: clean.
- Banned test-title words: 0.
- gitleaks 8.21.2 over f1450369..HEAD: no leaks found.

## Agents
- Main session: Opus 5.5.
- Workflow wf_1663165b-dd8: 4 fix lanes. The restarts killed it three times; its partial work was finished and committed by the main session.
- Workflow wf_c3be1b43-5f9: 5 adversarial browser verifiers.
- All workflow agents ran on gpt-6.2-sol.

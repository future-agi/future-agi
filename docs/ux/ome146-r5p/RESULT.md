# OME-146 r5P result

Branch `ome-146/seal-fixes-r5p` (origin fa-t48m), created from a809947100b078a9b2cd46300f06ca3a2c4a632e. Before starting, I checked that origin/ome-146/seal-r5no pointed at that commit and that the inputs passed SHA256SUMS. Author and committer of every commit: nik13 <oss@futureagi.com>. Each commit was pushed as soon as it was made. No merges, no force-push. The head sha is in the board result; it is the docs commit that adds this file.

Code-only patch: `ome146-r5p-code.patch`, made with `git format-patch a8099471..e6ab92671 --stdout -- frontend` (2 patches, 37561 bytes, sha256 6207f276573d86a19ad81eb02418d9c562821c89226c67bb33c86d12c91b107b).

## Status
| Item | Status | Commit |
|---|---|---|
| 1 Lanes picker on legacy compare: "N shown" equals the lanes listed | **DONE** | e6ab92671 |
| 2 Row with no example (404): Copy task ID and Expected stay | **DONE** | 0bd59b6f4 |
| 3 Production note on legacy compare, not a toggle (operator item) | **DONE** | e6ab92671 |

Commits, in order:
1. 0bd59b6f4 Keep Copy task ID and Expected on a compare row with no example
2. e6ab92671 List classic lanes in the Lanes picker and explain the missing Production lane
3. (docs) Record the r5P result, browser checks and proof

Files touched (all in frontend/src/sections/task-compare/):
- TopBar.jsx
- ExpectedCard.jsx
- LanePicker.jsx
- TaskCompareWorkspace.jsx (the props of TopBar and LanePicker, plus the classic lane list)
- __tests__/r5p-no-example-row.test.jsx (new)
- __tests__/r5p-legacy-lane-picker.test.jsx (new)

useWorkspaceData.js and workspaceModel.js are unchanged, so the null guard in `legacyCompareBackHref` is unchanged.

## Item 1: which option
I chose the first option: list the legacy lanes the picker counts, with Hide and Show working.
- Classic ids never reach `selectionRuns`, which only holds the dataset's ExperimentRun records. That is why the base picker said "2 shown" but listed nothing.
- TaskCompareWorkspace now remembers every classic lane the page was opened with, in first-seen order. It takes each lane's label and name from the task-compare response, or "Classic experiment <short id>" when the row 404s. So a hidden lane stays listed and can be shown again.
- Hide and Show go through the existing `setLanes` path, so the URL `runs` changes. The rule that one lane must stay is unchanged.
- On a mixed compare (other runs plus classic ones), the other runs stay listed and stay in the URL when a classic lane is hidden. The checker found this case; I fixed it and added a test.
- On classic compare the picker no longer offers controls that have nothing to work on there: Sort lanes, "See all as cards", and each classic row's result dot and trials expander. Blind review stays.

## Item 2
- TopBar gets `rowId` (the URL row, once the task-compare read has settled) and `noExample` (404, or classic row unavailable, with no row data).
- With no row data, the header still renders the same CopyId (Task id, short 4) for that id. Expected keeps its trigger, and its card reads: "This row has no example, so there is nothing expected to show."
- Normal rows and r5O's wrap rules at 390 and 360 are unchanged; r5o-header-wrap passes 2/2.

## Item 3
In the place where other compares show the `Production · <ref>` checkbox, legacy compare shows: "Production comparison isn't available for classic experiments (they have no production traces)." It is plain text, not a toggle. It shows whether or not the row has a source ref. SDK and exec compare are unchanged: the Production checkbox is there and the note is not.

## RED proof (the new test files, run on a8099471 code)
- r5p-legacy-lane-picker.test.jsx: **4 failed**, 2 passed. Failed:
  - "lists classic lanes and keeps a hidden lane available to show again"
  - "keeps the other runs when a classic lane is hidden on a mixed compare"
  - "lists fallback lanes when the classic task is unavailable"
  - "explains why Production cannot be shown for a classic task with a source"
  - Passed (unchanged guards): "keeps the Production checkbox for sdk runs" and "… for exec runs".
- r5p-no-example-row.test.jsx: **2 failed**, 1 passed.
  - Failed: "keeps the task ID and Expected available without an example at 1440 px" and "… at 390 px".
  - Passed (guard): "shows the task ID and expected summary for a normal row".
- At the tip, both files pass: 6/6 and 3/3.

## Vitest, frontend/src/sections/task-compare (one file per run, 300 s each)
- a8099471: 16 files, 53 passed, 0 failed.
- Tip: 18 files, 62 passed, 0 failed.
- **PASS_TO_FAIL by test id: EMPTY.** No base test id is missing at the tip.

## Static checks
- eslint on the 6 changed files: 0 errors. There are 3 warnings, all react-refresh/only-export-components on files that already export constants.
- prettier --check: clean.
- Banned words in test titles (charge|billing|credit|money|cost|double|paid): 0.
- gitleaks: the result is in the board result. It was run over a8099471..HEAD after the docs commit.

## Real browser (Playwright Chromium)
Setup: the real TaskCompareWorkspace in the app's light theme, with the network mocked at the axios adapter. The harness was a scratch install and was removed afterwards; it is not committed.
- Legacy seed: completed classic experiments, either with saved answers (`legacy-saved`) or with the row returning 404 (`legacy-missing`, the one-line Experiments form).
- Guards: one SDK compare and one exec compare, each with a production source.

Results are the same at 1440×900, 390×844 and 360×780 (base → tip):

| Scenario | Task id copy | Expected | Picker | Lanes listed | Production checkbox | Classic note |
|---|---|---|---|---|---|---|
| legacy-saved | yes → yes | yes → yes | 2 shown | **0 → 2** | no → no | **no → yes** |
| legacy-missing | **no → yes** | **no → yes** | 2 shown | **0 → 2** | no → no | **no → yes** |
| sdk (guard) | yes → yes | yes → yes | 2 shown | 2 → 2 | yes → yes | no → no |
| exec (guard) | yes → yes | yes → yes | 2 shown | 2 → 2 | yes → yes | no → no |

In every case: no horizontal overflow, every header action within the viewport, and 0 console errors. The raw per-case facts are in browser-facts-base.json and browser-facts-tip.json. The `legacy-missing-expected-*-tip.png` shots show the no-example line in the Expected card.

## Notes (not changed)
- Blind review leaves run names visible in the picker rows. Other compare kinds already do this; the classic rows match them.
- At 360 the Expected card spans close to the full screen width (it is the shared HoverCard). Sort lanes is clipped at 360 in the SDK and exec pickers on both base and tip. Both are outside this brief.

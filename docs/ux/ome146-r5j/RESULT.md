# OME-146 r5J result

Branch ome-146/seal-fixes-r5j, from ca4b07e6a8cc844b1be4168f1cc61e9aa286eba6 (origin/ome-146/seal-r5-full head checked; inputs SHA256SUMS OK). Code head 9f09e5da. The head of this file's commit is in the board note `patch:ome-146/seal-fixes-r5j`.

## Files
- 35b: frontend/src/sections/projects/Alerts/components/AlertDateRangeStrip.jsx is the preview range strip that the Set Alert Configuration step (AlertConfiguration.jsx) and the alert details page share. New test next to it: AlertDateRangeStrip.test.jsx. CreateAlertsDrawer.jsx and AlertConfiguration.jsx are unchanged.
- 37a: frontend/src/sections/develop-detail/RunPrompt/Components/ImportPromptBtn.jsx. The User message editor in the Run prompt drawer is rendered by frontend/src/sections/develop-detail/RunPrompt/PromptTemplatesSection.jsx (it renders PromptCard and PromptEditor). New tests: ImportPromptBtn.test.jsx and PromptTemplatesSection.test.jsx. The shared PromptCards files are unchanged.
- 37e: frontend/src/sections/develop-detail/DataTab/DataGrid/FloatingSelectionBar.jsx, plus the grid shell that holds it, frontend/src/sections/develop-detail/DataTab/DevelopDataV2.jsx (one spread in the shell sx and its import). New test: DataGrid/__tests__/floating-selection-bar-grid-end.test.jsx. DoubleClickEditCell/** is not touched.

## Fixes
1. 35b: below sm the strip now wraps its ranges inside the screen width by default (`wrapOnPhone` now defaults to true). This is the shared choice the details page already used, so the Create drawer and the details page now behave the same. sm and up get no styles, as before.
2. 37a: the Import prompt button keeps the width of its label (flex-shrink 0, nowrap), and the heading beside it wraps instead. Below sm, the empty Quill editor (`.ql-editor.ql-blank`) is a one-cell grid with its `::before` placeholder and its empty first line in the same cell. The editor therefore grows to every placeholder line (2 lines, 40 px at 390). sm and up are unchanged.
3. 37e: while the floating bar is shown at sm and up, it sets `--fa-selection-bar-space` on the grid shell. The value is the room the bar covers at the bottom of the grid body, plus 8 px: max(bar height, body bottom minus bar top), measured with getBoundingClientRect and offsetHeight. A ResizeObserver on the bar, the shell and the grid body keeps it current. The shell pads `.ag-body-viewport` and AG Grid's own `.ag-body-vertical-scroll-viewport` by that value, so the last row ends above the bar whether the grid is scrolled with the wheel or with its scrollbar. The value is removed when the bar goes away. Below sm the bar docks under the grid and nothing is reserved.

## Commits
abb9601c (35b), dcbbeae2 (37a), 515e9f43 (37e), 4dcfb48b (lint fixes in two of the new tests), a66320e5 (37e: also cover the gap between the bar's bottom and the body's bottom; the browser showed 3 px still covered), 9e151dbb (37e review: AG Grid scrollbar range, body resize), 9f09e5da (review: tighter CSS-rule checks in the 35b and 37a tests). Each commit was pushed straight after it was made.

## RED proof (vitest, the new tests against the base component code)
- AlertDateRangeStrip.test.jsx at ca4b07e6: "wraps the ranges inside the screen width by default" fails (the phone max-width is undefined, so the range group never wraps). Re-checked at 9f09e5da with only the component restored to base: 1 failed. Tip: 3/3 pass.
- ImportPromptBtn.test.jsx at ca4b07e6: 2/2 fail (flex-shrink undefined). Tip: 2/2 pass.
- PromptTemplatesSection.test.jsx at ca4b07e6: 1/1 fails (no phone grid rule). Tip: 1/1 pass.
- floating-selection-bar-grid-end.test.jsx at ca4b07e6: 5 of 6 fail (reserved 0 < bar height 64). The phone case passes at base by design. The gap case also fails against 515e9f43. Tip: 8/8 pass.

## Real browser (Playwright Chromium 1140, headless; component harnesses mount the real components with the app theme and fonts, network mocked)
35b, Create drawer configuration step (the real CreateAlertsDrawer), Custom..12M:
| viewport | base | tip |
|---|---|---|
| 390x844 | one row, strip scrollWidth 409 > clientWidth 350; 6M x344-385 and 12M x384-429 not fully visible (6 of 8 visible) | two rows, scrollWidth 350 = clientWidth 350; all 8 fully visible; 6M x20-61 and 12M x65-110 on row 2 (y150-178); 12M selected by an unforced click; reached in 7 Tabs from Custom, fully visible |
| 768x1024 | 8/8 visible, strip 409 | identical rects (all 8 buttons) |
| 1440x900 | 8/8 visible, strip 409 | identical rects (all 8 buttons) |
The details-page strip is identical at base and tip at all three widths (350/582/700 px).

37a, Prompt template section at the drawer's content width:
| viewport | Import prompt scrollWidth/clientWidth | label right vs button inner right | User placeholder line boxes (fully visible) | editor height |
|---|---|---|---|---|
| 390x844 base | 95/91 | 4.11 px past | y290-310 yes, y310-330 no (10 of 15 px text painted) | 20 |
| 390x844 tip | 115/115 | inside | y290-310 yes, y310-330 yes | 40 |
| 768x1024 base = tip | 115/115 | inside | 1 line, yes | 20 |
| 1440x900 base = tip | 115/115, rect x1290-1407 at both | inside | 1 line, yes | 20 |
The reviewer also checked in Chromium that clicking the second placeholder line, typing the first character and inserting a mention all work, in LTR and in RTL.

37e, real AG Grid Enterprise (server-side, 60 rows), the real FloatingSelectionBar and SelectionBar, and the shell sx read from the checkout. 3 rows selected, scrolled to the end:
| viewport | base last row / bar (y) | base covered | tip last row / bar (y) | tip gap | tip reserved | via AG scrollbar (tip) |
|---|---|---|---|---|---|---|
| 1440x900 | 767-803 / 728-792 | 25 px | 684-720 / 728-792 | 8 px | 83 px | 684-720, overlap 0; scrollbar max 1571 = body max 1571 |
| 768x1024 | 891-927 / 820-916 | 25 px | 776-812 / 820-916 | 8 px | 115 px | overlap 0; 1479 = 1479 |
| 900x850 | not measured | (reviewer: whole row under the bar after dragging the scrollbar) | 602-638 / 646-742 | 8 px | 115 px | overlap 0; 1653 = 1653 |
| 390x844 | 719-755 / 792-832 (docked) | 0 | 719-755 / 792-832 | unchanged | none | unchanged |

Shots: see STEPS.md.

## Review (workflow, 3 reviewers on gpt-6.2-sol, one per item)
- 37e, major: dragging AG Grid's own vertical scrollbar stopped short of the padded end. Fixed in 9e151dbb (the scrollbar viewport gets the same padding). Measured above: the scrollbar max equals the body max at every width.
- 37e, major: a resize of the grid body alone (for example its horizontal scrollbar going away) was not observed. Fixed in 9e151dbb (the body is observed). There is a unit test for this; the column-hide case was not re-run in the browser.
- 35b and 37a, minor: the CSS-rule checks could match across a media block, or could ignore selector spaces. Tightened in 9f09e5da; the RED results were re-checked.
- Not changed: the reviewers suggested in-browser tests inside vitest for the label in its real row and for the scrollbar drag. Those are covered by the Playwright numbers above, not by vitest.
- The reviewers found no runtime regression for 35b or 37a.

## Proof
- vitest, one file per run (300 s each), over every test file directly in the touched folders and their __tests__ folders (158 files: Alerts/components, Alerts/__tests__, RunPrompt, RunPrompt/Components, RunPrompt/__tests__, DataTab, DataTab/__tests__, DataGrid, DataGrid/__tests__). Run at ca4b07e6 and at the tip. Coverage is partial: the 65-minute cap ran out while the host load was 20 to 29 on 8 CPUs. Files with results: 113 of 158 at base, 75 of 158 at the tip, and 72 at both. The 3 new test files exist only at the tip (11 ids, all passed). Over the 72 files run at both: base 782 ids (761 passed, 21 failed); tip 547 ids (532 passed, 15 failed). **PASS_TO_FAIL by id: EMPTY.** Every tip failure also fails at base: gridEditCancellation (11, clipboard) and runPromptErrorToast (4). The base also fails alert-edit-preview-range-sentence (6), which r5D and r5F recorded too. Outside the touched folders, the FloatingSelectionBar consumers were run at the tip: DevelopBarRightSection (3 files), export-menu-gate, and the floating-selection-bar and w5-a DataGrid tests. 8 files, 57 ids, all passed. Not run at both because of the time cap: 86 of the 158 files (mostly DataTab/__tests__ and Alerts/__tests__). Their base results are partly in, and the same 5 code files are touched.
- eslint (.eslintrc.cjs) on the 9 touched frontend files: 0 errors (7 warnings, all react-refresh/only-export-components or existing exhaustive-deps in DevelopDataV2.jsx). prettier --check: clean.
- Banned test-title words (charge|billing|credit|money|cost|double|paid): 0 in the 4 new test files.
- gitleaks 8.21.2 over ca4b07e6..HEAD: 7 commits scanned no leaks found (7 code commits)

## Agents
Main session: Opus 5.5 (high). Workflows, all agents on gpt-6.2-sol: wf_6ab07221-ab7 (3 harness builders that measured the base) and wf_c12b8d84-fd9 (3 reviewers).

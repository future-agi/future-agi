# OME-146 r5H result

Branch ome-146/seal-fixes-r5h, from ca4b07e6a8cc844b1be4168f1cc61e9aa286eba6 (origin/ome-146/seal-r5-full head checked; inputs SHA256SUMS OK).

Files changed (code):
- frontend/src/sections/develop-detail/DataTab/DoubleClickEditCell/TextCellSheet.jsx — the phone bottom-sheet text cell editor that DoubleClickEditCell.jsx opens below sm.
- frontend/src/sections/develop-detail/DataTab/DoubleClickEditCell/__tests__/text-cell-sheet-focus-return.test.jsx — new test.

DoubleClickEditCell.jsx is unchanged. It opens the sheet and clears the edit store on close, and the fix belongs in the sheet. Nothing outside DataTab was touched. The desktop popup editor (TextCellEditor.js) is unchanged.

## Root cause (Chromium, at ca4b07e6)
At 390 px a double-tap on a text cell makes AG Grid start its popup TextCellEditor and focus that editor's textarea. The grid's cellDoubleClicked callback runs after that, on a timer, then calls stopEditing(true) and opens the sheet. The MUI Drawer records the element that has focus when it opens (the popup textarea), and its field takes focus. stopEditingWhenCellsLoseFocus then removes the popup. On close, MUI tries to give focus back to that textarea, which is no longer in the page, so focus falls to document.body. AG Grid still reports 2/question as its focused cell, but the keys go to body, so ArrowDown and ArrowRight do nothing.

## Fix (TextCellSheet.jsx)
- When the sheet opens, it records the cell: grid api, row node, column, row index and pinned state.
- Every way of closing goes through one `close()`: Save, Cancel, the Close icon, Escape, and a tap on the backdrop. `close()` calls onClose and then, on the next task, `focusGridCell`. That runs `api.setFocusedCell(rowIndex, column, rowPinned)`, AG Grid's own focus model with browser focus, after ensureIndexVisible and ensureColumnVisible.
- The row is found again by id (`api.getRowNode(node.id)`), so a redrawn or reloaded row still works. If Save removed the row, the nearest displayed row in the same column takes focus: the old index, capped at the last row.
- If the server-side grid is reloading when the sheet closes (the row is not found, or the target index is a loading stub), it waits for AG Grid's next `modelUpdated`, up to 5 times, then focuses the row. If the user has already moved focus somewhere other than body or the closing sheet, it leaves focus where it is.
- The Drawer gets `disableRestoreFocus`, so MUI no longer tries to refocus an element that may be gone.
- At sm and up nothing changes: the sheet only opens below sm (opensTextSheet with phone), and the desktop popup editor's code is unchanged.

## Commits
- ced34cc1 RED test
- d8a7b4d7 fix
- b6e0e75d test prop types (eslint)
- 879d27eb browser shots, STEPS.md, base.json and tip.json
- c7102ba9 this file (first version)
- 80ff6496 RED test for a server-side reload in flight (review follow-up)
- 66e40e1e fix: wait for the reload instead of focusing a loading row
- final commit: tip shots and tip.json at 66e40e1e, and this file

## RED proof (vitest, jsdom)
text-cell-sheet-focus-return.test.jsx mounts a real AgGridReact wired like the dataset grid: a popup TextCellEditor, stopEditingWhenCellsLoseFocus, getRowId, and a double-tap handler that calls stopEditing(true) and opens the sheet. It moves keyboard focus to a cell and double-taps it, and the grid redraws its rows while the sheet is open. That removes the element MUI would restore focus to, the same failure as the detached popup textarea in Chromium. jsdom does not start the popup editor on a double click.
7 tests: Save, Cancel, Escape, the Close button, row removed by Save (focus goes to the nearest row in the column), ArrowDown moves on from the returned cell, and a server-side row model reload in flight when Cancel is pressed (a deferred datasource response). Each checks that the AG Grid focused cell is that row and column and that document.activeElement is that cell, never body.
- TextCellSheet.jsx at ca4b07e6: the first 6 fail, 6 of 6 (activeElement is body; for the removed row, the focused cell stays at the removed index 2). The server-side case was added after review.
- TextCellSheet.jsx at d8a7b4d7 (first fix): the server-side case fails (focus goes to the loading row 0). The other 6 pass.
- tip 66e40e1e: 7 of 7 pass.

## Real browser (Playwright Chromium 130, headless, 390x844 and 1440x900)
The harness mounts the real TextCellSheet and the real TextCellEditor popup in a real AgGridReact. It has 8 rows, Question and Answer text columns, and the same double-tap path as DevelopDataV2 (stopEditing(true), then open the sheet). The base run uses the ca4b07e6 files. The tip run uses 66e40e1e; it was first run at b6e0e75d with the same results. Each step: Tab from a "Before grid" button into the grid header, ArrowDown to row-index 2 Question, double-tap to open the sheet, close, then ArrowDown and ArrowRight.

| 390x844 | ca4b07e6 after close | ca4b07e6 ArrowDown / ArrowRight | tip after close | tip ArrowDown / ArrowRight |
|---|---|---|---|---|
| Save (value changed) | BODY (grid still holds 2/question) | no move (BODY) | cell 2/question | 3/question, then 3/answer |
| Cancel | BODY | no move | cell 2/question | 3/question, then 3/answer |
| Escape | BODY | no move | cell 2/question | 3/question, then 3/answer |
| Close icon | BODY | no move | cell 2/question | 3/question, then 3/answer |
| F2 (opens the popup editor, not the sheet), then Escape | cell 2/question | 3/question, then 3/answer | same | same |

| 1440x900 (inline popup editor) | ca4b07e6 | tip |
|---|---|---|
| F2, type, Enter | cell 2/question; ArrowDown to 3/question | same |
| F2, Escape | cell 2/question; ArrowDown to 3/question | same |
| double-click (popup only, no sheet) | cell 2/question; ArrowDown to 3/question | same |

In every case, document.activeElement and the AG Grid focused cell matched. Shots and traces are in this folder (STEPS.md lists them; base.json and tip.json hold the per-step focus traces).

## Proof
- vitest: each file under frontend/src/sections/develop-detail/DataTab run alone (300 s, 3 at a time, on a busy host, load around 18 on 8 CPUs). Base ca4b07e6 and tip (66e40e1e for every file that imports TextCellSheet, DoubleClickEditCell or DevelopDataV2; 21 of those 22 files ran after 66e40e1e). By the 50-minute cutoff, 180 of 185 files had finished at both commits (the rest were still running: qa5-grid-recovery-lifecycle, w3-c-other-workspace, whenIdle, dataset_point_read, and the base copy of one more).
  - ca4b07e6: 181 files, 179 rc 0. 1448 ids in the common 180 files: 1437 passed, 11 failed.
  - tip: 181 files, 180 rc 0. 1448 ids: 1439 passed, 9 failed.
  - PASS_TO_FAIL by id: EMPTY.
  - Failing at both: gridEditCancellation.test.jsx (9 ids at tip, 10 at base: clipboard copy cases, Escape before popup close, commit once on Tab/Enter). This is a known base failure in the popup editor's test. It does not touch TextCellSheet. At base, pending-discard-confirm.test.jsx also failed once (dialog focus), but passes at tip.
  - The new test passes 7 of 7 at 66e40e1e.
- eslint (.eslintrc.cjs) on both files: 0 errors. prettier --check: clean.
- Banned test-title words (charge|billing|credit|money|cost|double|paid): 0.
- gitleaks 8.21.2 over ca4b07e6..HEAD: no leaks found.

## Review
Workflow wf_ec625dfd-edf, two gpt-6.2-sol reviewers:
- Major (both reviewers): with the server-side row model, closing the sheet during a purge reload treated the unloaded row as deleted. Focus went to the loading row 0 and stayed there, or ended on body. Fixed in 66e40e1e (wait for modelUpdated), and test 7 covers it: it fails at d8a7b4d7 and passes at 66e40e1e.
- Minor: usePhone() opens the sheet below 640 px, but MUI sm starts at 600 px, so the sheet's new close behaviour also applies between 600 and 639 px. This is deliberate and not changed. The behaviour belongs to the phone sheet, whatever width opens it, and leaving focus on body in that band would keep the bug there. The editor routing is unchanged, and the desktop popup editor (used at 640 px and up, and checked at 1440) has no changes.
- Minor: the jsdom test detaches the focused element with a grid redraw. In Chromium the detached element is the popup editor's textarea. The Chromium base/tip runs above cover that path directly (4 of 4 close methods on body at base, 4 of 4 on the cell at tip). jsdom does not start the popup editor on a double click, so it cannot reproduce that exact order.

## Agents
Main session: Opus 5.5 at high effort. Workflows on gpt-6.2-sol (owner rule): wf_d27bf00c-dac (1 agent: harness builder, base and tip browser runs) and wf_ec625dfd-edf (2 agents: a correctness reviewer, and an adversarial check of the RED test).

# OME-146 r5K result

Branch ome-146/seal-fixes-r5k, from 16260d8a2e5f0aaf971b68ba882a88a03df3d984 (origin/ome-146/seal-r5ghij head checked; inputs SHA256SUMS OK). The head sha is in the task result: this file is part of the final commit.

## Commits (RED test, then fix, per item)
- 9ab19732 item 1 RED test; adc4cba9 item 1 fix
- 1240cd1a item 2 RED test; 90350453 item 2 fix; 7b70f6f1 item 2 review follow-up (datapoint rows only)
- 467cdcf9 item 3 RED test; a278c1c4 item 3 fix; 57d9e11d item 3 review follow-up (two-line clamp)
- final commit: shots, base/tip JSON, STEPS.md, this file

## Files touched
- Item 1: frontend/src/sections/projects/ObservePage.jsx (the Observe content Box that holds the TraceGrid/SpanGrid/Sessions list and the pager); new test frontend/src/sections/projects/__tests__/ObservePage.pagerWidth.test.jsx.
- Item 2: frontend/src/sections/develop-detail/DataTab/DevelopDataV2.jsx (only `AgGridReact.onCellKeyDown`, the grid's cell keyboard handler, which now calls `handleDatasetCellKeyDown`); DoubleClickEditCell/mediaEditorRoute.js (new `opensTextSheetFromKey` and `handleDatasetCellKeyDown`); DoubleClickEditCell/TextCellEditor.js (on a phone key edit, the popup cancels before it builds or focuses its textarea). New test DoubleClickEditCell/__tests__/text-cell-sheet-keyboard.test.jsx. The frozen `suppressKeyboardEvent` line and `doubleClickCellEdit` are unchanged.
- Item 3: frontend/src/sections/annotations/queues/items/add-items-dialog.jsx (`sourcePickerSx`); new test items/__tests__/add-items-dataset-toolbar.test.jsx.
- Not touched: TraceFilterPanel.jsx, CursorGridPagination.jsx, Alerts, ExperimentTab, experiment-detail, RunPrompt, tasks, dashboard layout.

## Item 1 root cause
It is not the grid, the toolbar or the assistant button. CursorGridPagination renders two nested MUI Stacks: the page-size group, the result range and the Back/Next group sit in one row that does not wrap. In that row, the 254 px navigation Stack keeps its automatic minimum width (flex `min-width: auto`). At 360 the footer is 328 px wide but holds 443 px of content, so Next runs from x=393 to x=456. The Observe content pane then has scrollWidth 459 at both 360 and 390.
The fix is in ObservePage's content Box, only on the llm-tracing and sessions routes and only below sm. It lets the pager footer wrap and puts navigation on its own full line, using descendant selectors from the page container. The pager file is unchanged. Overflow is not hidden. Known coupling: the rule finds the footer by structure, with `:has()` selectors over the Stack and PaginationItem previous/next classes. If the pager's markup changes, this rule needs updating; the new test would catch that. A visible footer keeps the existing phone FAB inset.

## RED proof (vitest, jsdom; the new test run in a base worktree at 16260d8a, then removed)
- Item 1, ObservePage.pagerWidth: base 0/3 pass (traces, spans and sessions controls are not on their own wrapping line below sm). Tip 3/3 pass.
- Item 2, text-cell-sheet-keyboard: base 3 pass, 2 fail ("Enter opens the phone text sheet and Save restores focus", "F2 opens the phone text sheet and Save restores focus": no sheet field). Tip 5/5. Desktop F2 popup, desktop Enter opening the row, and the numeric column keeping its popup pass at both.
- Item 3, add-items-dataset-toolbar: base 3 pass, 2 fail (min-width 540 at 360 and 390). Tip 5/5. 600/768/1440 keep 540 at both.

## Real browser (Playwright, Chromium 143.0.7499.4 headless, vite harnesses mounting the real components, network mocked)
Item 1 mounts the real chain: DashboardLayout → ObserverWrapper → ObservePage → Traces, Spans and Sessions, with 57 rows and many columns.

| viewport | doc scrollWidth | pane client/scroll | Next x (base → tip) | Back x | page size x | grid scroller |
|---|---|---|---|---|---|---|
| 360x780 | 360 → 360 | 360/459 → 360/360 | 393..456 (off-screen) → 222..285 | 208..273 → 37..102 | 79..135 → 128..184 | 328, unchanged |
| 390x844 | 390 → 390 | 390/459 → 390/390 | 393..456 (clipped) → 252..315 | 208..273 → 67..132 | 79..135 → 128..184 | 358, unchanged |
| 768x1024 | 768 | 768/768 | 670..733 both | 485..550 | 128..184 | 736 |
| 1440x900 | 1440 | 1240/1240 | 1342..1405 both | 1157..1222 | 328..384 | 1208 |

- At the tip, clicking Next by viewport coordinates with no scroll at all sent cursor offset-25 and loaded page 2. This passed in all 6 phone cases (traces, spans and sessions at 360 and 390).
- The grid still scrolls sideways inside its own scroller: it moved 200 px while pane and document scrollX stayed 0.
- 768/1440: all 42 control, pager, toolbar, grid and scroller rects are identical at base and tip. A verifier reproduced every number above independently.

Item 2 uses a real AgGridReact wired with the changed handler, the real TextCellSheet and the real TextCellEditor. The steps are: Tab into the grid, arrow to row 2 "question", then press the key.

| viewport | base | tip |
|---|---|---|
| 360x780 | Enter opened the row; F2 opened the 328x112 popup | Enter and F2 open the sheet. Focus returns to cell 2/question after Save (2 of 2), Escape (2 of 2) and Cancel (1 of 1). ArrowDown then reaches 3/question. |
| 390x844 | Enter opened the row; F2 opened the 358x85 popup | Same as 360 |
| 768x1024 / 1440x900 | Enter opens the row; F2 opens the 360x85 popup | Identical trace; the F2 screenshot is byte-identical |

At the tip no popup textarea attaches on a phone key edit. A double tap still opens the same sheet and returns focus.

Item 3 mounts the real AddItemsDialog on the Dataset step, with a long dataset name.

| viewport | toolbar client/scroll | selector width | inside toolbar |
|---|---|---|---|
| 360x780 | 311/540 → 311/311 | 540 → 311 | no → yes |
| 390x844 | 341/540 → 341/341 | 540 → 341 | no → yes |
| 768x1024 | 719/719 both | 540 both | yes |
| 1440x900 | 1213/1213 both | 540 both | yes |

On phones the Dataset label and value are readable and the value wraps. The same rule also applies to Project and Version (Trace, Span and Session selectors) and to Test and Execution run (Simulation selector).

## Adversarial verification (one gpt-6.2-sol verifier per item) and follow-ups
- Item 2 (medium): Enter or F2 on a loading stub row or a pinned summary row opened an empty sheet. **Fixed** in 7b70f6f1: the key route now needs a loaded row (`data.row_id`) that is not pinned. The 5 vitest tests pass again. The verifier's shots i2-verify-tip-*.png show the state before this fix. The fix was not re-run in the browser before the deadline.
- Item 3 (high, edge case): an 1800-character dataset name wrapped without limit and grew the toolbar until the grid had 0 px. **Fixed** in 57d9e11d: the value is clamped to two lines below sm. The 5 vitest tests pass. The verifier's shots i3-verify-*-name-1800.png show the state before this fix. The fix was not re-run in the browser before the deadline.
- Item 1 (high, **OPEN**): this case needs a touch device on first run with the lazy PrimaryGraph chart loading more than 3 s late. The grid's viewport fit is then stale, so a tap at Next's centre hits the first-run "Ask AI" hint instead of the button. The horizontal fix holds there too: Next is fully inside the viewport. The verifier's suggested fix is to refit the grid height when the graph above it changes height. That belongs to the grid viewport-fit hook, which is outside this task's files, so it was not done and needs a follow-up task. With the normal chart timing, all 6 phone taps on Next reached page 2.

## Proof
- vitest, one file per run (300 s, 2 at a time), over every test file in the touched folders (projects/LLMTracing, projects/SessionsView, DataTab/DoubleClickEditCell, annotations/queues/items, with their __tests__). The implementers also ran: projects/ and projects/__tests__ (26 files: base 257/0, tip 257/0); DataTab plus DoubleClickEditCell (40 files: base 352 pass/10 fail, tip 354/8, all failures are the known gridEditCancellation clipboard cases); items (6 files, 38/38 at both). PASS_TO_FAIL by id: EMPTY in each implementer's run. Main-session census over the 206 files in the touched folders, stopped at the 63-minute mark: 197 of 206 files finished at base and 60 at the tip, 52 of them at both. Over those 52 files there are 655 ids: base 655 passed, 0 failed; tip 655 passed, 0 failed. **PASS_TO_FAIL by id: EMPTY.** The tip also ran 8 SessionsView files with no base result yet: 61 ids, all passed. Base had 2 non-zero exits, both in InstantEval/page (AskPage timed out, askViewer failed). Both are outside the changed code, and neither reached the tip run. Not run at both because of the time cap: 154 files, mostly LLMTracing/__tests__. The 3 new test files ran alone at the tip: 3/3, 5/5 and 5/5.
- eslint: 0 errors on every touched file; the warnings were already there at base. prettier --check: clean. Banned test-title words: 0.
- gitleaks 8.21.2 over 16260d8a..HEAD (at a70c38c8): no leaks found.

## Agents
Main session: Opus 5.5 (high). Workflow wf_feed709b-93d, 6 agents on gpt-6.2-sol: 3 implementers (harness, RED test, fix, base/tip browser runs) and 3 adversarial verifiers.

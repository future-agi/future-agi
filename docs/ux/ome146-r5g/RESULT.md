# OME-146 r5G result

Branch ome-146/seal-fixes-r5g, from ca4b07e6a8cc844b1be4168f1cc61e9aa286eba6 (origin/ome-146/seal-r5-full head checked; inputs SHA256SUMS OK).

Files changed:
- frontend/src/sections/projects/LLMTracing/TraceFilterPanel.jsx: FilterRow (renders "Select property first") and PropertyPicker.
- frontend/src/sections/projects/LLMTracing/CursorGridPagination.jsx: the Observe list's pager (Traces, Spans and Sessions use it).
- New tests: frontend/src/sections/projects/LLMTracing/__tests__/TraceFilterPanel.phoneConditionRow.test.jsx and CursorGridPagination.fabClearance.test.jsx.
Nothing under Alerts/** was touched, and neither was the assistant button (FalconAIFab.jsx).

## Commits
- 0a91fc5d 32b: below sm, property, type and operator each take a full line, and the value shares the last line with the remove button. The empty "Select property first" box gets the rest of that line (290 px at 360, 320 px at 390), and its text is cut with an ellipsis instead of spilling. The picker paper is capped at 100vw - 24 px.
- 90eee694 32e: the pager's bottom padding is calc(8px + var(--fa-fab-gutter, 0px)). useFabGutter sets that variable to 56 px while the assistant button shows (16 px offset plus its 40 px height) and to 0 px while it is hidden (drawer, dialog, Falcon sidebar).
- 7835ad0f 32b review follow-up: the stacked rows could put a lower row's picker partly below a short phone screen (verifier: 390x605, second row, paper bottom y=638, last option unreachable). Below sm the picker's max-height is now the larger free side of its trigger less 12 px (160..380 px), and Popper flips it to that side. The preventOverflow/flip modifiers now apply below sm only, so sm and up keep Popper's defaults (the reviewer saw a 6 px shift at 768/1440 with panelWidth=360 near an edge). A true/false value select loses its 140 px cap on a phone.

## RED proof (vitest, each new file run alone against base code vs tip)
- TraceFilterPanel.phoneConditionRow: at ca4b07e6, 4 of 5 fail (property/operator lines, empty-text overflow rules, picker width at 360 and at 390: 480 px > 336/366 px). "Leaves sm and up as they were" passes at both, as intended. At the tip: 6 of 6 pass (the sixth is the picker height check added in 7835ad0f).
- CursorGridPagination.fabClearance: at ca4b07e6, 4 of 6 fail (Next and the assistant button overlap by 36x24 px in the laid-out model at 1440, 768, 390 and 360). At the tip: 6 of 6 pass.

## Real browser (Playwright, Chromium 143.0.7499.4 headless)
These are vite component harnesses, not the authenticated app. 32b mounts the real TraceFilterPanel with the production theme and fonts. 32e mounts the real dashboard <main>, viewport-fit hook, CursorGridPagination and FalconAIFab inside a copy of the Observe wrappers. Network is mocked to empty 200s.

32b, panel open with an empty condition (base ca4b07e6 -> tip; the shots and 32b-measurements.json were re-taken at 7835ad0f and give the same numbers):
| viewport | row width | empty box WxH (scrollWidth/clientWidth) | property / operator line | picker overflow right | doc scrollWidth (panel / picker) |
|---|---|---|---|---|---|
| 360x780 | 312 | 24x28 (68/22) -> 290x28 (288/288) | 1/1 -> 1/2 | 120 -> 0 (12 px gaps) | 360/480 -> 360/360 |
| 390x844 | 342 | 28x28 (70/26) -> 320x28 (318/318) | 1/1 -> 1/2 | 90 -> 0 (12 px gaps) | 390/480 -> 390/390 |
| 768x1024 | 536 | 198x28, unchanged | unchanged | 0 | 768/768 |
| 1440x900 | 536 | 198x28, unchanged | unchanged | 0 | 1440/1440 |
- At 390 base, the spilled label overlapped the remove button by 18x15 px. At the tip it overlaps nothing at 360, 375, 390 or 599.
- Filters panel element rects, base vs tip: 768 had 54 of 54 equal. 1440 had 53 of 54 equal, the outer paper rect was identical and the screenshots were pixel-identical. The one difference was the Basic tab underline, 43 vs 42.97 px: a sub-pixel indicator measurement that varied between runs and is not styled by this change.
- Picker height re-check at 7835ad0f (independent agent, Chromium). Every picker stayed inside the screen and the document never scrolled sideways:
  | viewport | row | paper x,y,w,h | placement | gaps L,R,T,B |
  |---|---|---|---|---|
  | 390x605 | 2 | 12,301,366,292 | bottom | 12,12,301,12 |
  | 390x605 | 3 | 12,48,366,337 | top | 12,12,48,220 |
  | 390x620 | 2 | 12,301,366,307 | bottom | 12,12,301,12 |
  | 360x660 | 2 | 12,301,336,337 | bottom | 12,12,301,22 |
  | 360x660 | 3 | 12,48,336,337 | top | 12,12,48,275 |
  | 360x780 | 1 | 12,189,336,337 | bottom | 12,12,189,254 |
  | 390x844 | 1 | 12,189,366,337 | bottom | 12,12,189,318 |
  | 768x1024 | 1 | 28,191,480,337 | bottom | 28,260,191,496 |
  | 1440x900 | 1 | 28,191,480,337 | bottom | 28,932,191,372 |
  At max list scroll the last option was visible and hit-testable in every case. At 90eee694, the 390x605 row-2 paper had ended at y=638.
- Independent verifier at the tip: 375 and 599 fit as well. 600 px matched base across 1,165 element rects. Filled rows (string, number, date range, long property name, two rows) did not overflow.

32e, Next vs the assistant button (intersection; base -> tip):
| viewport | base | tip |
|---|---|---|
| 1440x900 | Next 17x31.8 px | none (Next bottom 819.8 vs button top 844) |
| 768x1024 | Next 17x31.8 px | none (943.8 vs 968) |
| 390x844 | page 3 25x24 at load; Next 40x24 once scrolled right | none (756 vs 788) |
| 360x780 | pages 2 and 3 17x24 each; Next 40x24 once scrolled right | none (692 vs 724) |
Previous and Results per page did not intersect the button at either revision. With the button hidden (a right drawer open), the gutter is 0 px and the pager padding is back to 8 px.

## Open points (reported, not fixed here)
- 32e: the padding only clears the button while the pager sits at the bottom of the screen or the scroll range. The 32e verifier found tip overlaps mid-scroll at 360x780: (a) a tall Trace layout (stacked Compare graphs push the grid down, and the 320 px minimum grid height then puts the pager below the fold; Next is covered 40x24 at some scroll positions), and (b) the Sessions tab scrolled 113 px sideways at vertical scroll 0 (40x24). Both clear at the end of the vertical scroll. At 360 with a coarse pointer, the first-run "Ask AI" hint can cover Previous until the first scroll dismisses it. Fixing these needs the list owners (Session-grid.jsx, Sessions-view.jsx, LLMTracingView.jsx) or a scroll-padding change, all outside this brief.
- CursorGridPagination is shared: in User details > Sessions (a fixed 50vh box) and agent Call Logs (78vh), the 56 px comes out of the grid while the button shows, even though that footer already clears it. An opt-in prop would need edits to those consumers.
- Phone width: at 360 and 390, Next still sits past the right edge until the pager is scrolled sideways, at both revisions (base behaviour).
- Native datetime inputs clip their text at 360/390 at both revisions (base behaviour).

## Proof
- vitest, frontend/src/sections/projects/LLMTracing (the only touched folder), each file run alone with a 300 s timeout, 4 at a time:
  - ca4b07e6: 167 of 167 files, all rc 0. 2164 unique test ids, 2164 passed, 0 failed.
  - Tip 7835ad0f: PARTIAL, stopped at the 60-minute limit on a host loaded by the browser harnesses. 41 of 169 files ran, all rc 0: 449 ids passed, 0 failed. They ran in impact order, starting with files that import TraceFilterPanel, CursorGridPagination, TraceGrid, SpanGrid, ObserveToolbar or LLMTracingView: 39 of those 63 files, including CursorGridPagination (3 files), every LLMTracingView file and the ObserveToolbar files. Also run alone at 7835ad0f, outside the census: TraceFilterPanel.test.jsx 241/241, TraceFilterPanel.phoneConditionRow 6/6, CursorGridPagination.fabClearance 6/6 (and CursorGridPagination 21/21 and .range 8/8 at 90eee694, with the pager file unchanged since).
  - PASS_TO_FAIL by id over every file run at the tip: EMPTY. 128 tip files were not reached, so the full-folder census is not complete.
- eslint (.eslintrc.cjs) on all 4 files: 0 errors (warnings only, already present in TraceFilterPanel.jsx, plus one react-refresh export warning). prettier --check: clean.
- Banned test-title words (charge|billing|credit|money|cost|double|paid) in the new tests: 0.
- gitleaks 8.30.0 (release checksum verified) over ca4b07e6..HEAD: no leaks found.

## Agents
Main session: Opus 5.5 at high effort. Workflow wf_d321bd64-055 had 5 agents on gpt-6.2-sol: the 32b harness, the 32e harness, an adversarial verifier for each, and a code reviewer. Workflow wf_120a7f9b-d72 had 1 gpt-6.2-sol agent for the picker height re-check at 7835ad0f.

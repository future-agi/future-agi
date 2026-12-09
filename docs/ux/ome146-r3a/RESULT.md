# OME-146 r3A — rows 32/33 (Observe tab row, toolbar, Save view popover, applied view tab)

Task #17587 (RESUME4). Branch `ome-146/seal-fixes-r3a`, from 28872a99 (r2b, row 35 Define
Alert), continued from f250a916. RED base = f5646323. Sealed snapshot = 2d0f8c38.
Status: DONE. Code head 0ece287135e35127ef6a9d8a5fbe36f5e3c26287 (last source commit); shots cbcd6f1e; final branch head (this report) is given in the task result and the board note `patch:ome-146/seal-fixes-r3a`.
Regenerate the patch: `git format-patch 28872a99..origin/ome-146/seal-fixes-r3a` (source-only commits: d97c0a20 ab22d1b0 f250a916 4b45045f 8f63ee5f bb63092e 0ece2871).

## Commits (28872a99..HEAD), all nik13 <oss@futureagi.com> author and committer

| sha | what |
|---|---|
| d97c0a20 | Test: Observe tab row and toolbar stay inside the content width instead of scrolling the page sideways |
| ab22d1b0 | Observe tab row wraps the toolbar under the tabs and scrolls the tabs inside their own strip, so nothing runs past the content edge at 1440 or on a phone |
| f250a916 | Flow OBS-E2E-067 checks the Observe tabs, create-view button and toolbar stay inside the content width at 1280 and 1440 with no sideways page scroll |
| 4b45045f | Test: on a phone the Observe toolbar keeps Filter, date, search and Evaluate in view and puts Bookmarked and Display in a More menu |
| 8f63ee5f | Test: the Save view popover and the applied saved-view tab stay in view, with the tab's close (x) tappable on a phone |
| bb63092e | The applied saved-view tab stays fully inside the tab strip after the page settles, at 1440 and on a phone, and shows its close (x) so it can be tapped |
| 0ece2871 | On a phone the Observe toolbar fits in two lines: Bookmarked and Display move into a More menu (Trace/Spans, search, date, Filter and Evaluate stay in view); sm and up unchanged |
| cbcd6f1e | Shots (docs/ux/ome146-r3a/, STEPS.md) |
| 265f3e06 + next | this report (draft, then final) |

## Rows

### Row 32 — Observe project toolbar and tab bar: FIXED
- frontend/src/components/observe-tabs/ObserveTabBar.jsx:469 the row wraps (toolbar beside the tabs when both fit, under them otherwise); :488 `data-observe-tab-strip` fixed + saved-view tabs scroll inside their own strip (min-width 0), "+" pinned after it; toolbar slot min-width 0 / max-width 100%.
- frontend/src/sections/projects/LLMTracing/ObserveToolbar.jsx:348 controls wrap inside the width they get (right-aligned from md); :232 `isPhone` (below sm): :474 Bookmarked and :537 Display leave the bar, :553-559 a 26px "More" button (aria-label "More", red dot while Bookmarked is on) opens a menu with "Bookmarked" (menuitemcheckbox, aria-checked) and "Display" (opens the same DisplayPanel, mounted once). sm and up: same DOM and every control's x/y/w/h identical to f250a916; button sizes identical to f5646323.
- Tests: ObserveTabBar.layout.test.jsx, ObserveToolbar.fitsWidth.test.jsx (d97c0a20); ObserveToolbar.moreMenu.test.jsx (4b45045f).
- Shots: 32a-traces-toolbar-{390,1440}-light.png, 32b-traces-toolbar-saved-views-{390,1440}-light.png, 32c-more-menu-open-390-light.png.
- Measured (real Chromium, harness, content box 216..1424 at 1440, 16..374 at 390):

| tree | width | views | page sideways (main) | "+" x | right-most control |
|---|---|---|---|---|---|
| f5646323 | 1440 | 0 | 222 | 756 | 1662 (Bookmarked cut, Display/Evaluate off screen) |
| f5646323 | 1440 | 1 | 395 | 929 | 1835 |
| f5646323 | 390 | 0 | 498 | 556 | 888 |
| tip | 1440 | 0 / 1 | 0 | 756 / 926 | 1424 |
| tip | 390 | 0 / 1 | 0 | 348 | inside 16..374; toolbar 2 lines (Trace/Spans + search; Past 7D, Filter, More, Evaluate 16..354) |

  At 1440 the toolbar now sits on a second line under the tabs (tab Paper 64.4 -> 98.4 px high): one line cannot hold 536 px of tabs + 872 px of toolbar in the 1208 px content box; 1440 was broken at base (222/395 px sideways), so this is allowed by the brief.

### Row 33 — Spans view, Save view popover, applied view tab: FIXED
- frontend/src/components/observe-tabs/ObserveTabBar.jsx:415-456 the active tab is scrolled into the strip window again whenever the strip, its sections or the active tab change size (ResizeObserver; fonts arriving late had left the applied tab 12-24 px past the strip edge at the r2 tip); observer disconnects on unmount.
- frontend/src/components/observe-tabs/CustomViewTab.jsx:144 (applied view tab) close (x) visible on the active tab (it already took its space: same tab width at 1440).
- frontend/src/components/traceDetail/SaveViewDialog.jsx (Save view popover, `SaveViewPopover`): unchanged — it fits once "+" is in view (paper 54..374 at 390, 24..344 at 360, 632..952 / 1104..1424 at 1440; every part inside the paper, nothing clipped).
- Test: ObserveTabBar.saveViewInView.test.jsx (8f63ee5f).
- Shots: 33a-save-view-popover-{390,1440}-light.png, 33b-applied-view-after-reload-{390,1440}-light.png.
- Measured applied tab (x..right vs strip right edge): 390: 187..344 / 344 (1 view), 92..344 (5 views, 38-char name ellipsised at 200 px with full name in tooltip/accessible name); 1440: 765..922 (1 view, identical to base), 1142..1394 / 1394 (5 views; base 1266..1518 off screen). Base 390: tab at 565 / 1066 off screen, "+" at 649, page 498-602 px sideways.

### Components rendered (named per brief)
ObserveHeader.jsx itself: unchanged (its header box fits at 390 and 1440 at every tree). Tab row: ObserveTabBar.jsx (+ FixedTab.jsx unchanged, CustomViewTab.jsx = applied view tab), SaveViewDialog.jsx = Save view popover (unchanged), ObserveToolbar.jsx portalled into #observe-toolbar-slot.

## Row-33 verdict vs 2d0f8c38: PRE-EXISTING (r2 verdict CONFIRMED, two corrections)
- 2d0f8c38..f5646323 (and ..5a1ff720) on observe-tabs, ObserveToolbar.jsx, InputOutputSearch.jsx, InstantEval, toolbarStyles.js, SaveViewDialog.jsx, ObservePage.jsx, ObserveHeader.jsx, layouts: only ObserveHeader.jsx changes (+14/-3): a Prettier re-wrap and the header action box getting flexWrap/flexShrink 1/minWidth 0 below sm (can only narrow; it is in the header Paper, not the tab-row Paper).
- Measured in Chromium, 12 runs: sealed 2d0f8c38 and base f5646323 identical at 390 and 1440, views 0 and 1 (390: main 888/390, "+" 556 / 649, applied tab 565..722; 1440: 222 / 395 px sideways, Evaluate right 1662 / 1835).
- Corrections to the r2 note: (1) the sideways scroller is `<main>`, not the document (document scrollWidth = viewport; r2's 888/1662 figures are main's); (2) the pre-fix popover does not need the page scrolled — MUI clamps the paper to 54..374 while its "+" anchor is off screen at x 556/649, so the popover is detached from its button (same defect).

## OBS-E2E-067 (e2e/flows/observe/tab-bar-one-line.spec.ts), rewritten in f250a916
Seeding (trace -> project, two saved views via API, pg check of 2 views) and the flowAnnotation shape are kept (id, area, steps, backendChecks; userGoal and last step reworded). Changed assertions:
- REMOVED "create-view button and toolbar slot start on the same row (SAME_ROW_TOLERANCE)": it only held by overflowing the content box (the 222 px the walk measured); the fixed layout drops the toolbar under the tabs when both do not fit.
- KEPT/EXTENDED "nothing overlaps": was "+" vs the whole slot box; now "+" vs every visible toolbar button/input.
- ADDED: document scrollWidth <= viewport and `<main>` scrollWidth <= clientWidth + 1 (no sideways page scroll); "+", the Trace tab and both saved-view tabs inside the tab row and the viewport; every visible toolbar control inside the row and the viewport.
- FLOWS.md regenerated with the catalog script (`node scripts/flow-catalog.mjs --check`: "FLOWS.md is current").
- Not run against the full e2e stack on this VM (no backend stack here); its assertions were checked by round 2 against the harness page (pass on the fix, fail at base).

## RED proof (each test file copied into the f5646323 tree, run, removed; then run at tip)
- ObserveTabBar.saveViewInView.test.jsx: base 5 failed (5); tip 5 passed (5). (writer + independent verifier)
- ObserveToolbar.moreMenu.test.jsx: base 3 failed | 1 passed (4) (the passing one is the 1440 "unchanged" case); tip 4 passed. (writer + verifier)
- ObserveTabBar.layout.test.jsx (d97c0a20, tab-bar describe rewritten): base 5 failed | 1 passed (6) (the passing one is the kept pre-existing InputOutputSearch case); tip 6 passed.
- ObserveToolbar.fitsWidth.test.jsx (d97c0a20): base 2 failed (2); tip 2 passed.
- All four re-run by the lead at 00:5x UTC, one file at a time; base tree left clean.

## Proof at tip vs f5646323 (one tree at a time)
- vitest, folders src/components/observe-tabs, src/sections/projects/LLMTracing, src/components/traceDetail, per file, `timeout 300`, 2 files at a time with 1 worker each: base f5646323: 240 files, all rc 0, 3138 passed, 0 failed. Tip (0ece2871): 243 files, all rc 0, 3151 passed, 0 failed, 0 skipped. NEW failures by test id: 0. PASS_TO_FAIL by id: 3 ids, all REMOVED not failing — the old `ObserveTabBar stays on one line at laptop widths` describe in ObserveTabBar.layout.test.jsx ("stops wrapping the row from md up and keeps the toolbar's content floor", "drops the saved-view scroller floor to 80px below the md breakpoint", "keeps no scroller floor without saved views"); they pinned the md nowrap/min-content contract that caused the 222 px overflow and were replaced in d97c0a20 by the 5 `fits the content width` tests. 16 new test ids at tip, all passing. The two known OME-890 hangs (RunExperiment promptPrefillReadiness, runExperiment snakeCase) are not in these folders; the runner excludes them by name anyway.
- eslint (frontend/.eslintrc.cjs) on the 7 touched frontend files: 0 errors, 5 warnings (the same 5 at base on the same files).
- prettier --check (frontend/.prettierrc) on the 7 touched frontend files: clean. e2e/ has no prettier config or dependency; the frontend config flags the base version of the e2e spec too, so it is not a gate there.
- conflict markers in non-test source: 0.
- banned test-title words (charge|billing|credit|money|cost|double|paid) in added tests: 0.
- gitleaks 8.21.2 `git --log-opts=28872a99..HEAD`: 7 commits scanned, no leaks; re-run at the final head: see task result.

## Residual (not blocking the brief; outside my files)
- At 360 the toolbar takes 4 lines (the 240 px search box in InputOutputSearch.jsx does not shrink; Evaluate wraps alone). Nothing is clipped or off screen. Next step if wanted: InputOutputSearch.jsx search width `{xs: "100%", sm: 240}` (not my file).
- Not-active saved-view tabs still show their close (x) only on hover (tap the tab first). 12 px close icon, no keyboard focus. Save view popover close icon has no accessible name (SaveViewDialog unchanged from base).
- Trace drawer span-name truncation at 390 (row 32 note) is in traceDetail tree files, not mine.
- Commit 0ece2871's message says "two lines": true at 390 without Save view; 3 lines with Save view shown, 4 at 360.

## Workflow
1 Workflow (wf_c50ac112-450), 6 agents, all claude-opus-5-5 effort high (no Sonnet): harness, writer save-view, writer more-menu, verifier save-view (PASS), verifier more-menu (PASS), row-33 verdict.

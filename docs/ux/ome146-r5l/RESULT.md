# OME-146 r5L result

Branch ome-146/seal-fixes-r5l, from 16260d8a2e5f0aaf971b68ba882a88a03df3d984. Before starting I checked that origin/ome-146/seal-r5ghij pointed at that commit and that the inputs passed SHA256SUMS. Code head is 77bbe39b7. The commit that adds this file is the branch head; its 40-hex sha is in the board task result and in the note `patch:ome-146/seal-fixes-r5l`.

## Commits (author and committer nik13 <oss@futureagi.com>, each pushed straight after it was made)
| sha | rows | behaviour |
|---|---|---|
| 06e8768c9 | 24c + 38a (items 1-2) | Keep Sort and More in reach on the phone Data toolbar |
| 6fae2d114 | 24a (item 3) | Keep leaderboard medal help clear of the selection bar |
| 77bbe39b7 | 35k-a/b/c (item 4) | Close alert picker menus when keyboard focus leaves |

Items 1 and 2 share one commit. They have one root cause and one fix, so a separate commit for item 2 would be empty.

## Files
- Items 1-2 (the Data toolbar of the experiment and dataset compare pages, and its More menu):
  - frontend/src/sections/experiment-detail/results/RunResultsView.jsx: the `results-toolbar` row and the box that holds the selection bar.
  - frontend/src/sections/experiment-detail/results/ResultsToolbar.jsx: the Search, Show, Filter and Sort group.
  - frontend/src/sections/experiment-detail/ExperimentBarRightSection/ExperimentBarDataRightSection.jsx: the action bar with More.
  - Test: results/__tests__/r5l-toolbar-phone-wrap.test.jsx.
  - The dashboard layout (frontend/src/layouts/dashboard/main.jsx) is NOT changed. With the toolbar fixed, nothing on the compare page is wider than the screen any more. A guard of `overflow-x: clip` next to `overflow-y: auto` would compute to `hidden`, and a hidden box can still be scrolled by focus, so the guard would not fix 38a on its own. For that reason the Settings, keys and Observe pages needed no re-check.
- Item 3: frontend/src/sections/develop-detail/ExperimentTab/SelectionBar.jsx and LeaderboardFooter.jsx. Test: ExperimentTab/__tests__/r5l-selection-bar-medal-line.test.jsx. ExperimentRunCards.jsx is unchanged, because the cards already reserve the shared gutter variable, which now holds the measured value.
- Item 4: frontend/src/sections/projects/Alerts/components/AlertSettingsForm.jsx. Its pickers now use a local AlertSelect (field and menu). Test: Alerts/__tests__/r5l-alert-select-tab-closes.test.jsx. These are unchanged: CreateAlertsDrawer.jsx (and its focus logic), AlertDateRangeStrip.jsx, AlertConfiguration.jsx, SelectAlertType.jsx, and the shared src/components/FromSearchSelectField.
- Not touched: anything r5K owns (projects/LLMTracing/**, project/**, develop-detail/DataTab/**, annotations/**).

## Root cause, items 1-2 (24c, 38a)
In RunResultsView the toolbar row was `flex-wrap: nowrap`. Inside it, ResultsToolbar's Search, Show, Filter and Sort group was also `nowrap` with `flex-shrink: 0`. At 390 px their combined width (Search, Show menu, Filter, Sort, live status, runs chip and action bar) was more than the 366 px row. Because the row did not clip, it spilled into the dashboard `<main>`, which is `overflow: auto`. As a result `<main>` scrolled sideways, the Sort control was cut, and the action bar was squeezed to a zero width, leaving More off-screen. When the keyboard focused More, the browser scrolled `<main>` sideways to reveal it, and nothing scrolled it back after the menu or drawer closed. That is why Back, the switcher, the status and the header stayed shifted.

The fix applies below sm (600 px) only:
- The row and the Search/Show/Filter/Sort group wrap. The group may shrink (`min-width: 0`, `max-width: 100%`).
- The action bar (More) and the selection bar each take a full line (`flex-basis: 100%`).

With nothing wider than the screen, `<main>` can no longer scroll sideways, so focus cannot shift it. From sm up the generated styles are the same as before, and the 768 and 1440 rects below are identical.

## Root cause, item 3 (24a)
The selection bar floats above the leaderboard footer. The grid reserved a fixed gutter equal to the bar's height plus 16 px. The "Medal: …" legend is a sibling under the grid, and the bar sits lower than the grid's end, so the legend stayed under the bar.

Now, at sm and up, the gutter is the room the bar really covers, plus 8 px: max(bar height, end of the table slot minus the bar's top). The legend moves up by the same gutter. A ResizeObserver on the bar, `<main>` and the table slot keeps the value current, and so do window resizes and any scroll (one capture-phase listener). The scroll listener was added after review: a scroll moves the table without resizing anything. The bar's own place above the footer is re-read on scroll too. When the selection clears, the gutter is removed. Phone spacing is unchanged.

## Root cause, item 4 (35k)
The alert form used the shared FormSearchSelectField. It opens a modal MUI Popover on focus, and its blur handler did not close that Popover. On Tab, focus moved on but the menu stayed open, and each picker reached next opened another page-wide overlay over the fields that followed and over Cancel and Create Alert. The shared component exposes no controlled open state and no close-on-blur option.

The alert form now has a local picker. Its menu is a non-modal Popper inside the field's FormControl:
- Focus leaving the field and its options (Tab or Shift+Tab) closes the menu.
- ArrowDown and ArrowUp move into the options and Enter chooses one. Escape closes the menu, and so does a click away.
- Clicking the field and then an option works as before.

Two more changes came from review:
- The menu height is capped to the room on one side of the field inside the drawer, at every width.
- Long option names end in an ellipsis instead of scrolling sideways.

The group headers of the Metric picker are kept. The thin dividers between its groups are dropped.

## RED proof (new tests against the base component code)
- r5l-toolbar-phone-wrap.test.jsx: base 2 failed / 0 passed (no phone wrap, no min-width rule); tip 2/2 pass.
- r5l-selection-bar-medal-line.test.jsx:
  - At base: 3 failed / 1 passed. The legend intersects the bar at 1440 and at 768, and again after a resize. The phone case passes by design.
  - At the tip: 5/5 pass, including the scroll case added after review.
  - With only the scroll listener removed, the scroll case fails (1 failed / 4 passed).
- r5l-alert-select-tab-closes.test.jsx: base 2 failed / 0 passed (the Interval options stay after Tab; ArrowDown and Enter do not choose); tip 2/2 pass.

## Real browser (Playwright 1.57, Chromium headless shell 143, build 1200)
Each lane used a component harness that mounts the real components with the app theme, React Query and a router, with the network mocked. The data has the lb-seed shape: 5 runs, 2 vs 3 evaluators, 2 experiments. The harnesses were deleted afterwards. The numbers below were measured at the lane fixes. The review follow-ups listed above were checked by unit tests only and were not re-measured in the browser.

### Items 1-2 (24c, 38a)
The real toolbar row sits inside the real dashboard `<main>`. Rects are x,y,w,h. SW/CW means scrollWidth/clientWidth. "Main SL" is `<main>`.scrollLeft at load / after Tab to More / after Escape from More / after Escape from the Download dialog. Values are base → tip; a single value means unchanged.

| Mode | Viewport | Toolbar rect | Toolbar SW/CW | Sort rect | More rect | Document SW | Main SW/CW | Main SL |
|---|---|---|---|---|---|---:|---|---|
| Experiment | 390×844 | 12,155,366,32 → 12,155,366,140 | 604/366 → 366/366 | 313,155,126,32 → 12,195,126,32 | 558.58,157,65,28 → 313,267,65,28 | 390 | 616/390 → 390/390 | 0/226/226/226 → 0/0/0/0 |
| Experiment | 360×780 | 12,155,336,32 → 12,155,336,140 | 604/336 → 336/336 | 313,155,126,32 → 12,195,126,32 | 558.58,157,65,28 → 283,267,65,28 | 360 | 616/360 → 360/360 | 0/256/256/256 → 0/0/0/0 |
| Experiment | 390×600 | 12,155,366,32 → 12,155,366,140 | 604/366 → 366/366 | 313,155,126,32 → 12,195,126,32 | 558.58,157,65,28 → 313,267,65,28 | 390 | 616/390 → 390/390 | 0/226/226/226 → 0/0/0/0 |
| Experiment | 768×1024 | 12,155,744,32 | 744/744 | 313,155,126,32 | 691,157,65,28 | 768 | 768/768 | 0/0/0/0 |
| Experiment | 1440×900 | 12,115,1416,32 | 1416/1416 | 506,115,154,32 | 1363,117,65,28 | 1440 | 1440/1440 | 0/0/0/0 |
| Dataset | 390×844 | 12,155,366,32 → 12,155,366,140 | 620/366 → 366/366 | 313,155,126,32 → 12,195,126,32 | 574.58,157,65,28 → 313,267,65,28 | 390 | 632/390 → 390/390 | 0/242/242/242 → 0/0/0/0 |
| Dataset | 360×780 | 12,155,336,32 → 12,155,336,140 | 620/336 → 336/336 | 313,155,126,32 → 12,195,126,32 | 574.58,157,65,28 → 283,267,65,28 | 360 | 632/360 → 360/360 | 0/272/272/272 → 0/0/0/0 |
| Dataset | 390×600 | 12,155,366,32 → 12,155,366,140 | 620/366 → 366/366 | 313,155,126,32 → 12,195,126,32 | 574.58,157,65,28 → 313,267,65,28 | 390 | 632/390 → 390/390 | 0/242/242/242 → 0/0/0/0 |
| Dataset | 768×1024 | 12,155,744,32 | 744/744 | 313,155,126,32 | 691,157,65,28 | 768 | 768/768 | 0/0/0/0 |
| Dataset | 1440×900 | 12,115,1416,32 | 1416/1416 | 506,115,154,32 | 1363,117,65,28 | 1440 | 1440/1440 | 0/0/0/0 |

- Pointer clicks without force opened both Sort and More at 390×844, 390×600 and 360×780, in both modes.
- At the tip, the rects of Back, the switcher, the status and the header were identical before Tab and after each Escape. At 390×844 they were 12,48,45,28 / 65,48,118,28 / 191,54,83,16 / 12,80,366,18.
- With the real experiment Edit drawer, closing it left no modal layer, and `<main>`.scrollLeft after Escape went from 226 at base to 0 at the tip at 390×844 (256 → 0 at 360×780; 226 → 0 at 390×600).
- The harness's base overflow (604 px) differs from the walk's 520 because the header is a stand-in and the data is mocked.

### Item 3 (24a)
One Prompt run and one Agent run are selected, measured at scroll end. Rects are left,top,right,bottom; values are base → tip.

| Viewport, layout | Medal text | Bar | Medal ∩ bar | Last row/card | scrollHeight / scrollTop |
|---|---|---|---|---|---|
| 1440×900 table | 232,854,582.84,870 → 232,798,582.84,814 | 321.31,822,1318.69,862 | yes → no (8 px gap) | 812,426,1428,474 | 558/0 |
| 768×1024 table | 32,978,382.84,994 → 32,888,382.84,904 | 16,912,752,986 | yes → no (8 px gap) | 312,474,884,522 | 600/0 |
| 1440×900 cards (forced) | 244,786,420.17,802 → 244,778,420.17,794 | 321.31,844,1318.69,884 | no → no | 224,656,553.39,774 → 224,648,553.39,766 | 937/37 → 945/45 |
| 768×1024 cards (forced) | 44,871,220.17,887 → 44,849,220.17,865 | 16,912,752,986 → 16,915,752,989 | no → no | 24,741,353.39,859 → 24,719,353.39,837 | 976/0 → 998/22 |
| 390×844 cards | 44,628,220.17,644 (unchanged) | 16,686,374,828 | no → no | unchanged | 1039/243 |

With no selection, every rect and scroll metric is identical at base and tip. The last row or card never meets the bar.

### Item 4 (35k)
The real CreateAlertsDrawer, keyboard only, Tab through both steps from the first control to Create Alert, then Shift+Tab back. At each focus I recorded: the rect, whether it is inside the viewport, whether `elementFromPoint` at its centre is the control, and the number of open menus.

| Viewport | Type step hit | Configuration forward hit | Configuration reverse hit | Max open menus | Drawer SW/CW/SL |
|---|---:|---:|---:|---:|---|
| 390×844 | 7/7 → 7/7 | 16/29 → 29/29 | 0/28 → 28/28 | 4 → 1 | 390/390/0 |
| 390×600 | 7/7 → 7/7 | 16/29 → 29/29 | 0/28 → 28/28 | 4 → 1 | 390/390/0 |
| 1440×900 | 7/7 → 7/7 | 15/28 → 28/28 | 0/27 → 25/27 | 4 → 1 | 1440/1440/0 |

- The one open menu at the tip belongs to the focused picker, which opens on focus. Once Tab leaves it, 0 menus are open.
- At 390×600, Cancel (20,552,172,32) and Create Alert (200,552,170,32) are reachable and not covered at every stop. At base they were missed with 4 menus open.
- The two 1440 reverse misses are the drawer's sticky header over Static value and over Toggle chart height when they scroll under it. No menu was open at either. That is the drawer's focus logic, which is out of scope here.
- At all three sizes, ArrowDown then Enter chose "5 minute interval", and clicking "15 minute interval" chose it. Clicking "Span response time" in the longer Metric menu worked too.

Shots: see STEPS.md.

## Review (one workflow, wf_3ad6efe8-2f4: 3 fix lanes and 3 adversarial reviewers, all on gpt-6.2-sol)
- Toolbar, major: below sm the selection bar's box had a zero flex basis, so the wrap could squeeze its More button. Fixed in 06e8768c9 with `flex-basis: 100%` below sm (`0%` from sm, as `flex: 1` gave before).
- Medal line, major: the gutter went stale on scroll. Fixed in 6fae2d114 with a capture-phase scroll listener for both the gutter and the bar's place above the footer, plus a test.
- Alerts, minor ×2: the menu height was capped only below sm, and long labels scrolled sideways. Both are fixed in 77bbe39b7.

## Proof
- vitest, one file per run (300 s each), over every test file directly in the touched folders and their `__tests__` folders: experiment-detail/results (65), ExperimentBarRightSection/__tests__ (6), ExperimentTab (77), Alerts/components (2) and Alerts/__tests__ (82). That is 232 files at base, plus the 3 new ones at the tip.
  - Base (16260d8a, a separate worktree): 192 of 232 files have results. The 40 missing files (38 Alerts/__tests__, 2 Alerts/components) were stopped because of the time cap.
  - Tip (77bbe39b7): 117 files have results, run in this order:
    1. the 3 new files;
    2. all 50 files that import a touched component (RunResultsView, ResultsToolbar, SelectionBar, LeaderboardFooter, ExperimentRunCards, AlertSettingsForm, CreateAlertsDrawer and similar);
    3. the 6 ExperimentBarRightSection files;
    4. other files until the cap.
  - Files run at both: 114. Base had 769 ids (768 passed, 1 failed); the tip had 769 ids (768 passed, 1 failed).
  - **PASS_TO_FAIL by id: EMPTY.** The only failure, in alert-edit-preview-range-sentence, fails the same way at base; r5D, r5F and r5J recorded it too.
  - The 3 new files exist only at the tip: 9 ids, all passed.
  - Not run at both because of the cap: 118 files (43 experiment-detail/results, 6 ExperimentTab, 64 Alerts/__tests__, 2 Alerts/components, plus 3 base-only gaps). Coverage is therefore partial. The host load was 16 to 21 on 8 CPUs while the workflow agents ran.
- eslint (.eslintrc.cjs) on the 9 touched frontend files: 0 errors and 16 warnings. All the warnings are react-refresh/only-export-components or exhaustive-deps, the same as at base. `prettier --check`: clean.
- Banned test-title words (charge|billing|credit|money|cost|double|paid): 0 in the 3 new test files.
- gitleaks 8.21.2 over 16260d8a..HEAD: no leaks found (3 code commits; the RESULT commit is scanned again before the note is posted).

## Agents
Main session: Opus 5.5. Workflow wf_3ad6efe8-2f4: 6 agents on gpt-6.2-sol (3 fix lanes, 3 reviewers).

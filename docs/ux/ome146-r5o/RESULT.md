# OME-146 r5O result

Branch `ome-146/seal-fixes-r5o`, created from 978042202fcca3afef78c17c9d1f992e47647896 (checked: origin/ome-146/seal-fixes-r5m contains it; inputs passed SHA256SUMS). Author and committer of every commit: nik13 <oss@futureagi.com>. Each commit was pushed as soon as it was made. No force-push and no merges. The head sha is in the board result.

## Status
| Item | Row | Status | Commits |
|---|---|---|---|
| 1 alert drawer focus geometry | 35k | **DONE** | 638b999fb, b25b28e11 (review follow-up: the Project list no longer covers Next at 1440) |
| 2 legacy compare lanes | 24c | **PARTIAL**: the main classic views are fixed. Review found three views that still hide saved answers (see Gaps) | 15b7446f1 |
| 3 legacy compare header at 390/360 | 24c | **PARTIAL**: 5/5 actions are reachable when the row maps to an example. When the row has no example (404), Copy task ID and Expected are absent (3/5) | f908e14a4 |

The supervisor restarted at about 23:15 UTC and killed the fix-up lanes. The alerts fix-up had finished its edit, so I tested it and committed it as b25b28e11. The compare fix-up had no edits, so the item 2 and 3 gaps below remain open.

## Item 1: root cause (confirmed, with one correction)
- Confirmed: r5M's in-flow Threshold menus (`menuInFlow`, scrollIntoView, scrollMarginBottom 88) grew the drawer's scroll body by 85 px each time they opened. r5M's Project chooser also used an inline replacement for the Popper that ignored its open state, so MUI's "No option found" panel stayed mounted after the list was dismissed.
- Correction: on its own, the 85 px growth does not explain the two focus misses.
  - Emails at 390×844: the inner input already cleared the footer. It was the surrounding outlined box that sat 52.11 px under it. Taking the menu out of flow, or removing the date-strip padding, left that overlap unchanged.
  - Percentage change at 390×600: the drawer measured the inner radio button, not its taller wrapped label.
  - Both are fixed in AlertSettingsForm.jsx without touching CreateAlertsDrawer.jsx:
    - Tab reveals the whole Emails box. Pointer focus does not move it.
    - On phones, the radio's focus box stretches to the wrapped label.
- Fix:
  - AlertSettingsForm.jsx: out-of-flow Poppers again. On phones, the Threshold options open above Value. Interval and the chart controls stay under the Metric menu.
  - SelectProject.jsx: the real Popper, mounted inside the dialog, with room for the input halo and the active-option ring.
  - CreateAlertsDrawer.jsx, AlertDateRangeStrip.jsx and alert-create-focus-above-footer-390 are unchanged.

## Item 2: which option, and why
Both options, chosen per lane, using data the page already loads:
- Read only:
  - model_hub/views/task_comparison.py:41-49 calls services/task_comparison.py:85-99 and 156-176. These map one example and can return 404.
  - services/task_legacy.py:70-161 returns a classic lane's saved cells as unscored trials, or empty trials when no cell maps.
  - The Matrix (views/dataset_results.py:26-31, services/results_catalog.py:50-60) lists ExperimentRun records only, so the classic rail's skeletons never resolved.
- When the response has saved cells, the lane shows the saved answer with "Saved result · not scored", never "Didn't run".
- When a lane can't be mapped (empty, or a 404 for the row), the page shows one line with a link to Experiments. The link comes from the unchanged `legacyCompareBackHref`.
- The task rail resolves to the current task, or to that line. It never shows skeletons.
- Files: TaskCompareWorkspace.jsx, useWorkspaceData.js, workspaceModel.js (`laneVerdict` only; `legacyCompareBackHref` is untouched) and storyGrid.js.

## Item 3
TopBar.jsx, below sm only: the header wraps. Lanes, Copy link and Ask Falcon get their own full-width row. Copy task ID and Expected stay with the task title. The sm-and-up rules are unchanged.

## RED proof (BASE 978042202 → tip)
- Item 1, Alerts/__tests__/r5o-alert-menus-overlay.test.jsx: 6 failed → 6/6 pass.
  - Test ids: "overlays both phone Threshold menus and dismisses them without a focus trap"; "reveals the whole Emails field on Tab without moving it on a click"; "overlays Project results inside its dialog"; and "Escape / Tab / Shift+Tab dismisses the empty Project results without closing the dialog".
  - alert-create-focus-above-footer-390 is unchanged: 3/3 pass.
  - r5m-alert-create-picker-layout.test.jsx was changed:
    - "keeps both Threshold menus in flow before the Value label at 390px" was replaced, because in-flow is the regression.
    - "keeps Next in place through a click when the Project list is open" was renamed to "dismisses the Project list without swallowing a click on Next".
- Item 2, task-compare/__tests__/r5o-legacy-lanes-state.test.jsx: 4 failed → 4/4 pass.
- Item 3, task-compare/__tests__/r5o-header-wrap.test.jsx: 1 failed / 1 passed → 2/2 pass. The desktop case passes at both.

## Real browser (Playwright, Chromium; real components with the network mocked; harnesses deleted)
### Item 1: focus stops inside the scroll body that sit under the header or footer, BASE → tip
Every step was walked with Tab and Shift+Tab, plus the radio arrow stops.

| Viewport | Violations BASE → tip | Notes |
|---|---|---|
| 360×780 | 0/126 → 0/126 | |
| 390×844 | 2/126 → 0/126 | Emails clearance −52.11 → +165.89 px (create), +182.89 px (edit) |
| 390×600 | 1/127 → 0/127 | Percentage change −1.17 → +7.83 px |
| 1440×900 | 4/134 → 4/134 | Unchanged, outside the phone rule |

- An independent verifier re-walked the three phone viewports: 0/102 body violations at each, and 0/21 radio violations at each 390 px viewport.
- Options and stacking:
  - At every viewport, all 20 sampled option centres hit their own row (37/37 in the verifier's run).
  - Opening a phone Threshold menu changed the scroll height by +85 → 0 px.
  - At the Interval/Metric overlap, the hit target changed from the Interval label to the Metric menu.
  - Hits in the chart overlap owned by the Metric menu: 0/4 → 4/4 at 390×844, and 0/2 → 2/2 at 1440.
- Dismissal: Escape, Tab and Shift+Tab close the menu. After Project is dismissed, 0 listboxes remain, and the leftover "No option found" panel count went 1 → 0 at all widths.
- Rings: the Project halo has 4 px of clearance for its 3 px shadow (it had 0). The 12M ring's 4 px footprint fits at all phone widths.

### Item 2: classic fixtures after 10 s, at all four viewports
- Saved fixture:
  - Answers shown 0 → 2.
  - "Didn't run" text 4 → 0.
  - Rail skeletons 24 → 0.
  - Two "Saved result · not scored" badges.
- Missing fixture:
  - "Didn't run" 4 → 0; "did not include this row" 3 → 0.
  - The fallback line with the Experiments link 0 → 1.
- Mixed fixture at 1440: 1 answer plus 1 fallback; skeletons 24 → 0.
- SDK and execution compare at 1440×900:
  - Lane text, summaries (Passed 1/1, Failed 0/1), header geometry and GET requests (path, query, status) are identical between BASE and tip.
  - Request counts were 7 → 7 in the fixer's run and 9 → 9 in the verifier's run.

### Item 3: header action rects (x,y,w,h) for Copy task ID, Expected, Lanes, Copy link and Ask Falcon
- 390×844 and 390×600:
  - Header height 40 → 69 px.
  - Center-hit actions 2/5 → 5/5.
  - Tip rects: (281,7,22,22) (311,8,67,20) (170,36,72,28) (246,37,26,26) (276,36,102,28).
- 360×780:
  - Center-hit actions 2/5 → 5/5.
  - Tip rects: (251,7,22,22) (281,8,67,20) (140,36,72,28) (216,37,26,26) (246,36,102,28).
- 1440×900: header 40 → 40, with identical rects: (286,8.5,22,22) (316,9.5,67,20) (1220,5.5,72,28) (1296,6.5,26,26) (1326,5.5,102,28).
- At the phone widths, real clicks copied the task ID and the link, opened Expected and Lanes, and reached Falcon.
- Document scrollWidth equals the viewport width.

## Gaps (from the adversarial verifiers; follow-ups listed in the board result)
- Item 1, 1440×900 with 20 projects: the Project list extended 5 px over the top edge of Next. b25b28e11 reserves room for the whole list (its padding and offset) before the action row.
  - Unit tests pass: r5m-alert-create-picker-layout 5/5 (the renamed id is "dismisses a long Project list and advances with the selected project on Next"), r5o-alert-menus-overlay 6/6, alert-create-focus-above-footer-390 3/3, SelectProject 4/4.
  - Not re-measured in the browser after the restart.
- Item 2:
  - On a session-backed task, switching Lanes → Production hides the two classic answers.
  - Hiding a lane down to one classic lane shows "Pick at least 2 runs".
  - A `depth=graph` link shows neither the answer nor the fallback line.
  - Minor issues:
    - When the first variant is null, the lane opens on an empty variant.
    - On phones there is no control to reopen the current-task rail.
- Item 3: when the row has no example (404), Copy task ID and Expected are not rendered at 360 and 390 (3/5).

## Proof
- vitest, one file per run, 300 s timeout, PAR 4 on a loaded VM:
  - BASE: 223 files run before the restart (ExperimentTab, experiment-detail and the first Alerts files), then a second pass over Alerts, sections/alerts and task-compare.
  - Tip: Alerts, sections/alerts and task-compare first, then the rest.
  - The 23:15 restart killed both sweeps. Neither covered all 404 files: BASE ran 233 files, tip ran 68, and 7 files were run at both.
  - PASS_TO_FAIL by id over those 7 files is EMPTY (69 passed at BASE, 69 passed at tip).
  - The new and changed test files and the r5F focus test were re-run alone at the final tip, and all pass (listed under Gaps and RED proof).
  - **The sweep is not complete, so PASS_TO_FAIL is not proven for the remaining files.**
- Failures seen at tip that also fail at BASE when re-run alone, so they are not PASS_TO_FAIL:
  - alert-create-flow-390-footer: 1 fail at BASE and 1 at tip (a lazy-load timeout under load).
  - alert-edit-preview-range-sentence: 4 fail at BASE, 2 at tip.
  - reviewOwnership: 2 fail at both.
- eslint on the touched files: 0 errors, 1 warning. `prettier --check`: clean.
- Banned test-title words: 0.
- gitleaks 8.21.2 over 978042202..HEAD: no leaks found.
- Fences:
  - CreateAlertsDrawer.jsx, w11-experiment-matrix.test.jsx and the `legacyCompareBackHref` lines are unchanged.
  - No backend files changed.

## Agents
- Main session: Opus 5.5.
- Workflow wf_2d014a02-14a: 2 fix lanes, 2 adversarial browser verifiers and 2 fix-up lanes, all on gpt-6.2-sol.

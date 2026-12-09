# OME-146 r5D result

Branch ome-146/seal-fixes-r5d, from 8dffad7b727f6bd39f86054d74896430ca866219 (tree e83a9419; inputs SHA256SUMS OK). Area: frontend/src/sections/projects/Alerts/** only. No file outside the area was changed.

| item | status | commits | where | test | shots |
|---|---|---|---|---|---|
| 1 Alert details at 390 | FIXED | 1c5fc8c2, 35b10b97 | components/AlertDateRangeStrip.jsx (phone wrap), components/AlertsChart.jsx (legend under plot, status key in flow, phone collapse/resize, keyboard grip), components/AlertsSheetView/AlertsSheetView.jsx, components/AlertsSheetView/Issues.jsx (grid bounded in its own scroller, r4B column minimums kept, Actions reachable by keyboard) | __tests__/alert-details-390-fit.test.jsx (8) | 35d-* |
| 2 Alert list names at 390 | FIXED | 8cd2203c, ce91c4bd | components/AlertsListView/AlertsListView.jsx (phone: names wrap to two lines, taller rows, full name in title) | __tests__/alert-list-name-390.test.jsx | 35e-* |
| 3 Create flow at 390 | FIXED, one open point below | 0b683568 | components/CreateAlertsDrawer.jsx (phone sticky footer, "Choose a project / Completed" step heading), SelectAlertType.jsx (Next/Cancel in footer), AlertConfiguration.jsx + AlertSettingsForm.jsx (Create/Update in footer, tied to the form) | __tests__/alert-create-flow-390-footer.test.jsx (6) | 35f-* |

## Verification in Chromium (gpt-6.2-sol verifiers, measured with getBoundingClientRect)
- Item 1 (verifier on 35b10b97 lineage): at 390, document scrollWidth 390; content x=20..370; all 8 presets in two rows, reachable by Tab and touch; plot, Apex legend and status key do not overlap; grid viewport x=36..354 with the 5 r4B minimums; Actions reached by Tab and opened by Enter/Space; chart collapses to 0 and restores. At 1440: 108 rects equal to 8dffad7b.
- Item 2 (verifier on ce91c4bd): at 390 both pairs of names readable in full, scrollWidth 390, gutters 16/17 px, toolbar and selection actions on screen, checkbox and row open work. At 1440: 653 rects (719 with a row selected) equal to 8dffad7b.
- Item 3 (verifier on 0b683568's change): at 390, Next moved from y=1192 to y=796..828 and Create/Update from y=2266 to y=796..828, all visible without scrolling; Create submits; project step heading shown. At 1440: 276 rects equal to 8dffad7b.

## NOT FIXED / open points
- Item 3: on the configuration step at 390, pressing Tab into a field that sits under the sticky footer leaves it partly behind the footer (the drawer does not scroll). A repair was still running at the time cap and is not on this branch. Suggested change: CreateAlertsDrawer.jsx PaperProps sx below sm: scrollPaddingBottom equal to the footer height (about 72 px).
- Outside area, base defect (found by item 1 verifier): Custom date picker at 390 is wider than the screen. frontend/src/components/custom-datepicker/DatePicker.jsx:147 and :183: below sm set the two-calendar flex container to flexDirection "column" and hide its vertical divider.
- Item 2 limits: names longer than two lines at 390 (e.g. 50 characters with a long shared prefix) are clamped, with the full name in the title. The earlier-rule note under a name is cut with a title, the same as at base.

## RED at 8dffad7b (writer runs, re-run by each verifier with only the source files restored to base)
- Item 1: 7 of 8 tests fail at base (no phone wrap; Apex legend on top; no phone collapse past Apex min height; no "Chart height" slider; Tab lands on the Actions cell, not its button; menu not opened on Space; no grid frame bound). The 1440 test passes at both.
- Item 2: the 390 tests fail at base (no full name / aria-label, names not wrapped); the 600 and 1440 cases pass at both.
- Item 3: 4 of 6 tests fail at base (no project step heading; Next/Cancel, Create Alert, Update Alert not in a drawer footer).

## Proof (vitest, every test file under frontend/src/sections/projects/Alerts, one file per run, 300 s, 2 at a time; OME-890 hang files promptPrefillReadiness and snakeCase skipped by name, none in this folder)
- Base 8dffad7b: 79 files, 78 rc 0, 1 rc 1; 575 ids, 574 passed, 1 failed (alert-edit-preview-range-sentence.test.jsx, service_provider_error_rates case).
- Tip 0b683568 (items 1-3 before the item 1 repair): 82 files, 81 rc 0, 1 rc 1; 588 ids, 587 passed, 1 failed (the same base failure). PASS_TO_FAIL by id: empty.
- Tip 35b10b97 (with the item 1 repair): run was partway at the time cap (33 of 82 files done, only the same base file failing). The item 1 writer and verifier ran the 8-test suite and 32 related suites green at that commit.
- eslint (frontend/.eslintrc.cjs) on touched files: 0 errors. prettier --check: clean. Conflict markers: none. Banned test-title words: 0. gitleaks 8dffad7b..HEAD: no leaks.

## Agents
Workflows wf_50a1d5e8-0d3, wf_7e5818df-1f7, wf_946310d8-24d; every agent was gpt-6.2-sol (owner rule), effort high; no Sonnet. The first workflow's isolated worktrees started at 9448615a, not 8dffad7b, so item 3 was rewritten on 8dffad7b and item 2 was verified again there. Results from the 9448615a tree were not used.

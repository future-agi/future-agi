# OME-146 round 3, part B: rows 34 and 35-rest at 390

Branch `ome-146/seal-fixes-r3b`, started from 28872a99 (r2b, which already has the row 35 Define Alert fix; that fix and its test are kept unchanged).
RED base: f564632324d276d34d8096f5446ba4bf58389cea. The 1440 comparisons are against the same commit.
Source: the round-2 work-in-progress at 7898d39b was ported file by file (`git checkout 7898d39b -- <file>`, only this part's files). AlertSettingsForm.jsx was compared with 28872a99 first: the only differences left were the threshold, Metric and Interval stacking rules, and the Define Alert `optionSx` is unchanged. One new change: Issues.jsx passes FormSearchField an object `sx` (built with `useTheme()`) instead of a function. That removes the React "Invalid prop `sx` of type `function`" warning (round 2's g4 open item).

## Commits

- edc9f8ef: Test: on a phone the evaluation list, variable mapping, span Evals table and task status line keep their content readable without overlap
- 9eef23d4: On a phone the evaluation list keeps a readable name column and scrolls sideways, variable mapping stacks under the config, the span Evals table keeps Add Evals on screen, and the task status line sits on its own band
- 711caa18: Test: on a phone the alert threshold fields, step tabs, date ranges and the Issues and alerts list toolbars fit the screen
- e5a84d81: On a phone the alert threshold fields stack at full width, step tab labels wrap inside their tabs, date ranges scroll sideways, and the Issues and alerts list toolbars wrap so New Alert and the filter buttons stay on screen
- (this file), then the shots commit with STEPS.md, which is the last commit.

## Rows

| Row | Status | Where | Test | Shots |
|---|---|---|---|---|
| 34 Select Evaluation list, name column | FIXED | frontend/src/sections/common/EvalPicker/EvalPickerList.jsx:55-60 (phone table min-width, name column 220 px), :942-957 (phone rule), :1085-1106 (title on the name, minWidth 0) | src/sections/common/EvalPicker/__tests__/eval-picker-list-phone-width.test.jsx | 34a-select-evaluation-list-{390,1440}-light.png |
| 34 Task Variable Mapping panel | FIXED | frontend/src/sections/common/EvalPicker/EvalPickerConfigFull.jsx:2569-2600 (panels stack on a phone, handle hidden), :3408-3426 (action bar wraps, status line on its own row) | src/sections/common/EvalPicker/__tests__/eval-config-mapping-phone-width.test.jsx | 34b-variable-mapping-{390,1440}-light.png |
| 34 span Evals table | FIXED | frontend/src/components/traceDetail/EvalsTabView.jsx:100-114 (phone column minimums, row min-width), :148-152, :782 and :804 (search shrinks, Add Evals on screen) | src/components/traceDetail/__tests__/EvalsTabView.phone-width.test.jsx | 34f-span-evals-tab-{390,1440}-light.png, 34f-span-evals-tab-230px-pane-390-light.png |
| 34 (minor) "1 row found" over "Basic info" | FIXED | frontend/src/sections/tasks/components/task_panels.jsx:61-77 | src/sections/tasks/components/__tests__/task-panels-status-phone-width.test.jsx | 34c-task-form-status-line-{390,1440}-light.png |
| 35 threshold fields at ~14 px | FIXED | frontend/src/sections/projects/Alerts/components/AlertSettingsForm.jsx:831 (Metric/Interval stack), :1188 and :1323 (Critical/Warning rows stack), :1263 and :1393 (picker full width) | src/sections/projects/Alerts/__tests__/alert-threshold-fields-phone-width.test.jsx | 35d-alert-thresholds-{390,1440}-light.png |
| 35 Define Alert options | KEPT (fixed at 28872a99) | AlertSettingsForm.jsx:1068 optionSx | alert-define-alert-phone-width.test.jsx (unchanged; 2/2 pass) | 35d-alert-thresholds-390-light.png |
| 35 step tabs | FIXED | frontend/src/sections/projects/Alerts/components/AlertTabs.jsx:25-34, :40, :46-50, :83 | src/sections/projects/Alerts/__tests__/alert-step-tabs-phone-width.test.jsx | 35d-alert-step-tabs-date-ranges-{390,1440}-light.png |
| 35 date range strip | FIXED | frontend/src/sections/projects/Alerts/components/AlertDateRangeStrip.jsx (new), AlertConfiguration.jsx:298 (Refresh wraps), AlertsSheetView/AlertsSheetView.jsx:407-412 | src/sections/projects/Alerts/__tests__/alert-date-range-phone-width.test.jsx | 35d-alert-step-tabs-date-ranges-*, 35g-alert-details-date-ranges-{390,1440}-light.png |
| 35 alerts list toolbar, New Alert reachable | FIXED | frontend/src/sections/projects/Alerts/components/AlertsListView/Actions.jsx:101, :109, :120 | src/sections/projects/Alerts/__tests__/alerts-list-toolbar-phone-width.test.jsx | 35f-alerts-list-toolbar-{390,1440}-light.png |
| 35 Issues toolbar, plus the sx warning | FIXED | frontend/src/sections/projects/Alerts/components/AlertsSheetView/Issues.jsx:108, :506, :511-515 (object sx) | src/sections/projects/Alerts/__tests__/alert-issues-toolbar-phone-width.test.jsx | 35g-alert-details-issues-toolbar-{390,1440}-light.png |

## RED proof (each test file copied into a clean f5646323 worktree, run, then removed; one tree at a time)

| Test file | f5646323 | tip |
|---|---|---|
| eval-picker-list-phone-width | 2/2 fail (the name column is 0 wide; no title) | 2/2 pass |
| eval-config-mapping-phone-width | 1/1 fail (the panels do not stack) | 1/1 pass |
| EvalsTabView.phone-width | 2/2 fail (Score has no room; the search does not shrink) | 2/2 pass |
| task-panels-status-phone-width | 1/1 fail (no band or rule) | 1/1 pass |
| alert-threshold-fields-phone-width | 3/3 fail | 3/3 pass |
| alert-step-tabs-phone-width | 2/2 fail | 2/2 pass |
| alert-date-range-phone-width | 2/2 fail | 2/2 pass |
| alerts-list-toolbar-phone-width | 3/3 fail | 3/3 pass |
| alert-issues-toolbar-phone-width | 2/2 fail | 2/2 pass |

Total: 18 of 18 new tests fail at f5646323 and pass at the tip. Every failure is an assertion failure, not an import error. alert-define-alert-phone-width (from 28872a99) passes 2/2.
Workflow verifiers repeated these runs on their own and got the same result.

## Browser verification (headless Chromium through a Vite component harness; real app providers, mocked API)

Four adversarial verifier lanes all returned PASS, and none needed a repair.
- L1+L4, the evaluation list and the task status line. At 390: name column 220 px (0 px at base), names end in an ellipsis and carry a title, the V1 chip does not touch the name, the table scrolls inside its container, and docScrollWidth is 390. The status line ends at y188 and the form scroller starts at y188, so "Basic info" no longer overlaps it (at base it does). At 1440: 60 rects for the list and 14 for the task panels, 0 differences against base.
- L2+L3, variable mapping and the span Evals tab. At 390 the panels stack at x60 w310 with offRight 0, overlaps 0 and clipped 0 (base: the mapping is squeezed, with 3 overlaps). In the Evals tab, Score no longer overlaps Name or Span, and View span and Add Evals stay inside the 390 and 230 containers. At 1440: 40 rects, 0 differences.
- L5+L6, thresholds, tabs and dates. At 390 the threshold pickers are w250 (FormControl w0 at base), the Define Alert gap is 8 px, and a tab label wraps inside its tab (at base it ran past the border by 9 px). 12M is reachable in the sideways strip, and Refresh is on screen. At 1440 the layout is identical to base.
- L7, toolbars. At 390, View Docs (x154-259) and New Alert (x271-374) are on screen and respond to clicks (base: x471-574, matching the walker). The Issues filter and column buttons are on screen, and so are the row-selection actions. At 360 everything is still on screen. At 1440: 100 control rects across 4 states, 0 differences. No "Invalid prop `sx`" warning in the browser console or in the logs of 19 Alerts test files.

Problems found, none of them in this part's requirement:
- frontend/src/sections/evals/components/TracingTestMode.jsx:448 (MappingRow), outside this part's files, NOT FIXED. At 360 px a variable name of 30+ characters is not truncated and squeezes the value select to about 85 px. This is fine at 390 with the walk data, and base is worse. Next step: in MappingRow, give the chip Box minWidth 0, flexShrink 1 and maxWidth 45%, give its Typography noWrap with a title, and give the select wrapper flex 1 with minWidth 120.
- EvalPickerList.jsx:849: at 360 px (not 390) the search and Filter row is 10 px wider than the drawer. Base is the same, and the change did not touch it.
- EvalsTabView: in the 70 px phone Score column the "Skipped" chip shows as "Skip…" (base showed "S…").

## Proof at the tip vs f5646323 (one tree at a time)

- Vitest covered every touched folder: src/components/traceDetail, src/sections/common/EvalPicker, src/sections/tasks/components and src/sections/projects/Alerts. Each file was run on its own with a 300 s timeout, 2 at a time, one worker each.

| | files | tests | passed | failed | skipped |
|---|---|---|---|---|---|
| f5646323 | 217 | 2693 | 2579 | 4 | 110 |
| tip (e5a84d81 source) | 227 | 2713 | 2602 | 1 | 110 |

- PASS_TO_FAIL by test id: 0. NEW failures: 0. Missing at tip: 0. Only at tip: 20 (the 18 new tests and the 2 Define Alert tests from 28872a99).
- Failing at both trees, pre-existing and in a file not touched here: Alerts/__tests__/alert-edit-preview-range-sentence.test.jsx, "the edit drawer's chart when the preview of an edit fails shows the range sentence of a service_provider_error_rates alert saved at 400 and 300, not the generic line".
- Failing at base only (passed at tip): 3 TaskConfigPanel.drawer "historical task composite mappings" tests. Round 2's notes call this file load-sensitive.
- No file hit the 300 s timeout. The two known harness hangs (RunExperiment promptPrefillReadiness, runExperiment snakeCase, OME-890) are not in these folders, so they were not run.
- eslint (frontend/.eslintrc.cjs) on the touched files: 0 errors, 7 warnings (react-hooks/exhaustive-deps, pre-existing).
- prettier --check on the touched files: clean.
- Conflict markers in non-test source: 0. Banned test-title words: 0.
- gitleaks 8.21.2, 28872a99..HEAD: no leaks.
- Workflow agents: 20 in total, all claude-opus-5-5 at high effort, none on Sonnet. Run 1: 1 harness builder done, plus 7 verifiers and 7 retries that all died on 429 rate limits before reporting. Run 2: 4 merged-lane verifiers, all PASS, so no repair agents were needed.

# OME-146 r3B shots (rows 34 and 35-rest)

Taken in headless Chromium (light theme, 390x844 and 1440x900). Each component was rendered on its own in a Vite harness with the app's theme, query client, router and auth providers, and with mocked API replies shaped like the walk data. Tip tree: ome-146/seal-fixes-r3b. The same cases were measured on f5646323 for the before and 1440 comparison.

| Shot | Row | Steps |
|---|---|---|
| 34a-select-evaluation-list-390-light.png, 34a-select-evaluation-list-1440-light.png | 34 | Create eval task > Select Evaluation drawer, 5 evals (user and System, names of 60+ characters, V1/V12 versions). At 390 the name column keeps 220 px, long names end in an ellipsis and carry the full name in a title, and the table scrolls sideways inside its container. |
| 34b-variable-mapping-390-light.png, 34b-variable-mapping-1440-light.png | 34 | Pick an eval with 3 required variables on a spans source. At 390 the config and the Task Variable Mapping panels stack at full width and the action bar buttons stay on screen. At 1440 the panels sit side by side as before. |
| 34c-task-form-status-line-390-light.png, 34c-task-form-status-line-1440-light.png | 34 (minor) | Task form at phone width with the "1 row found" status line. The form is scrolled under the line, and "Basic info" is cut at the rule under the status line instead of running into it. |
| 34f-span-evals-tab-390-light.png, 34f-span-evals-tab-230px-pane-390-light.png, 34f-span-evals-tab-1440-light.png | 34 | Span detail > Evals tab with 8 results (pass/fail, percentage, choices, error, skipped, removed). In the full-width drawer and in the 230 px span pane, Score never overlaps Name or Span, Add Evals stays on screen, and rows scroll sideways in their own scroller. |
| 35d-alert-thresholds-390-light.png, 35d-alert-thresholds-1440-light.png | 35 | Create alert > Set Alert Configuration > Count of errors, Critical 400 / Warning 300. At 390 the Above/Below pickers are 250 px wide above their Value fields, Metric and Interval stack, and the Define Alert options keep an 8 px gap. |
| 35d-alert-step-tabs-date-ranges-390-light.png, 35d-alert-step-tabs-date-ranges-1440-light.png | 35 | Same drawer, top: the step tab labels wrap inside their tabs, the date ranges scroll sideways (6M and 12M reachable), and Refresh wraps under them. |
| 35f-alerts-list-toolbar-390-light.png, 35f-alerts-list-toolbar-1440-light.png | 35 | Alerts list with 2 alerts. At 390 the search has its own row, and View Docs and New Alert are on screen. |
| 35g-alert-details-date-ranges-390-light.png, 35g-alert-details-date-ranges-1440-light.png | 35 | Alert details page: Back, the name and the actions fit, and the date ranges scroll sideways. |
| 35g-alert-details-issues-toolbar-390-light.png, 35g-alert-details-issues-toolbar-1440-light.png | 35 | Alert details > Issues: the search shrinks beside the filter and column buttons, which stay on screen. |

The filter, columns and docs icons render blank in the harness because it does not serve the app's public icons. Their boxes are a fixed 16 px, so layout is the same as in the app.

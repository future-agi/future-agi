# OME-28 fold onto F25: conflict resolutions

Branch `fa/f25-fold-o28`, fold commit 48fdaeaec91641a503f4282355f91660f4d4afca on F25 `fa/final25-prettier`
3ce446cda471991d46c3815a36017697c66fde3b. In each conflict the first side is F25 (3ce446cd) and the second is
the OME-28 tip (8811a2e2). Neither that tip nor the merge base a981c771 is in this repository, so ownership comes
from `subjects-o28.txt`: 164 of its 260 subjects are already on F25 by exact subject, and lines 166 to 260 are
the 95 OME-28 commits F25 does not have.

## Rule applied

- A file that no OME-28 commit owns keeps F25's version, byte for byte (`git checkout 3ce446cd -- <file>`).
- An OME-28 file keeps F25's behaviour and OME-28's change. Where the two really overlap, OME-28 wins for its own
  B1-B8 items. F25 wins for anything another graded ticket shipped (OME-146 compare and legacy-id fixes, the
  follow-ups pager, the stale pin).

## Out of scope: reverted to F25 (16 of the 23 conflicted files)

In every one of these files the fold's whole diff against F25 was the conflict markers plus the OME-28 tip's older
text. That older text is a state F25 has since moved past, and none of the 95 OME-28 commits touches these files.

| file                                                                                               | F25 commit whose text is kept                            |
| -------------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| agentcc-gateway/internal/a2a/client.go                                                             | e567509fad (cut error bodies read through RedactCutText) |
| agentcc-gateway/internal/async/store.go                                                            | e567509fad (RedactParam on stored response errors)       |
| agentcc-gateway/internal/models/errors.go                                                          | 8fae3e27bc (nested error metadata redaction)             |
| agentcc-gateway/internal/models/redact.go                                                          | bffc3b749a (scheme-relative userinfo password)           |
| agentcc-gateway/internal/models/redact_cut.go                                                      | c341c63e44 (bounded scheme-relative fallback)            |
| agentcc-gateway/internal/plugins/logging/record.go                                                 | b9f9488e4b (credentials in provider error code and text) |
| agentcc-gateway/internal/translation/anthropic/to_anthropic.go                                     | 06bcc9300a (credential in translated error code)         |
| futureagi/accounts/tests/hard_erase_source_sites.py                                                | bab3d9a345 (0108 classification rows)                    |
| futureagi/accounts/tests/test_hard_erase_sql_source.py                                             | bab3d9a345                                               |
| frontend/src/sections/develop-detail/ExperimentTab/SelectionBar.jsx                                | a92a8b5c94 (OME-146: shared comparison group line)       |
| frontend/src/sections/develop-detail/ExperimentTab/**tests**/compare-mixed-runs-selection.test.jsx | 9f586e0272 (OME-146)                                     |
| frontend/src/sections/experiment-detail/CompareWrapperView.jsx                                     | dfc5d0d595 (OME-146: matrix baseline and candidate ids)  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.clients-switch.test.jsx                     | e12ee8e816                                               |
| frontend/src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx                  | ff33bab34a                                               |
| frontend/src/sections/projects/Alerts/components/AlertDateRangeStrip.jsx                           | 98e7d49e81 (the OME-28 alert commits are already on F25) |
| frontend/src/sections/projects/Alerts/components/AlertSettingsForm.jsx                             | d996c74e06 (the OME-28 alert commits are already on F25) |

## Non-conflicting changed files outside OME-28's scope

All 323 files in `git diff --name-only 3ce446cd 48fdaeae` were reviewed. Apart from the 16 above, every changed file
belongs to an OME-28 commit:

- 197 files under `docs/ux/ome28-*` (OME-28's design, build, port and walk records);
- the traceDetail, LLMTracing, tasks, EvalsTasks and utils sources and tests, owned by subjects 166-260;
- the e2e flows that follow OME-28's labels and pinned name column:
  - `call-log-eval-columns`: breakdown wording and Fail label, subjects 232 and 253;
  - `eval-log-source-navigation` and `task-usage-trace-drawer`: "Trace ID:", subject 229;
  - `catalog-history-live-parity` and `openrouter-usage`: pinned name fragment, subjects 227, 237 and 251;
  - `eval-task`, `eval-count-tiles` and `native-trace-desktop-detail`, plus `FLOWS.md`: subjects 186-194, 212-213 and 215;
- `futureagi/tracer/services/clickhouse/v2/query_builders/trace_detail.py` and its two tracer tests: subject 218
  (eval write time) and 224 (judge model).

No non-conflicting file was reverted.

## In scope: resolved (7 files)

| file                                                                             | resolution                                                                                                                                                                                                                                                                                                                                      |
| -------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| frontend/src/components/traceDetail/DrawerHeader.jsx                             | The label reads "Trace ID:" (OME-28 L-01-06). OME-28's middle cut that keeps the end of the ID visible (port r4 6a) applies at every width, so the 280 px cap goes. F25's phone `inline-flex` ID and phone flex sizing stay. The no-shrink rule for copy and nav arrows now covers desktop too. The F25 header comment is replaced by OME-28's. |
| frontend/src/components/traceDetail/EvalsTabView.jsx                             | OME-28's stacked phone rows (subjects 228, 234, 235, 255) replace the earlier phone sideways-scroll minimum widths, which came from an OME-28 commit already on F25. F25's desktop and run-time column layout is kept, and the duplicate imports and `useTheme` from the F25 side are dropped.                                                  |
| frontend/src/components/traceDetail/**tests**/EvalsTabView.phone-width.test.jsx  | OME-28's test: the header row is hidden and rows stack on a phone. The sideways-scroll assertions go with the layout they described.                                                                                                                                                                                                            |
| frontend/src/components/traceDetail/SpanDetailPane.jsx                           | OME-28's MetricChip: usage chips marked "incl. children" (subjects 180, 181), and a Start time chip that wraps in a narrow split at any width (182). F25's phone span header styles are kept, along with OME-28's AttributeText (178). Duplicate declarations from the two sides are removed.                                                   |
| frontend/src/components/traceDetail/**tests**/SpanDetailPane.phoneChips.test.jsx | OME-28's tests: the start time wraps in a narrow desktop split, and the other desktop chips stay on one line. F25's first phone test is unchanged.                                                                                                                                                                                              |
| frontend/src/components/traceDetail/TraceLeftPanel.jsx                           | OME-28's full-height flex container for the graph fit (subjects 198-207). F25's 16 px phone gutter, padding and divider stay on the graph heading (91e3eb24ac) and are not repeated on the container.                                                                                                                                           |
| frontend/src/sections/tasks/components/TaskUsageTab.jsx                          | OME-28's theme callback wraps whole preset chips on a phone (subject 236). F25's picker width cap, overflow container and focus scrolling (a60349cbb4) are kept, and the runs grid comment combines both sides.                                                                                                                                 |

No conflict touched the OME-146 compare or legacy-id fixes, the follow-ups pager or the stale pin, apart from the
OME-146 compare files kept at F25 above.

## How the resolutions were checked

- Each in-scope file had one writer and then an independent verifier.
- The verifier checked that no markers remain, that the diff against the fold commit only removes the
  conflicting text, and that imports and names are consistent.
- The verifier ran every vitest file that imports the file (one file per run), plus eslint (0 errors) and prettier.
- The marker check below is empty at the last resolution commit:
  `git grep -n '^<<<<<<< \|^>>>>>>> ' -- . ':!futureagi/ee' ':!**/ee/**' ':!futureagi/tfc/settings' ':!**/settings*.py' ':!**/openapi.py' ':!**/.env*'`
- The resolution commits go in folder groups: agentcc-gateway, accounts tests, frontend files kept at F25,
  traceDetail, then tasks with this file. Only the last one is marker-free.

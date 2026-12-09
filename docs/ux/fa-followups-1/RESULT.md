# FA follow-ups 1 (OME-953, OME-965)

Branch fa/followups-1, from f14503698056c33331f3b706ac447bdbb31d2534. Before starting I checked that origin/ome-146/seal-r5kl pointed there and that the inputs passed SHA256SUMS. Author and committer on every commit: nik13 <oss@futureagi.com>. Each commit was pushed straight after it was made.

| sha       | item        | behaviour                                                        |
| --------- | ----------- | ---------------------------------------------------------------- |
| 1ca6e3ba8 | 1 (OME-953) | Keep list pager Next clear of the floating assistant button      |
| 4a526b228 | 2 (OME-965) | Show a pin hint instead of errors when no baseline run is pinned |

## Item 1, OME-953: DONE

Files: frontend/src/sections/projects/LLMTracing/CursorGridPagination.jsx, TraceGrid.jsx, SpanGrid.jsx, frontend/src/hooks/use-fit-height.js (the viewport-fit hook), frontend/src/sections/projects/ObservePage.jsx. Tests: LLMTracing/**tests**/ome953-pager-footprint.test.jsx (new) and projects/**tests**/ObservePage.pagerWidth.test.jsx (one assertion changed, see below).

- The pager measures Next against the button's real rect (and against the first-run touch hint when it shows). It moves the controls left only when they would overlap, and moves them below when Next cannot fit beside the button. The measurement uses Next's unshifted position, so the inset does not switch itself off. It re-measures on captured scroll (vertical and sideways), window resize, element resize and when the button shows or hides.
- When nothing can overlap, the fixed 56 px bottom gutter is gone; the pager keeps its normal 8 px.
- On narrow widths the controls wrap and keep their right edge fixed, so the inset moves Next instead of stretching the row (this came from review).
- use-fit-height takes `observeAbove`. With it set, the hook also watches the content above the grid up to the scroll pane. TraceGrid and SpanGrid turn it on, so a late PrimaryGraph load refits the grid. Other callers are unchanged.
- ObservePage no longer adds its own `--fa-fab-inset` end padding to the pager, because the pager now handles this itself.

Changed existing assertion: ObservePage.pagerWidth.test.jsx used to assert that from sm up the pager and its controls do not wrap. They now wrap when the row is too narrow, with no forced second row. The test now checks that the controls do not take a full line from sm up. Run against tip, the original file fails 3/3 on that line. Run against base, the edited file passes 3/3.

## Item 2, OME-965: DONE

Classic page files: frontend/src/sections/experiment-detail-classic/ExperimentWrapperView.jsx mounts the legacy Data view (experiment-detail-classic/ExperimentData/ExperimentDataView.jsx) and the legacy Summary view (experiment-detail-classic/ClassicExperimentSummary.jsx). Neither requests ci-summary: in the browser the classic control made 0 requests at both base and tip. The page that does request it is experiment-detail/ExperimentData/ExperimentDataView.jsx, through results/RunResultsView.jsx and then results/EvalBaselineChips.jsx, using api/develop/eval-movement.js.
Where the toasts came from: the app's QueryCache handler (utils/queryErrorHandler.js) shows one error toast for each rejected query, so each compared run produced one "No baseline run is pinned" toast. "Could not read how the evals moved against the baseline" was the inline fallback line in the chips.
Files changed: frontend/src/api/develop/eval-movement.js and frontend/src/sections/experiment-detail/results/EvalBaselineChips.jsx. Tests: results/**tests**/ome965-eval-movement.test.jsx (new) and results/**tests**/eval-baseline-chips.test.jsx (its "genuine refusal" fixture now uses a different 409 reason).

- A 409 whose reason is "No baseline run is pinned" now resolves as `{noBaseline: true}`: no rejected query, no toast, and one inline line, "Pin a baseline run to see how evals moved". Other 409s and 500s still reject as before (inline line plus toast).
- When the dataset runs catalog (already on the page) reports `pinned_run_id` null or empty, ci-summary is not called. While that catalog is loading, the chips wait for it.
- The hint counts only queries that are currently successful, so a real error on a refetch replaces it (this came from review).
- The page's existing "Pin as dataset baseline" run-menu action stays available in the no-pin state; a test checks this. The hint itself does not add a new action.

## Tests (vitest, one file per run, 300 s)

- RED proof at base: ome953-pager-footprint 7 failed of 7. ome965-eval-movement 7 failed, 2 passed of 9 (the 2 that pass at base are the unchanged other-409 and 500 controls).
- At tip: 7/7 and 9/9 pass.
- Folder census, base vs tip, every file in the touched folders:
  - Item 1: 156 files and 1,800 tests in hooks/**tests**, LLMTracing/**tests** and projects/**tests**, plus 21 tests in 5 related files. Equal on both trees. TraceFilterPanel.test.jsx hit the 300 s limit on both trees, so its 241 cases were run in 4 name-filtered runs, and they passed on both.
  - Item 2: 123 files: 1125 passed / 3 failed at base, 1126 passed / 2 failed at tip. Both tip failures also fail at base: two classic staging timing assertions, which pass 20/20 on rerun on both trees.
  - These censuses ran before the review fixes. After the fixes, focused reruns passed: 349 tests in 28 files (item 1) and 99 tests in 10 files (item 2).
- PASS_TO_FAIL by id: empty. The one caveat is the ObservePage.pagerWidth assertion described under item 1.
- Final run at the committed tip: 11 files, 150 tests, all pass.
- eslint: 0 errors (2 existing exhaustive-deps warnings in TraceGrid and SpanGrid). prettier: clean. Banned words in test titles: 0. gitleaks over f1450369..tip: no leaks.

## Browser (Playwright 1.57, Chromium headless shell 143)

Method: component harnesses that mount the real FalconAIFab and touch hint, the dashboard main, TraceGrid, SessionGrid, CallLogsGrid and CursorGridPagination; for item 2, the real routed Experiment Data page. Each harness used the app theme, React Query, a router and notistack, with the network mocked. The graph above the grid was a height fixture, not the real PrimaryGraph. The harnesses were deleted afterwards. Overlap means the width of the intersection between Next and the button (or hint), in px. Tip numbers are from the final run at the committed tip.

| Case                                                           | Base overlap                                   | Tip overlap                                           |
| -------------------------------------------------------------- | ---------------------------------------------- | ----------------------------------------------------- |
| Traces at the last row, 768x1024, after the header grows 48 px | 17                                             | 0                                                     |
| Traces at the last row, 360/390/768/1440 settled               | 0                                              | 0                                                     |
| Tall Trace mid-scroll 768x1024 / 1440x900                      | 17 / 17                                        | 0 / 0                                                 |
| Tall Trace mid-scroll and end, 360/390                         | 0                                              | 0                                                     |
| Tall Trace end 768/1440                                        | 0                                              | 0                                                     |
| Sessions scrolled fully right, 360x780 and 390x844             | 0 (normal click lands)                         | 0 (normal click lands)                                |
| Touch first run, graph grows at 3.5 s, 360/390                 | Next falls below the fold (grid stays 504/568) | grid refits 504 to 324 and 568 to 388, hint overlap 0 |

At tip, all 27 sampled states had 0 overlap and Next was the element at its own centre.

Embedded grids (50vh sessions, 78vh call logs): pager padding-bottom 64 px at base, 8 px at tip, at all four widths. Pager height at 768 and 1440 was 105 px at base and 49 px at tip.

Item 2: GET /model-hub/experiments/v2/{id}/ci-summary/?run_id={run}.

- Pin unknown, answer 409 no-baseline:
  - Base: inline failure line, and one error toast with the `result` envelope.
  - Tip: 0 toasts and 1 hint, at 1440, 768, 390 and 360. Tip makes 2 requests, both 409.
- Catalog already says no pin: base made 1 request and showed 1 toast; tip makes 0 requests, shows 0 toasts and 1 hint (1440 and 390).
- Cold load (catalog not yet read): 1 request (409), 0 toasts, 1 hint.
- A 500 still shows 1 toast and 1 inline failure.

Screenshots: see STEPS.md. Item 1 tip shots are from the final run. Item 2 tip shots are from the run before the review follow-up; that follow-up only changes the refetch-after-error case.

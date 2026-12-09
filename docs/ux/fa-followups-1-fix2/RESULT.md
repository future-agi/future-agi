# FA follow-ups 1, fix round 2 (OME-953, OME-965)

Branch `fa/followups-1`, fast-forwarded from `bf329f19dedf2fefc40e86cfdb48c76b178e0d78`; never forced, no merges. Inputs passed SHA256SUMS. Author and committer on every commit: nik13 <oss@futureagi.com>. No trailers. Each commit was pushed straight after it was made.

| sha                                      | item         | behaviour                                                               |
| ---------------------------------------- | ------------ | ----------------------------------------------------------------------- |
| 40c374fe6a27b693e844672b1c6623ca16d06181 | 5            | Observe pager width test catches a forced full-width row from sm up     |
| 96de18712d9941b4a70e79d5bdec52b306faa7f9 | D1 (OME-953) | Refit list grids when content above the Observe pane changes height     |
| befe873cbfea41d8b95842d05a679a996ed138c1 | D2 (OME-953) | Re-measure pager clearance when content above it changes                |
| 05b2d401e0af0c2b00967196910dfc3a474df136 | D3 (OME-965) | Read eval movement once per run after the dataset runs load             |
| b9494998f3d8f514e27d780702a13b40b267b26e | D4 (OME-965) | Show the pinned run as the baseline instead of comparing it with itself |
| (this commit)                            | evidence     | shots and this file                                                     |

None of the files that OME-146 r5Q is changing were touched. No backend or excluded files were touched.

Method: one writer per file and one independent verifier per item. Each verifier copied the new tests into its own worktree at bf329f19 to show they fail there, then re-ran them at the fix. Browser runs used Playwright 1.48.2 with Chromium 130.0.6723.31, real components, the app theme, React Query, a router and notistack. The network was mocked and all identities and values were synthetic. Overlap is the intersection of Next's rect with the assistant button's rect, in px. Hit means `elementFromPoint` at Next's centre (or at 9 points in Next) returns Next.

## D1 MAJOR, OME-953: DONE

Files: `frontend/src/hooks/use-fit-height.js`; new test `frontend/src/hooks/__tests__/use-fit-height-above-pane.test.jsx`.

- With `observeAbove`, the hook now watches the previous siblings of every ancestor up to the nearest `main`/`body`. It no longer stops at the scroll pane, so the Observe header and dashboard notices are watched.
- It also refits on text or child-list changes above the grid, batched into one frame. Changes inside the grid itself are ignored.
- State is set only when the fitted height changes. Observers are disconnected and the pending frame is cancelled on cleanup.
- Browser setup: the real DashboardLayout, FalconAIFab, ObservePage, LLMTracingView, PrimaryGraph, TraceGrid (AG Grid) and CursorGridPagination. The real graph reply grows the header 108→148 px at 1440×900, then +40 px and +48 px variants run at each width.
  - bf329f19, Next y: 1440×900 844–876 → 884–916 after the reply (484 px grid, unchanged), and 924–956 / 932–964 after +40/+48. 768×1024 1008–1040 / 1016–1048 after +40/+48. 390×844 828–860 / 836–868 after +40/+48. All 7 clipped samples missed Next's centre.
  - Final tip b9494998: Next stays at 844–876 (1440×900; the grid refits 484→444→404→396), 968–1000 (768×1024) and 788–820 (390×844) in every state. 12/12 fully in view and hit.
  - Verifier, at 360×780 as well: 16/16 in view and hit at the fix. Real clicks after +48 px advanced 1–25 → 26–50 at all four widths at the fix and missed at all four at base. No click opened the assistant.
- Vitest: the new file fails 4 and passes 1 at bf329f19 (the passing one is the opt-out control), and passes 5/5 at the fix.

## D2 MAJOR, OME-953: DONE

Files: `frontend/src/sections/projects/LLMTracing/CursorGridPagination.jsx`; new test `.../LLMTracing/__tests__/pager-clearance-content-change.test.jsx`.

- The pager's MutationObserver now also schedules a re-measure on `characterData` changes. Style attributes are still ignored.
- A ResizeObserver (border box) watches the previous siblings of every ancestor up to `body`. The chain is rebuilt when nodes are inserted above.
- Over 25 idle frames and 25 style-churn frames there were 0 measurements and 0 style writes.
- The lens's reproduction, in the browser: the real DashboardLayout/Main, HostUpdateNotice, FalconAIFab, the 78vh CallLogsGrid (AG Grid) and CursorGridPagination at 768×1400. A characterData-only text change grows the notice from 35 to 79 px.
  - bf329f19: Next and the FAB overlap 17×32 px, 6/9 hits land on Next, and a real click opens `/dashboard/falcon-ai`.
  - Final tip: Next [649,1345,712,1377], FAB [716,1344,756,1384]; 0 overlap, 9/9 hits. The click selects page 2 ("26–50 of 50"), the route is unchanged and the assistant is not open.
- Vitest: the new file fails 3/3 at bf329f19 and passes 3/3 at the fix.

## D3 MAJOR, OME-965: DONE

Files: `frontend/src/sections/experiment-detail/results/EvalBaselineChips.jsx`; new test `.../results/__tests__/eval-movement-cold-load.test.jsx`.

- The chips wait until the experiment and dataset-runs catalog reads have settled, reading the real query state of the Data tab's shared keys, before any ci-summary read. Each compared run then gets one read with a stable key.
- This adds no new non-ci-summary requests: every other URL and method count matched base.
- Browser setup: the real routed ExperimentDataView → RunResultsView → EvalBaselineChips with the app's QueryCache error handler and notistack, at 1440×900, 768×1024, 390×844 and 360×780.
  - ci-summary GETs: 4 → 2 at every width, with an 850 ms catalog and with a 6.1 s catalog plus a 500.
  - GETs sent before the catalog settled: 2 → 0.
  - Error toasts for one 500: 2 → 1.
- Vitest: the new file fails 5/5 at bf329f19 and passes 5/5 at the fix. ome965-eval-movement (9) and eval-baseline-chips (14) still pass.

## D4 MINOR, OME-965: DONE

Files: `EvalBaselineChips.jsx`; new test `.../results/__tests__/eval-movement-pinned-compared.test.jsx`.

- The run that is the dataset's pinned baseline is never read against itself. Its row is the plain line "Run B is the pinned baseline; the other runs are compared to it" (text.secondary, no alert role, no live region, no toast).
- The other runs are still compared to it, keeping their existing note when the view's baseline differs.
- Browser, with the real "Pin as dataset baseline" menu while the view baseline is A:
  - Reads after the pin: B and C → C only.
  - Error toasts: 1 → 0.
  - The success toast and view baseline A stay.
- Vitest: the new file fails 2/2 at bf329f19 (opening with B pinned, and pinning B after mount) and passes 2/2 at the fix.

## Item 5, pagerWidth assertion: DONE

File: `frontend/src/sections/projects/__tests__/ObservePage.pagerWidth.test.jsx` (test only).

- The test asserts the r5K phone stacking rule under the theme's `down("sm")` query:
  - pager: `flex-wrap: wrap`;
  - controls: `flex-basis: 100%`, `flex-wrap: wrap`, `justify-content: flex-end`.
- It scans every matching CSSOM rule outside that query (unconditional rules and sm+ media rules). It asserts none sets a full-line `flex-basis`, `flex`, `width`, `min-width`, `inline-size` or `min-inline-size`.
- It also asserts that the scan found the real component styles (controls `margin-inline-start: auto`, pager `display: flex`), so it cannot pass by reading "".
- Mutation checks, run by the writer and again by the verifier: an sm+ `flexBasis: "100%"` fails 3/3, and an unconditional `width: "100%"` fails 3/3. The old line passed both.
- 3/3 pass at bf329f19 (the product is unchanged) and at the tip.
- Known gap, found by the verifier: an sm+ rule that sets `flex-basis: var(--x)` with `--x: 100%` is not caught. Resolving custom properties was not in scope.

## Proof

- **Lens matrix re-run at the final tip b9494998**, Call Logs with the notice grown:

  | Viewport | Overlap | Hits | Next click                           |
  | -------- | ------- | ---- | ------------------------------------ |
  | 360×780  | 0×0     | 9/9  | pages to 26–50, assistant not opened |
  | 390×844  | 0×0     | 9/9  | same                                 |
  | 768×1024 | 0×0     | 9/9  | same                                 |
  | 1440×900 | 0×0     | 9/9  | same                                 |
  | 768×1400 | 0×0     | 9/9  | same                                 |

  In the Observe route after the header grows, Next was fully in view and hit at 1440, 768 and 390 at the tip. The verifier added 360 at 96de18712.

- **eslint** on the 8 touched files: 0 errors, 0 warnings. **prettier --check**: clean.
- **gitleaks** v8.21.2 `git --log-opts=bf329f19..HEAD`: 5 commits scanned, no leaks.
- **Banned words in test titles** (charge|billing|credit|money|cost|double|paid): 0.
- **Vitest census**: every test file under src/hooks, src/sections/projects/LLMTracing, src/sections/projects/**tests**, src/sections/experiment-detail/results and src/api/develop. One file per run, at most 2 at a time, at bf329f19 and at b9494998. Results:
  - bf329f19: 344 files, 3697 passed, 0 failed.
  - b9494998: 348 files, 3712 passed, 0 failed. The 4 extra files are the new tests.
  - New test ids: 18. Ids missing at the tip: 3. 3697 − 3 + 18 = 3712.
  - **PASS_TO_FAIL: no test fails at the tip.** By strict id the list is not empty: the 3 base ids "Observe list pager width keeps the {traces,spans,sessions} controls on their own wrapping line below sm" no longer exist. Item 5 renamed them to "only forces a full wrapping line for %s controls below sm", and the renamed tests pass 3/3 at the tip. Apart from that rename, the list is empty.
- gitleaks over bf329f19..HEAD after this commit: see the task result.

## Shots (this folder)

- d1-observe-header-{1440x900,390x844}-{base,tip}.png: after the header grows. At base Next is clipped; at the tip it is in view.
- d2-notice-{1440x900,390x844,768x1400}-{base,tip}.png: after the notice grows. 768×1400 is the lens's reproduction.
- d3-cold-load-{1440x900,390x844}-{base,tip}.png: the 500 case after a slow catalog. The duplicate toast at base comes 6.8 s after the first, so a single frame shows one toast; the counts above are from request and toast traces.
- d4-pin-compared-{1440x900,390x844}-{base,tip}.png: after pinning run B. Base shows the self-comparison error; the tip shows the calm baseline line.

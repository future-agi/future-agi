# OME-28 port r4 — result

- Branch: `ome-28/evals-on-146` (fast-forward from `82ab01eb8e0fe17ef6801e92b990fbe614f0c407`)
- Last code commit: `a4f2e807c5cbd68ee7f7c42a0d2420ca1b184cdd`; this file and the shots are in the evidence commit on top of it.
- All commits: author and committer nik13 <oss@futureagi.com>, no trailers, no merges, no force pushes. Pushed after every commit.

## Commits (82ab01eb..a4f2e807)

| sha                                      | item | behaviour                                                                                                                              |
| ---------------------------------------- | ---- | -------------------------------------------------------------------------------------------------------------------------------------- |
| 47eab28d7de694849770e12fd3363050676f91be | 2    | Span list puts Timestamp right after Span Name / Status; row names stay visible beside eval chips                                      |
| 5f561a96384440431cb59001d8febe9f9577a235 | 1    | Root Evals rows stack on phones (name + run time, full span name, result, View span), no pinned Action column                          |
| 55b707437c2a64148606ab8a3d0dfcede335ef79 | 6a   | Trace drawer header shows the full ID when it fits, otherwise keeps the suffix                                                         |
| 8613f77dc39b6be5d0b4b50e3c30cc619b831433 | 6b   | List pager label on one line and Next inside the pager on phones                                                                       |
| 6a8baad502851cbdba94bdeac5a734408a84f729 | 5a   | Visible "Copied" label after copying an explanation; Copy tooltip opens to the left                                                    |
| 33cd46527e7d267bdaf8c59491f0faed9cacea63 | 4    | Tree badges in words; root toggle "Show per-span breakdown · 1 eval across 2 spans" (only evaluated spans counted)                     |
| 7ea303804d5a02e3c8eb28fe7a48e62362853f36 | 5b   | Breakdown block gets 12 px side insets                                                                                                 |
| 368df8ee0463b8cb8d576f9c35f5126845b1647a | 1    | Existing phone grid tests rewritten for the stacked rows                                                                               |
| f6d5b2aef54fa1d864cda7ff91160a2e8e9c8b14 | 1    | Grid area renamed (`span` is a CSS keyword) so the span name sits in the content column                                                |
| db614696f44ca2371f71a3a3145ae01b3b8a23b3 | 3    | Task Usage: compact phone row (Result + Ran at under the eval), "Completed evaluation runs", wrapping date chips, 24-hour fixed window |
| b9de7fad9a2887a26bd98ecb45dde99a90243929 | 2    | Name column pinned on phones only (desktop pinning split AG Grid rows and broke OBS-E2E-037)                                           |
| a4f2e807c5cbd68ee7f7c42a0d2420ca1b184cdd | 4    | Tree badges read "N of M passed" (the "1/1 passed" text collided with EVAL-E2E-001's breakdown match)                                  |

## Items

| item                        | status  | browser evidence (tip, real Chromium on the Standalone stack)                                                                                                                                                                                                                                                                                                                                                             | shots                                                  |
| --------------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------ |
| 1 Step 02 root Evals at 390 | DONE    | RED at 82ab01eb: scroller 437/389, span cells 56 px wide ("llm"), View span right gap 0. GREEN: scroller 389/389, both span names fully visible (345 px, uncovered), View span 33 px from left / 270 px from right. 1440 columns and Action unchanged.                                                                                                                                                                    | 02-evals-root-\*                                       |
| 2 Step 06 lists             | PARTIAL | 1440: span list Timestamp at x 666-938 with no sideways scroll (was off-screen). 390: name pinned (128 px) and visible beside its chips after scrolling (namePinned true, within viewport). At 1440 the name is NOT pinned: desktop pinning moved the name into AG Grid's separate pinned row and broke OBS-E2E-037, so chips at the far right of the trace list still need a sideways scroll away from the name at 1440. | 06-span-list-_, 06-span-list-chips-_, 06-trace-list-\* |
| 3 Step 03 task usage        | DONE    | 390 compact row (Result + Ran at under the eval); heading was the wrong part: the list holds completed runs (status success) whose verdict can be Fail, so it is now "Completed evaluation runs" (failed runs/errors stay in Logs); Yesterday chip whole (chip strip wraps); fixed window in 24-hour UTC.                                                                                                                 | 03-task-usage-grid-_, 03-task-header-_                 |
| 4 Steps 01/02 wording       | DONE    | Tree: "1 of 2 passed", "1 passed", "1 failed"; toggle "Show per-span breakdown · 1 eval across 2 spans".                                                                                                                                                                                                                                                                                                                  | 01-span-tree-_, 02-evals-root-breakdown-_              |
| 5 Step 04/05 copy + insets  | DONE    | "Copied" text visible after click (shot 55-125 ms after); hover tooltip x 231-356 y 703-731 does not intersect the Span cell; breakdown 12 px insets.                                                                                                                                                                                                                                                                     | 04-explanation-copied-_, 05-counted-_                  |
| 6 Minor                     | DONE    | 1440 trace ID shows the suffix ("…7b0476e2"); 390 pager label 1 line, Next right 355 inside pager right 374.                                                                                                                                                                                                                                                                                                              | 06-drawer-header-\*, 06-span-list-390-light            |

Known limits (from the independent verifiers): a phone visit narrows a saved desktop Span Name width (phone maxWidth) until the view is reset; a deeply nested span (depth >= 13) can push the tree badge past the pane; the trace-ID suffix can be clipped in a drawer dragged to its 180 px minimum.

## Proof

- vitest, one folder at a time, 2 workers (82ab01eb → tip): traceDetail 1182/1182 → 1202/1202; LLMTracing 2205/2205 → 2215/2215; tasks 762/762 → 768/768. PASS_TO_FAIL: EMPTY. Seven base test titles no longer exist because their tests were rewritten for the intended new behaviour (EvalsTabView.gridFit ×2 sticky Action, EvalsTabView.phone-width sideways scroll, EvalsTabView.viewSpanInView phone width, TaskUsageTab.emptyScope ×2 and TaskUsageTab.stats "successful runs" wording).
- Each new test was re-run at 82ab01eb by an independent verifier agent and failed there for the intended reason; all pass at the tip.
- eslint: 0 errors on changed files (existing warnings only). prettier: clean. Banned test-title words: 0.
- gitleaks 8.30.1 over 82ab01eb..tip: no leaks found.
- Standalone stack at a4f2e807 (frontend + standalone app rebuilt from the tip; link-canary/link-worker-canary removed for the 28084/28085 clash with otlp-sink/siem-sink, uncommitted): OBS-E2E-037 passed, EVAL-E2E-001 passed (2 passed, 1.2 m).
- Shots: docs/ux/ome28-port4/ (see STEPS.md), taken by an uncommitted Playwright harness with synthetic data (checkout-agent root, llm-answer-refund Pass, llm-answer-shipping Fail, judge answer-correctness-judge, task "nightly answer check"), browser zone UTC.

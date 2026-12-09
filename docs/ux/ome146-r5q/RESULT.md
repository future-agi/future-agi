# OME-146 r5Q result

Branch: `ome-146/seal-fixes-r5p` (origin fa-t48m). I fast-forwarded it from BASE 5f9517529e2571afa09de570761ae8c6936f3a65 and checked that origin pointed at that sha before starting. The inputs in /srv/fleet/inputs/o146r5q/ passed `sha256sum -c SHA256SUMS`. Author and committer of every commit: nik13 <oss@futureagi.com>. I pushed after every commit. No merges, no force-push, no trailers.
Head: the docs commit that adds this file. Its 40-hex sha is in the board result for #18469.

Code-only patch: `ome146-r5q-code.patch`, made with `git format-patch 5f9517529..323b8b3e0 --stdout -- frontend`. It holds 6 patches, 63048 bytes, sha256 4e9cbcefd8e29775400023021f5d4457f75d3d5ef484fad5a49023ac80ca36e7.

## Status
| Item | Status | Commits |
|---|---|---|
| 1 Legacy compare: no Lanes picker; one plain line instead | **DONE** | 038ced84e, 323b8b3e0 |
| 2 Production note wraps at 360 and 390 | **DONE** | 4e3551971 |
| 3 Open Expected card fits at 360 and 390 | **DONE** | 14c7787e4 |
| 4 Exec compare analysis 409 shown inline, no toast | **DONE** | f2cb5991e, e411ccb39 |

Commits, in order:
1. 4e3551971 Show the classic Production note in the page so it wraps on phones (item 2)
2. 038ced84e Replace the Lanes picker on classic compare with a line saying lanes aren't available (item 1)
3. 14c7787e4 Fit the open Expected card inside narrow screens and wrap long text (item 3)
4. f2cb5991e Show the execution compare analysis conflict inline instead of as a toast (item 4)
5. e411ccb39 Keep toasting other analysis conflicts; only incomplete run evidence shows inline (item 4, from review)
6. 323b8b3e0 Keep the classic lanes line whole beside a long task title on desktop (item 1, from review)
7. (docs) Record the r5Q result, browser checks and proof

Item 2 is committed before item 1. Hiding the picker (item 1) would otherwise also hide the note, which lived inside the picker.

## Files touched
- frontend/src/sections/task-compare/TopBar.jsx
- frontend/src/sections/task-compare/LanePicker.jsx
- frontend/src/sections/task-compare/TaskCompareWorkspace.jsx
- frontend/src/sections/task-compare/ExpectedCard.jsx
- frontend/src/sections/experiment-detail/matrix/useMatrixData.js: **the hook that raised the toast**, `useRootCauses`. Only its error options changed.
- frontend/src/sections/task-compare/__tests__/r5p-legacy-lane-picker.test.jsx (updated)
- frontend/src/sections/task-compare/__tests__/r5q-legacy-lanes-line.test.jsx (new)
- frontend/src/sections/task-compare/__tests__/r5q-expected-card-fit.test.jsx (new)
- frontend/src/sections/task-compare/__tests__/r5q-exec-analysis-409.test.jsx (new)

workspaceModel.js and useWorkspaceData.js are unchanged, so r5N's null guard in `legacyCompareBackHref` is unchanged. r5P's no-example row behaviour (Copy task ID, Expected with its no-example line) is unchanged, and r5p-no-example-row passes 3/3.

## Item 1
- On legacy compare (URL runs include a classic id), TaskCompareWorkspace passes no `lanePicker` to TopBar. So there is no Lanes button, no `Edit lanes` action and no `Edit lanes` ⌘K command.
- In the picker's place, TopBar shows plain text: "Lanes aren't available for classic experiments." It is not a button, link or toggle.
  - At desktop widths it keeps its width, and a long task title ellipsizes first.
  - Below md it takes its own row and wraps.
- The classic-only picker code is removed: the classic rows, the classic lane history in the workspace, and the `legacy` prop.
- SDK and exec compare keep the picker exactly as before: Sort lanes, the Production checkbox when the row has a source, and Blind review. Blind review stays in ⌘K on every compare.

## Item 2
The note "Production comparison isn't available for classic experiments (they have no production traces)." moved out of the picker's fixed 380 px box. It now sits in the legacy strip under the top bar, below the existing classic line, in both legacy states (saved answers, and unavailable row). It is plain text with no fixed width, so it wraps to the screen width.

## Item 3
- Root cause: at 360 the card's paper was capped only by the fixed 420 px maxWidth. Popper's preventOverflow placed it 8 px from the left edge but did not resize it. So the right edge, and the document scrollWidth, reached 368.
- ExpectedCard now caps the paper's border box at `min(420px, calc(100vw - 16px))`, through HoverCard's existing `cardProps`. HoverCard itself is unchanged.
- The content Stack has min-width 0 below sm; a normal row keeps 300 px from sm up. The text wraps long tokens (`overflow-wrap: anywhere`).

## Item 4
- **Source of the toast:** the Task compare page calls `useRootCauses` (src/sections/experiment-detail/matrix/useMatrixData.js), which reads GET /model-hub/datasets/<id>/results/analysis/?include=root_causes. That read had no `meta.errorHandled`, so the global QueryCache handler (src/utils/queryErrorHandler) toasted the 409.
- `useRootCauses` now also accepts `errorHandled` as a function of the error. Its `meta.errorHandled` getter reads the stored error, and for matching errors it skips retries. The matrix caller still passes `true`, so its behaviour is unchanged.
- TaskCompareWorkspace passes a predicate that matches only status 409 **and** the server text "Immutable run evidence is incomplete…".
  - Then: no toast, no retry. One quiet line (role=status) shows under the top bar, where the page's notes render: "Analysis isn't available for these runs: their recorded evidence is incomplete."
  - Any other error, including a different 409 (the reviewer pointed to the endpoint's "no shared evaluator" conflict), is retried and toasted as before.
- Retry: the Task compare page offers no retry control for this read today, so none was added.

## RED proof (new tests on the code before each item)
- Item 2: r5q-legacy-lanes-line on base code: **2 failed**, 2 passed. Failed:
  - "puts the Production note in the page strip for classic compare with 'saved answers'"
  - "… with 'no example'"
  - The tip passes them.
- Item 1: r5q-legacy-lanes-line on item-2 code: **3 failed**, 4 passed. Failed: "replaces the Lanes picker with plain header text for classic compare with" 'saved answers', 'no example' and 'mixed runs'. Tip: 7/7.
- Item 3: r5q-expected-card-fit on base code: **4 failed**, 1 passed. Failed:
  - "fits the opened no-example card at 360 px" and "… at 390 px"
  - "lets normal Expected text shrink and wrap at 360 px" and "… at 390 px"
  - Tip: 5/5.
- Item 4: r5q-exec-analysis-409 on item-3 code: **4 failed**, 2 passed. Failed:
  - "shows the execution analysis conflict directly under the header at 360 px" and "… at 390 px"
  - "does not send an execution analysis conflict to the toast"
  - "does not retry an execution analysis conflict"
  - The review follow-up added "still toasts a different analysis conflict and shows no inline line". Tip: 7/7.

## Retired tests (superseded by item 1, not failing)
Three tests in r5p-legacy-lane-picker.test.jsx asserted the classic Lanes picker, which item 1 removes on purpose. Their titles are no longer true, so they were removed rather than left failing:
- "lists classic lanes and keeps a hidden lane available to show again"
- "keeps the other runs when a classic lane is hidden on a mixed compare"
- "lists fallback lanes when the classic task is unavailable"

"explains why Production cannot be shown for a classic task with a source" stays. It now finds the note in the page, not in the picker.

## Vitest (one file per run, 300 s each)
- frontend/src/sections/task-compare, at 5f951752: 18 files, 62 passed, 0 failed.
- The same folder at the tip, on the final code (323b8b3e0): 21 files, 78 passed, 0 failed.
- frontend/src/sections/experiment-detail/matrix (useRootCauses lives there): 18 test files at 5f951752 and at the tip, 115 passed and 0 failed both times. `ts2Matrix.fixture.js` is a fixture, not a test.
- **PASS_TO_FAIL by test id: EMPTY** in both folders.
- Base test ids missing at the tip: only the 3 retired r5p tests listed above. They were removed, not failing.

## Static checks
- eslint on every changed file: 0 errors. The only warnings are the existing react-refresh/only-export-components ones.
- prettier --check: my files are clean. Four untouched task-compare files (laneEvidence.js, LaneTimelines.jsx, two tests) were already unformatted at base.
- Banned words in test titles (charge|billing|credit|money|cost|double|paid): 0.
- gitleaks 8.21.2 over 5f9517529..HEAD: no leaks found. The final run is after the docs commit; the count is in the board result.

## Real browser (Playwright Chromium 130)
Setup: a scratch Vite harness mounted the real TaskCompareWorkspace in the light theme. It used the app's real QueryClient error handler and notistack toasts, with the network mocked at the axios adapter, so no backend was involved. The harness is not committed; it was deleted afterwards. Scenarios:
- `legacy`: two completed classic experiments with saved answers.
- `legacy-missing`: classic compare where the row's task-compare GET returns 404 (the no-example row).
- `exec`: two execution runs whose GET results/analysis/ returns 409 "Immutable run evidence is incomplete or incompatible with analysis.". The seed does not produce this, so it is mocked.
- `sdk`: the guard.

Every case rendered the real workspace (no error boundary) with 0 console errors, at 1440x900, 390x844 and 360x780, on base 5f951752 and on the tip.

| Scenario @ width | Base | Tip |
|---|---|---|
| legacy @1440 | Lanes picker shown; note inside it | **no picker**; line "Lanes aren't available for classic experiments." whole in the header (x 1019, w 241, header 40 px); note in the page strip, whole |
| legacy @390 / @360 | picker shown; note cut by the 380 px box (360) | **no picker**; line whole, wrapped to 2 rows; note wraps, whole, not clipped |
| legacy-missing, Expected open @360 | card x 8 to 368, **scrollWidth 368 > 360** | card x 8 to 352, **scrollWidth 360 = 360** |
| legacy-missing, Expected open @390 / @1440 | fits (363 px wide) | unchanged (363 px wide) |
| exec @1440 / @390 / @360 | **toast** with the server text; it overlaps the header at 390 and 360 | **no toast**; the inline line "Analysis isn't available for these runs: their recorded evidence is incomplete." under the header, inside the viewport |
| sdk @all | picker + Production checkbox, no notes, no toast | unchanged |

At every width, on every scenario: document scrollWidth equals clientWidth at the tip. Extra check (the reviewer's case): legacy with a 162-character task title. At 1440 the title ellipsizes and the lanes line stays whole (w 241) in a 40 px header; at 390 and 360 it wraps whole. Shots: `longtitle-legacy-*-tip.png`.
Raw facts: browser-facts-base.json, browser-facts-tip.json and browser-facts-longtitle-tip.json. File names are listed in STEPS.md.


## Review
Each item was built and checked independently. Two reviewer findings were blocking, and both are fixed:
- Item 1: a 163-character task title squeezed the lanes line to 0 px at 1440. Fixed in 323b8b3e0, and checked in the browser with a long title.
- Item 4: the status-only match also hid the endpoint's other 409. Fixed in e411ccb39, with a test added.

Minor points, not changed:
- The Expected cap uses 100vw, which assumes no classic page scrollbar. This page has none.
- On a two-run classic compare, the lane menu's Hide lane can still leave one run, and the page then asks to pick two. This is outside the four items.

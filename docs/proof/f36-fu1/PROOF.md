# Observe follow-ups fold onto F35: proof

- Branch `fa/f36-fu1`. Start: fold input `695c9cc447c564ec71708330a017eddda692ed96` (F35 `ad07e3ec9ba8847d1d753b2832a0155dec7adc43` plus the follow-ups fold `fa/f14-fold-fu1` @ `82f706f0`, with conflict markers in 3 files).
- `4529be7e45fc160a91ad67e52dddd4409d359af9`: Resolve the Observe follow-ups fold onto F35.
- `8ea59d20a5ca9986d4a6942640d2e06a0dc7e602`: fixes from the independent verifiers (measured tip).
- This file is committed after the tip it measures and changes no code.
- Base arm: F35 `ad07e3ec`. Tip arm: `8ea59d20`.
- Conflict markers at the tip: `git grep -c -E '^(<<<<<<<|=======|>>>>>>>)( |$)' -- frontend/src` prints nothing (0).

## Resolution per hunk

| File                                  | Hunk                              | Kept                                | Why                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------------- | --------------------------------- | ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LLMTracing/CursorGridPagination.jsx` | 1: footer `sx` callback parameter | follow-ups (`muiTheme`)             | The component body already has `const theme = useTheme()`. `muiTheme` avoids shadowing it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `LLMTracing/CursorGridPagination.jsx` | 2: footer phone rules             | both                                | Below sm the footer keeps the L-06-13 rules (wrap, `minWidth: 0`, `columnGap: 1`, `rowGap: 0.5`), merged into the follow-ups' single `down("sm")` entry. The follow-ups' compact-embed wrap (`&[data-compact-pager]`) stays. The one-row rule moves from the base style to `&:where(:not([data-compact-pager]))`. `:where()` gives it the same specificity as the phone media rule, which comes later in the emitted CSS and wraps on phones. The F35 test that requires no base `flex-wrap` (`CursorGridPagination.phoneWidth`) and the follow-ups test that reads computed `nowrap` at 960 px (`ObservePage.pagerWidth`) both hold. |
| `LLMTracing/CursorGridPagination.jsx` | 3: page controls                  | both                                | Follow-ups: `ref={controlsRef}` (measured assistant clearance), `alignSelf`/`justifyContent` flex-end, `marginInlineStart: auto` (RTL-safe form of F35's `ml: auto`), base `nowrap`, and `flexShrink: 0` on the items. L-06-13: `compactItems()` (phone media rule and compact embeds) carries `flexWrap: wrap`, `justifyContent: flex-end`, `maxWidth: 100%`, `minWidth: 0` and `rowGap: 0.5`.                                                                                                                                                                                                                                       |
| `LLMTracing/SpanGrid.jsx`             | 1: grid height                    | FA (`useTraceGridHeight`), extended | See below. `useFitHeight` is not imported.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `LLMTracing/TraceGrid.jsx`            | 1: grid height                    | FA (`useTraceGridHeight`), extended | Same.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |

### Grid height: why `useTraceGridHeight`, combined, not `useFitHeight`

`useFitHeight(ref, { observeAbove: true })` does not meet what the FA line introduced `useTraceGridHeight` for (842eea2b and the OME-28 fold):

- It fits to `window.innerHeight`. The FA hook fits above the dashboard `main`'s reserved bottom padding (the space kept for the floating button). `SpanGrid.fitHeight.test.jsx` checks this at 1440x900 and 390x844.
- It has no compensation for page scrolling.
- Its floor is 320 px, not 160 px, so a short phone screen can push the pager off screen.
- It has no `enabled` gate.

The two sides are therefore combined in `useTraceGridHeight.js`, which now also does what `observeAbove` added:

- It observes preceding siblings at every level by their border box, so padding or border growth refits the grid.
- It watches the preceding siblings' `style` and `class` attributes.
- A content `MutationObserver` on `main` (childList and characterData, subtree) refits on edits that precede the grid. When an ancestor's children change, it walks the sibling chain again, so an inserted notice is observed and a removed one is dropped.
- It watches the ancestors above `main` for inserted or removed children (a banner outside main).
- Refits from mutations are throttled to one per animation frame. Row updates inside the grid do not refit.
- Observers and the pending frame are released on unmount or when `enabled` turns false.

New test `__tests__/useTraceGridHeight.aboveContent.test.js` (6 tests). 3 tests failed on the F35 hook at the resolution commit, and 1 more (border-box and higher-up notice) failed on the `4529be7e` hook. All 6 pass at the tip.

### Test edits (commit 8ea59d20)

- `useTraceGridHeight.test.js`: `toHaveBeenCalledWith(chart)` becomes `toHaveBeenCalledWith(chart, { box: "border-box" })`. It still requires the chart to be observed, and now also requires the border box.
- `ome953-pager-footprint.test.jsx` (follow-ups test, new at the tip):
  - It stubs `matchMedia` in `beforeEach`. The F35 grids call `useMediaQuery` for the phone breakpoint, and `vi.restoreAllMocks()` in `afterEach` clears the setup file's `matchMedia` mock. Without the stub, the last test crashed with "Cannot read properties of undefined (reading 'matches')".
  - Its layout mock finds the grid wrapper (the element whose direct child is the grid body) instead of the footer's parent. F35's TraceGrid nests the pager in `<Box sx={{ flexShrink: 0 }}>`, and the original footer-parent lookup is kept as the fallback.
  - No assertion was removed or loosened.

### Independent verification

- Round 1 at `4529be7e` returned FIX from both verifiers:
  - Pager: the controls' L-06-13 rules were in the base style, not the phone rule, and `CursorGridPagination.phoneWidth` failed.
  - Height: preceding siblings were observed by content box only, so padding-only growth was missed.
  - Both were fixed in `8ea59d20`.
- Round 2 at `8ea59d20` returned KEEP from both:
  - Pager: 23/23 across the 4 pager suites. The emitted CSS order and specificity were checked.
  - Height: a 17/17 differential probe against `useFitHeight`'s above-pane scenarios.
  - One low note, accepted: a MUI portal appended to `body` causes one extra, frame-throttled refit when it opens and one when it closes.

## Hook checks by name (at 8ea59d20, each file passed as an argument)

| File                                                           | check-staged-safety.mjs | lint-staged-frontend.mjs |
| -------------------------------------------------------------- | ----------------------- | ------------------------ |
| `LLMTracing/CursorGridPagination.jsx`                          | passed                  | passed                   |
| `LLMTracing/SpanGrid.jsx`                                      | passed                  | passed                   |
| `LLMTracing/TraceGrid.jsx`                                     | passed                  | passed                   |
| `LLMTracing/useTraceGridHeight.js`                             | passed                  | passed                   |
| `LLMTracing/__tests__/useTraceGridHeight.aboveContent.test.js` | passed                  | passed                   |
| `LLMTracing/__tests__/useTraceGridHeight.test.js`              | passed                  | passed                   |
| `LLMTracing/__tests__/ome953-pager-footprint.test.jsx`         | passed                  | passed                   |

Checked 7 files x 2 hooks: 14 passed, 0 failed. The pre-commit hook (lint-staged) also ran in full on both code commits without `--no-verify`. On the first attempt `check-staged-safety.mjs` rejected a helper named `fit(` as a focused-test marker; it was renamed `refit`. See `commit-hooks-4529be7e.txt`, `commit-hooks-8ea59d20.txt` and `hooks.tsv`.

## vitest, one file per run (both arms)

Every test file under `frontend/src/sections/projects/LLMTracing/__tests__/` plus `frontend/src/hooks/__tests__/use-fit-height*`, run with `npx vitest run <file> --reporter=json`, 4 files in parallel.

- F35 `ad07e3ec`: 122 files, 1439 tests, 1439 passed, 0 failed.
- Tip `8ea59d20`: 126 files, 1468 tests, 1468 passed, 0 failed.
- NEW failures: none.
- No suite has 0 tests or a load error. No suite drifts more than 10% below base.
- New at the tip, all passing:
  - `ome953-pager-footprint` 7/7
  - `pager-clearance-content-change` 9/9
  - `use-fit-height-above-pane` 7/7
  - `useTraceGridHeight.aboveContent` 6/6
- One note: `ObserveToolbar.moreMenu.test.jsx` exited 1 with no test output on its first tip run, while the verifiers and the browser harness were using the CPU. Run again alone it passed 4/4, and that run is the one counted.
- An earlier tip arm at `4529be7e` is not counted. Its `node_modules` symlink was replaced mid-run, and it found the two failures fixed in `8ea59d20`.

Per-file table: `vitest-per-file.md`.

## Browser: L-06-13 at the tip (OME-28 component harness)

- Harness: OME-28's `docs/fold-o28/l-06-13/harness` from `fa/f25-fold-o28`, run against `8ea59d20` (`l-06-13/harness/`). Command: `l-06-13/harness/run.sh /srv/fleet/work/w1-tip2/frontend docs/proof/f36-fu1/l-06-13`.
- Stack: headless Chromium 130.0.6723.31, Playwright 1.48.2, Vite 5.4.21.
- Mocked: only the list API and the detail drawers.

| grid   | width | centre viewport x | Timestamp cells x (min-max) | `<time>` x | column px | result |
| ------ | ----- | ----------------- | --------------------------- | ---------- | --------- | ------ |
| Spans  | 390   | 176-374           | 176-336                     | 239-316    | 160       | PASS   |
| Spans  | 360   | 176-344           | 176-336                     | 239-316    | 160       | PASS   |
| Traces | 390   | 176-374           | 176-336                     | 239-316    | 160       | PASS   |
| Traces | 360   | 176-344           | 176-336                     | 239-316    | 160       | PASS   |

These match OME-28's own tip numbers in `docs/fold-o28/PROOF.md`. Evidence: `l-06-13/measure.json` (records head `8ea59d20`) and PNGs.

## Browser: Next at the end of a tall Traces list

- Setup: the real TraceGrid, with mocked rows, in Chromium. A fixed 40x40 assistant launcher (`aria-label="Ask the AI assistant"`) sits at the bottom inline-end corner. The grid is scrolled to the end of the list.
- PASS means Next's whole box is inside the window and `elementFromPoint` at Next's centre is the Next button.

| viewport | Next box (l,t)-(r,b)  | assistant box         | grid scrollTop / max | hit at Next centre | result |
| -------- | --------------------- | --------------------- | -------------------- | ------------------ | ------ |
| 390x844  | (271,788)-(334,820)   | (338,788)-(378,828)   | 523 / 539            | BUTTON "Next page" | PASS   |
| 1440x900 | (1321,844)-(1384,876) | (1388,844)-(1428,884) | 247 / 247            | BUTTON "Next page" | PASS   |

- At 390 the end scroll stopped 16 px short of the maximum. The pager sits outside the scrolling body, so this does not affect the check.
- The touch hint (`data-hint="falcon-ask-ai"`) was not mounted in this harness. Hint clearance is covered by `ome953-pager-footprint` and `ObservePage.pagerWidth` in vitest.
- Evidence: `pager/pager.json` (records head `8ea59d20`), `pager/pager-390x844.png`, `pager/pager-1440x900.png`, harness in `pager/harness/`.

## Leak scan

`gitleaks` 8.21.2, config-free: the `git log -p ad07e3ec..<tip>` text is piped to `gitleaks stdin` in a container with no network and no config. The repo's `.gitleaks.toml` and `.gitleaksignore` are not applied. The result is in the RESULT.

# OME-146 r5A: compare Matrix gutter and default tab, experiment header at 390, selection bar at 390

Branch `ome-146/seal-fixes-r5a` on fa-t48m origin, from `8dffad7b727f6bd39f86054d74896430ca866219`
(origin/ome-146/seal-fixes-r4e, tree `e83a94198f6b93146392244545bc2344e610f7f7`, checked at start).
Inputs `/srv/fleet/inputs/o146r5a/`: SHA256SUMS OK. Base for RED and "unchanged" = 8dffad7b.
Area: `frontend/src/sections/experiment-detail/**`, `frontend/src/sections/develop-detail/ExperimentTab/**`
and their `__tests__`. Nothing outside it was changed. Frontend only.

STATUS: FINAL. Items 1-3 FIXED and verified in a real browser; proof complete.

## Commits (author and committer nik13 <oss@futureagi.com>)

1. `f4413703fbedd0ce1fcc64c774a58a359c017781` item 1: Matrix empty-state gutter, Compare opens on Summary.
2. `b90359f7aca5e3698417fc8aabb576e277f464a5` item 2: experiment header wraps on a phone.
3. `b4f31bb1e2bdf2a8a29a7507a78990225f9480bc` draft RESULT.
4. `0ec80bd9fbc1b0da0eb8c343814439871ea3fa19` item 3 (addendum): selection bar wraps on a phone.
5. `49352c004cf70e85183829ab24e385697fecdd43` item 2: the header also wraps below 1024 px (verifier found clipping at 600 and an overlap at 768).
6. `e6dc752f7f8562b2dc28f5ba04b2541fe87beb19` item 3: the bar wraps whenever it runs out of room (verifier found actions off screen at 640).
7. `4623a0b173f0f766c38f8495f2f2346a8cf47634` item 1: the Compare hint names the Summary when Compare opens the Summary.
8. (this commit) shots, STEPS.md, RESULT.md.

## Items

### 1. Row 24 (390): Matrix empty-state gutter and the tab Compare opens on: FIXED

- Gutter: `frontend/src/sections/experiment-detail/matrix/MatrixView.jsx:1244`: the empty state
  (`matrix-left-out`, and "Pick at least 2 runs") has `px: 2`: 16 px on BOTH edges at every width.
- Opening tab: `frontend/src/sections/develop-detail/ExperimentTab/leaderboardModel.js:734` and `:747`
  (`compareOpeningTab`): with no tab named, Compare opens `summary` when the Matrix can line up fewer than
  2 of the runs (`comparableRunIds`, the Matrix's own rule), else the old default. A link that names its tab,
  and clicking the Matrix tab, still open the Matrix. Toolbar Compare, row menu and selection bar all go
  through `compareUrl`.
- Hint: `frontend/src/sections/develop-detail/ExperimentTab/SelectionBar.jsx:223` and `:337`: the Compare
  button's hint said "Every task, every try, in the Matrix" even when it opened the Summary; it now names
  the tab it opens.
- Tests: `matrix/__tests__/r5a-matrix-empty-gutter.test.jsx` (3),
  `ExperimentTab/__tests__/r5a-compare-opens-summary.test.jsx` (12).
- Browser (Chromium, real app): at 390 the paragraph is x 16-374 (base 0-390), text lines 19.5-370.5 at
  the widest; 360 and 768 also keep >= 16 px both sides; a sweep 320-1920 px kept >= 16 px with no
  sideways scroll. Compare 3 runs (#1, #3, #4) opens Matrix at base, Summary at tip, from both the
  selection bar and the toolbar; clicking Matrix then shows the Matrix empty state. Two runs that line up
  still open the Matrix. At 1440 all 569 measured element and text rects on the Matrix state equal base.
- Shots: `item1-compare-opens-summary-390-light.png`, `item1-compare-opens-summary-1440-light.png`,
  `item1-matrix-empty-390-light.png`, `item1-matrix-empty-1440-light.png`.
- NOT FIXED (outside the area): the bare `/compare` index redirect,
  `frontend/src/routes/sections/dashboard.jsx:589-602` (`CompareIndexRedirect`), still uses
  `defaultRunsTab(runs)`. Exact change: replace `defaultRunsTab(runs)` with
  `compareOpeningTab(runIds, new URLSearchParams(search).get("baseline") ?? runIds[0], runs)`, imported from
  `src/sections/develop-detail/ExperimentTab/leaderboardModel`. No Experiments-tab entry uses the bare
  `/compare` URL, so the walked flow is fixed without it.

### 2. Row 38a (390): experiment header after the Evaluations drawer: FIXED

- `frontend/src/sections/experiment-detail/ExperimentRow.jsx:172` (`wrapHeader`, max-width 1023.95px) and the
  header row, left group and actions below it: below 1024 px the left group (Back, switcher, status) takes
  its own row and the actions (Compare, Audit log, Rerun, More) the next, each wrapping inside, nothing
  clipped. From 1024 px up nothing changes: one nowrap line, the name ellipsizes.
- Cause: not the drawer (no stale measurement, no scroll left behind). The one-line row gave the actions
  their full width and left the overflow-hidden left group 33 px at 390, so it looked broken whenever the
  drawer closed and showed the page.
- Test: `experiment-detail/__tests__/experimentHeader.phone.test.jsx` (6: 390, 600, 768, 1023 wrap,
  after a drawer closes the header stays wrapped and the page scroll is handed back, 1440 one line).
- Browser: at 390 Back (8,65,71x28), switcher (95,60,223x38), Completed (8,106), Compare (8,141),
  Audit log (139,138), Rerun (185,141), More (295,138): all inside 0..390, no overlap, no ancestor
  clipping, each hit at its centre. After opening and closing All evaluations the rects are identical,
  scroll stays 0,0, body overflow is restored. A 60-character name ellipsizes inside the switcher.
  Checked also at 360, 599, 600, 768, 1023, 1024. At 1440 every header rect and the header pixels equal base,
  before and after the drawer.
- Shots: `item2-header-390-light.png`, `item2-header-after-drawer-390-light.png`,
  `item2-header-1440-light.png`, `item2-header-after-drawer-1440-light.png`.

### 3. (owner addendum) Row 24 (390): selection bar cut at "Side by si": FIXED

- `frontend/src/sections/develop-detail/ExperimentTab/SelectionBar.jsx:311`: the action strip wraps
  (`flexWrap: "wrap"`) instead of a sideways scroller, at any width where the bar runs out of room; where
  it fits (1440) it stays one line. The bar publishes its taller height through the selection gutter.
- Test: `ExperimentTab/__tests__/r5a-selection-bar-phone.test.jsx` (3).
- Browser: at 390 the bar is x 16-374; count, Compare 3 runs, Side by side (3), Pairwise review,
  Pin as baseline, Re-score, More, Delete, Clear all whole, no overlap, strip clientWidth = scrollWidth
  (base 356 vs 996, Side by side 90 of 133 px visible). Re-score and More open their menus, Clear removes
  the bar; the last card scrolls fully above the bar. Also checked at 360, 639, 640. At 1440 every bar
  rect equals base.
- Shots: `item3-selection-bar-390-light.png`, `item3-selection-bar-1440-light.png`.
- NOT FIXED (follow-up, not the walked row): at a fresh 640x844 window with runs ticked, the taller
  (wrapped) bar leaves the grid body about 18 px of scroll room, so ticking further runs by mouse is
  awkward. Exact change: `frontend/src/sections/develop-detail/ExperimentTab/LeaderboardStates.jsx:307`,
  keep the 280 px minimum and use `calc(280px + var(--fa-selection-gutter, 0px))` for 640-1439.95 px.
  Not done in this round because it changes the grid height at widths up to 1439 px.

## RED proof (new tests at 8dffad7b, tests copied into a scratch base checkout, one file per run)

| test file | at 8dffad7b | at tip |
|---|---|---|
| matrix/__tests__/r5a-matrix-empty-gutter.test.jsx | 3 failed of 3 | 3 passed |
| ExperimentTab/__tests__/r5a-compare-opens-summary.test.jsx | 4 failed, 8 passed of 12 | 12 passed |
| ExperimentTab/__tests__/r5a-selection-bar-phone.test.jsx | 2 failed, 1 passed of 3 | 3 passed |
| experiment-detail/__tests__/experimentHeader.phone.test.jsx | 5 failed, 1 passed of 6 | 6 passed |

The tests that pass at base are the "unchanged at desktop" guards and the compare cases that must keep
their old tab. The follow-up tests (600/768/1023 header, 640 bar, Summary hint) were also RED against
0ec80bd9 before their fixes.

## Proof

vitest over `sections/experiment-detail/**` and `sections/develop-detail/ExperimentTab/**`, one file per run,
300 s timeout, 2 at a time, one tree at a time; the OME-890 hang files (promptPrefillReadiness, snakeCase)
skipped by name (neither is in these folders). Tip tree = 4623a0b1 (the last product commit; later commits are docs only).

| tree | files | rc 0 | test ids | passed | failed |
|---|---|---|---|---|---|
| BASE 8dffad7b | 285 | 285 | 1968 | 1968 | 0 |
| TIP 4623a0b1 | 289 | 289 | 1992 | 1992 | 0 |

- PASS_TO_FAIL by test id (base vs tip): **0** (empty). The 4 extra files and 24 extra ids are the r5A tests.
- No file hit the 300 s timeout.

- eslint on every touched file: 0 errors (unused-variable and fast-refresh warnings only).
- prettier --check: the touched test files, SelectionBar.jsx, leaderboardModel.js and MatrixView.jsx are clean.
  `ExperimentRow.jsx` already fails `--check` at 8dffad7b on lines this round does not touch (52, 66, 132,
  396 ...); every r5A hunk in it is prettier-clean. The file was not reformatted.
- Conflict markers: 0. Banned test-title words (charge|billing|credit|money|cost|double|paid) in added
  test titles: 0.
- gitleaks 8.21.2 `git --log-opts=8dffad7b..HEAD`: no leaks found.

## How it was verified

- Real browser: Playwright Chromium against the real app (router, DashboardLayout, pages) on Vite dev
  servers of 8dffad7b and of the tip, API answers mocked in the browser, no unmocked requests and no page
  errors. At base it reproduced the walk's numbers (Matrix paragraph x 0-390; selection strip 996 vs 356 px,
  Side by side 90 of 133 px; header left group 33 px, switcher and status 0 px visible).
- Workflow agents (all on the run's workflow model, gpt-6.2-sol): harness builder; one adversarial
  verifier per item (RED at base, browser at 390/1440 and extra widths); a writer for each item the
  verifier failed. The verifiers failed item 1 (hint wording), item 2 (600/768) and item 3 (640); the
  follow-up commits 5-7 fix those.

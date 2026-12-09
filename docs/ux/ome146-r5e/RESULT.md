# OME-146 r5E: compare page dataset rail at 390 (walk row 38c)

Branch: `ome-146/seal-fixes-r5e`, created from
`8dffad7b727f6bd39f86054d74896430ca866219` (head of `origin/ome-146/seal-fixes-r4e`, checked before branching).
Inputs: `/srv/fleet/inputs/o146r5e/` (SHA256SUMS OK).
Code head: `c71904f1` (this RESULT and the shots are in the commit after it).
Format-patch of the 4 code commits: `git format-patch 8dffad7b..c71904f1`, 21481 bytes,
sha256 `06936ef7b48bf4401a19d2a4234b1d04923a112467ac17d461fa85ec5905ca0f`. The board note `patch:ome-146/seal-fixes-r5e` has the branch, range and sha256 so the patch can be regenerated from the pushed branch.

## Row 38c: FIXED

File: `frontend/src/sections/develop-detail/DatasetSummaryTab/CompareSummaryTab.jsx` (the only source file changed).

Below 600 px (xs):
- The layout stacks. The rail is a full-width strip above the panel, with a bottom border instead of a right border. Compare and the dataset entries wrap inside it (12px 16px padding, 8px gap).
- Dataset names wrap (`white-space: normal`, `overflow-wrap: anywhere`), so an 80-character name takes two lines instead of being clipped.
- The wrapper height is `auto`, so the page scrolls as one. Before this, a fixed 87vh box squeezed the panel under the strip.

All widths:
- Dataset entries are `ButtonBase component="div"`: role=button, Tab stop, Enter and Space select. They carry `aria-pressed` and show a 2px `primary.main` outline on keyboard focus. Compare has `aria-pressed` too.
- The Tooltip now wraps the entry, so keyboard focus shows the full name. On desktop a long name is still ellipsized.

From sm up (600 px and wider), the layout and look match `8dffad7b`:
- 17.5% rail with a right border, 90% list, 20px/18px top margins, names on one line.
- Text can still be selected (`user-select: auto`) and entries have no ripple.

This is the change from `R5B-RAIL-NOTE.md`, plus four additions. Review found these issues on the first fix (`67e66829`) and fixed them in `c71904f1`:
- the wrapper height on xs (major: the panel overflowed the 87vh box on a phone)
- the Tooltip on the focusable entry (major: keyboard focus did not reveal a clipped desktop name)
- `user-select` back to auto, and `disableRipple` (minor: desktop parity)

## Commits (8dffad7b..c71904f1)
- `7ea2ae5a` test: phone layout stacks, entries are keyboard toggles, long names wrap (RED)
- `b0e3e1c5` test: read phone values from the xs media block
- `67e66829` fix: rail stacks on phones, entries are keyboard toggles, names wrap
- `6a42205a` test: one page scroll on phones, focus shows the full name, desktop list stays a block (RED against 67e66829)
- `c71904f1` fix: page scrolls as one on phones, focus shows the full name, desktop keeps text selection and no ripple

Author and committer of every commit: `nik13 <oss@futureagi.com>`. No AI trailers, no merges, no force pushes. Each commit was pushed right after it was made.

## RED proof
Test: `frontend/src/sections/develop-detail/DatasetSummaryTab/__tests__/compare-rail-phone.test.jsx` (4 tests).
jsdom does not evaluate media queries, so the test reads the emotion rules directly: xs values from the `(min-width:0px)` block, sm values from the `(min-width:600px)` block.
- At `8dffad7b`: 3 failed, 1 passed (the sm guard). The failures:
  - "stacks above the panel…": expected undefined to be 'column'
  - "makes every dataset entry a keyboard-reachable toggle": Compare has no aria-pressed and the entries are not Tab stops
  - "wraps long dataset names…": expected 'nowrap' to be 'normal'
- At `67e66829` with the final test: 2 failed (height expected 'auto', got '87vh'; no tooltip on keyboard focus).
- At `c71904f1`: 4/4 pass.

## Browser (Playwright, Chromium 131.0.6778.33)
Harness: the real CompareSummaryTab inside the app's SettingsProvider, ThemeProvider and CssBaseline, with global CSS and Inter; light mode, DPR 1. Props:
- 3 datasets: "Comparison baseline set", "Support transcripts v2", and an 80-character name with no spaces
- isCommonColumn=false, so the panel is the "no common columns" info box

No network requests on first render. The 2 requests after selecting an entry were stubbed.

At 390x844, `8dffad7b`:
- rail [0,0,57.5,734]
- every label clipped (Compare 83/51, A 139/9, B 126/10, C 477/9 scrollWidth/clientWidth)
- Tab reaches only Compare

At 390x844, `c71904f1`:
- root [0,0,390,289]
- rail [0,0,390,161], one full-width strip
- panel container [0,161,390,128], info box [16,193,358,80]
- Compare [16,12,91,32], A [115,12,187.8,36], B [16,56,174.8,36], C [16,100,358,48]
- every label in full (scrollWidth equals clientWidth); the 80-character name wraps to 2 lines (315/315)
- rail and document scrollWidth/clientWidth 390/390; no element outside x 0..390
- Tab goes Compare → A → B → C, each with a 2px rgb(120,87,252) outline. Enter on A sets A aria-pressed=true and Compare aria-pressed=false.

At 1440x900, these rects are identical at `8dffad7b` and `c71904f1`:
- rail [0,0,213.875,783]
- panel container [213.875,0,1226.125,783], info box [229.875,32,1194.125,64]
- Compare [10.64,20,191.58,32]
- A [10.64,70,191.58,36], B [10.64,124,191.58,36], C [10.64,178,191.58,36]
- label rects identical too; C is ellipsized as before

The only differences at 1440 are the new semantics: role, tabIndex and aria-pressed. An independent verifier with its own harness confirmed the numbers. It also found 600 and 768 px identical to base, and the 1440 screenshots byte-identical.

Shots (light): `38c-compare-rail-390-light.png`, `38c-compare-rail-1440-light.png`, `base-38c-compare-rail-390-light.png`. They are listed in STEPS.md.

## Proof
- vitest, one file per run, 300 s timeout, over every test file under `frontend/src/sections/develop-detail/DatasetSummaryTab` (recursive):
  - base `8dffad7b`: 7 files, 68 passed, 0 failed
  - tip `c71904f1`: 8 files, 72 passed, 0 failed (+4 new)
  - PASS_TO_FAIL by test id: EMPTY
- eslint (frontend config) on the 2 touched files: 0 errors, 0 warnings
- prettier --check on the 2 touched files: clean
- banned words in test titles (charge|billing|credit|money|cost|double|paid): 0
- gitleaks 8.21.2, `git --log-opts=8dffad7b..HEAD`: no leaks found

## NOT FIXED
None.

## Agents
Main: claude-opus-5-5. Workflow wf_ce41b97c-363 ran 3 workers (browser, proof, review), each followed by an independent verifier, all on gpt-6.2-sol.
- The browser and proof verifiers confirmed their lanes.
- The review verifier upheld 2 major and 3 minor findings on `67e66829`. All 5 are addressed in `6a42205a`/`c71904f1`: the code findings in the component, the test-coverage finding in the test.
- I re-ran the browser measurements and the proof above at `c71904f1`.

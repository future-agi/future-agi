# OME-146 r6 result

Branch: `ome-146/seal-fixes-r5t` (origin fa-t48m). Fast-forwarded from BASE e518329d31d58ebb3aa1bbbc1b48dc3763f05c0e. I checked that origin pointed at BASE before starting.
- The inputs in /srv/fleet/inputs/o146r6/ matched SHA256SUMS.
- Author and committer of every commit: nik13 <oss@futureagi.com>.
- Pushed after every commit. No merges, no force-push, no trailers.

Head: the docs commit that adds this file. Its 40-hex sha is in the board result for #18686.
Code-only patch: `ome146-r6-code.patch` in this folder (`git format-patch e518329d..<code tip> --stdout -- frontend`).

## Status
| Item | Status | On this branch |
|---|---|---|
| 1 Step 24: incomplete-evidence 409 inline on Compare runs | **STOPPED** (adversarial review BLOCK, not fixable safely in the box) | no |
| 2 Step 24: phone compare density (390/360) | **STOPPED** (review BLOCK; after the fix round the re-review BLOCKED again) | no |
| 3 Step 38: OME-965 toast over the All evaluations drawer | **STOPPED** (built, not reviewed in the box) | no |
| 4 Step 35: alert Step 2 at 390x600; Alert Type column at 390 | **STOPPED** (review BLOCK; after the fix round the re-review BLOCKED again) | no |
| 5 Step 32 / OME-953: assistant button vs pager Next at 768 | **DONE** (review PASS) | de940298217bf196bee87b0e7ef518729740fd0a |
| 6 Minor (36, 38e, 32 raw input, 28) | **NOT SHIPPED**: gated on items 1-5 being DONE. Item 1 is STOPPED. 6b also had a review BLOCK. | no |

No unfinished item is on the release branch. Each one is preserved, unreviewed or blocked, on its own side branch for release-lead:
- item 1: `ome-146/seal-fixes-r6-wip-item1` @ 0f9fed4d2437c8b6a365fd53402150fc4570ef78
- item 2: `ome-146/seal-fixes-r6-wip-item2` @ a98124e56acb6516d084b72f44e9713c838ca95e (6 commits, plus 3 commits from review)
- item 3: `ome-146/seal-fixes-r6-wip-item3` @ b884c94322e873e03cd6a7f962cc1cb3e6c16ce8
- item 4: `ome-146/seal-fixes-r6-wip-item4` @ 3acf333d38dded9ae2b3a5644fe33f6f77a45375 (2 commits, plus 1 from review)
- item 6: `ome-146/seal-fixes-r6-wip-item6` @ f7e9e52d18d6770d1b1098b383ab04ed0947a8ac (4 commits; the 6b review fix was not committed)

Why so little shipped: 6 writers in parallel, each with vite, Chromium and vitest, ran the VM (31 GB) out of memory at about 06:00. The supervisor restarted, and every writer lost its progress. On the resume I capped the workflow at 4 concurrent agents and one vitest process per agent. Even so, the one-file-per-run sweeps under load took most of the remaining box.

## Item 5: DONE
Commit de940298217bf196bee87b0e7ef518729740fd0a "Keep Observe's Next button clear of the floating assistant". Its files are frontend/src/sections/projects/ObservePage.jsx and its test, __tests__/ObservePage.pagerWidth.test.jsx.
- **What changed:** when the floating assistant launcher is visible, the shared Observe pager (Traces, Spans, Sessions) now reserves the launcher's existing footprint as its end inset. The controls wrap only when needed. r5's phone wrap at 390/360 is the same mechanism, unchanged: the 390 and 360 Traces PNGs are byte-identical to BASE.
- **RED:** on BASE, the three new cases "reserves clearance beside the [traces, spans, sessions] pager at 768 px without forcing a second row" fail: the inset is undefined. The three existing phone cases pass at BASE. All 6 pass at the tip. The reviewer re-ran the tip test file against BASE code independently.
- **Browser** (Playwright Chromium, mocked network; the real Traces, Spans and Sessions lists):
  - Viewports: 768x1024, 1024x768, 1280x800, 1440x900, 390x844 and 360x780.
  - At 768 the Traces pager went from a 17x24 px overlap with the launcher to a 23 px gap. The previously covered chevron edge now receives the click.
  - In all 18 cases, on pages 1 and 2, Next and the launcher are at least 23 px apart, and Next, Back and the launcher all work.
  - Facts are in item5-facts.json. Shots are listed in STEPS.md, with `before` = BASE.
- **Review** (adversarial, GPT workflow agent): **PASS**.
  - (a) results-owner-wiring 5/5 and registry-705-wiring 56/56, at BASE and at the tip. All 19 pinned files are byte-identical.
  - (b), (c) and (d): unchanged by the diff, which only changes pager styling. No query, key, retry or toast code changed.

## Item 1: STOPPED
Built on the required option (1): an opt-in `ownKey` on `useRootCauses`, used only by the Compare runs Data call site. The matcher was moved verbatim to src/api/develop/analysisEvidence.js, and the Summary line was added. It is preserved on the wip branch.
The adversarial reviewer blocked it, and the fix round could not close the findings without touching pinned files:
1. **Re-test toast.** With a production re-test strip on first render and a warm cache, the Data tab makes 2 analysis requests and shows an unrelated "These runs share no evaluator." toast. BASE makes 0 requests and shows 0 toasts. The notice reader mounts even when the Why button is replaced.
2. **Drawer open on Data.** With the Data row drawer open, the scoped key doubles the requests and unhandled settlements for the same non-matching 409: BASE 2 requests and 1 unhandled, tip 4 and 2. The pinned drawer's own read still toasts the matching 409, as the task allows ("keeps today's key and behaviour").
3. **Matrix parity unproven.** The terminal Matrix drawer toast and retry parity, while a Data read is in flight, was not proven.

The fixer's conclusion: a correct fix needs one owner for identical Data and drawer requests that keeps Matrix's retry and toast. In practice that means sharing the drawer's read, and ResultDrawer.jsx is registry-705 pinned. That is a release-lead decision. Not shipped.

## Items 2, 3, 4: STOPPED (not reviewed to PASS inside the box)
- **Item 2:** the first review found 3 blocking defects.
  - Long stories pushed Steps and lane switching out of reach at 360 and 390.
  - Opening the task list at 360 hid the lanes.
  - The Call lens cut the "First difference" label.
  - The fix round added 3 commits.
  - The re-review then confirmed 7 RED/green files and found clean (a)-(d). It BLOCKED on two new defects:
    - Opening a recorded span breaks Steps at 360 and 390.
    - Call lane statuses disappear on both phones, and recording waveforms have zero width at 360.
  - Not shipped. Every other sub-item behaves as specified in the reviewer's 21-state replay: toolbar labels whole, lane indicator follows swipes, Summary tab whole at 360, SDK picker inside the screen, one "Classic" notice. They are on the wip branch for the next round.
- **Item 3:** implemented and tested by its writer: RED at BASE, and 466 tests over 61 files with no P2F. The "No baseline run is pinned" refusal becomes a calm status note below the All evaluations title instead of a toast. It has had no adversarial review, so it is not shipped.
- **Item 4:** the first review found that a keyboard resize of the chart (End/ArrowUp) pushed both height controls below the step viewport at 390x600. The fix commit 3acf333d3 addresses the keyboard path. The re-review BLOCKED again: at 390x600, resizing by touch or mouse still hides both chart-height controls. Not shipped.

## Vitest (one file per run, 300 s, at most 2 workers)
- **BASE e518329d:** task-compare, experiment-detail, common/Analysis, src/launch and projects/Alerts (411 files), plus sections/projects/__tests__ (26 files).
  - The 411-file run was interrupted by the OOM restart and resumed. When this was written, 329 files had finished: 2951 passed, 6 failed (the failures are listed below). The rest of projects/Alerts was still running. None of those files is touched by the shipped code.
  - sections/projects/__tests__ at BASE: 26 files, 256 passed, 0 failed.
- **Tip, for the shipped code:** `git diff --stat e518329d de940298` touches only ObservePage.jsx and its test. Every other test file and source in task-compare, experiment-detail, common/Analysis and src/launch is byte-identical to BASE, so no P2F there is possible.
  - Re-run at the tip: src/launch results-owner-wiring 5/5 and registry-705-wiring 56/56.
  - sections/projects/__tests__ at the tip (de940298): 26 files, 259 passed, 0 failed. That is BASE's 256 plus the 3 new 768 px cases.
  - The writer's sweep: 30 files, 298 passed, 0 failed.
- Known pre-existing src/launch failures at BASE, which may stay (full names):
  - classic-experiments-entries.test.jsx (×3):
    - "classic experiment entry controls as shipped (unreleased parts shown) opens prompt creation from the header button, and its kinds menu offers the harness, greys the voice agent until the server answers and says which ways are not built"
    - "… opens prompt creation from the experiments button, and its kinds menu offers the harness, greys the voice agent until the server answers and says which ways are not built"
    - "… offers Agent graph as a card, and the harness card too, while the ways not built say so"
  - launch-gates.test.jsx (×1): "gates in shown surfaces as shipped (unreleased parts shown) the source picker offers every card and says which way is not in this release"
  - Also failing at BASE in this host's run, in files the branch does not touch:
    - w5-b-board-state.test.js: "every pivot chart kind is a board kind BOARD_CHARTS = the pivot's chart picker"
    - stopConsistency.test.jsx: "cooperative Stop state and kept rows reconciles …"
- **PASS_TO_FAIL by id: EMPTY** for the shipped code.

## Static checks (shipped code)
- eslint: 0 errors, 0 warnings. prettier --check: clean.
- Banned test-title words: 0.
- gitleaks 8.21.2 over e518329d..HEAD: no leaks found.

## Registry-705 pins
Unchanged. No pinned file and no fixture was touched, so no provenance note is needed.

## Method
- Main session: Opus 5.5.
- Writers, reviewers and fixers: GPT workflow agents (gpt-6.2-sol). Each worked in its own /tmp worktree on a local `r6/itemN` branch.
- Shipped commits were cherry-picked here with author and committer kept as nik13.
- Scratch worktrees and harnesses under /tmp/o146r6 were removed at the end.
- No backend file changed. No excluded file was opened.

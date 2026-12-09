# OME-36 merged finish — RESULT

Branch `ome-36/wire-2a`. Start checks passed: `origin/ome-36/wire` = `368b48a611f080c3edcd5845cc0d83878be22056`, `origin/ome-36/build-2a-fix` = `78369e7393d44cc71c078bc814baad81168371cc`, input SHA256SUMS OK, no earlier-run branch on origin. The bundle's `fa/ome36-wire-2a` = `aa69aaf2a0f85a403cdaecd95e4048455f94c02a` was pushed as `ome-36/wire-2a` and every later commit is a fast-forward on it, pushed after each commit. Author and committer `nik13 <oss@futureagi.com>`; hooks ran (`core.hooksPath`), none skipped.

The tip sha is in the board result (this file is part of the last commit).

## 1. The merge at `aa69aaf2` (one file per run, two at a time)

71 files, 1252 tests: 1130 passed, 121 failed, 1 todo (2A's own `it.todo` L026).

- **Must-pass list (NOTE.md): all green.** ListRecoveryWire 27/27, StandaloneInstallRecovery 7/7, RecoveryGuardWorkspace 6/6, OffStateLongWorkspaceWrap 1/1, recoveryGuard 30/30, ListLimit2QuickReturn 1/1, ListLimit3FirstSettingsFailure 2/2, ListLimit6AdoptPendingList 2/2, ListOwner2AStability 5/5, BannerSupersededSettings 2/2, ListNetworkNoticeRealClient 2/2, ListRejectedOffReason 5/5, and the three adapted files SandboxesListPage 48/48, SandboxesOffRound11PageFix 14/14 (+1 todo), Unavailable 62/62.
- **Red set: exactly the expected 15 files**, nothing else: SandboxesOffRound4 (9), Round5 (5), Round6 (3), Round6b (11), Round7 (13), Round8 (18), Round9Reason (9), Round10C2b (11), Round10C2bFix (5), Round11Page (18), Round11Hold (1), SandboxesOffHost (4), SandboxesOff (7), SandboxesOffRound3 (6), ListRejectedDrawerReason (1).

## 2. Tests moved to the redesign

All 15 files and the 2A browser harness, one writer per file group, an independent skeptic per group told to refute the move (it proved negatives live by temporary test mutations), then one fix pass. No test deleted or skipped; per-file counts equal to the merge. Ledger with every test, old check and new check: `docs/ux/ome36-merge/MOVED-TESTS.md`. 11 tests were retitled (id prefix kept), listed there and in `receipts/vitest-per-file.md`. Converted tests (intent gone in the redesign, nearest real check): 9, each with its reason in the ledger (for example FAOFF-NO-NEW-URL now clicks every action and checks routes and `window.open`, because navigation is buttons, not anchors).

## 3. Product fixes (both RED first)

1. **`6f83dd837` — the panel's buttons, from 2A's interaction contract** (8 moved cases in Round 6b, 7 and 8, proved red against the `aa69aaf2` product): no ripple on a mouse press, with the focus-visible outline; Check again keeps its resting fill on hover, press and touch; its busy ring is the same steady 16px ring in the label's colour as the other Check again buttons; 6px icon gaps.
2. **`35c6ecea1` — copy feedback and steadiness, found by the browser harness**, with new `RecoveryPanelSteady.test.jsx` red at `eec97636b` (5 of 6): a clipboard write that lands after the request changed, or after a newer write, no longer shows Copied, the fallback field or takes focus (a time-only refresh still keeps the confirmation); Check again holds both labels in one cell, so nothing moves at 390 while checking; the outlined setup guide keeps its resting fill after the guide's tab.

3. **`d5ee6c9d0` — swapped labels start beside their icon** (RP-CHECK-LABEL-SLOT extended and RP-COPY-NEXT-TO-ICON, red at the commit before): Checking… and Copied were centred in the longer label's reserved cell, so they moved sideways (browser L020–L022, COV-PARTIAL-SPINNER).

No guard changed: 2A's `guardRecovery` still decides which model reaches `GuardedRecoveryPanel`.

## 4. The flash ("Couldn't show sandbox recovery.")

Never seen. jsdom probe over the real client (200 and 503 off, admin and member): the neutral shell never mounted before the panel. Browser (Standalone stack, MutationObserver installed before navigation): 0 appearances of the text or of `sandboxes-unavailable` across 36 first loads, 36 reloads, 12 Check again rounds and 6 cause-swap probes; the panel appears once, already with its final cause. No fix was needed.

## 5. Proof

### Vitest, Sandboxes folder, per file

| Arm              | Files | Total | Passed | Failed | Todo |
| ---------------- | ----- | ----- | ------ | ------ | ---- |
| base `e311f908`  | 58    | 1105  | 1105   | 0      | 0    |
| merge `aa69aaf2` | 71    | 1252  | 1130   | 121    | 1    |
| tip `d5ee6c9d0`  | 72    | 1259  | 1258   | 0      | 1    |

Per-file counts at all three arms: `receipts/vitest-per-file.md`. No suite with 0 tests or a load error; no suite drifts more than 10% below base.

**P2F: EMPTY by status** (base→tip and merge→tip). By id, 56 base ids are absent at the tip and none fails: 11 retitled by the step-2 moves (named in the receipt), 45 already retitled by the 2A and wire rounds before the merge (absent at `aa69aaf2` too).

### Lint

eslint: 0 errors on every changed JS/JSX file (`aa69aaf2..tip`). `prettier --check`: clean. Banned words (charge|billing|credit|money|cost|double|paid) in test titles at the tip: 0.

### Browser harness (2A, `run-sandboxes-browser.mjs`)

Run at `d5ee6c9d0` (Chromium, the app's theme; cell lists in `receipts/browser-gate-2A.txt`):

| Mode        | Merge `aa69aaf2` (before the move) | Tip            |
| ----------- | ---------------------------------- | -------------- |
| `--smoke`   | 12 / 6 passed / 6 failed           | 12 / 12 / 0    |
| `--gate 2A` | 304 / 117 / 187                    | 304 / 285 / 19 |

The 19 tip failures are KNOWN LIMIT 2: 16 Copied-gap cells (S4-COPY-OUTCOMES second-write-rejected 4, COV-PARTIAL-STATUS-503 12) and 3 R2-FOCUS-KBD cells. The 18 payload-replacement cells and the spinner cells (L020–L022, COV-PARTIAL-SPINNER) that failed after the move pass after the product fixes. The default and `--walk` modes were not re-run at the tip (time box).

### Walk on the Standalone stack

`docs/ux/ome36-merged/` (`STEPS.md`, `walk.json`, `walk-swaps.json`, re-runnable `walk.mjs`). Published `futureagi/standalone:latest` with the UI root replaced by the production build of the tip product `d5ee6c9d0` (index.html sha256 `1133b206…f0ed0a`; earlier builds `aa69aaf2`, `6f83dd83`, `35c6ecea` gave the same result) and this branch's `deploy/standalone/nginx.conf` (`/omega/api/healthz` → `200 {"live":false}`). Real sign-in for the owner and an invited Member. S1 is the real Standalone answer; S2–S6 script only the Omega answers.

S1 Standalone (HOST), S2 off by admin (HOST), S3 off by deployment (REASON), S4 not available on this install (HOST), S5 recovering (REASON), S6 unknown (SERVICE); admin and member; 1440 light, 390 light, 1440 dark: **36/36 ok** (right cause, redesign present, no legacy screen, no generic error), plus **12/12** `-checked` shots after Check again with the preview open. Focus stayed on Check again in all 12 checks and the 6 swap probes.

### e2e walk

`e2e/flows/walks/sandboxes-unavailable.spec.ts` was run in attach mode against the Standalone stack and **fails in its fixture before the page opens**: `API 404 on /accounts/e2e/clean-signup/` (that route exists only in the e2e test image). Output: `e2e-walk.txt`. KNOWN LIMIT 1.

### gitleaks

gitleaks 8.21.2 over `aa69aaf2..` (18 commits up to `9778b53b6`, re-run on the final tip for the board result): **no leaks found**.

## KNOWN LIMITS (with the exact next step)

1. **e2e walk not run on its own stack.** It needs the e2e image's `/accounts/e2e/clean-signup/`. Next: `bin/e2e build standalone && E2E_STACK=standalone bin/e2e up`, then `E2E_STACK=standalone bin/e2e test -c playwright.walk.config.ts flows/walks/sandboxes-unavailable.spec.ts`.
2. **Browser harness: 19 gate cells still red at the tip.**
   - 16 cells hold 2A's Copied gap (icon to "Copied" 4px); the redesign's icons sit 6px from the label (the R8-10d rule these same tests hold). Next: decide the one gap with design, then either set CopyAction's start icon to 4px while copied, or move these cells to 6px (`run-sandboxes-browser.mjs`, the S4-COPY-OUTCOMES and COV-PARTIAL-STATUS-503 geometry check, ~l.1904).
   - 3 R2-FOCUS-KBD cells: when a new answer removes the focused setup guide while its tab is open, the redesign's K4 rule focuses the heading, but GuardedRecoveryPanel's documented return ("the guide, else Check again") never runs, because the page document never lost focus in headless Chromium. Next: in `list/ListRecoveryOff.jsx` GuardedRecoveryPanel, add a layout effect on the model's action ids that, while `guideOpen.current` is set and the guide action is gone, moves focus from the heading to `[data-recovery-action="check-again"]`; write the vitest first (render the list page with a HOST answer, click the guide, re-answer REASON, expect Check again focused), then re-run `node run-sandboxes-browser.mjs --gate 2A`.
   - The fix pass of the harness group was stopped at the time box; the default (`GUIDE-AFTER-POPUP`, `R8B-SPINNER-STABLE`) and `--walk` modes were not re-run at the tip. Next: `node run-sandboxes-browser.mjs` and `--walk` from `frontend/`.
3. **The wire's own limits stand** (detail and Settings pages on Standalone, legacy screen for fact-less `fakeApi` answers, a successful check that reopens the list drops its result): see `docs/ux/ome36-wire/RESULT.md` KNOWN LIMITS 2, 3 and 5.

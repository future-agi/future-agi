# OME-146 finish A result (task #19388)

Branch `ome-146/finish-a` (origin fa-t48m), created from `ome-146/build` @ 18ee4db1414c903c1b55c3728169969c5067a077. I checked that head before starting.

- Code tip: 8ecb98573aecd40a5d692dddad1050edd9e97c73. The commits after it add docs and evidence only.
- Branch tip: the commit that adds this file. Its 40-hex sha is in the board result for #19388.
- Inputs: /srv/fleet/inputs/o146fa/ matched SHA256SUMS (TASK.md, SPEC.md, ledger.json).
- Every commit is authored and committed by nik13 <oss@futureagi.com>. There are no merges, no force-pushes and no trailers. I pushed after every commit. Nothing was pushed to `ome-146/build`.
- Code-only patch: `ome146-finish-a-code.patch` in this folder (`git format-patch 18ee4db1..8ecb98573 --stdout -- frontend`).
- Scope: P1-P5 files plus the L-01 drawer files. No P6-P8 file was touched. The pinned `ResultDrawer.jsx` and the registry-705 fixture are unchanged.

## Commits (in order)

| sha       | kind     | what                                                                                                                      |
| --------- | -------- | ------------------------------------------------------------------------------------------------------------------------- |
| f257d17b2 | RED      | L-01: an open row on a phone starts below the Compare Data heading and status line                                        |
| 375ad3518 | fix      | L-01: the phone row sheet starts at its host's floor (`drawerLayer.phoneSheetTop`, `RowPanelSheetFloor`)                  |
| 8f6e87ed8 | evidence | L-01 managed-stack before/after                                                                                           |
| 1f7affc8e | RED      | P1: root-causes reads stop starting attempts when demand ends                                                             |
| 5f4bc4c94 | fix      | P1: no new attempt or retry with zero eligible readers; the current read keeps going                                      |
| ecea93aa6 | RED      | P1: a disabling commit blocks a saved refetch                                                                             |
| 8c2bfc546 | fix      | P1: the refetch guard sees the disable before layout effects run                                                          |
| 3bf5cb71e | RED      | P2: verdict recovery after a pause during the refusal                                                                     |
| fe1a38793 | fix      | P2: the neutral branch keeps the pause-time snapshot current                                                              |
| ceedb040d | RED      | P3: expression `run()` operands in compare routes (test only, despite its subject)                                        |
| ec1560e25 | fix      | P3: operands are classified through the app's expression parser                                                           |
| 3eff6b193 | RED      | P4: the backstop reads the validator before it is shortened                                                               |
| e39605dd4 | fix      | P4: the backstop matches the flattened validator; length validators count when they name a run field anywhere             |
| 7eb92498e | RED      | P5: phone toasts follow the heading when it moves or re-wraps after open                                                  |
| 8ecb98573 | fix      | P5: the heading is watched (ResizeObserver on the row and the elements before it, MutationObserver, rAF-throttled scroll) |
| 483ded30c | evidence | final-tip managed stack, all arms                                                                                         |

## Step 1: one adversarial verifier over P1-P5 at 18ee4db1

The verifiers were three scoped workflow lanes (P1+P2, P3+P4, P5), one round. A separate skeptic agent re-checked every BLOCK and tried to refute it. Verdict: **BLOCK**.

The six round-2 fixes held:

- P1: saved and returned refetch callbacks stayed guarded after passive effects. A cold remount after `clear()` is pending on its first commit.
- P3: plain, nested and URL-encoded `run("legacy:…")` in multiple pills were blocked.
- P4: `/api` and `/api/` bases, relative and absolute.
- P5: a title wrapped at mount stays inside the reservation. The blocked Back is 44×44 below 600 px.

The new defects:

| id                               | sev   | skeptic                                                                                                          | finding                                                                                                                                                                                   | fix                   |
| -------------------------------- | ----- | ---------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------- |
| P1-RETRY-WITHOUT-DEMAND          | BLOCK | reproduced (also via the real Compare Matrix → Paths switch with the closed Iterate dock as a disabled follower) | With a disabled same-key follower mounted, a retry started after the last eligible reader left: 2 GETs instead of 1, and the refusal was lost. Breaks SPEC §3(a) Consumers and lifecycle. | 1f7affc8e → 5f4bc4c94 |
| P1-REFETCH-DISABLING-COMMIT      | MINOR | reproduced                                                                                                       | A saved refetch called in the layout phase of the disabling commit still fetched.                                                                                                         | ecea93aa6 → 8c2bfc546 |
| P1-ROLE-CHANGE-REMOUNTS-OBSERVER | —     | refuted (Data and Matrix render different subtrees)                                                              | —                                                                                                                                                                                         | none                  |
| P2-PAUSE-SNAPSHOTS-OLD-VERDICT   | BLOCK | reproduced                                                                                                       | A pause during the refusal, then recovery, showed the pre-refusal tie instead of the verdict current at pause time (L-58, F162).                                                          | 3bf5cb71e → fe1a38793 |
| P3-EXPRESSION-OPERANDS           | BLOCK | reproduced (Node, exact parser and Results query)                                                                | Literal-text matching missed valid classic `run()` spellings (for example single-quoted) and blocked all-native links when the text sat in a string literal (h14, MUST-FIX boundary).     | ceedb040d → ec1560e25 |
| P4-FLATTENED-VALIDATOR-MATCH     | BLOCK | reproduced                                                                                                       | The backstop matched the sanitizer output, so a multi-line UUID validator became "Something went wrong" (h15, L-51).                                                                      | 3eff6b193 → e39605dd4 |
| P4-LENGTH-VALIDATOR-LEAK         | MINOR | reproduced                                                                                                       | A length validator that named a run field after the length clause leaked the raw text.                                                                                                    | same pair             |
| P5-R3-1                          | MINOR | reproduced                                                                                                       | The toast reservation went stale when the heading moved or re-wrapped with no resize or scroll event.                                                                                     | 7eb92498e → 8ecb98573 |

RED evidence, each at the commit before its fix:

- P1: 3 of 8 failed (2 GETs instead of 1, ×2; 1 GET instead of 0 after reconnect). Then 1 of 9 failed (2 GETs instead of 1).
- P2: 1 of 1 failed (±0.0-pt tie shown instead of +50.0 pts).
- P3: 4 of 31 failed.
- P4: 3 of 28 failed.
- P5: 3 of 12 failed (104 vs 161; 56 vs 100; 80 re-measures vs 0 before the frame).

P3 note: the fix commit also edits the new string-literal test. Its quote escape change is a no-op: `\"` and `"` are the same character in a template literal. It also drops that test's "no toast" check, because the fixture's mocked server answers that native read with "runs: Expected a UUID." That toast comes from the fixture's non-UUID ids, not from the classifier. The test still asserts that the native GET is made with the filter.

Non-blocking notes from the verifiers (not fixed):

- On Matrix and Paths at phone widths, toasts still sit at the top over Back. SPEC a1/a2 name only Data and Summary.
- `CompareBlockedState` raises no toasts by design and has no reservation of its own.
- a3/a4 complete/empty and a live Summary Retry were not replayed in a browser.

## Step 2: L-01 (phone row drawer)

**Cause.** On phones, `RowPanelShell` renders the open row as a sheet with `position: fixed; inset: 0`. Fixed positioning escapes the ResultDrawer overlay, which already started at `max(overlayTop, topFloor)`. The sheet's own header (Back to rows, Row N) therefore covered the page's Back, the title and the inline line.

**Fix.** The fix follows the drawer-layer rules:

- `utils/drawerLayer.js` gains `phoneSheetTop(floor, viewportHeight)` and `PHONE_SHEET_MIN_HEIGHT` (320).
- `RowPanelShell` reads a `RowPanelSheetFloor` context (default 0, so other row panels are unchanged) and starts the sheet there.
- `RunResultsView` passes the same `evidenceFloor` it already gives ResultDrawer. The results Box becomes `RowPanelSheetFloorBox`, a 2-line change with no re-indent, so P7's edits to the same file merge cleanly.
- The sheet's layer is unchanged and stays inside the overlay's stacking context (1150): above the 48 px phone bar and under MUI drawer and modal layers.

**Managed stack, same seeded incomplete pair, row drawer open (light):**

| viewport | arm                           | Back hits   | title hits | line hits | drawer top | Close hits | toasts |
| -------- | ----------------------------- | ----------- | ---------- | --------- | ---------- | ---------- | ------ |
| 390×844  | before (18ee4db1)             | **no**      | **no**     | **no**    | 369        | yes        | 0      |
| 390×844  | after (375ad351 and 8ecb9857) | yes (44 px) | yes        | yes       | 369        | yes        | 0      |
| 360×780  | before                        | **no**      | **no**     | **no**    | 365        | yes        | 0      |
| 360×780  | after                         | yes (44 px) | yes        | yes       | 365        | yes        | 0      |
| 1440×900 | both                          | yes         | yes        | yes       | 163        | yes        | 0      |

Shots and facts are in `l01-before/` and `l01-after/` (frontend 375ad351), and in `final-tip/` (frontend 8ecb9857, all arms).

**Final-tip arms (`final-tip/facts.json`):**

- Classic, MIXED and no-example, Data and Summary, at 1440 light, 1440 dark, 768, 390 and 360: 0 requests and 0 toasts. Back and the title hit-test.
- The blocked-state Back is now **44 px tall at 390 and 360** (the build's saved facts still showed 28 px from before its round-2 fix) and 28 px from 600 up.
- Incomplete Summary: 0 toasts.
- Unrelated 409 at 390/360: the BASE text toast "These runs share no evaluator." is kept, and Back and the title hit-test. The toast had left the screen by the time geometry was captured, so its rectangle is not recorded.

## Step 4: proof

Vitest ran one file per run with 2 workers and a 300 s cap per file (900 s for `compare-analysis-owner.test.jsx`), resume-safe. It covered every vitest file in the folders this branch touches: `src/utils` (64 files), `src/sections/common/RowPanel` (4) and `src/sections/experiment-detail` (229), plus the one new file. That is 298 files at the tip and 297 at BASE.

- **BASE** is 18ee4db1 (worktree at the build tip). **TIP** is 8ecb98573 (code tip). The tip arm ran the files covering changed code first.
- Every file reached at both arms. Per file: `vitest-PERFILE.tsv` (total, passed, failed and skipped plus the collect error at each arm).

| folder                         | BASE total | BASE passed | BASE failed | BASE skipped | TIP total | TIP passed | TIP failed | TIP skipped |
| ------------------------------ | ---------- | ----------- | ----------- | ------------ | --------- | ---------- | ---------- | ----------- |
| src/utils                      | 1203       | 1200        | 1           | 2            | 1212      | 1210       | 0          | 2           |
| src/sections/common/RowPanel   | 21         | 21          | 0           | 0            | 24        | 24         | 0          | 0           |
| src/sections/experiment-detail | 1658       | 1658        | 0           | 0            | 1677      | 1677       | 0          | 0           |
| **all**                        | **2882**   | **2879**    | **1**       | **2**        | **2913**  | **2911**   | **0**      | **2**       |

- **P2F (pass at BASE, fail at TIP): EMPTY.** NEW failures by id: none.
- Failing at TIP: none.
- Failing at BASE only (1): `src/utils/auth/__tests__/resetAllUserStores.versionsAndRunTray.test.js` :: "logout resets the dataset Versions stores and the run tray puts the viewed version, the pending change set and the version dialogs back to their initial state". It was a STACK_TRACE_ERROR under sweep load and passed at the tip. This branch does not touch it.
- Load or collect errors: 0 at both arms. Zero-test suites: 0 at the tip. At BASE, the only 0-test row is `results/__tests__/ResultsVerdict.pause-refusal.test.jsx`, which does not exist at BASE (new at tip, 1/1).
- Drift above 10% below BASE: none. Every file at the tip has at least BASE's count.
- Files whose counts changed are exactly the ones this branch adds tests to:

| file                                                     | BASE  | TIP   |
| -------------------------------------------------------- | ----- | ----- |
| utils/**tests**/drawerLayer.test.js                      | 2/2   | 5/5   |
| common/RowPanel/**tests**/row-panel-phone-sheet.test.jsx | 5/5   | 8/8   |
| matrix/**tests**/rootCausesQuery.test.jsx                | 5/5   | 9/9   |
| results/**tests**/ResultsVerdict.pause-refusal.test.jsx  | new   | 1/1   |
| **tests**/compare-runs-legacy.test.jsx                   | 27/27 | 31/31 |
| utils/**tests**/queryErrorHandler.legacyIds.test.js      | 19/19 | 25/25 |
| **tests**/compare-heading-toast.test.jsx                 | 5/5   | 12/12 |
| **tests**/compare-analysis-owner.test.jsx                | 41/41 | 44/44 |

Outside these folders, the fix lanes ran related suites at their own commits: `task-compare/__tests__/r5q-exec-analysis-409.test.jsx` 16/16 (P1 and P4 lanes), `utils/__tests__/axios.test.js` 28/28 and `experiment-detail-classic/__tests__/l3-compare-hidden.test.jsx` 31/31. The sweep did not cover task-compare; it is listed as a known limit below.

## Known limits

1. `src/sections/task-compare` was not swept per file at both arms, because this branch changes no file there. Its consumer of the owner (`r5q-exec-analysis-409.test.jsx`) was run at the fix commits: 16/16. Next step: run `src/sections/task-compare/**` one file per run at 18ee4db1 and at 8ecb9857.
2. Verifier non-blocking notes (Matrix and Paths toast placement on phones, no reservation on the blocked state, a3/a4 browser replay) are not fixed. SPEC a1/a2 scope them to Data and Summary.
3. The unrelated-409 toast rectangle was not captured on the managed stack (the toast had left the screen before capture). Its placement is covered by `compare-heading-toast.test.jsx` (12/12).

## Checks

- eslint over every changed frontend file (16 files): 0 errors (15 warnings, existing kinds).
- prettier --check: clean.
- Banned test-title words (charge|billing|credit|money|cost|double|paid) in added lines: 0.
- gitleaks 8.21.2 `git --log-opts=18ee4db1..HEAD`: no leaks. `dir` over each evidence folder: no leaks. The seed file with test identities is not committed.
- No excluded path was opened. No privileged container and no host setting change.
- Managed stack workarounds: the e2e lane reports building the two missing mock images, leaving out the conflicting link canaries, and using a scratch runner under /tmp to keep the same synthetic actor across arms. The measurement code is unchanged, and no compose file was read or edited.

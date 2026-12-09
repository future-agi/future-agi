# Sandboxes vitest, per file (one file per run, at most 2 at a time)

Folder: `frontend/src/sections/omega/sandboxes/__tests__/` (`*.test.js`, `*.test.jsx`). Each arm ran in its own clean worktree with the same `node_modules` (yarn.lock unchanged across arms), reporter JSON per file.

| Arm                                                                | Files | Total | Passed | Failed | Todo |
| ------------------------------------------------------------------ | ----- | ----- | ------ | ------ | ---- |
| base `e311f908`                                                    | 58    | 1105  | 1105   | 0      | 0    |
| merge `aa69aaf2`                                                   | 71    | 1252  | 1130   | 121    | 1    |
| tip `d5ee6c9d0` (last product/test commit; later commits are docs) | 72    | 1259  | 1258   | 0      | 1    |

New suite at the tip: `RecoveryPanelSteady.test.jsx` (7), the RED-first tests for the second and third panel fixes.

No suite has 0 tests or a load/collect error at any arm. No suite drifts more than 10% below base. The one todo is 2A's own `it.todo` L026 in `SandboxesOffRound11PageFix` (present at `78369e73`).

At the merge, the red set was exactly the 15 expected files (121 failures): SandboxesOffRound4, 5, 6, 6b, 7, 8, 9Reason, 10C2b, 10C2bFix, 11Page, 11Hold, SandboxesOffHost, SandboxesOff, SandboxesOffRound3, ListRejectedDrawerReason. Every NOTE.md must-pass file passed at the merge and passes at the tip.

## P2F

- **By status: EMPTY.** No test that passed at base, or at the merge, fails at the tip (merge→tip P2F by id: empty).
- **By id (title), base→tip: 56 ids are absent at the tip, none failing.**
  - 11 were retitled by the step-2 moves (same id prefix; listed in `docs/ux/ome36-merge/MOVED-TESTS.md`):
    - ('SandboxesOff.test.jsx', 'Sandboxes off state FAOFF-NO-NEW-URL: links only to known routes or constants (canEdit true)')
    - ('SandboxesOff.test.jsx', 'Sandboxes off state FAOFF-NO-NEW-URL: links only to known routes or constants (canEdit false)')
    - ('SandboxesOffRound5.test.jsx', "Copied keeps the button still R5-COPIED-NO-SHIFT: the button's width comes from the longer label and it has no ripple")
    - ('SandboxesOffRound6b.test.jsx', 'Polish R6B-COPIED-GAP: Copied sits next to its icon with a half-step gap')
    - ('SandboxesOffRound7.test.jsx', 'Fix 2: a non-host cause gets its own title R7-REASON-TITLE: after a check, the absolute check time sits under the actions in text.secondary')
    - ('SandboxesOffRound7.test.jsx', "Fix 3: the off state's buttons keep their look R7-PRIMARY-HOVER (light): the primary keeps its idle fill under :hover, and keyboard focus still shows a ring")
    - ('SandboxesOffRound7.test.jsx', "Fix 3: the off state's buttons keep their look R7-PRIMARY-HOVER (dark): the primary keeps its idle fill under :hover, and keyboard focus still shows a ring")
    - ('SandboxesOffRound7.test.jsx', "Fix 3: the off state's buttons keep their look R7-CHECK-AGAIN-OUTLINED (light): Check again is a small outlined button with no hover pill on touch")
    - ('SandboxesOffRound7.test.jsx', "Fix 3: the off state's buttons keep their look R7-CHECK-AGAIN-OUTLINED (dark): Check again is a small outlined button with no hover pill on touch")
    - ('SandboxesOffRound7.test.jsx', 'Fix 7: Copied R7-COPIED-CENTRED: icon and label are one centred group; the check passes 3:1 in dark')
    - ('SandboxesOffRound8.test.jsx', 'R8 gaps (r8c) R8-10c: the result timestamp is text.secondary, in a distinct status below the actions')
  - 45 were already retitled before the merge by the 2A and wire rounds (absent at `aa69aaf2` too), so not a change of this branch.

## Per file

| File                                    | base e311f908 total/pass/fail | merge aa69aaf2 total/pass/fail | tip total/pass/fail |
| --------------------------------------- | ----------------------------- | ------------------------------ | ------------------- |
| BannerSupersededSettings.test.jsx       | —                             | 2/2/0                          | 2/2/0               |
| CreateSandboxDrawer.test.jsx            | 13/13/0                       | 13/13/0                        | 13/13/0             |
| DeleteInFlight.test.jsx                 | 4/4/0                         | 4/4/0                          | 4/4/0               |
| DeleteNavigation.test.jsx               | 5/5/0                         | 5/5/0                          | 5/5/0               |
| DeletedAndCap.test.jsx                  | 12/12/0                       | 12/12/0                        | 12/12/0             |
| FilesActions.test.jsx                   | 43/43/0                       | 43/43/0                        | 43/43/0             |
| FilesHeaderLayout.test.jsx              | 3/3/0                         | 3/3/0                          | 3/3/0               |
| KeyboardFocus.test.jsx                  | 8/8/0                         | 8/8/0                          | 8/8/0               |
| ListEntryGuard.test.jsx                 | 16/16/0                       | 16/16/0                        | 16/16/0             |
| ListLimit2QuickReturn.test.jsx          | —                             | 1/1/0                          | 1/1/0               |
| ListLimit3FirstSettingsFailure.test.jsx | —                             | 2/2/0                          | 2/2/0               |
| ListLimit6AdoptPendingList.test.jsx     | —                             | 2/2/0                          | 2/2/0               |
| ListNetworkNoticeRealClient.test.jsx    | —                             | 2/2/0                          | 2/2/0               |
| ListOwner2AStability.test.jsx           | —                             | 5/5/0                          | 5/5/0               |
| ListRecoveryWire.test.jsx               | —                             | 27/27/0                        | 27/27/0             |
| ListRejectedDrawerReason.test.jsx       | —                             | 3/2/1                          | 3/3/0               |
| ListRejectedOffReason.test.jsx          | —                             | 5/5/0                          | 5/5/0               |
| OffStateLongWorkspaceWrap.test.jsx      | —                             | 1/1/0                          | 1/1/0               |
| PauseResume.test.jsx                    | 17/17/0                       | 17/17/0                        | 17/17/0             |
| RecoveryGuardWorkspace.test.jsx         | —                             | 6/6/0                          | 6/6/0               |
| RecoveryPanelSteady.test.jsx            | —                             | —                              | 7/7/0               |
| RunTab.test.jsx                         | 20/20/0                       | 20/20/0                        | 20/20/0             |
| SandboxDetailPage.test.jsx              | 26/26/0                       | 26/26/0                        | 26/26/0             |
| SandboxesListPage.test.jsx              | 48/48/0                       | 48/48/0                        | 48/48/0             |
| SandboxesOff.test.jsx                   | 7/7/0                         | 7/0/7                          | 7/7/0               |
| SandboxesOffHost.test.jsx               | 8/8/0                         | 8/4/4                          | 8/8/0               |
| SandboxesOffRound10A.test.jsx           | 13/13/0                       | 13/13/0                        | 13/13/0             |
| SandboxesOffRound10B.test.jsx           | 16/16/0                       | 16/16/0                        | 16/16/0             |
| SandboxesOffRound10C1.test.jsx          | 10/10/0                       | 10/10/0                        | 10/10/0             |
| SandboxesOffRound10C1Fix.test.jsx       | 4/4/0                         | 4/4/0                          | 4/4/0               |
| SandboxesOffRound10C1b.test.jsx         | 4/4/0                         | 4/4/0                          | 4/4/0               |
| SandboxesOffRound10C2b.test.jsx         | 11/11/0                       | 11/0/11                        | 11/11/0             |
| SandboxesOffRound10C2bFix.test.jsx      | 5/5/0                         | 5/0/5                          | 5/5/0               |
| SandboxesOffRound10D2.test.jsx          | 14/14/0                       | 14/14/0                        | 14/14/0             |
| SandboxesOffRound10D2Check.test.jsx     | 3/3/0                         | 3/3/0                          | 3/3/0               |
| SandboxesOffRound11Banner.test.jsx      | 10/10/0                       | 10/10/0                        | 10/10/0             |
| SandboxesOffRound11BannerFix.test.jsx   | 5/5/0                         | 5/5/0                          | 5/5/0               |
| SandboxesOffRound11D2.test.jsx          | 10/10/0                       | 10/10/0                        | 10/10/0             |
| SandboxesOffRound11Drawer.test.jsx      | 9/9/0                         | 9/9/0                          | 9/9/0               |
| SandboxesOffRound11DrawerFix.test.jsx   | 6/6/0                         | 6/6/0                          | 6/6/0               |
| SandboxesOffRound11DrawerFix2.test.jsx  | 6/6/0                         | 6/6/0                          | 6/6/0               |
| SandboxesOffRound11Hold.test.jsx        | 1/1/0                         | 1/0/1                          | 1/1/0               |
| SandboxesOffRound11Page.test.jsx        | 12/12/0                       | 18/0/18                        | 18/18/0             |
| SandboxesOffRound11PageFix.test.jsx     | 6/6/0                         | 15/14/0 (+1 todo)              | 15/14/0 (+1 todo)   |
| SandboxesOffRound3.test.jsx             | 9/9/0                         | 9/3/6                          | 9/9/0               |
| SandboxesOffRound4.test.jsx             | 12/12/0                       | 12/3/9                         | 12/12/0             |
| SandboxesOffRound5.test.jsx             | 20/20/0                       | 20/15/5                        | 20/20/0             |
| SandboxesOffRound6.test.jsx             | 11/11/0                       | 12/9/3                         | 12/12/0             |
| SandboxesOffRound6b.test.jsx            | 26/26/0                       | 26/15/11                       | 26/26/0             |
| SandboxesOffRound7.test.jsx             | 33/33/0                       | 33/20/13                       | 33/33/0             |
| SandboxesOffRound7Verify.test.jsx       | 8/8/0                         | 8/8/0                          | 8/8/0               |
| SandboxesOffRound8.test.jsx             | 39/39/0                       | 48/30/18                       | 48/48/0             |
| SandboxesOffRound9Banner.test.jsx       | 9/9/0                         | 9/9/0                          | 9/9/0               |
| SandboxesOffRound9Reason.test.jsx       | 10/10/0                       | 10/1/9                         | 10/10/0             |
| SandboxesOffRound9Settings.test.jsx     | 9/9/0                         | 9/9/0                          | 9/9/0               |
| SandboxesOffRound9Spinner.test.jsx      | 6/6/0                         | 6/6/0                          | 6/6/0               |
| SandboxesTableLayout.test.jsx           | 18/18/0                       | 18/18/0                        | 18/18/0             |
| SizesAndTemplates.test.jsx              | 22/22/0                       | 22/22/0                        | 22/22/0             |
| SnapshotRestoreErrors.test.jsx          | 4/4/0                         | 4/4/0                          | 4/4/0               |
| SnapshotsAndFiles.test.jsx              | 4/4/0                         | 4/4/0                          | 4/4/0               |
| StandaloneInstallRecovery.test.jsx      | —                             | 7/7/0                          | 7/7/0               |
| Unavailable.test.jsx                    | 33/33/0                       | 62/62/0                        | 62/62/0             |
| filesMove.test.js                       | 4/4/0                         | 4/4/0                          | 4/4/0               |
| lib.test.js                             | 14/14/0                       | 14/14/0                        | 14/14/0             |
| queries.test.jsx                        | 1/1/0                         | 1/1/0                          | 1/1/0               |
| queriesRecovery.test.jsx                | 35/35/0                       | 35/35/0                        | 35/35/0             |
| recovery.test.js                        | 258/258/0                     | 258/258/0                      | 258/258/0           |
| recoveryGuard.test.js                   | —                             | 30/30/0                        | 30/30/0             |
| recoveryRead.test.js                    | 42/42/0                       | 42/42/0                        | 42/42/0             |
| runOptions.test.js                      | 10/10/0                       | 10/10/0                        | 10/10/0             |
| sandboxesApi.test.js                    | 10/10/0                       | 10/10/0                        | 10/10/0             |
| sandboxesRecoveryWire.test.js           | 83/83/0                       | 83/83/0                        | 83/83/0             |

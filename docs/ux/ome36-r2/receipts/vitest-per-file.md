# Sandboxes vitest, one file per run (at most 2 at a time)

Arms: base `e311f9082bb0ae2000b1a4191d9c855e2b949c6a`; tip `94df63b7ac5d57d7e93fe1a38dec90a09b9f9638` (code head of round 2).

| File                                    | base total | base passed | base failed | tip total | tip passed | tip failed | tip todo | note       |
| --------------------------------------- | ---------- | ----------- | ----------- | --------- | ---------- | ---------- | -------- | ---------- |
| BannerSupersededSettings.test.jsx       | -          | -           | -           | 2         | 2          | 0          | 0        | new at tip |
| CreateSandboxDrawer.test.jsx            | 13         | 13          | 0           | 13        | 13         | 0          | 0        |            |
| DeleteInFlight.test.jsx                 | 4          | 4           | 0           | 4         | 4          | 0          | 0        |            |
| DeleteNavigation.test.jsx               | 5          | 5           | 0           | 5         | 5          | 0          | 0        |            |
| DeletedAndCap.test.jsx                  | 12         | 12          | 0           | 12        | 12         | 0          | 0        |            |
| FilesActions.test.jsx                   | 43         | 43          | 0           | 43        | 43         | 0          | 0        |            |
| FilesHeaderLayout.test.jsx              | 3          | 3           | 0           | 3         | 3          | 0          | 0        |            |
| KeyboardFocus.test.jsx                  | 8          | 8           | 0           | 8         | 8          | 0          | 0        |            |
| ListEntryGuard.test.jsx                 | 16         | 16          | 0           | 16        | 16         | 0          | 0        |            |
| ListLimit2QuickReturn.test.jsx          | -          | -           | -           | 1         | 1          | 0          | 0        | new at tip |
| ListLimit3FirstSettingsFailure.test.jsx | -          | -           | -           | 2         | 2          | 0          | 0        | new at tip |
| ListLimit6AdoptPendingList.test.jsx     | -          | -           | -           | 2         | 2          | 0          | 0        | new at tip |
| ListNetworkNoticeRealClient.test.jsx    | -          | -           | -           | 2         | 2          | 0          | 0        | new at tip |
| ListOwner2AStability.test.jsx           | -          | -           | -           | 5         | 5          | 0          | 0        | new at tip |
| ListRejectedDrawerReason.test.jsx       | -          | -           | -           | 3         | 3          | 0          | 0        | new at tip |
| ListRejectedOffReason.test.jsx          | -          | -           | -           | 5         | 5          | 0          | 0        | new at tip |
| OffStateLongWorkspaceWrap.test.jsx      | -          | -           | -           | 1         | 1          | 0          | 0        | new at tip |
| PauseResume.test.jsx                    | 17         | 17          | 0           | 17        | 17         | 0          | 0        |            |
| RecoveryGuardWorkspace.test.jsx         | -          | -           | -           | 6         | 6          | 0          | 0        | new at tip |
| RunTab.test.jsx                         | 20         | 20          | 0           | 20        | 20         | 0          | 0        |            |
| SandboxDetailPage.test.jsx              | 26         | 26          | 0           | 26        | 26         | 0          | 0        |            |
| SandboxesListPage.test.jsx              | 48         | 48          | 0           | 48        | 48         | 0          | 0        |            |
| SandboxesOff.test.jsx                   | 7          | 7           | 0           | 7         | 7          | 0          | 0        |            |
| SandboxesOffHost.test.jsx               | 8          | 8           | 0           | 8         | 8          | 0          | 0        |            |
| SandboxesOffRound10A.test.jsx           | 13         | 13          | 0           | 13        | 13         | 0          | 0        |            |
| SandboxesOffRound10B.test.jsx           | 16         | 16          | 0           | 16        | 16         | 0          | 0        |            |
| SandboxesOffRound10C1.test.jsx          | 10         | 10          | 0           | 10        | 10         | 0          | 0        |            |
| SandboxesOffRound10C1Fix.test.jsx       | 4          | 4           | 0           | 4         | 4          | 0          | 0        |            |
| SandboxesOffRound10C1b.test.jsx         | 4          | 4           | 0           | 4         | 4          | 0          | 0        |            |
| SandboxesOffRound10C2b.test.jsx         | 11         | 11          | 0           | 11        | 11         | 0          | 0        |            |
| SandboxesOffRound10C2bFix.test.jsx      | 5          | 5           | 0           | 5         | 5          | 0          | 0        |            |
| SandboxesOffRound10D2.test.jsx          | 14         | 14          | 0           | 14        | 14         | 0          | 0        |            |
| SandboxesOffRound10D2Check.test.jsx     | 3          | 3           | 0           | 3         | 3          | 0          | 0        |            |
| SandboxesOffRound11Banner.test.jsx      | 10         | 10          | 0           | 10        | 10         | 0          | 0        |            |
| SandboxesOffRound11BannerFix.test.jsx   | 5          | 5           | 0           | 5         | 5          | 0          | 0        |            |
| SandboxesOffRound11D2.test.jsx          | 10         | 10          | 0           | 10        | 10         | 0          | 0        |            |
| SandboxesOffRound11Drawer.test.jsx      | 9          | 9           | 0           | 9         | 9          | 0          | 0        |            |
| SandboxesOffRound11DrawerFix.test.jsx   | 6          | 6           | 0           | 6         | 6          | 0          | 0        |            |
| SandboxesOffRound11DrawerFix2.test.jsx  | 6          | 6           | 0           | 6         | 6          | 0          | 0        |            |
| SandboxesOffRound11Hold.test.jsx        | 1          | 1           | 0           | 1         | 1          | 0          | 0        |            |
| SandboxesOffRound11Page.test.jsx        | 12         | 12          | 0           | 18        | 18         | 0          | 0        |            |
| SandboxesOffRound11PageFix.test.jsx     | 6          | 6           | 0           | 12        | 11         | 0          | 1        |            |
| SandboxesOffRound3.test.jsx             | 9          | 9           | 0           | 9         | 9          | 0          | 0        |            |
| SandboxesOffRound4.test.jsx             | 12         | 12          | 0           | 12        | 12         | 0          | 0        |            |
| SandboxesOffRound5.test.jsx             | 20         | 20          | 0           | 20        | 20         | 0          | 0        |            |
| SandboxesOffRound6.test.jsx             | 11         | 11          | 0           | 12        | 12         | 0          | 0        |            |
| SandboxesOffRound6b.test.jsx            | 26         | 26          | 0           | 26        | 26         | 0          | 0        |            |
| SandboxesOffRound7.test.jsx             | 33         | 33          | 0           | 33        | 33         | 0          | 0        |            |
| SandboxesOffRound7Verify.test.jsx       | 8          | 8           | 0           | 8         | 8          | 0          | 0        |            |
| SandboxesOffRound8.test.jsx             | 39         | 39          | 0           | 48        | 48         | 0          | 0        |            |
| SandboxesOffRound9Banner.test.jsx       | 9          | 9           | 0           | 9         | 9          | 0          | 0        |            |
| SandboxesOffRound9Reason.test.jsx       | 10         | 10          | 0           | 10        | 10         | 0          | 0        |            |
| SandboxesOffRound9Settings.test.jsx     | 9          | 9           | 0           | 9         | 9          | 0          | 0        |            |
| SandboxesOffRound9Spinner.test.jsx      | 6          | 6           | 0           | 6         | 6          | 0          | 0        |            |
| SandboxesTableLayout.test.jsx           | 18         | 18          | 0           | 18        | 18         | 0          | 0        |            |
| SizesAndTemplates.test.jsx              | 22         | 22          | 0           | 22        | 22         | 0          | 0        |            |
| SnapshotRestoreErrors.test.jsx          | 4          | 4           | 0           | 4         | 4          | 0          | 0        |            |
| SnapshotsAndFiles.test.jsx              | 4          | 4           | 0           | 4         | 4          | 0          | 0        |            |
| Unavailable.test.jsx                    | 33         | 33          | 0           | 62        | 62         | 0          | 0        |            |
| filesMove.test.js                       | 4          | 4           | 0           | 4         | 4          | 0          | 0        |            |
| lib.test.js                             | 14         | 14          | 0           | 14        | 14         | 0          | 0        |            |
| queries.test.jsx                        | 1          | 1           | 0           | 1         | 1          | 0          | 0        |            |
| queriesRecovery.test.jsx                | 35         | 35          | 0           | 35        | 35         | 0          | 0        |            |
| recovery.test.js                        | 258        | 258         | 0           | 258       | 258        | 0          | 0        |            |
| recoveryGuard.test.js                   | -          | -           | -           | 30        | 30         | 0          | 0        | new at tip |
| recoveryRead.test.js                    | 42         | 42          | 0           | 42        | 42         | 0          | 0        |            |
| runOptions.test.js                      | 10         | 10          | 0           | 10        | 10         | 0          | 0        |            |
| sandboxesApi.test.js                    | 10         | 10          | 0           | 10        | 10         | 0          | 0        |            |
| sandboxesRecoveryWire.test.js           | 83         | 83          | 0           | 83        | 83         | 0          | 0        |            |
| **Total (58 / 69 files)**               | 1105       | 1105        | 0           | 1215      | 1214       | 0          | 1        |            |

NEW failures at tip (P2F) by name: **none**. Base failures: none. Files with 0 tests or a load error: 0 at either arm. Files drifting more than 10% below base: 0.
The one todo is `SandboxesOffRound11PageFix` › "Phase 2D gate — banner check attempts" › L026 banner case, deferred per SPEC l.1466/l.1468.

An intermediate arm at `701060e7` (after steps 1-4) was 63 files, 1203 tests, 1202 passed, 0 failed, 1 todo.

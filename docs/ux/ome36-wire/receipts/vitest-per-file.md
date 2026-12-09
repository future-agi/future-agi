# Sandboxes vitest, one file per run

Folder `frontend/src/sections/omega/sandboxes/__tests__/`, every `*.test.js`/`*.test.jsx`, each file in its own `vitest run` (6 at a time), JSON reporter counts.

- Base: `e71797d51f2335900cf927f9e4b0329f15c8b9b0`
- Tip: `1f556be9394836069df99b88cce5a1aec857124f` (last product commit; later commits touch docs only)

| File                                     | Base total | Base passed | Base failed | Tip total | Tip passed | Tip failed |
| ---------------------------------------- | ---------- | ----------- | ----------- | --------- | ---------- | ---------- |
| `CreateSandboxDrawer.test.jsx`           | 13         | 13          | 0           | 13        | 13         | 0          |
| `DeleteInFlight.test.jsx`                | 4          | 4           | 0           | 4         | 4          | 0          |
| `DeleteNavigation.test.jsx`              | 5          | 5           | 0           | 5         | 5          | 0          |
| `DeletedAndCap.test.jsx`                 | 12         | 12          | 0           | 12        | 12         | 0          |
| `FilesActions.test.jsx`                  | 43         | 43          | 0           | 43        | 43         | 0          |
| `FilesHeaderLayout.test.jsx`             | 3          | 3           | 0           | 3         | 3          | 0          |
| `KeyboardFocus.test.jsx`                 | 8          | 8           | 0           | 8         | 8          | 0          |
| `ListEntryGuard.test.jsx`                | 16         | 16          | 0           | 16        | 16         | 0          |
| `ListRecoveryWire.test.jsx`              | —          | —           | —           | 27        | 27         | 0          |
| `PauseResume.test.jsx`                   | 17         | 17          | 0           | 17        | 17         | 0          |
| `RunTab.test.jsx`                        | 20         | 20          | 0           | 20        | 20         | 0          |
| `SandboxDetailPage.test.jsx`             | 26         | 26          | 0           | 26        | 26         | 0          |
| `SandboxesListPage.test.jsx`             | 48         | 48          | 0           | 48        | 48         | 0          |
| `SandboxesOff.test.jsx`                  | 7          | 7           | 0           | 7         | 7          | 0          |
| `SandboxesOffHost.test.jsx`              | 8          | 8           | 0           | 8         | 8          | 0          |
| `SandboxesOffRound10A.test.jsx`          | 13         | 13          | 0           | 13        | 13         | 0          |
| `SandboxesOffRound10B.test.jsx`          | 16         | 16          | 0           | 16        | 16         | 0          |
| `SandboxesOffRound10C1.test.jsx`         | 10         | 10          | 0           | 10        | 10         | 0          |
| `SandboxesOffRound10C1Fix.test.jsx`      | 4          | 4           | 0           | 4         | 4          | 0          |
| `SandboxesOffRound10C1b.test.jsx`        | 4          | 4           | 0           | 4         | 4          | 0          |
| `SandboxesOffRound10C2b.test.jsx`        | 11         | 11          | 0           | 11        | 11         | 0          |
| `SandboxesOffRound10C2bFix.test.jsx`     | 5          | 5           | 0           | 5         | 5          | 0          |
| `SandboxesOffRound10D2.test.jsx`         | 14         | 14          | 0           | 14        | 14         | 0          |
| `SandboxesOffRound10D2Check.test.jsx`    | 3          | 3           | 0           | 3         | 3          | 0          |
| `SandboxesOffRound11Banner.test.jsx`     | 10         | 10          | 0           | 10        | 10         | 0          |
| `SandboxesOffRound11BannerFix.test.jsx`  | 5          | 5           | 0           | 5         | 5          | 0          |
| `SandboxesOffRound11D2.test.jsx`         | 10         | 10          | 0           | 10        | 10         | 0          |
| `SandboxesOffRound11Drawer.test.jsx`     | 9          | 9           | 0           | 9         | 9          | 0          |
| `SandboxesOffRound11DrawerFix.test.jsx`  | 6          | 6           | 0           | 6         | 6          | 0          |
| `SandboxesOffRound11DrawerFix2.test.jsx` | 6          | 6           | 0           | 6         | 6          | 0          |
| `SandboxesOffRound11Hold.test.jsx`       | 1          | 1           | 0           | 1         | 1          | 0          |
| `SandboxesOffRound11Page.test.jsx`       | 12         | 12          | 0           | 12        | 12         | 0          |
| `SandboxesOffRound11PageFix.test.jsx`    | 6          | 6           | 0           | 6         | 6          | 0          |
| `SandboxesOffRound3.test.jsx`            | 9          | 9           | 0           | 9         | 9          | 0          |
| `SandboxesOffRound4.test.jsx`            | 12         | 12          | 0           | 12        | 12         | 0          |
| `SandboxesOffRound5.test.jsx`            | 20         | 20          | 0           | 20        | 20         | 0          |
| `SandboxesOffRound6.test.jsx`            | 11         | 11          | 0           | 11        | 11         | 0          |
| `SandboxesOffRound6b.test.jsx`           | 26         | 26          | 0           | 26        | 26         | 0          |
| `SandboxesOffRound7.test.jsx`            | 33         | 33          | 0           | 33        | 33         | 0          |
| `SandboxesOffRound7Verify.test.jsx`      | 8          | 8           | 0           | 8         | 8          | 0          |
| `SandboxesOffRound8.test.jsx`            | 39         | 39          | 0           | 39        | 39         | 0          |
| `SandboxesOffRound9Banner.test.jsx`      | 9          | 9           | 0           | 9         | 9          | 0          |
| `SandboxesOffRound9Reason.test.jsx`      | 10         | 10          | 0           | 10        | 10         | 0          |
| `SandboxesOffRound9Settings.test.jsx`    | 9          | 9           | 0           | 9         | 9          | 0          |
| `SandboxesOffRound9Spinner.test.jsx`     | 6          | 6           | 0           | 6         | 6          | 0          |
| `SandboxesTableLayout.test.jsx`          | 18         | 18          | 0           | 18        | 18         | 0          |
| `SizesAndTemplates.test.jsx`             | 22         | 22          | 0           | 22        | 22         | 0          |
| `SnapshotRestoreErrors.test.jsx`         | 4          | 4           | 0           | 4         | 4          | 0          |
| `SnapshotsAndFiles.test.jsx`             | 4          | 4           | 0           | 4         | 4          | 0          |
| `StandaloneInstallRecovery.test.jsx`     | —          | —           | —           | 7         | 7          | 0          |
| `Unavailable.test.jsx`                   | 33         | 33          | 0           | 33        | 33         | 0          |
| `filesMove.test.js`                      | 4          | 4           | 0           | 4         | 4          | 0          |
| `lib.test.js`                            | 14         | 14          | 0           | 14        | 14         | 0          |
| `queries.test.jsx`                       | 1          | 1           | 0           | 1         | 1          | 0          |
| `queriesRecovery.test.jsx`               | 35         | 35          | 0           | 35        | 35         | 0          |
| `recovery.test.js`                       | 258        | 258         | 0           | 258       | 258        | 0          |
| `recoveryRead.test.js`                   | 42         | 42          | 0           | 42        | 42         | 0          |
| `runOptions.test.js`                     | 10         | 10          | 0           | 10        | 10         | 0          |
| `sandboxesApi.test.js`                   | 10         | 10          | 0           | 10        | 10         | 0          |
| `sandboxesRecoveryWire.test.js`          | 83         | 83          | 0           | 83        | 83         | 0          |
| **Total (58 / 60 files)**                | **1105**   | **1105**    | **0**       | **1139**  | **1139**   | **0**      |

P2F (passed at base, fails at tip): none.

Files with 0 tests or a load error at either arm: none (every file produced a JSON report with tests).
Files whose count drifted more than 10% below base: none.
New files at tip: `ListRecoveryWire.test.jsx`, `StandaloneInstallRecovery.test.jsx`.

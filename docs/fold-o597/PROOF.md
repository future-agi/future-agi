# OME-597 fold onto F13: proof

- Base arm: F13 `abe4cfdc0d09f2b0d3bf3b53fc743c30cf27d1bc`.
- Tip arm: `3245b0bafb4e521eed7a47e40e435f1fbc0ac1c9` (fold `f40f41c8` plus the conflict resolution) for the full per-file runs.
- Branch `fa/f13-fold-o597` then adds `f97848fb` and `cd1dd832`. Between `3245b0ba` and the branch tip only two files change: `docs/fold-o597/RESOLUTIONS.md` and the titles in `runnerLens5NonFinite.execution.test.js`. That file was re-run at `cd1dd832308957940595fb33138eb71e6ae45a65`: 22 total, 22 passed, 0 failed (the same as at `3245b0ba`).

## Vitest, one file per run

Each file ran in its own `vitest run <file>` (JSON reporter) inside `node:22.18-bookworm` with `python3-requests` added, because the runner execution tests run the generated Python. The whole worktree was mounted, so tests that read `futureagi/model_hub/tests/fixtures` find them. Two runs at a time: one container per arm, each running its files in sequence. Dependencies come from `yarn install --frozen-lockfile --ignore-scripts`; the frontend package files are identical at both arms.

An earlier pass that mounted only `frontend/` and had no `requests` failed 4 files for environment reasons (missing `../futureagi` fixture, `ModuleNotFoundError: requests`). It was discarded and both arms were re-run from the start in the environment above.

| Group             | Arm      | files run / listed | tests total | passed | failed | skipped | failing files |
| ----------------- | -------- | ------------------ | ----------- | ------ | ------ | ------- | ------------- |
| RunSources        | abe4cfdc | 62/62              | 770         | 768    | 0      | 2       | 0             |
| RunSources        | tip      | 79/79              | 1411        | 1409   | 0      | 2       | 0             |
| gateway/mcp       | abe4cfdc | 163/163            | 1329        | 1329   | 0      | 0       | 0             |
| gateway/mcp       | tip      | 163/163            | 1329        | 1329   | 0      | 0       | 0             |
| layouts/dashboard | abe4cfdc | 44/44              | 436         | 436    | 0      | 0       | 0             |
| layouts/dashboard | tip      | 44/44              | 436         | 436    | 0      | 0       | 0             |

- Every file exited 0 at both arms: 269 of 269 at abe4cfdc, 286 of 286 at the tip. No file had 0 tests or a load or collect error.
- The 17 extra tip files are the fold's new RunSources tests, absent at abe4cfdc. RunSources at the tip is 79 files with 1409 passed, the same as the source line's fix-round proof (79 files, 1409/0).
- The 2 skipped tests are in `cliName.test.js` at both arms (`describe.skipIf(process.env.FI_REPO_SCANS !== "1")`).
- **NEW failures at the tip (failing at the tip, not at abe4cfdc): none.**
- Count drift: no file is more than 10% below base. One base test id is absent at the tip because the fold renamed it. In `setupRecipe.test.js` (7 tests at both arms), "the order line says the run is added first" became "the order line says the script creates its own run". The runner now creates its own run (range commit `61b16b774b6e Your code runner: create the run and upload to registered routes`).
- `nav-baseline.test.jsx` and both MCP files whose conflicts were resolved pass at both arms (see the per-file table).

## pytest

`futureagi/model_hub/tests/test_your_code_runner_*.py`, one file per run at `3245b0ba`. The tests ran in a Python 3.12 container with the repo's locked dependencies, against PostgreSQL and Redis service containers, with JUnit XML per file. The fold leaves these files unchanged after `3245b0ba`.

| File                                 | abe4cfdc                  | tip total | passed | failed | skipped | errors |
| ------------------------------------ | ------------------------- | --------- | ------ | ------ | ------- | ------ |
| test_your_code_runner_harness_e2e.py | ABSENT (new in the range) | 1         | 1      | 0      | 0       | 0      |
| test_your_code_runner_snapshot.py    | ABSENT (new in the range) | 1         | 1      | 0      | 0       | 0      |
| test_your_code_runner_upload.py      | ABSENT (new in the range) | 3         | 3      | 0      | 0       | 0      |

- NEW failures: none.
- These files have no base arm because the fold adds them.
- Earlier attempts to bootstrap the database hit a refused PostgreSQL connection and an already existing database object. These were environment setup errors and are not counted. The final run of each file is the one shown.
- ClickHouse schema hooks were disabled and MinIO was not exercised; the runner routes under test use PostgreSQL.

## ESLint

The 29 changed frontend JS files at the tip (and the 11 of them that exist at abe4cfdc) were linted with the repo's config. Errors: 0 at both arms. Warnings: 4 at both arms, all in `PathTabs.jsx` and unchanged by the fold. `runnerLens5NonFinite.execution.test.js` at `cd1dd832`: 0 errors, 0 warnings.

## Test titles

The check counts case-insensitive matches of `charge|billing|credit|money|cost|double|paid` in the executed test full names, taken from the vitest JSON (this includes expanded `it.each` titles), plus the pytest test names.

- The fold's changed tests at `cd1dd832`: **0**. At `3245b0ba`, 4 titles in the fold's new `runnerLens5NonFinite.execution.test.js` contained "cost": the `it.each` labels "cost-reporting", "nested-cost" and "malformed cost plus nested number", and one `it` title. `f97848fb` renames them to "spend". The test bodies and the `cost_usd` payloads are unchanged, and the re-run shows the new titles.
- pytest test names: 0.
- Five titles in files the fold does not change match at both arms. They are F13's titles and are unchanged by the fold: `gateway-mobile.test.jsx`, `narrow-routes.test.js` (billing), `ToolCallsTab.test.jsx` (billing), `w6-b-transformModel.test.js` (cost) and `priceReconciliation.toolCallDrawer.test.jsx` (credits, charged).

## gitleaks

gitleaks v8.30.1 ran config-free over `abe4cfdc..cd1dd832`. It ran in git mode on a bare clone, with no working tree, so the repo's `.gitleaks.toml` and `.gitleaksignore` are not loaded, and with no `--config`. Result: 4 commits scanned, no leaks found.

## Per-file vitest counts (total/passed/failed)

| File                                                                               | abe4cfdc total/passed/failed | tip total/passed/failed |
| ---------------------------------------------------------------------------------- | ---------------------------- | ----------------------- |
| src/layouts/dashboard/SkipLink.r9.test.jsx                                         | 2/2/0                        | 2/2/0                   |
| src/layouts/dashboard/WorkspaceSwitcher/SelectOrganization.test.jsx                | 5/5/0                        | 5/5/0                   |
| src/layouts/dashboard/WorkspaceSwitcher/SwitcherSubmenu.gutter.test.jsx            | 2/2/0                        | 2/2/0                   |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.g24c.test.jsx            | 2/2/0                        | 2/2/0                   |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.g4b.test.jsx             | 15/15/0                      | 15/15/0                 |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.org-settings.test.jsx    | 24/24/0                      | 24/24/0                 |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.r5g4.test.jsx            | 5/5/0                        | 5/5/0                   |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.r6b.test.jsx             | 8/8/0                        | 8/8/0                   |
| src/layouts/dashboard/WorkspaceSwitcher/**tests**/organization-scope.test.jsx      | 2/2/0                        | 2/2/0                   |
| src/layouts/dashboard/**tests**/RouteSkeleton.test.jsx                             | 4/4/0                        | 4/4/0                   |
| src/layouts/dashboard/**tests**/compact-settings-shell.test.jsx                    | 9/9/0                        | 9/9/0                   |
| src/layouts/dashboard/**tests**/config-navigation.test.jsx                         | 20/20/0                      | 20/20/0                 |
| src/layouts/dashboard/**tests**/dashboard-layout-omega.test.jsx                    | 12/12/0                      | 12/12/0                 |
| src/layouts/dashboard/**tests**/document-title.test.jsx                            | 1/1/0                        | 1/1/0                   |
| src/layouts/dashboard/**tests**/fa-mobile-bar.g4b.test.jsx                         | 4/4/0                        | 4/4/0                   |
| src/layouts/dashboard/**tests**/falcon-launcher-placement.test.jsx                 | 25/25/0                      | 25/25/0                 |
| src/layouts/dashboard/**tests**/falcon-nav-item.test.jsx                           | 40/40/0                      | 40/40/0                 |
| src/layouts/dashboard/**tests**/falcon-selection-action.test.jsx                   | 8/8/0                        | 8/8/0                   |
| src/layouts/dashboard/**tests**/narrow-routes.test.js                              | 2/2/0                        | 2/2/0                   |
| src/layouts/dashboard/**tests**/nav-baseline.test.jsx                              | 4/4/0                        | 4/4/0                   |
| src/layouts/dashboard/**tests**/nav-distinct-icons.test.jsx                        | 3/3/0                        | 3/3/0                   |
| src/layouts/dashboard/**tests**/nav-gateway-catalog.test.jsx                       | 15/15/0                      | 15/15/0                 |
| src/layouts/dashboard/**tests**/nav-gateway-integrations-restore.test.jsx          | 8/8/0                        | 8/8/0                   |
| src/layouts/dashboard/**tests**/nav-gateway.g4.test.jsx                            | 3/3/0                        | 3/3/0                   |
| src/layouts/dashboard/**tests**/nav-gateway.test.jsx                               | 25/25/0                      | 25/25/0                 |
| src/layouts/dashboard/**tests**/nav-omega-gateway-probe.test.jsx                   | 4/4/0                        | 4/4/0                   |
| src/layouts/dashboard/**tests**/nav-omega-off-current.test.jsx                     | 5/5/0                        | 5/5/0                   |
| src/layouts/dashboard/**tests**/nav-omega.test.jsx                                 | 8/8/0                        | 8/8/0                   |
| src/layouts/dashboard/**tests**/nav-settings-early-access.test.jsx                 | 9/9/0                        | 9/9/0                   |
| src/layouts/dashboard/**tests**/phone-drawer-tap-targets.test.jsx                  | 8/8/0                        | 8/8/0                   |
| src/layouts/dashboard/**tests**/responsive-navigation.test.jsx                     | 8/8/0                        | 8/8/0                   |
| src/layouts/dashboard/**tests**/search-commands-button.test.jsx                    | 12/12/0                      | 12/12/0                 |
| src/layouts/dashboard/**tests**/settings-nav-api-keys.test.jsx                     | 14/14/0                      | 14/14/0                 |
| src/layouts/dashboard/**tests**/settings-nav-falcon-connectors.test.jsx            | 9/9/0                        | 9/9/0                   |
| src/layouts/dashboard/**tests**/settings-nav-hosted-sandboxes.test.jsx             | 43/43/0                      | 43/43/0                 |
| src/layouts/dashboard/**tests**/settings-nav-integrations.test.jsx                 | 6/6/0                        | 6/6/0                   |
| src/layouts/dashboard/**tests**/settings-nav-sentence-case.test.jsx                | 8/8/0                        | 8/8/0                   |
| src/layouts/dashboard/**tests**/settings-panel-switcher-overlap.test.jsx           | 23/23/0                      | 23/23/0                 |
| src/layouts/dashboard/**tests**/shortcut-sheet-command-key.test.jsx                | 2/2/0                        | 2/2/0                   |
| src/layouts/dashboard/**tests**/simulate-hosted-sandboxes-off.test.jsx             | 4/4/0                        | 4/4/0                   |
| src/layouts/dashboard/**tests**/workspace-search-keyboard.r7.test.jsx              | 8/8/0                        | 8/8/0                   |
| src/layouts/dashboard/**tests**/workspace-switcher-keyboard.test.jsx               | 4/4/0                        | 4/4/0                   |
| src/layouts/dashboard/gateway-mobile.test.jsx                                      | 12/12/0                      | 12/12/0                 |
| src/layouts/dashboard/nav-mini.r6b.test.jsx                                        | 1/1/0                        | 1/1/0                   |
| src/sections/common/RunSources/**tests**/agentContract.test.js                     | 8/8/0                        | 8/8/0                   |
| src/sections/common/RunSources/**tests**/brandLogos.test.jsx                       | 19/19/0                      | 19/19/0                 |
| src/sections/common/RunSources/**tests**/catalog.capabilities.test.js              | 42/42/0                      | 42/42/0                 |
| src/sections/common/RunSources/**tests**/catalog.everyOption.test.js               | 42/42/0                      | 42/42/0                 |
| src/sections/common/RunSources/**tests**/catalog.test.js                           | 19/19/0                      | 19/19/0                 |
| src/sections/common/RunSources/**tests**/ciComment.execution.test.js               | 14/14/0                      | 28/28/0                 |
| src/sections/common/RunSources/**tests**/ciComment.test.js                         | 15/15/0                      | 15/15/0                 |
| src/sections/common/RunSources/**tests**/ciRunnerFlags.test.js                     | 4/4/0                        | 4/4/0                   |
| src/sections/common/RunSources/**tests**/cliName.test.js                           | 22/20/0 skip2                | 22/20/0 skip2           |
| src/sections/common/RunSources/**tests**/codeSourceTruth.test.js                   | 21/21/0                      | 21/21/0                 |
| src/sections/common/RunSources/**tests**/harnessCard.offered.test.js               | 3/3/0                        | 3/3/0                   |
| src/sections/common/RunSources/**tests**/harnessE2eFixture.test.js                 | ABSENT                       | 1/1/0                   |
| src/sections/common/RunSources/**tests**/harnessRunner.i4.execution.test.js        | ABSENT                       | 8/8/0                   |
| src/sections/common/RunSources/**tests**/harnessRunner.routes.test.js              | 4/4/0                        | 23/23/0                 |
| src/sections/common/RunSources/**tests**/l5-g2-rerun-dialog.test.js                | 5/5/0                        | 5/5/0                   |
| src/sections/common/RunSources/**tests**/l7b-rerun-engine-mediafields.test.js      | 3/3/0                        | 3/3/0                   |
| src/sections/common/RunSources/**tests**/l7b-rerun-engine-sourcefields.test.js     | 3/3/0                        | 3/3/0                   |
| src/sections/common/RunSources/**tests**/l7c-g2-picker.test.js                     | 4/4/0                        | 4/4/0                   |
| src/sections/common/RunSources/**tests**/l7c-g2-search-alias.test.js               | 6/6/0                        | 6/6/0                   |
| src/sections/common/RunSources/**tests**/noFakePaths.test.js                       | 6/6/0                        | 6/6/0                   |
| src/sections/common/RunSources/**tests**/pickerUi.test.js                          | 2/2/0                        | 2/2/0                   |
| src/sections/common/RunSources/**tests**/rerunBudget.test.js                       | 2/2/0                        | 2/2/0                   |
| src/sections/common/RunSources/**tests**/rerunFailedScope.nothingCounted.test.jsx  | 7/7/0                        | 7/7/0                   |
| src/sections/common/RunSources/**tests**/rerunWithChanges.host.test.jsx            | 2/2/0                        | 2/2/0                   |
| src/sections/common/RunSources/**tests**/rerunWithChanges.httpRequests.test.jsx    | 31/31/0                      | 31/31/0                 |
| src/sections/common/RunSources/**tests**/rerunWithChanges.menu.test.jsx            | 16/16/0                      | 16/16/0                 |
| src/sections/common/RunSources/**tests**/rerunWithChanges.realRequests.test.jsx    | 20/20/0                      | 20/20/0                 |
| src/sections/common/RunSources/**tests**/runOnRows.test.js                         | 6/6/0                        | 6/6/0                   |
| src/sections/common/RunSources/**tests**/runOnRowsButton.test.js                   | 3/3/0                        | 3/3/0                   |
| src/sections/common/RunSources/**tests**/runnerCaptureI1.execution.test.js         | ABSENT                       | 16/16/0                 |
| src/sections/common/RunSources/**tests**/runnerFix5Loop1.execution.test.js         | ABSENT                       | 28/28/0                 |
| src/sections/common/RunSources/**tests**/runnerFix5Loop1b.execution.test.js        | ABSENT                       | 18/18/0                 |
| src/sections/common/RunSources/**tests**/runnerFix5Loop2.execution.test.js         | ABSENT                       | 25/25/0                 |
| src/sections/common/RunSources/**tests**/runnerLens5Harness.execution.test.js      | ABSENT                       | 41/41/0                 |
| src/sections/common/RunSources/**tests**/runnerLens5NonFinite.execution.test.js    | ABSENT                       | 22/22/0                 |
| src/sections/common/RunSources/**tests**/runnerLens5Reads.execution.test.js        | ABSENT                       | 84/84/0                 |
| src/sections/common/RunSources/**tests**/runnerLens5RowNumbers.execution.test.js   | ABSENT                       | 58/58/0                 |
| src/sections/common/RunSources/**tests**/runnerUpload.execution.test.js            | ABSENT                       | 64/64/0                 |
| src/sections/common/RunSources/**tests**/runnerUploadI23.execution.test.js         | ABSENT                       | 96/96/0                 |
| src/sections/common/RunSources/**tests**/runnerUploadI5.execution.test.js          | ABSENT                       | 9/9/0                   |
| src/sections/common/RunSources/**tests**/runnerUploadRedirect.execution.test.js    | ABSENT                       | 6/6/0                   |
| src/sections/common/RunSources/**tests**/runnerUploadRoutes.test.js                | ABSENT                       | 26/26/0                 |
| src/sections/common/RunSources/**tests**/runnerUploadTs.execution.test.js          | ABSENT                       | 88/88/0                 |
| src/sections/common/RunSources/**tests**/runnerUploadTsPlain.execution.test.js     | ABSENT                       | 18/18/0                 |
| src/sections/common/RunSources/**tests**/sandboxAvailability.test.jsx              | 32/32/0                      | 32/32/0                 |
| src/sections/common/RunSources/**tests**/sdkDoorPanel.test.jsx                     | 4/4/0                        | 4/4/0                   |
| src/sections/common/RunSources/**tests**/sdkPrereleaseDoors.test.jsx               | 8/8/0                        | 8/8/0                   |
| src/sections/common/RunSources/**tests**/setupRecipe.test.js                       | 7/7/0                        | 7/7/0                   |
| src/sections/common/RunSources/**tests**/snippetGrammar.test.js                    | 37/37/0                      | 37/37/0                 |
| src/sections/common/RunSources/**tests**/snippets.test.js                          | 37/37/0                      | 37/37/0                 |
| src/sections/common/RunSources/**tests**/sourceCards.heldA11y.test.jsx             | 6/6/0                        | 6/6/0                   |
| src/sections/common/RunSources/**tests**/sourceCards.phone.test.jsx                | 4/4/0                        | 4/4/0                   |
| src/sections/common/RunSources/**tests**/sourceCards.sameEveryWidth.test.jsx       | 2/2/0                        | 2/2/0                   |
| src/sections/common/RunSources/**tests**/sourceModel.absentSources.test.js         | 17/17/0                      | 17/17/0                 |
| src/sections/common/RunSources/**tests**/sourceModel.test.js                       | 28/28/0                      | 28/28/0                 |
| src/sections/common/RunSources/**tests**/sourcePicker.absentSources.test.jsx       | 15/15/0                      | 15/15/0                 |
| src/sections/common/RunSources/**tests**/sourcePicker.capabilities.test.jsx        | 21/21/0                      | 21/21/0                 |
| src/sections/common/RunSources/**tests**/sourcePicker.everyOption.test.jsx         | 31/31/0                      | 31/31/0                 |
| src/sections/common/RunSources/**tests**/sourcePicker.greyedHitsAndKeys.test.jsx   | 15/15/0                      | 15/15/0                 |
| src/sections/common/RunSources/**tests**/startIt.test.js                           | 4/4/0                        | 4/4/0                   |
| src/sections/common/RunSources/**tests**/startItL3.test.js                         | 8/8/0                        | 8/8/0                   |
| src/sections/common/RunSources/**tests**/useRunSourceAvailability.test.jsx         | 8/8/0                        | 8/8/0                   |
| src/sections/common/RunSources/**tests**/voiceRunSource.test.js                    | 4/4/0                        | 4/4/0                   |
| src/sections/common/RunSources/**tests**/w6-c-humanSourceModel.test.js             | 6/6/0                        | 6/6/0                   |
| src/sections/common/RunSources/**tests**/waiting-no-simulation.test.jsx            | 1/1/0                        | 1/1/0                   |
| src/sections/common/RunSources/**tests**/whereItRunsSlots.test.js                  | 3/3/0                        | 3/3/0                   |
| src/sections/common/RunSources/endpoint/**tests**/a2aMessage.test.js               | 7/7/0                        | 7/7/0                   |
| src/sections/common/RunSources/endpoint/**tests**/endpointModel.test.js            | 6/6/0                        | 6/6/0                   |
| src/sections/common/RunSources/endpoint/**tests**/http-endpoint-test-real.test.jsx | 15/15/0                      | 15/15/0                 |
| src/sections/common/RunSources/endpoint/**tests**/l5-g5-endpoint.test.jsx          | 2/2/0                        | 2/2/0                   |
| src/sections/common/RunSources/endpoint/**tests**/w6-b-a2aAuthModel.test.js        | 4/4/0                        | 4/4/0                   |
| src/sections/common/RunSources/endpoint/**tests**/w6-b-endpoint-parts.test.jsx     | 8/8/0                        | 8/8/0                   |
| src/sections/common/RunSources/endpoint/**tests**/w6-b-previewModel.test.js        | 2/2/0                        | 2/2/0                   |
| src/sections/common/RunSources/endpoint/**tests**/w6-b-requestModel.test.js        | 9/9/0                        | 9/9/0                   |
| src/sections/common/RunSources/endpoint/**tests**/w6-b-transformModel.test.js      | 4/4/0                        | 4/4/0                   |
| src/sections/common/RunSources/recipe/**tests**/recipeL3.test.js                   | 14/14/0                      | 14/14/0                 |
| src/sections/common/RunSources/recipe/**tests**/recipeModel.test.js                | 15/15/0                      | 15/15/0                 |
| src/sections/common/RunSources/recipe/**tests**/recipeTruth.test.js                | 48/48/0                      | 48/48/0                 |
| src/sections/common/RunSources/recipe/**tests**/toolSubsetL3.test.js               | 9/9/0                        | 9/9/0                   |
| src/sections/gateway/mcp/AddMCPServerDialog.test.jsx                               | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/MCPConfigTab.test.jsx                                     | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/MCPDeploymentRemedy.test.jsx                              | 9/9/0                        | 9/9/0                   |
| src/sections/gateway/mcp/MCPManagementSection.calls-switch.test.jsx                | 14/14/0                      | 14/14/0                 |
| src/sections/gateway/mcp/MCPManagementSection.clients-switch.test.jsx              | 25/25/0                      | 25/25/0                 |
| src/sections/gateway/mcp/MCPManagementSection.dev.test.jsx                         | 7/7/0                        | 7/7/0                   |
| src/sections/gateway/mcp/MCPManagementSection.g2.test.jsx                          | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/MCPManagementSection.g24dLayout.test.jsx                  | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/MCPManagementSection.installs-switch.test.jsx             | 17/17/0                      | 17/17/0                 |
| src/sections/gateway/mcp/MCPManagementSection.layout.test.jsx                      | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/MCPManagementSection.layout1024.test.jsx                  | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/MCPManagementSection.mcpoff1009.test.jsx                  | 26/26/0                      | 26/26/0                 |
| src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx           | 8/8/0                        | 8/8/0                   |
| src/sections/gateway/mcp/MCPManagementSection.siem-switch.test.jsx                 | 40/40/0                      | 40/40/0                 |
| src/sections/gateway/mcp/MCPManagementSection.tabs-visible798.test.jsx             | 8/8/0                        | 8/8/0                   |
| src/sections/gateway/mcp/MCPManagementSection.test.jsx                             | 87/87/0                      | 87/87/0                 |
| src/sections/gateway/mcp/MCPManagementSection.trust-switch.test.jsx                | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/MCPManagementSection.turn-off.test.jsx                    | 34/34/0                      | 34/34/0                 |
| src/sections/gateway/mcp/MCPManagementSection.w07-restore.test.jsx                 | 11/11/0                      | 11/11/0                 |
| src/sections/gateway/mcp/MCPManagementSection.w07-switches.test.jsx                | 21/21/0                      | 21/21/0                 |
| src/sections/gateway/mcp/MCPOffState.test.jsx                                      | 21/21/0                      | 21/21/0                 |
| src/sections/gateway/mcp/MCPPlaygroundSession.test.jsx                             | 6/6/0                        | 6/6/0                   |
| src/sections/gateway/mcp/MCPRefreshFailure.test.jsx                                | 10/10/0                      | 10/10/0                 |
| src/sections/gateway/mcp/MCPRetainedOffAction.test.jsx                             | 18/18/0                      | 18/18/0                 |
| src/sections/gateway/mcp/MCPSemanticFailure.test.jsx                               | 11/11/0                      | 11/11/0                 |
| src/sections/gateway/mcp/MCPStatusBanner.test.jsx                                  | 26/26/0                      | 26/26/0                 |
| src/sections/gateway/mcp/MCPStatusCompatibility.test.jsx                           | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/MCPStatusRecovery.test.jsx                                | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/MCPWriteHold.w07-restore.test.jsx                         | 10/10/0                      | 10/10/0                 |
| src/sections/gateway/mcp/OffInventory.layout.test.jsx                              | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/OffInventory.layout1024.test.jsx                          | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/OffInventory.test.jsx                                     | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/TurnOffMCPDialog.r6b.test.jsx                             | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/approvals/ApprovalsTab.d4.test.jsx                        | 6/6/0                        | 6/6/0                   |
| src/sections/gateway/mcp/approvals/ApprovalsTab.g2.test.jsx                        | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/approvals/ApprovalsTab.g24cWords.test.jsx                 | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/approvals/ApprovalsTab.layout1024.test.jsx                | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/approvals/ApprovalsTab.r6b.test.jsx                       | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/approvals/ApprovalsTab.r8.test.jsx                        | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/approvals/ApprovalsTab.redis.test.jsx                     | 9/9/0                        | 9/9/0                   |
| src/sections/gateway/mcp/approvals/ApprovalsTab.test.jsx                           | 10/10/0                      | 10/10/0                 |
| src/sections/gateway/mcp/approvals/approvalBindings.test.jsx                       | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/approvals/approvalRecovery.test.jsx                       | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/approvals/approvalRoutes.integration.test.js              | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/calls/SiemDestinationForm.r6b.test.jsx                    | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/calls/SiemExportDrawer.test.jsx                           | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/calls/SiemHec.test.jsx                                    | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/calls/ToolCallDrawer.rawValues.test.jsx                   | 7/7/0                        | 7/7/0                   |
| src/sections/gateway/mcp/calls/ToolCallDrawer.w07-restore.test.jsx                 | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/calls/ToolCallSwitches.test.jsx                           | 42/42/0                      | 42/42/0                 |
| src/sections/gateway/mcp/calls/ToolCallTrace.test.jsx                              | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/calls/ToolCallsExplorer.test.jsx                          | 6/6/0                        | 6/6/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.g24d.test.jsx                          | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.g24dLayout.test.jsx                    | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.g4b.test.jsx                           | 7/7/0                        | 7/7/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.gated.test.jsx                         | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.layout1024.test.jsx                    | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.r5g1.test.jsx                          | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.r6b.test.jsx                           | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.r7.test.jsx                            | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/calls/ToolCallsTab.test.jsx                               | 18/18/0                      | 18/18/0                 |
| src/sections/gateway/mcp/calls/ToolCallsTimeWindow.test.jsx                        | 13/13/0                      | 13/13/0                 |
| src/sections/gateway/mcp/calls/callTimes.g2b.test.jsx                              | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/calls/priceReconciliation.toolCallDrawer.test.jsx         | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/clients/MCPClientsTab.g2.test.jsx                         | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/clients/MCPClientsTab.g2c.test.jsx                        | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/clients/MCPClientsTab.layout1024.test.jsx                 | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/clients/MCPClientsTab.r8.test.jsx                         | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/clients/MCPClientsTab.test.jsx                            | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/clients/consentApi.test.js                                | 9/9/0                        | 9/9/0                   |
| src/sections/gateway/mcp/components/FilterSelect.r6b.test.jsx                      | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/components/controls.g2b.test.jsx                          | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/components/knownApps.test.js                              | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/connect/ConnectTab.test.jsx                               | 16/16/0                      | 16/16/0                 |
| src/sections/gateway/mcp/connect/clientInstalls.test.js                            | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/credentials/CredentialDialogs.test.jsx                    | 11/11/0                      | 11/11/0                 |
| src/sections/gateway/mcp/credentials/CredentialsTab.g2.test.jsx                    | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/credentials/CredentialsTab.g24c.test.jsx                  | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/credentials/CredentialsTab.g24cWords.test.jsx             | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/credentials/CredentialsTab.g24dLayout.test.jsx            | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/credentials/CredentialsTab.g4b.test.jsx                   | 8/8/0                        | 8/8/0                   |
| src/sections/gateway/mcp/credentials/CredentialsTab.gated.test.jsx                 | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/credentials/CredentialsTab.r6b.test.jsx                   | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/credentials/CredentialsTab.test.jsx                       | 18/18/0                      | 18/18/0                 |
| src/sections/gateway/mcp/emptyCreateControls.test.jsx                              | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/guardrails/GuardrailsTab.layout.test.jsx                  | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/guardrails/GuardrailsTab.layout1024.test.jsx              | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/guardrails/GuardrailsTab.r8.test.jsx                      | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/guardrails/GuardrailsTab.r9.test.jsx                      | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/guardrails/GuardrailsTab.suggestions.test.jsx             | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/guardrails/GuardrailsTab.test.jsx                         | 12/12/0                      | 12/12/0                 |
| src/sections/gateway/mcp/guardrails/StoredSettingsDialog.changed.test.jsx          | 9/9/0                        | 9/9/0                   |
| src/sections/gateway/mcp/guardrails/StoredSettingsDialog.otherShape.test.jsx       | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/guardrails/StoredSettingsDialog.rows.test.jsx             | 14/14/0                      | 14/14/0                 |
| src/sections/gateway/mcp/guardrails/StoredSettingsDialog.test.jsx                  | 10/10/0                      | 10/10/0                 |
| src/sections/gateway/mcp/guardrails/storedGuardrails.test.js                       | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/hooks/useMCPConfig.R7ConsoleB.test.jsx                    | 10/10/0                      | 10/10/0                 |
| src/sections/gateway/mcp/hooks/useMCPConfig.callers.R7ConsoleB.test.jsx            | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/hooks/useMCPConfig.interceptor.test.jsx                   | 8/8/0                        | 8/8/0                   |
| src/sections/gateway/mcp/hooks/useMCPConfig.isolation817.test.jsx                  | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/hooks/useMCPConfig.mcpoff1009.test.jsx                    | 11/11/0                      | 11/11/0                 |
| src/sections/gateway/mcp/hooks/useMCPConfig.test.jsx                               | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/hooks/useMCPConfig.w07-legacy.test.jsx                    | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/hooks/useMCPReleaseFeatures.test.jsx                      | 24/24/0                      | 24/24/0                 |
| src/sections/gateway/mcp/hooks/useMCPToolCalls.switches.test.jsx                   | 11/11/0                      | 11/11/0                 |
| src/sections/gateway/mcp/mcpWords.r6b.test.js                                      | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/overview/OverviewTab.test.jsx                             | 19/19/0                      | 19/19/0                 |
| src/sections/gateway/mcp/playground/PlaygroundTab.layout.test.jsx                  | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/playground/PlaygroundTab.mcpoff1009.test.jsx              | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/playground/PlaygroundTab.test.jsx                         | 27/27/0                      | 27/27/0                 |
| src/sections/gateway/mcp/playground/PlaygroundTab.toolFacts.test.jsx               | 8/8/0                        | 8/8/0                   |
| src/sections/gateway/mcp/prompts/PromptsTab.test.jsx                               | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/resources/ResourcesPrompts.cards.test.jsx                 | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/resources/ResourcesTab.r6b.test.jsx                       | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/resources/ResourcesTab.test.jsx                           | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/servers/AddMCPServerDialog.cacheTtl.test.jsx              | 16/16/0                      | 16/16/0                 |
| src/sections/gateway/mcp/servers/AddMCPServerDialog.edit.test.jsx                  | 9/9/0                        | 9/9/0                   |
| src/sections/gateway/mcp/servers/AddMCPServerDialog.g24cWords.test.jsx             | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/servers/AddMCPServerDialog.keepSecret.test.jsx            | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/servers/AddMCPServerDialog.mcpoff1009.test.jsx            | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/servers/AddMCPServerDialog.r9.test.jsx                    | 7/7/0                        | 7/7/0                   |
| src/sections/gateway/mcp/servers/AddMCPServerDialog.server-id.test.jsx             | 31/31/0                      | 31/31/0                 |
| src/sections/gateway/mcp/servers/AddMCPServerDialog.test.jsx                       | 26/26/0                      | 26/26/0                 |
| src/sections/gateway/mcp/servers/ServedToolsPanel.test.jsx                         | 31/31/0                      | 31/31/0                 |
| src/sections/gateway/mcp/servers/ServerCatalog.truncation.test.jsx                 | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/servers/ServerDrawer.g2.test.jsx                          | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/servers/ServerDrawer.inventory.test.jsx                   | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/servers/ServerDrawer.rawValues.test.jsx                   | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/servers/ServersTab.cardActions.test.jsx                   | 10/10/0                      | 10/10/0                 |
| src/sections/gateway/mcp/servers/ServersTab.g2.test.jsx                            | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/servers/ServersTab.g24cWords.test.jsx                     | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/servers/ServersTab.mcpoff1009.test.jsx                    | 10/10/0                      | 10/10/0                 |
| src/sections/gateway/mcp/servers/ServersTab.status-unknown.test.jsx                | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/servers/ServersTab.test.jsx                               | 17/17/0                      | 17/17/0                 |
| src/sections/gateway/mcp/servers/ServersTab.toolStats.test.jsx                     | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/servers/ServersTab.w07-restore.test.jsx                   | 5/5/0                        | 5/5/0                   |
| src/sections/gateway/mcp/servers/ToolsGrid.g24dLayout.test.jsx                     | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/servers/ToolsGrid.hover.test.jsx                          | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/servers/ToolsGrid.r8.test.jsx                             | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/servers/ToolsGrid.test.jsx                                | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/servers/ToolsGrid.toolDetails.test.jsx                    | 9/9/0                        | 9/9/0                   |
| src/sections/gateway/mcp/servers/ToolsGrid.toolStats.g2b.test.jsx                  | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/servers/ToolsGrid.toolStats.test.jsx                      | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/servers/catalog.test.js                                   | 14/14/0                      | 14/14/0                 |
| src/sections/gateway/mcp/trust/RevisionReview.lastPinBaseline.test.jsx             | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/trust/RevisionReview.layout1024.test.jsx                  | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/trust/RevisionReview.policy.test.jsx                      | 19/19/0                      | 19/19/0                 |
| src/sections/gateway/mcp/trust/RevisionReview.r6b.test.jsx                         | 6/6/0                        | 6/6/0                   |
| src/sections/gateway/mcp/trust/TrustTab.test.jsx                                   | 20/20/0                      | 20/20/0                 |
| src/sections/gateway/mcp/trust/revisionApi.test.js                                 | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/trust/revisionDiff.test.js                                | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/utils.test.js                                             | 36/36/0                      | 36/36/0                 |
| src/sections/gateway/mcp/virtual/ToolInventoryNotice.r6b.test.jsx                  | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/virtual/VirtualServerDrawer.connector-members.test.jsx    | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/virtual/VirtualServersTab.connector-line.test.jsx         | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/virtual/VirtualServersTab.layout1024.test.jsx             | 1/1/0                        | 1/1/0                   |
| src/sections/gateway/mcp/virtual/VirtualServersTab.r5g1.test.jsx                   | 3/3/0                        | 3/3/0                   |
| src/sections/gateway/mcp/virtual/VirtualServersTab.r6b.test.jsx                    | 2/2/0                        | 2/2/0                   |
| src/sections/gateway/mcp/virtual/VirtualServersTab.r9.test.jsx                     | 4/4/0                        | 4/4/0                   |
| src/sections/gateway/mcp/virtual/VirtualServersTab.test.jsx                        | 23/23/0                      | 23/23/0                 |
| src/sections/gateway/mcp/virtual/approvalPolicy.test.js                            | 6/6/0                        | 6/6/0                   |
| src/sections/gateway/mcp/virtual/toolLimits.test.js                                | 8/8/0                        | 8/8/0                   |
| src/sections/gateway/mcp/virtual/virtualServers.test.js                            | 19/19/0                      | 19/19/0                 |

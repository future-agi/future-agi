# OME-146 pre-walk proof (fixes only)

Arms: BASE = 22a33cf2 (clean worktree), TIP = ome-146/prewalk-r1. Each test file runs as its own vitest invocation (`npx vitest run <file> --reporter=json`). Counts are total/passed/failed. Folders: every folder that holds a committed fix. promptActions was reverted, so it is untouched. task-compare has no committed change: the Classic fix is a patch only.

| file                                                                                                            | base t/p/f | tip t/p/f | note              |
| --------------------------------------------------------------------------------------------------------------- | ---------- | --------- | ----------------- |
| src/layouts/dashboard/WorkspaceSwitcher/SelectOrganization.test.jsx                                             | 5/5/0      | 5/5/0     |                   |
| src/layouts/dashboard/WorkspaceSwitcher/SwitcherSubmenu.gutter.test.jsx                                         | 2/2/0      | 2/2/0     |                   |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.g24c.test.jsx                                         | 2/2/0      | 2/2/0     |                   |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.g4b.test.jsx                                          | 15/15/0    | 15/15/0   |                   |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.org-settings.test.jsx                                 | 24/24/0    | 24/24/0   |                   |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.r5g4.test.jsx                                         | 5/5/0      | 5/5/0     |                   |
| src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher.r6b.test.jsx                                          | 8/8/0      | 8/8/0     |                   |
| src/layouts/dashboard/WorkspaceSwitcher/**tests**/menu-accessibility.test.jsx                                   | absent     | 3/3/0     |                   |
| src/layouts/dashboard/WorkspaceSwitcher/**tests**/organization-scope.test.jsx                                   | 2/2/0      | 2/2/0     |                   |
| src/sections/common/Lenses/**tests**/audioLensReadouts.test.js                                                  | 2/2/0      | 2/2/0     |                   |
| src/sections/common/Lenses/**tests**/docModel.test.js                                                           | 9/9/0      | 9/9/0     |                   |
| src/sections/common/Lenses/**tests**/lensKind.test.js                                                           | 3/3/0      | 3/3/0     |                   |
| src/sections/common/Lenses/**tests**/lensModel.test.js                                                          | 21/21/0    | 21/21/0   |                   |
| src/sections/common/Lenses/**tests**/ome146-call-desktop-status.test.jsx                                        | absent     | 2/2/0     |                   |
| src/sections/common/Lenses/**tests**/ome146-call-phone.test.jsx                                                 | 3/3/0      | 3/3/0     |                   |
| src/sections/common/Lenses/**tests**/tool-chip-wrap.test.jsx                                                    | absent     | 1/1/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/AddColumnDrawer.phone-fields.test.jsx                           | absent     | 1/1/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/ExecuteCode.phone-layer.test.jsx                                | 2/2/0      | 2/2/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/ExecuteCode.phone-width.test.jsx                                | 1/1/0      | 1/1/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/ExtractJsonKey.phone-header-pinned.test.jsx                     | 3/3/0      | 3/3/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/ExtractJsonKey.phone-layer.test.jsx                             | 2/2/0      | 2/2/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/ExtractJsonKey.phone-width.test.jsx                             | 2/2/0      | 2/2/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/ExtractJsonKey.preview-body.test.jsx                            | 2/2/0      | 2/2/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/PreviewAddColumn.phone-stack.test.jsx                           | 5/5/0      | 5/5/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/add-column-search-empty.test.jsx                                | 8/8/0      | 8/8/0     |                   |
| src/sections/develop-detail/AddColumn/**tests**/code-door-followups.test.jsx                                    | 8/8/0      | 8/8/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/edit-image-buttons.test.jsx                   | 19/19/0    | 19/19/0   |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/edit-image-cell-dialog.test.jsx               | 12/12/0    | 12/12/0   |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/edit-image-dark-dialog.test.jsx               | 6/6/0      | 6/6/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/edit-image-standard-dialog.test.jsx           | 9/9/0      | 9/9/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/edit-image-stored-name.test.jsx               | 10/10/0    | 10/10/0   |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/text-cell-editor.test.jsx                     | 6/6/0      | 6/6/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/text-cell-sheet-focus-return.test.jsx         | 7/7/0      | 7/7/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/text-cell-sheet-keyboard.test.jsx             | 5/5/0      | 5/5/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/text-cell-sheet-old-value.test.jsx            | absent     | 1/1/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/text-cell-sheet-reveal.test.jsx               | 5/5/0      | 5/5/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/text-cell-sheet.test.jsx                      | 6/6/0      | 6/6/0     |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/w10-json-cell-add-enter-plain-values.test.jsx | 18/18/0    | 18/18/0   |                   |
| src/sections/develop-detail/DataTab/DoubleClickEditCell/**tests**/w4-a-json-root-roundtrip.test.jsx             | 18/18/0    | 18/18/0   |                   |
| src/sections/develop/AddRowDrawer/CreateSyntheticDataView.append.test.jsx                                       | 4/4/0      | 4/4/0     |                   |
| src/sections/develop/AddRowDrawer/ExistingDatasetModal.test.jsx                                                 | 4/4/0      | 4/4/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/ExistingDatasetModal.test.jsx                                       | 3/3/0      | 3/3/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/add-row-drawer-phone.test.jsx                                       | absent     | 1/1/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/classic-add-rows.test.jsx                                           | 9/9/0      | 9/9/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/copy-from-no-datasets.test.jsx                                      | 3/3/0      | 3/3/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/copy-import-prompt-config-restore.test.jsx                          | 1/1/0      | 1/1/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/copy-rows-close-names.test.jsx                                      | 2/2/0      | 2/2/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/copy-skip-g8.test.js                                                | 3/3/0      | 3/3/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/paste-rows-real-backend.test.jsx                                    | 44/44/0    | 44/44/0   |                   |
| src/sections/develop/AddRowDrawer/**tests**/paste-validation.test.js                                            | 32/32/0    | 32/32/0   |                   |
| src/sections/develop/AddRowDrawer/**tests**/pasteMapping.test.js                                                | 29/29/0    | 29/29/0   |                   |
| src/sections/develop/AddRowDrawer/**tests**/pasteRows.test.js                                                   | 3/3/0      | 3/3/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/synthetic-data-drawer-event-fields.test.jsx                         | 2/2/0      | 2/2/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/synthetic-data-event-fields-helper.test.js                          | 3/3/0      | 3/3/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/synthetic-data-event-fields.test.jsx                                | 3/3/0      | 3/3/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/upload-preview-key-g8.test.js                                       | 3/3/0      | 3/3/0     |                   |
| src/sections/develop/AddRowDrawer/**tests**/uploadFileModal.test.jsx                                            | 3/3/0      | 3/3/0     |                   |
| src/sections/error/**tests**/ErrorFallbackView.test.jsx                                                         | 4/4/0      | 4/4/0     |                   |
| src/sections/error/**tests**/not-found-view-auth-redirect.test.jsx                                              | absent     | 3/3/0     |                   |
| src/sections/error/**tests**/not-found-view.test.jsx                                                            | 2/2/0      | 2/2/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/choice-label-matrix.test.jsx                                    | 4/4/0      | 4/4/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/headerVerdict.test.js                                           | 2/2/0      | 2/2/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/matrix-hover-failed-name.test.jsx                               | absent     | 4/4/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/matrixCell.nothingCounted.test.jsx                              | 10/10/0    | 10/10/0   |                   |
| src/sections/experiment-detail/matrix/**tests**/matrixGroups.nothingCounted.test.jsx                            | 9/9/0      | 9/9/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/matrixMeasurements.test.js                                      | 8/8/0      | 8/8/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/matrixModel.test.js                                             | 22/22/0    | 22/22/0   |                   |
| src/sections/experiment-detail/matrix/**tests**/matrixSuccess.nothingCounted.test.js                            | 10/10/0    | 10/10/0   |                   |
| src/sections/experiment-detail/matrix/**tests**/paretoLabels.test.js                                            | 6/6/0      | 6/6/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/r5a-matrix-empty-gutter.test.jsx                                | 3/3/0      | 3/3/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/r5i-matrix-phone-scroll.test.jsx                                | 4/4/0      | 4/4/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/r5m-experiment-matrix-baseline.test.jsx                         | 9/9/0      | 9/9/0     |                   |
| src/sections/experiment-detail/matrix/**tests**/rootCausesQuery.test.jsx                                        | 9/9/0      | not run   | INCOMPLETE (time) |
| src/sections/keys/view/**tests**/ActionMenu.test.jsx                                                            | 2/2/0      | 2/2/0     |                   |
| src/sections/keys/view/**tests**/CreateApiKey.test.jsx                                                          | 3/3/0      | 3/3/0     |                   |
| src/sections/keys/view/**tests**/KeyExpiryStatus.test.jsx                                                       | 7/7/0      | 7/7/0     |                   |
| src/sections/keys/view/**tests**/SecretKeyRenderer.test.jsx                                                     | 2/2/0      | 2/2/0     |                   |
| src/sections/keys/view/**tests**/api-base-url.test.jsx                                                          | 5/5/0      | 5/5/0     |                   |
| src/sections/keys/view/**tests**/copy-feedback.test.jsx                                                         | 18/18/0    | 18/18/0   |                   |
| src/sections/keys/view/**tests**/key-actions-menu-closes.test.jsx                                               | 6/6/0      | 6/6/0     |                   |
| src/sections/keys/view/**tests**/key-read-scope.test.jsx                                                        | 11/11/0    | 11/11/0   |                   |
| src/sections/keys/view/**tests**/keyExpiry.test.js                                                              | 4/4/0      | 4/4/0     |                   |
| src/sections/keys/view/**tests**/keys-default-name-unique.test.jsx                                              | 1/1/0      | 1/1/0     |                   |
| src/sections/keys/view/**tests**/keys-list-hint.test.jsx                                                        | 15/15/0    | 15/15/0   |                   |
| src/sections/keys/view/**tests**/keys-narrow-cards.test.jsx                                                     | 5/5/0      | 5/5/0     |                   |
| src/sections/keys/view/**tests**/keys-page-polish.test.jsx                                                      | 6/6/0      | 6/6/0     |                   |
| src/sections/keys/view/**tests**/keys-tail-and-action.test.jsx                                                  | absent     | 3/3/0     |                   |
| src/sections/keys/view/**tests**/keys-walk-fixes.test.jsx                                                       | 9/9/0      | 9/9/0     |                   |
| src/sections/keys/view/**tests**/no-key-bootstrap.test.js                                                       | 2/2/0      | 2/2/0     |                   |
| src/sections/keys/view/**tests**/personal-key-flow.test.jsx                                                     | 25/25/0    | 25/25/0   |                   |
| src/sections/keys/view/**tests**/personal-key-union.test.jsx                                                    | 17/17/0    | 17/17/0   |                   |
| src/sections/keys/view/**tests**/snippet-clipboard.test.jsx                                                     | 2/2/0      | 2/2/0     |                   |
| src/sections/task-compare/**tests**/canonicalRunIds.test.js                                                     | 3/3/0      | 3/3/0     |                   |
| src/sections/task-compare/**tests**/classic-mixed-workspace.test.jsx                                            | absent     | 6/6/0     |                   |
| src/sections/task-compare/**tests**/fixStepHrefCause.test.js                                                    | 1/1/0      | 1/1/0     |                   |

P2F (new failures at tip): EMPTY
Load/0-test files: none
Count drift >10% below base: none
Files not reached at both arms (time): 1

## Not reached at both arms before the 06:18Z hard stop (14 files)

These were run at the TIP only, one file per run, outside the two-arm job:

- matrix: all 20 files passed at 05:49-05:57Z, including the 7 below.
- AddColumn: the fix lane and its verifier ran all 17 files, 91/91 passed.

Next step for the base arm: `cd /srv/fleet/work/w1-base/frontend && npx vitest run <file>` for each file listed:

- src/sections/experiment-detail/matrix/**tests**/runFingerprint.test.js
- src/sections/experiment-detail/matrix/**tests**/w11-comparable-runs.test.js
- src/sections/experiment-detail/matrix/**tests**/w11-compare-matrix.test.jsx
- src/sections/experiment-detail/matrix/**tests**/w11-experiment-matrix.test.jsx
- src/sections/experiment-detail/matrix/**tests**/w11-matrix-reads.test.jsx
- src/sections/experiment-detail/matrix/**tests**/w28-matrix-completed.test.jsx
- src/sections/experiment-detail/matrix/**tests**/w5-matrix-group-by-metadata.test.jsx
- src/sections/develop-detail/AddColumn/**tests**/execute-code-offered.test.js
- src/sections/develop-detail/AddColumn/**tests**/l5-g4-execute-code-absent.test.js
- src/sections/develop-detail/AddColumn/**tests**/qa5-chooser-a11y.test.jsx
- src/sections/develop-detail/AddColumn/**tests**/qa5-drawer-focus.test.jsx
- src/sections/develop-detail/AddColumn/**tests**/r566-code-disabled.test.jsx
- src/sections/develop-detail/AddColumn/**tests**/rerun-result-g8.test.js
- src/sections/develop-detail/AddColumn/**tests**/rerunScope.test.jsx

Banned words in added test titles: 0 of 35. gitleaks 8.21.2 over 22a33cf2..HEAD: no leaks (14 commits at scan time; the later commits are docs only).

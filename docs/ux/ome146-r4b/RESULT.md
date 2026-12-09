# OME-146 r4B result

Branch ome-146/seal-fixes-r4b, from fc5e1f0d795b75a5fdf184cd84546d65c3b59ce5 (tree d264e3a0, bundle SHA256SUMS OK, prereq r2b 28872a99).

| item | status | where | test |
|---|---|---|---|
| 1 Row 35c alert trigger table at 390 | FIXED, commit 7945eb4a | frontend/src/sections/projects/Alerts/components/AlertsSheetView/Issues.jsx (min widths below sm only) | __tests__/alert-issues-table-phone-width.test.jsx (3 tests) |
| 2 Row 24 compare-runs 409 toast | FIXED, commit ee755f76 | frontend/src/api/develop/r2.js, ExperimentTab/LeaderboardAnswer.jsx, ExperimentTab/SelectionBar.jsx, experiment-detail/matrix/comparableRuns.js | ExperimentTab/__tests__/compare-mixed-runs-selection.test.jsx (9 tests) |
| 3 Row 28 Settings > API keys | NOT FIXED (outside area) | see below | - |

## RED at fc5e1f0d
- Item 1: 2 of 3 new tests fail at fc5e1f0d ("expected 0 to be greater than or equal to 60": Issue column has no min width; same for Triggered at). The test for sm and up passes at both, as intended. The writer ran it and the verifier re-ran it in its own worktree.
- Item 2: 3 failed, 2 passed at fc5e1f0d (writer run): enqueueSnackbar was called with the mixed-runs words from the real queryErrorHandler on the 409; the read was retried; the selection bar's groups line was missing. At tip: 9/9 pass.

## Real browser (Chromium harness)
- Item 1, verifier PASS. At 390, fc5e1f0d reproduces the walk: grid 380 vs 318, Issue header 36 px with text clipped. At tip every header reads in full, the table scrolls inside itself and Actions can be reached. At 1440 every measured rect is equal to fc5e1f0d.
- Item 2, verifier PASS. It re-ran the new tests in its own fc5e1f0d worktree, and they failed there. In the harness, with the real queryErrorHandler, a real 409 refusal and 5 runs in two groups, tip shows no global toast at 390 or 1440, and the selection bar names the runs that compare together. At 1440 every bar button and label rect equals fc5e1f0d. The one intended difference: in a mixed selection the bar grows upward 22 px to hold the groups line.

## Item 3 (row 28): NOT FIXED, outside area
- The commented "API Keys" entry in frontend/src/pages/dashboard/settings/SettingsLayout.jsx:80-84 is dead code. `_tabs` is never rendered: the nav Paper at :172-178 is commented out, and the layout renders only the Outlet. Editing that file cannot change the Settings menu users see.
- The Settings menu users see is useNavSettingsData() in frontend/src/layouts/dashboard/config-navigation.jsx:494+, rendered by nav-vertical.jsx:61/:329. That file is outside the r4B area.
- History: `git log -S` on SettingsLayout.jsx shows only snapshot commits (9448615a, a0598ac4, a981c771). The entry is already commented out in the earliest one, and no launch or security reason is recorded. The checker also found commit f9e25835, which once gated a Settings "API keys" item to Owners in config-navigation.jsx.
- Exact change (config-navigation.jsx, Organization section, just before the "MCP server" push at ~:662): `if (realApp) orgItems.push({ title: "API keys", path: paths.dashboard.keys, icon: SettingsIcons.Keys });`. This adds no new route or page; it links to the sidebar Keys page /dashboard/keys (DevKeysPage, open to every role). Re-record frontend/src/layouts/dashboard/__tests__/__snapshots__/nav-baseline.test.jsx.snap.

## Proof
- eslint (frontend/.eslintrc.cjs) on touched files: 0 errors (6 warnings). prettier: clean.
- vitest base fc5e1f0d, folders Alerts, ExperimentTab, experiment-detail, api/develop, one file per run, 300 s, 2 at a time, 2 OME-890 hang files skipped: 403 files, 401 rc 0, 2 rc 1; 2868 ids, 2865 passed, 3 failed. The tip run was not finished at the time cap.
- Agents: one Workflow, all claude-opus-5-5 high (no Sonnet): writer x2, verifier x2, item-3 checker.

# fe per-file results (F7 158d0600 vs tip)

Cells: STATE total/passed/failed(incl. errors)/skipped. ABSENT = file does not exist at that arm (added in range).

Files in list: 434; files not run on at least one arm (NOT RUN, coverage gap): 156

- f7: {'files': 279, 'total': 2701, 'passed': 2695, 'failed': 6, 'skipped': 0, 'load_fail': 0, 'timeout': 0}
- tip: {'files': 278, 'total': 2685, 'passed': 2679, 'failed': 6, 'skipped': 0, 'load_fail': 0, 'timeout': 0}

## P2F by id (passed at F7, failed/error at tip): 0

## IDs passed at F7 and missing at tip: 0

## Failures in files added in range (absent at F7): 0

## Per file

| file | F7 | tip | total drift | flags |
|---|---|---|---|---|
| frontend/src/launch/__tests__/accepted-surface-claims.test.js | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/census-b-opt-in.test.js | PASS 12/12/0/0 | PASS 12/12/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/classic-census-restoration.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/classic-experiment-children.test.js | PASS 12/12/0/0 | PASS 12/12/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/classic-experiments-nohide.test.js | PASS 40/40/0/0 | PASS 40/40/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/collab-tags-claim.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/dataset-duplicate-move-scope.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-agreement-tools-claim.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-create-name-scope.test.js | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-create-output-type-scope.test.js | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-editor-header-scope.test.js | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-editor-pass-threshold-scope.test.js | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-groups-scope.test.js | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-notice-scope.test.js | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-reads-scope.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/eval-remote-claim.test.js | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/exp-rename-claim.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/f50-experiments-basic-on.test.js | PASS 52/52/0/0 | PASS 52/52/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/f50-splits-on.test.js | PASS 17/17/0/0 | PASS 17/17/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/glossary-shown-terms.test.jsx | PASS 16/16/0/0 | PASS 16/16/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/glossary-term-surfaces.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/launch-gates.modelHubUrlsPin.test.js | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/launch-hold-routes.test.js | PASS 24/24/0/0 | PASS 24/24/0/0 | +0.0% | dup-ids-numbered |
| frontend/src/launch/__tests__/launch-rerun-host.test.jsx | PASS 21/21/0/0 | PASS 21/21/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/launch-switch-show-unreleased.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/launch-switch.test.js | PASS 35/35/0/0 | PASS 35/35/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/launch-wizard-settings.test.jsx | PASS 18/18/0/0 | PASS 18/18/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/launch-wizard-submit.int.test.js | PASS 22/22/0/0 | PASS 22/22/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/not-found-page-scope.test.js | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/paths-offered.test.js | PASS 47/47/0/0 | PASS 47/47/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/preview-vocabulary.test.js | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/prototype-build-data.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registered-walk-claims.test.js | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705-cap-owners.test.js | PASS 47/47/0/0 | PASS 47/47/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705-claims.test.js | PASS 22/22/0/0 | PASS 22/22/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705-lane-additions.test.js | PASS 50/50/0/0 | PASS 50/50/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705-path-claims.test.js | PASS 14/14/0/0 | PASS 14/14/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705-path-owners.test.js | PASS 52/52/0/0 | PASS 52/52/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705-setting-owners.test.js | PASS 68/68/0/0 | PASS 68/68/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705-wiring-additions.test.js | PASS 36/36/0/0 | PASS 36/36/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705-wiring.test.js | FAIL_TEST 56/54/2/0 | FAIL_TEST 56/54/2/0 | +0.0% |  |
| frontend/src/launch/__tests__/registry-705.test.js | PASS 16/16/0/0 | PASS 16/16/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/result-surface-claims.test.js | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/results-owner-wiring.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/sdk-run-surface.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/surfaces-ship-shown.test.js | PASS 83/83/0/0 | PASS 83/83/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/txp-palette-kind-menu-gate.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/launch/__tests__/wizard-eval-chips.test.jsx | PASS 16/16/0/0 | PASS 16/16/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/trust/RevisionReview.layout1024.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/trust/RevisionReview.policy.test.jsx | PASS 19/19/0/0 | PASS 19/19/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/trust/RevisionReview.r6b.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/trust/TrustTab.test.jsx | PASS 20/20/0/0 | PASS 20/20/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/trust/revisionApi.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/trust/revisionDiff.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/AddMCPServerDialog.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPConfigTab.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPDeploymentRemedy.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.calls-switch.test.jsx | PASS 14/14/0/0 | PASS 14/14/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.clients-switch.test.jsx | PASS 25/25/0/0 | PASS 25/25/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.dev.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.g2.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.g24dLayout.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.installs-switch.test.jsx | PASS 17/17/0/0 | PASS 17/17/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.layout.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.layout1024.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.mcpoff1009.test.jsx | PASS 26/26/0/0 | PASS 26/26/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx | FAIL_TEST 8/4/4/0 | FAIL_TEST 8/4/4/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.siem-switch.test.jsx | PASS 40/40/0/0 | PASS 40/40/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.tabs-visible798.test.jsx | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.test.jsx | PASS 87/87/0/0 | PASS 87/87/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.trust-switch.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.turn-off.test.jsx | PASS 34/34/0/0 | PASS 34/34/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.w07-restore.test.jsx | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPManagementSection.w07-switches.test.jsx | PASS 21/21/0/0 | PASS 21/21/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPOffState.test.jsx | PASS 21/21/0/0 | PASS 21/21/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPPlaygroundSession.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPRefreshFailure.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPRetainedOffAction.test.jsx | PASS 18/18/0/0 | PASS 18/18/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPSemanticFailure.test.jsx | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPStatusBanner.test.jsx | PASS 26/26/0/0 | PASS 26/26/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPStatusCompatibility.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPStatusRecovery.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/MCPWriteHold.w07-restore.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/OffInventory.layout.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/OffInventory.layout1024.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/OffInventory.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/TurnOffMCPDialog.r6b.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.d4.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.g2.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.g24cWords.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.layout1024.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.r6b.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.r8.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.redis.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/approvalBindings.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/approvalRecovery.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/approvals/approvalRoutes.integration.test.js | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/SiemDestinationForm.r6b.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/SiemExportDrawer.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/SiemHec.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallDrawer.rawValues.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallDrawer.w07-restore.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallSwitches.test.jsx | PASS 42/42/0/0 | PASS 42/42/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallTrace.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsExplorer.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.g24d.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.g24dLayout.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.g4b.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.gated.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.layout1024.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.r5g1.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.r6b.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.r7.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTab.test.jsx | PASS 18/18/0/0 | PASS 18/18/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/ToolCallsTimeWindow.test.jsx | PASS 13/13/0/0 | PASS 13/13/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/callTimes.g2b.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/calls/priceReconciliation.toolCallDrawer.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/clients/MCPClientsTab.g2.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/clients/MCPClientsTab.g2c.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/clients/MCPClientsTab.layout1024.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/clients/MCPClientsTab.r8.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/clients/MCPClientsTab.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/clients/consentApi.test.js | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/components/FilterSelect.r6b.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/components/controls.g2b.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/components/knownApps.test.js | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/connect/ConnectTab.test.jsx | PASS 16/16/0/0 | PASS 16/16/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/connect/clientInstalls.test.js | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialDialogs.test.jsx | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialsTab.g2.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialsTab.g24c.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialsTab.g24cWords.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialsTab.g24dLayout.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialsTab.g4b.test.jsx | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialsTab.gated.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialsTab.r6b.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/credentials/CredentialsTab.test.jsx | PASS 18/18/0/0 | PASS 18/18/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/emptyCreateControls.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/GuardrailsTab.layout.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/GuardrailsTab.layout1024.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/GuardrailsTab.r8.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/GuardrailsTab.r9.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/GuardrailsTab.suggestions.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/GuardrailsTab.test.jsx | PASS 12/12/0/0 | PASS 12/12/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/StoredSettingsDialog.changed.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/StoredSettingsDialog.otherShape.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/StoredSettingsDialog.rows.test.jsx | PASS 14/14/0/0 | PASS 14/14/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/StoredSettingsDialog.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/guardrails/storedGuardrails.test.js | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPConfig.R7ConsoleB.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPConfig.callers.R7ConsoleB.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPConfig.interceptor.test.jsx | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPConfig.isolation817.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPConfig.mcpoff1009.test.jsx | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPConfig.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPConfig.w07-legacy.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPReleaseFeatures.test.jsx | PASS 24/24/0/0 | PASS 24/24/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/hooks/useMCPToolCalls.switches.test.jsx | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/mcpWords.r6b.test.js | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/overview/OverviewTab.test.jsx | PASS 19/19/0/0 | PASS 19/19/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/playground/PlaygroundTab.layout.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/playground/PlaygroundTab.mcpoff1009.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/playground/PlaygroundTab.test.jsx | PASS 27/27/0/0 | PASS 27/27/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/playground/PlaygroundTab.toolFacts.test.jsx | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/prompts/PromptsTab.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/resources/ResourcesPrompts.cards.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/resources/ResourcesTab.r6b.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/resources/ResourcesTab.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/AddMCPServerDialog.cacheTtl.test.jsx | PASS 16/16/0/0 | PASS 16/16/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/AddMCPServerDialog.edit.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/AddMCPServerDialog.g24cWords.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/AddMCPServerDialog.keepSecret.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/AddMCPServerDialog.mcpoff1009.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/AddMCPServerDialog.r9.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/AddMCPServerDialog.server-id.test.jsx | PASS 31/31/0/0 | PASS 31/31/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/AddMCPServerDialog.test.jsx | PASS 26/26/0/0 | PASS 26/26/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServedToolsPanel.test.jsx | PASS 31/31/0/0 | PASS 31/31/0/0 | +0.0% | dup-ids-numbered |
| frontend/src/sections/gateway/mcp/servers/ServerCatalog.truncation.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServerDrawer.g2.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServerDrawer.inventory.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServerDrawer.rawValues.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServersTab.cardActions.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServersTab.g2.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServersTab.g24cWords.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServersTab.mcpoff1009.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServersTab.status-unknown.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServersTab.test.jsx | PASS 17/17/0/0 | PASS 17/17/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServersTab.toolStats.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ServersTab.w07-restore.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ToolsGrid.g24dLayout.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ToolsGrid.hover.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ToolsGrid.r8.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ToolsGrid.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ToolsGrid.toolDetails.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ToolsGrid.toolStats.g2b.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/ToolsGrid.toolStats.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/servers/catalog.test.js | PASS 14/14/0/0 | PASS 14/14/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/utils.test.js | PASS 36/36/0/0 | PASS 36/36/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/ToolInventoryNotice.r6b.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/VirtualServerDrawer.connector-members.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/VirtualServersTab.connector-line.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/VirtualServersTab.layout1024.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/VirtualServersTab.r5g1.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/VirtualServersTab.r6b.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/VirtualServersTab.r9.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/VirtualServersTab.test.jsx | PASS 23/23/0/0 | PASS 23/23/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/approvalPolicy.test.js | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/toolLimits.test.js | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/gateway/mcp/virtual/virtualServers.test.js | PASS 19/19/0/0 | PASS 19/19/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentBarRightSection/__tests__/ExperimentBarSummaryRightSection.test.jsx | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentBarRightSection/__tests__/changedConfigItem.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentBarRightSection/__tests__/rerunHere.test.js | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentBarRightSection/__tests__/rerunMenu.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentBarRightSection/__tests__/rerunMenuFE0.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentBarRightSection/__tests__/rerunPlan.infra.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentData/ExperimentDetailDrawer.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentData/__tests__/experimentRowShape.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentData/__tests__/results-status-line-loading.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentData/experiment_rows_read.test.js | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% | dup-ids-numbered |
| frontend/src/sections/experiment-detail/ExperimentData/legacy_experiment_row_read.test.js | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.classification.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.copy.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.deadEnds.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.design.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.fabOnPhone.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.failureMessage.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.hideEmpty.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.names.test.jsx | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.ops.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.round2.test.jsx | PASS 10/10/0/0 | PASS 10/10/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.round3.banner.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.round3.copy.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.round3.states.test.jsx | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.round3.units.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.round4.test.jsx | PASS 16/16/0/0 | PASS 16/16/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.round5.test.jsx | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.round6.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/ExperimentAnalysisView.sharedEvaluations.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/SummaryVerdicts.oneVerdict.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/allRunsModel.pricePrecision.test.js | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/allRunsModel.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/compareWith-g6.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/failsOnCards.nothingCounted.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/failsOnModel.nothingCounted.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/failsOnModel.test.js | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/fr-summary-winner-door.test.jsx | PASS 23/23/0/0 | PASS 23/23/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/sectionSummaries.test.js | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/summary-notices-pickers-format.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/Analysis/__tests__/summaryStyles.contrast.test.js | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/CustomRenderers/ExperimentEvalCellRenderer.test.jsx | PASS 30/30/0/0 | PASS 30/30/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/__tests__/ExperimentSummaryView.ciComment.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/__tests__/ExperimentSummaryView.readRecovery.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/__tests__/ExperimentSummaryView.selectedRuns.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/__tests__/ExperimentSummaryView.winnerRunCount.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/__tests__/RunInCIPanel.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/__tests__/SummaryEvaluators.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/ExperimentSummary/__tests__/chooseWinnerOps-g6.test.js | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/ExperimentBar.phone.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/columnHeader.snakeCase.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/dataGridAgentColumns.snakeCase.test.jsx | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/dataToolbar.snakeCase.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/developExperimentSelect.number.test.jsx | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/eval-version-launch-gates.test.jsx | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/experimentDescription-g6.test.js | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/experimentHeader.phone.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/experimentNotFoundModel.test.js | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/experimentRunHistory.test.jsx | PASS 22/22/0/0 | PASS 22/22/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/failedRowsHttpAcknowledgement.test.jsx | PASS 28/28/0/0 | PASS 28/28/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/individual-summary-choose-winner.test.jsx | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/leaderboardCrumbs.test.jsx | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/linkedRunsHeader.test.jsx | PASS 9/9/0/0 | PASS 9/9/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/perRunHeldHeaderStop.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/r5i-compare-picker-left-out.test.jsx | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/rerun-paused-resume.test.jsx | PASS 21/21/0/0 | PASS 21/21/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/results-owner-doors.test.jsx | PASS 7/7/0/0 | PASS 7/7/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/rowDrawer.snakeCase.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/rowDrawerDiff.snakeCase.test.jsx | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| frontend/src/sections/experiment-detail/__tests__/stop-without-run-control.test.jsx | PASS 16/16/0/0 | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/__tests__/stopAllRunsWithoutRunControl.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/__tests__/stopConfirmRunsEnded.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/__tests__/stopConsistency.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/__tests__/stopDefaultPathRowsInFlight.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/__tests__/stopRequestsBothRunControlStates.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/__tests__/summary.snakeCase.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/__tests__/trace-launch-gates.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/__tests__/w4-header-matrix-scope.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/bannerPair.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/changeOfEntry.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/childCost.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/fixVerdict-w1.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/fixVerdict.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/iterateModel.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/iterateSummary.nothingCounted.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/iterateVerdict.nothingCounted.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/iterate_listed_run.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/iterate_session.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/iteration_support.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/iteration_transport.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/kh-c-PublishAndPin.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/kh-c-publishGate.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/l5-g2-commit-message.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/lineage-ribbon-reads.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/scopeFailed.nothingCounted.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/thenScope.nothingCounted.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/v21-g4-l7c-model.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/v21-g4-unscored-settle.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/v21-g4-version-params.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/iterate/__tests__/v21-iterate-outcome.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/choice-label-matrix.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/headerVerdict.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/matrixCell.nothingCounted.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/matrixGroups.nothingCounted.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/matrixMeasurements.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/matrixModel.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/matrixSuccess.nothingCounted.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/paretoLabels.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/r5a-matrix-empty-gutter.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/r5i-matrix-phone-scroll.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/r5m-experiment-matrix-baseline.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/runFingerprint.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/w11-comparable-runs.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/w11-compare-matrix.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/w11-experiment-matrix.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/w11-matrix-reads.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/w28-matrix-completed.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/matrix/__tests__/w5-matrix-group-by-metadata.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/paths/__tests__/PathsView.notInRelease.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/paths/__tests__/PathsView.release-line-pin.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/paths/__tests__/fixPath.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/paths/__tests__/paths.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/paths/__tests__/stepCompare.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/addColumn.calm.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/addToDatasetCopy.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/agentInputCell.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/agentOutput-react31.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/baseline-counts.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/candidate-match-door-off.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/cellHelpers.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/erroredTries-g6.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/eval-baseline-chips.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/external-run-handoff.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/ho-match-door.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/honest-lines-results-runs-held.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/http-selected-rerun-confirmation.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/itR5G3.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/k4f-b-dialog-error.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/k4f-b-dialog-plan.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/k4f-b-dialog-try.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/k4f-b-dialog.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/l7b-run-lifecycle-sourcelines.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/liveCountShare.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/liveModel.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/m6-resultsCollab.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/metric-display-names.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/oneViewResults.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/pairwise-judge-viewer.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/pairwise-judge.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/pairwise.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/r5l-toolbar-phone-wrap.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-add-to-dataset-outcome.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-aggregates-offered.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-column-sort-and-na-rate.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-delta-sort-request.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-filter-bar.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-filter-expression-request.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-g6.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-movement-filter-request.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-per-try-aggregates.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-review-queue-next-show.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-show-falls-back-without-baseline.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-show-not-offered.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-shows-need-a-baseline.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-sort-fits-view.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-sort-link-offered.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-sort-menu-offered.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-sort-offered.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/results-trace-id-paths.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/resultsModels.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/resultsRollups.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/resultsSimple.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/retestModel.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/rowFailureWords.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/runBar-open-experiment.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/runResultsView-error-fail-closed.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/runResultsView-hide-empty-more.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/runSourceLines.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/selection-bar-assign-not-offered.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/selection-bar-hide-empty-more.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/selection-bar-hide-empty-settles.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/selection-bar-settles.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/shareLink.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/triageRun.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/trialOutcome.wire.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/usePausedResults.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/voiceResults.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/w11-hide-empty-blocked.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/__tests__/zeroStepsChips.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/cellStatus.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/choice-label-cell.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/inputExtraFieldsHover.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/latency-eval-cell.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/rawValue-g6.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/t6-catch-all-sentence.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/t6-eval-error-reason-cell.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/t6-failed-eval-sentence.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/cells/__tests__/w4-data-first-open-cells.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/EvalStepsList.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/ResultCompareTab.trialVerdicts.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/ResultDrawerTabs.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/alignAcross.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/alignSteps.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/artifactsModel.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/choice-label-score-matrix.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/compare-votes-not-available.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/drawerAgentInputs.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/drawerBlankExpected.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/ho-pair-vote.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/ho-preview-field.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/http-row-rerun-confirmation.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/k4f-b-pairwise-blind.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/review-not-available.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/score-card-feedback.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/t6-eval-error-reason-scorecard.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/t6-unexpected-failure-next-step.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/drawer/__tests__/whyLine.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/headers/__tests__/evalVersionDialog.calm.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/headers/__tests__/evalVersionLabels.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/headers/__tests__/evalVersionSources.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/headers/__tests__/l7c-g7-edit-version-text.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/results/headers/__tests__/scoredWithText.test.js | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/traces/__tests__/TracesView.money.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/traces/__tests__/TracesView.route.test.jsx | NOT_RUN | NOT_RUN |  |  |
| frontend/src/sections/experiment-detail/traces/__tests__/w5-c-traces-model.test.js | NOT_RUN | NOT_RUN |  |  |

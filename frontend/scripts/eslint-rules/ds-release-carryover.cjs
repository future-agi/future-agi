// Screens that came to dev with the release/2026-12-11 changes, written before
// the icon, dialog and style checks applied to them. On the release line their
// existing lines sat under the committed baseline (ds-lint-baseline.json); on
// dev every line of these files is new to the changed-lines check, so they are
// listed here until they move to Solar icons and the shared components.
// Remove a file from this list when it is migrated. Do not add new files.
module.exports = [
  "src/sections/gateway/components/frame/GatewayDetailDrawer.jsx",
  "src/sections/gateway/components/GatewayEmptyState.jsx",
  "src/sections/gateway/guardrails/rules/AddCheckDialog.jsx",
  "src/sections/gateway/logs/attempts/AttemptsTimeline.jsx",
  "src/sections/gateway/logs/FilterPanel.jsx",
  "src/sections/gateway/logs/RequestRoutingDetails.jsx",
  "src/sections/gateway/providers/AddProviderDialog.jsx",
  "src/sections/gateway/providers/ByokOverviewStrip.jsx",
  "src/sections/gateway/settings/batch/BatchJobsTab.jsx",
  "src/sections/omega/code/CodeButton.jsx",
  "src/sections/omega/code/CodePanel.jsx",
  "src/sections/omega/code/KeyStrip.jsx",
  "src/sections/omega/deployments/components/ObserveTracingSection.jsx",
  "src/sections/omega/deployments/components/ScalingControlsSection.jsx",
  "src/sections/omega/deployments/detail/DeploymentLiveWorkspace.jsx",
  "src/sections/omega/hub/components/DecisionForm.jsx",
  "src/sections/omega/hub/components/DiffView.jsx",
  "src/sections/omega/hub/components/FileViewer.jsx",
  "src/sections/omega/hub/HubPublishersReviewPage.jsx",
  "src/sections/omega/hub/HubSubmissionsPage.jsx",
  "src/sections/omega/sandboxes/components/CreateRefusalBanner.jsx",
  "src/sections/omega/sandboxes/components/OffActions.jsx",
  "src/sections/omega/sandboxes/components/RecoveryPanel.jsx",
  "src/sections/omega/sandboxes/components/SandboxSdkModal.jsx",
  "src/sections/omega/sandboxes/create/CreateBlockedPanel.jsx",
  "src/sections/omega/sandboxes/create/CreateSandboxDrawer.jsx",
  "src/sections/omega/sandboxes/detail/FileViewer.jsx",
  "src/sections/omega/sandboxes/detail/RunOutput.jsx",
  "src/sections/omega/sandboxes/images/ImageRegistryView.jsx",
  "src/sections/omega/sandboxes/SandboxesListPage.jsx",
  "src/sections/settings/PricingV3/PricingPage.jsx",
  "src/sections/simulate/environments/workspace/BuildStoppedStrip.jsx",
  "src/sections/simulate/environments/workspace/runs/summary/RunsSummary.jsx",
];

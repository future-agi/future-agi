/* eslint-disable react-refresh/only-export-components */
import PropTypes from "prop-types";
import React from "react";
import { Suspense } from "react";
import { Navigate, Outlet, useLocation, useParams } from "react-router-dom";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";

import { AuthGuard } from "src/auth/guard";

import { LoadingScreen, SplashScreen } from "src/components/loading-screen";
import { Events, getPageViewEvent, trackEvent } from "src/utils/Mixpanel";
import HarnessToEnvironment from "../components/harness-to-environment";
import LegacyMetricsRedirect from "../components/legacy_metrics_redirect";
import MetricsGate from "src/sections/derived-metrics/MetricsGate";
import RoleProtection from "../components/role-protection";
import WorkspaceRoleProtection from "../components/workspace-role-protection";
import GatewayNotFound from "src/sections/gateway/components/GatewayNotFound";
import GatewayRedirect from "src/sections/gateway/shell/GatewayRedirect";
import BudgetsTabRedirect from "src/sections/gateway/budgets/BudgetsTabRedirect";
import CapabilitiesRedirect from "src/sections/gateway/shell/CapabilitiesRedirect";
import {
  hiddenPageRedirect,
  isGatewayControlHidden,
  isGatewayPageHidden,
} from "src/sections/gateway/shell/page-status";
import lazyWithRetry from "src/utils/lazyWithRetry";
import CapabilityGate from "src/components/capability-gate";
import { CAPABILITY } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { omegaDashboardRoutes, omegaSettingsRoutes } from "./omega";
import DatasetListPageGate from "./DatasetListPageGate";
import DatasetTabGate from "./DatasetTabGate";
import InsightsHubGate from "src/sections/insights-hub/InsightsHubGate";
import InsightsHubLanding from "src/sections/insights-hub/InsightsHubLanding";
import { HUB_TABS } from "src/sections/insights-hub/insightsHubLinks";
import ObserveToHub from "src/sections/insights-hub/ObserveToHub";

const DashboardLayout = lazyWithRetry(() => import("src/layouts/dashboard"));
const EmptyContent = lazyWithRetry(
  () => import("src/components/empty-content"),
);
const GatewayProvider = lazyWithRetry(() =>
  import("src/sections/gateway/context/GatewayContext").then((m) => ({
    default: m.GatewayProvider,
  })),
);
const GatewayGuard = lazyWithRetry(
  () => import("src/sections/gateway/components/GatewayGuard"),
);
// Lazy load all route components (with retry for chunk errors after deploys)
const DevKeysPage = lazyWithRetry(
  () => import("src/pages/dashboard/keys/dev-keys"),
);
const Develop = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/Develop"),
);
const DevelopDetail = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/DevelopDetail"),
);
const NativeCompareIndexRedirect = lazyWithRetry(
  () => import("./NativeCompareIndexRedirect"),
);
const ExperimentWrapper = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/ExperimentWrapper"),
);
const ExperimentMatrix = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/ExperimentMatrix"),
);
const ExperimentPaths = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/ExperimentPaths"),
);
const DatasetCompare = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/DatasetCompare"),
);
const DatasetReview = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/DatasetReview"),
);
const ExperimentData = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/ExperimentData"),
);
const ExperimentSummary = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/ExperimentSummary"),
);
const ExperimentTraces = lazyWithRetry(
  () => import("src/sections/experiment-detail/traces/ExperimentTraces"),
);
const TaskCompare = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/TaskCompare"),
);
const Leaderboards = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/Leaderboards"),
);
const EditSyntheticDataDrawer = lazyWithRetry(
  () =>
    import(
      "src/sections/develop/AddRowDrawer/EditSyntheticData/EditSyntheticDataDrawer"
    ),
);
const PricingPage = lazyWithRetry(
  () => import("src/pages/dashboard/settings/pricing"),
);
const CheckoutPage = lazyWithRetry(
  () => import("src/pages/dashboard/settings/checkoutPage"),
);
const Success = lazyWithRetry(
  () => import("src/pages/dashboard/settings/Success"),
);
const Cancel = lazyWithRetry(
  () => import("src/pages/dashboard/settings/Cancel"),
);
const AIProviders = lazyWithRetry(
  () => import("src/pages/dashboard/settings/AIProviders"),
);
const IntegrationsPage = lazyWithRetry(
  () => import("src/pages/dashboard/settings/Integrations"),
);
const DeveloperSettingsPage = lazyWithRetry(
  () => import("src/pages/dashboard/settings/Developer"),
);
const MCPServerPage = lazyWithRetry(
  () => import("src/pages/dashboard/settings/MCPServer"),
);
const IntegrationDetailPage = lazyWithRetry(
  () => import("src/sections/settings/integrations/IntegrationDetail"),
);
const SlackForDeploymentsPage = lazyWithRetry(
  () => import("src/sections/settings/integrations/SlackForDeploymentsPage"),
);
const WebhookEndpointPage = lazyWithRetry(
  () =>
    import("src/sections/settings/integrations/webhooks/WebhookEndpointPage"),
);
const ApiKeys = lazyWithRetry(
  () => import("src/pages/dashboard/settings/ApiKeys"),
);
const ComingSoon = lazyWithRetry(
  () => import("src/pages/dashboard/settings/ComingSoon"),
);
const UsageSummary = lazyWithRetry(
  () => import("src/pages/dashboard/settings/UsageSummary/UsageSummary"),
);
const WorkSpaceManagement = lazyWithRetry(
  () =>
    import("src/pages/dashboard/settings/UserManagementV2/WorkSpaceManagement"),
);
const UserManagementV2 = lazyWithRetry(
  () =>
    import("src/pages/dashboard/settings/UserManagementV2/UserManagementV2"),
);
const BillingPageV2 = lazyWithRetry(
  () => import("src/sections/settings/BillingV2/BillingPage"),
);
const HostUpdatesPage = lazyWithRetry(
  () => import("src/sections/settings/Updates/HostUpdatesPage"),
);
const DeploymentHealthPage = lazyWithRetry(
  () => import("src/sections/settings/DeploymentHealth/DeploymentHealthPage"),
);
const LicensePage = lazyWithRetry(
  () => import("src/sections/settings/License/LicensePage"),
);
const ProfileSettings = lazyWithRetry(
  () => import("src/pages/dashboard/settings/ProfileSettings"),
);
const OrgSettings = lazyWithRetry(
  () => import("src/pages/dashboard/settings/OrgSettings"),
);
const SkillsSpendPolicyPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/SkillsSpendPolicyPage"),
);
const SkillsWebhooksPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/SkillsWebhooksPage"),
);
const SkillsWorkspaceLayout = lazyWithRetry(
  () => import("src/sections/skills/components/SkillsWorkspaceLayout"),
);
const ContextLibraryPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/contexts/ContextLibraryPage"),
);
const ContextDetailPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/contexts/ContextDetailPage"),
);
const ContextEditorPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/contexts/ContextEditorPage"),
);
const ContextReviewPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/contexts/ContextReviewPage"),
);
const ContextCampaignPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/contexts/ContextCampaignPage"),
);
const SkillsReviewsPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/SkillsReviewsPage"),
);
const ArchivedSkillsPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/ArchivedSkillsPage"),
);
const SkillsLibraryPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/SkillsLibraryPage"),
);
const SkillDetailPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/SkillDetailPage"),
);
const SkillEditorPage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/SkillEditorPage"),
);
const SkillComparePage = lazyWithRetry(
  () => import("src/pages/dashboard/skills/SkillComparePage"),
);
const Evals = lazyWithRetry(() => import("src/pages/dashboard/evals/Evals"));
const EvalsUsage = lazyWithRetry(
  () => import("src/pages/dashboard/evals/EvalsUsage"),
);
const EvalCreate = lazyWithRetry(
  () => import("src/pages/dashboard/evals/EvalCreate"),
);
const EvalDetail = lazyWithRetry(
  () => import("src/pages/dashboard/evals/EvalDetail"),
);
const EvalGroups = lazyWithRetry(
  () => import("src/pages/dashboard/EvalGroups/EvalGroups.jsx"),
);
const EvalsIndividualGroup = lazyWithRetry(
  () => import("src/pages/dashboard/EvalGroups/EvalsIndividualGroup.jsx"),
);
const GatewayOverview = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayOverview"),
);
const GatewayLogs = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayLogs"),
);
const GatewayAnalytics = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayAnalytics"),
);
const GatewayKeys = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayKeys"),
);
const GatewayProviders = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayProviders"),
);
const GatewayConnectedAccounts = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayConnectedAccounts"),
);
const GatewayGuardrails = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayGuardrails"),
);
const GatewayBudgets = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayBudgets"),
);
const GatewayMonitoring = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayMonitoring"),
);
const GatewaySettings = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewaySettings"),
);
const GatewayWebhooks = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayWebhooks"),
);
const GatewaySessions = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewaySessions"),
);
const GatewayCustomProperties = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayCustomProperties"),
);
const GatewayFallbacks = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayFallbacks"),
);
const GatewayIntegrations = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayIntegrations"),
);
const GatewayManagedMcp = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayManagedMcp"),
);
const GatewayPolicies = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayPolicies"),
);
const GatewayPlayground = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayPlayground"),
);
const GatewayModels = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayModels"),
);
const GatewayCapabilities = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayCapabilities"),
);
const GatewayRuns = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayRuns"),
);
const GatewayRunDetail = lazyWithRetry(
  () => import("src/pages/dashboard/gateway/GatewayRunDetail"),
);
const gatewayPage = (pageId, element) =>
  isGatewayPageHidden(pageId) ? (
    <GatewayRedirect to={hiddenPageRedirect(pageId)} />
  ) : (
    element
  );
const ObserveList = lazyWithRetry(
  () => import("src/pages/dashboard/projects/ObserveList"),
);
const ProjectWrapper = lazyWithRetry(
  () => import("src/pages/dashboard/projects/ProjectWrapper"),
);
const HuggingFacePage = lazyWithRetry(
  () => import("src/pages/dashboard/huggingface/HuggingFace"),
);
const Models = lazyWithRetry(() => import("src/pages/dashboard/models/Models"));
const ModelDetail = lazyWithRetry(
  () => import("src/pages/dashboard/models/ModelDetail"),
);
const Performance = lazyWithRetry(
  () => import("src/pages/dashboard/models/Performance/Performance"),
);
const CustomMetric = lazyWithRetry(
  () => import("src/pages/dashboard/models/CustomMetric/CustomMetric"),
);
const Datasets = lazyWithRetry(
  () => import("src/sections/model/datasets/Datasets"),
);
const DatasetDetail = lazyWithRetry(
  () => import("src/pages/dashboard/models/DatasetDetail"),
);
const OptimizeList = lazyWithRetry(
  () => import("src/sections/model/optimize/OptimizeList"),
);
const OptimizeDetail = lazyWithRetry(
  () => import("src/pages/dashboard/models/OptimizeDetail"),
);
const PerformanceReport = lazyWithRetry(
  () =>
    import("src/pages/dashboard/models/PerformanceReport/PerformanceReport"),
);
const ModeConfig = lazyWithRetry(
  () => import("src/pages/dashboard/models/ModelConfig/ModeConfig"),
);
const DatasetContextProvider = lazyWithRetry(() =>
  import("src/pages/dashboard/models/DatasetContext").then((module) => ({
    default: module.DatasetContextProvider,
  })),
);
const IndividualExperimentWrapper = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/IndividualExperimentWrapper"),
);
const IndividualExperimentData = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/IndividualExperimentData"),
);
const IndividualExperimentSummary = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/IndividualExperimentSummery"),
);
const PreviewScreen = lazyWithRetry(
  () => import("src/sections/develop-detail/AnnotationsTab/PreviewScreen"),
);
const SQLQueryView = lazyWithRetry(
  () => import("src/sections/projects/SQLQuery/SQLQueryView"),
);
const ObserverWrapper = lazyWithRetry(
  () => import("src/pages/dashboard/observe/ObserverWrapper"),
);
const TraceFullPage = lazyWithRetry(
  () => import("src/pages/dashboard/observe/TraceFullPage"),
);
const SessionFullPage = lazyWithRetry(
  () => import("src/pages/dashboard/observe/SessionFullPage"),
);
const VoiceFullPage = lazyWithRetry(
  () => import("src/pages/dashboard/observe/VoiceFullPage"),
);
// const LogsView = lazyWithRetry(
//   () => import("src/sections/projects/LogsView/LogsView"),
// );
const SessionsView = lazyWithRetry(
  () => import("src/sections/projects/SessionsView/Sessions-view"),
);
const InsightsView = lazyWithRetry(
  () => import("src/sections/projects/Insights/InsightsView"),
);
const ScoreAnalyticsView = lazyWithRetry(
  () => import("src/sections/projects/ScoreAnalytics/ScoreAnalyticsView"),
);
const DownloadsView = lazyWithRetry(
  () => import("src/sections/projects/Downloads/DownloadsView"),
);
const AskPage = lazyWithRetry(
  () => import("src/sections/projects/LLMTracing/InstantEval/page/AskPage"),
);
const LLMTracingView = lazyWithRetry(
  () => import("src/sections/projects/LLMTracing/LLMTracingView"),
);
const UserList = lazyWithRetry(
  () => import("src/pages/dashboard/projects/UsersList"),
);
const CrossProjectUserDetailPage = lazyWithRetry(
  () =>
    import(
      "src/sections/projects/UsersView/CrossProjectUserDetailPage/CrossProjectUserDetailPage"
    ),
);

const GetStarted = lazyWithRetry(
  () => import("src/pages/dashboard/get-started/GetStarted"),
);
const ErrorFallbackView = lazyWithRetry(
  () => import("src/sections/error/ErrorFallbackView"),
);
const TasksPage = lazyWithRetry(
  () => import("src/pages/dashboard/tasks/TasksPage"),
);
const TaskCreate = lazyWithRetry(
  () => import("src/pages/dashboard/tasks/TaskCreate"),
);
const TaskDetail = lazyWithRetry(
  () => import("src/pages/dashboard/tasks/TaskDetail"),
);
const UsersView = lazyWithRetry(
  () => import("src/sections/projects/UsersView/UsersView"),
);
const KnowledgeBase = lazyWithRetry(
  () => import("src/pages/dashboard/knowledge-base/KnowledgeBase"),
);
const KnowledgeBaseDetailView = lazyWithRetry(
  () => import("src/pages/dashboard/knowledge-base/KnowledgeBaseDetailView"),
);
const CreateSyntheticData = lazyWithRetry(
  () => import("src/pages/dashboard/Develop/CreateSyntheticData"),
);
// const Workbench = lazyWithRetry(() => import("src/pages/dashboard/workbench/Workbench"));
const PromptDir = lazyWithRetry(
  () => import("src/pages/dashboard/workbench-v2/PromptDir"),
);
const FolderView = lazyWithRetry(
  () => import("src/sections/workbench-v2/FolderView"),
);
const CreatePrompt = lazyWithRetry(
  () => import("src/sections/workbench/createPrompt/CreatePrompt"),
);
const Scenarios = lazyWithRetry(
  () => import("src/pages/dashboard/scenarios/Scenarios"),
);
const CreateScenario = lazyWithRetry(
  () => import("src/pages/dashboard/scenarios/CreateScenario"),
);
const ScenarioDatasetView = lazyWithRetry(
  () => import("src/sections/scenarios/scenario-detail/ScenarioDatasetView"),
);
const AgentDetails = lazyWithRetry(
  () => import("src/pages/dashboard/agent-definitions/AgentDetails"),
);
const CreateNewAgentDefinition = lazyWithRetry(
  () =>
    import("src/pages/dashboard/agent-definitions/CreateNewAgentDefinition"),
);
// const SimulatorAgent = lazyWithRetry(
//   () => import("src/pages/dashboard/simulator-agent/SimulatorAgent"),
// );
const RunTests = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/RunTests"),
);
const SimulateEnvironmentsHome = lazyWithRetry(
  () => import("src/pages/dashboard/simulate/environments/EnvironmentsHome"),
);
const SimulatePrebuiltEnvironments = lazyWithRetry(
  () =>
    import("src/pages/dashboard/simulate/environments/PrebuiltEnvironments"),
);
const SimulateEnvironmentDesign = lazyWithRetry(
  () => import("src/pages/dashboard/simulate/environments/design"),
);
const SimulateEnvHubSubmissionStatus = lazyWithRetry(
  () =>
    import("src/sections/simulate/environments/hub/SubmissionStatusPage"),
);
const SimulateEnvironmentWorkspace = lazyWithRetry(
  () =>
    import("src/pages/dashboard/simulate/environments/EnvironmentWorkspace"),
);
const WorkspaceExecutionDetail = lazyWithRetry(
  () =>
    import(
      "src/sections/simulate/environments/workspace/runs/WorkspaceExecutionDetail"
    ),
);
const WorkspaceRunCompare = lazyWithRetry(
  () =>
    import(
      "src/sections/simulate/environments/workspace/runs/compare/WorkspaceRunCompare"
    ),
);
const SimulateEpochs = lazyWithRetry(
  () => import("src/pages/dashboard/simulate/Epochs"),
);
const SimulateRlTraining = lazyWithRetry(
  () => import("src/pages/dashboard/simulate/RlTraining"),
);
const WorkspaceImprovementDetail = lazyWithRetry(
  () =>
    import(
      "src/sections/simulate/environments/workspace/improvements/WorkspaceImprovementDetail"
    ),
);
const RunTestDetail = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/RunTestDetail"),
);
const TestRuns = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/TestRuns"),
);
const CallLogs = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/CallLogs"),
);
const TestAnalytics = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/TestAnalytics"),
);
const TestExecutionCallDetail = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/TestExecutionCallDetail"),
);
const TestExecutionPerformanceDetail = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/TestExecutionPerformance.jsx"),
);
const TestExecutionAnalyticsDetail = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/TestExecutionAnalytics"),
);
const TestExecutionOptimizationRunsDetail = lazyWithRetry(
  () =>
    import("src/pages/dashboard/run-tests/TestExecutionOptimizationRunsDetail"),
);
const TestDetail = lazyWithRetry(
  () => import("src/sections/test-detail/TestRunDetailView"),
);

const TestExecutionOptimizationDetail = lazyWithRetry(
  () => import("src/pages/dashboard/run-tests/TestExecutionOptimizationDetail"),
);
const TestExecutionOptimizationTrialDetail = lazyWithRetry(
  () =>
    import(
      "src/pages/dashboard/run-tests/TestExecutionOptimizationTrialDetail"
    ),
);

// Add SettingsLayout import at the top
const SettingsLayout = lazyWithRetry(
  () => import("src/pages/dashboard/settings/SettingsLayout"),
);

const AlertMainView = lazyWithRetry(
  () => import("src/sections/alerts/Alerts.jsx"),
);

// Workspace settings pages
const WorkspaceMembers = lazyWithRetry(
  () =>
    import("src/pages/dashboard/settings/WorkspaceSettings/WorkspaceMembers"),
);
const WorkspaceIntegrations = lazyWithRetry(
  () =>
    import(
      "src/pages/dashboard/settings/WorkspaceSettings/WorkspaceIntegrations"
    ),
);
const WorkspaceAIProviders = lazyWithRetry(
  () =>
    import(
      "src/pages/dashboard/settings/WorkspaceSettings/WorkspaceAIProviders"
    ),
);
const WorkspaceGeneral = lazyWithRetry(
  () =>
    import("src/pages/dashboard/settings/WorkspaceSettings/WorkspaceGeneral"),
);
const WorkspaceAuditLog = lazyWithRetry(
  () =>
    import("src/pages/dashboard/settings/WorkspaceSettings/WorkspaceAuditLog"),
);
const FalconAIPage = lazyWithRetry(
  () => import("src/pages/dashboard/falcon-ai/FalconAI"),
);
const ErrorFeed = lazyWithRetry(
  () => import("src/pages/dashboard/error-feed/ErrorFeed"),
);
const ErrorFeedAlerts = lazyWithRetry(
  () => import("src/pages/dashboard/error-feed/ErrorFeedAlerts"),
);
const ErrorFeedDetail = lazyWithRetry(
  () => import("src/pages/dashboard/error-feed/ErrorFeedDetail"),
);
// The Insights hub (behind the insightsHub flag).
const InsightsHubPage = lazyWithRetry(
  () => import("src/sections/insights-hub/InsightsHubPage"),
);
const InsightsHubPickProject = lazyWithRetry(
  () => import("src/sections/insights-hub/PickProject"),
);
// Preserve shared links from the early standalone Topics preview.
function TopicPreviewRedirect() {
  const { observeId, lens, topicId, explanationId } = useParams();
  const { pathname, search, hash, state } = useLocation();
  const hub = paths.dashboard.insightsHub;
  const target = !observeId
    ? hub.root
    : topicId
      ? hub.topic(observeId, lens, topicId)
      : explanationId
        ? hub.why(observeId, explanationId)
        : pathname.replace(/\/$/, "").endsWith("/changes")
          ? hub.whyList(observeId)
          : hub.overview(observeId);
  return (
    <Navigate replace to={{ pathname: target, search, hash }} state={state} />
  );
}

const TopicsOverview = lazyWithRetry(
  () => import("src/sections/topics/explore/TopicsOverview"),
);
const TopicPage = lazyWithRetry(
  () => import("src/sections/topics/explore/TopicPage"),
);
// The change explainer under the hub's Reports (behind the whyExplainer flag).
const WhyPage = lazyWithRetry(() => import("src/sections/topics/why/WhyPage"));
const WhyListPage = lazyWithRetry(
  () => import("src/sections/topics/why/WhyListPage"),
);
const AnnotationLabelsPage = lazyWithRetry(
  () => import("src/pages/dashboard/annotations/labels"),
);
const AnnotationQueuesPage = lazyWithRetry(
  () => import("src/pages/dashboard/annotations/queues"),
);

function LegacyFeedDetailRedirect() {
  const { id } = useParams();
  return <Navigate to={`/dashboard/error-feed/${id}`} replace />;
}
function ModelDetailDefaultRedirect() {
  const { id } = useParams();
  return <Navigate to={`/dashboard/models/${id}/performance`} replace />;
}

// The older usage page of one workspace added up what calls took from a prepaid
// balance. They take nothing from it any more, so it showed 0.
function WorkspaceUsageRedirect() {
  const { search, hash, state } = useLocation();
  return (
    <Navigate
      replace
      to={{ pathname: paths.dashboard.settings.usageSummary, search, hash }}
      state={state}
    />
  );
}

function ConnectorCatalogAlias() {
  const { search, hash, state } = useLocation();
  return (
    <Navigate
      replace
      to={{ pathname: paths.dashboard.gateway.integrations, search, hash }}
      state={state}
    />
  );
}

const MCP_SLUG_TO_HUB = {
  overview: { hub: "mcp", sub: "overview" },
  connect: { hub: "mcp", sub: "overview" },
  servers: { hub: "mcp", sub: "servers" },
  tools: { hub: "mcp", sub: "servers" },
  virtual: { hub: "mcp", sub: "virtual" },
  registry: { hub: "mcp", sub: "registry" },
  resources: { hub: "mcp", sub: "resources" },
  prompts: { hub: "mcp", sub: "resources" },
  playground: { hub: "try", sub: "" },
  guardrails: { hub: "security", sub: "guardrails" },
  approvals: { hub: "security", sub: "approvals" },
  credentials: { hub: "security", sub: "credentials" },
  clients: { hub: "security", sub: "clients" },
  trust: { hub: "security", sub: "trust" },
  calls: { hub: "calls", sub: "" },
};

function LegacyConnectorsRedirect() {
  const { search, hash, state } = useLocation();
  return (
    <Navigate
      to={{ pathname: paths.dashboard.gateway.connectors, search, hash }}
      state={state}
      replace
    />
  );
}

function McpUnifiedHubRedirect() {
  const { tab: pathTab } = useParams();
  const { search, hash, state } = useLocation();
  const params = new URLSearchParams(search);
  const slug = String(pathTab || params.get("tab") || "overview").toLowerCase();
  const target = MCP_SLUG_TO_HUB[slug] || { hub: "mcp", sub: "overview" };
  const requestedSub = params.get("sub");
  const openCallsLog =
    target.hub === "calls" &&
    !target.sub &&
    (requestedSub === "log" ||
      params.has("call") ||
      params.has("server") ||
      params.has("run"));
  const resolvedSub = openCallsLog ? "log" : target.sub;
  params.delete("tab");
  params.set("hub", target.hub);
  if (resolvedSub) params.set("sub", resolvedSub);
  else params.delete("sub");
  return (
    <Navigate
      replace
      to={{
        pathname: paths.dashboard.gateway.integrations,
        search: `?${params.toString()}`,
        hash,
      }}
      state={state}
    />
  );
}

function McpConsoleAlias() {
  return <McpUnifiedHubRedirect />;
}

function GatewayTabRoute({ tabPaths, children }) {
  const { tab } = useParams();
  const location = useLocation();
  const { root: _root, ...tabUrls } = tabPaths;
  if (!Object.prototype.hasOwnProperty.call(tabUrls, tab)) {
    return (
      <Navigate
        to={{
          pathname: Object.values(tabUrls)[0],
          search: location.search,
          hash: location.hash,
        }}
        replace
      />
    );
  }
  return children;
}
GatewayTabRoute.propTypes = {
  tabPaths: PropTypes.objectOf(PropTypes.string).isRequired,
  children: PropTypes.node.isRequired,
};
const gatewayPoliciesPage = (
  <GatewayTabRoute tabPaths={paths.dashboard.gateway.policies}>
    <GatewayPolicies />
  </GatewayTabRoute>
);
const QueueDetailPage = lazyWithRetry(
  () => import("src/pages/dashboard/annotations/queue-detail"),
);
const AnnotateWorkspacePage = lazyWithRetry(
  () => import("src/pages/dashboard/annotations/annotate-workspace"),
);

const MetricsListPage = lazyWithRetry(
  () => import("src/sections/derived-metrics/MetricsListPage"),
);
const MetricDetailPage = lazyWithRetry(
  () => import("src/sections/derived-metrics/MetricDetailPage"),
);
const MetricBuilderPage = lazyWithRetry(
  () => import("src/sections/derived-metrics/MetricBuilderPage"),
);

const DashboardsListView = lazyWithRetry(
  () => import("src/sections/dashboards/DashboardsListView"),
);
const DashboardDetailView = lazyWithRetry(
  () => import("src/sections/dashboards/DashboardDetailView"),
);
const WidgetEditorView = lazyWithRetry(
  () => import("src/sections/dashboards/WidgetEditorView"),
);

// const Agents = lazyWithRetry(() => import("src/sections/agent-playground/Agents"));
// const AgentPlayground = lazyWithRetry(
//   () => import("src/sections/agent-playground/AgentPlayground"),
// );
// const AgentBuilder = lazyWithRetry(
//   () => import("src/sections/agent-playground/AgentBuilder/AgentBuilder"),
// );
// const Overview = lazyWithRetry(
//   () => import("src/sections/agent-playground/Overview/Overview"),
// );
// const Executions = lazyWithRetry(
//   () => import("src/sections/agent-playground/Executions/Executions"),
// );

const Agents = lazyWithRetry(
  () => import("src/sections/agent-playground/Agents"),
);
const AgentsIndexRedirect = lazyWithRetry(
  () => import("src/sections/agent-playground/AgentsIndexRedirect"),
);
const ConnectedAgentsTab = lazyWithRetry(
  () => import("src/sections/agent-playground/ConnectedAgentsTab"),
);
const ConnectAgentPage = lazyWithRetry(
  () => import("src/sections/agent-playground/connect/ConnectAgentPage"),
);
const PlaygroundAgentsTab = lazyWithRetry(
  () => import("src/sections/agent-playground/PlaygroundAgentsTab"),
);
const AgentDetailLayout = lazyWithRetry(
  () =>
    import("src/sections/agent-playground/connected/detail/AgentDetailLayout"),
);
const AgentDetailIndexRedirect = lazyWithRetry(
  () =>
    import(
      "src/sections/agent-playground/connected/detail/AgentDetailIndexRedirect"
    ),
);
const AgentOverviewTab = lazyWithRetry(
  () =>
    import("src/sections/agent-playground/connected/detail/AgentOverviewTab"),
);
const AgentSkillsTab = lazyWithRetry(
  () => import("src/sections/agent-playground/connected/detail/AgentSkillsTab"),
);
const AgentDefinitionTab = lazyWithRetry(
  () =>
    import("src/sections/agent-playground/connected/detail/AgentDefinitionTab"),
);
const AgentVersionsTab = lazyWithRetry(
  () =>
    import("src/sections/agent-playground/connected/detail/AgentVersionsTab"),
);
const AgentEnvironmentsTab = lazyWithRetry(
  () =>
    import(
      "src/sections/agent-playground/connected/detail/AgentEnvironmentsTab"
    ),
);
const AgentEpochsTab = lazyWithRetry(
  () => import("src/sections/agent-playground/connected/detail/AgentEpochsTab"),
);
const AgentConstraintsTab = lazyWithRetry(
  () =>
    import(
      "src/sections/agent-playground/connected/detail/AgentConstraintsTab"
    ),
);
const AgentConnectionsTab = lazyWithRetry(
  () =>
    import(
      "src/sections/agent-playground/connected/detail/AgentConnectionsTab"
    ),
);
const AgentPlayground = lazyWithRetry(
  () => import("src/sections/agent-playground/AgentPlayground"),
);
const AgentBuilder = lazyWithRetry(
  () => import("src/sections/agent-playground/AgentBuilder/AgentBuilder"),
);
const Overview = lazyWithRetry(
  () => import("src/sections/agent-playground/Overview/Overview"),
);
const Executions = lazyWithRetry(
  () => import("src/sections/agent-playground/Executions/Executions"),
);

const DashboardRoutes = () => {
  const location = useLocation();

  React.useEffect(() => {
    const { eventName, extras = {} } = getPageViewEvent(
      location.pathname,
      location.search,
    ) || { eventName: Events.pageView, extras: {} };
    trackEvent(eventName, { path: location.pathname, ...extras });
  }, [location]);

  return (
    <AuthGuard>
      <Suspense fallback={<SplashScreen />}>
        <DashboardLayout>
          <Suspense fallback={<LoadingScreen sx={undefined} />}>
            <Outlet />
          </Suspense>
        </DashboardLayout>
      </Suspense>
    </AuthGuard>
  );
};

function CompareIndexRedirect() {
  return (
    <Suspense fallback={<LoadingScreen />}>
      <NativeCompareIndexRedirect />
    </Suspense>
  );
}

// `whyExplainer`: whether the change explainer routes (the list and one
// explanation) are registered. The Router passes useWhyExplainerRoute();
// with it false (the default) their URLs reach the 404, as before the pages
// existed.
function LegacyPromptAddRedirect() {
  const { id } = useParams();
  return (
    <Navigate
      to={id ? `/dashboard/workbench/create/${id}` : "/dashboard/workbench"}
      replace
    />
  );
}

export const dashboardRoutes = (
  user,
  workspaceRole,
  { isCloud = false, whyExplainer = false, omega } = {},
) => {
  const userOrgRole = user?.organization_role;
  const userDefaultWsRole = user?.default_workspace_role;
  const isOwner = user === null ? true : userOrgRole === "Owner";
  const effectiveWsRole = workspaceRole || userDefaultWsRole;
  const isAdmin =
    userOrgRole === "Admin" || effectiveWsRole === "workspace_admin";
  // Orgs created after the cutoff see only Environments in Simulate; the other
  // Simulate pages are not registered for them, so their URLs reach the 404.
  const restrictSimulateToEnvironments = Boolean(
    user?.restrict_simulate_to_environments,
  );
  const settingsRoute = [
    {
      index: true,
      element: <Navigate to="/dashboard/settings/profile-settings" replace />,
    },
    {
      path: "manage-team",
      element: <Navigate to="/dashboard/settings/user-management" replace />,
    },

    {
      path: "profile-settings",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "Operator",
            "Viewer",
            "workspace_admin",
            "workspace_member",
            "workspace_operator",
            "workspace_viewer",
          ]}
        >
          <ProfileSettings />
        </RoleProtection>
      ),
    },

    // The page owns the strict organization/deployment gate, including direct
    // navigation; workspace-inclusive RoleProtection is not sufficient here.
    { path: "updates", element: <HostUpdatesPage /> },
    {
      path: "deployment-health",
      element: (
        <RoleProtection allowedRoles={["Owner", "Admin"]}>
          <DeploymentHealthPage />
        </RoleProtection>
      ),
    },
    {
      path: "org-settings",
      element: (
        <RoleProtection allowedRoles={["Owner", "Admin"]}>
          <OrgSettings />
        </RoleProtection>
      ),
    },
    {
      path: "audit-log",
      element: (
        <RoleProtection allowedRoles={["Owner", "Admin"]}>
          <WorkspaceAuditLog />
        </RoleProtection>
      ),
    },

    {
      path: "api_keys",
      element: (
        <RoleProtection allowedRoles={["Owner"]}>
          <ApiKeys />
        </RoleProtection>
      ),
    },
    {
      path: "keys",
      element: <Navigate to="/dashboard/keys" replace />,
    },
    {
      path: "usage-summary",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "Operator",
            "Viewer",
            "workspace_admin",
            "workspace_member",
            "workspace_operator",
            "workspace_viewer",
          ]}
        >
          <UsageSummary />
        </RoleProtection>
      ),
    },
    {
      path: "user-management",
      element: (
        <RoleProtection allowedRoles={["Owner", "Admin"]}>
          <UserManagementV2 />
        </RoleProtection>
      ),
    },
    {
      path: "coming-soon",
      element: (
        <RoleProtection allowedRoles={["Owner"]}>
          <ComingSoon />
        </RoleProtection>
      ),
    },
    {
      path: "checkout",
      element: (
        <RoleProtection allowedRoles={["Owner"]}>
          <CheckoutPage />
        </RoleProtection>
      ),
    },
    // {
    //   path: "custom-model",
    //   element: (
    //     <RoleProtection allowedRoles={["Owner"]}>
    //       <UsersCustomModel />
    //     </RoleProtection>
    //   ),
    // },
    {
      path: "ai-providers",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "workspace_admin",
            "workspace_member",
          ]}
        >
          <AIProviders />
        </RoleProtection>
      ),
    },
    {
      path: "integrations",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "workspace_admin",
            "workspace_member",
          ]}
        >
          <IntegrationsPage />
        </RoleProtection>
      ),
    },
    {
      path: "integrations/:connectionId",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "workspace_admin",
            "workspace_member",
          ]}
        >
          <IntegrationDetailPage />
        </RoleProtection>
      ),
    },
    {
      path: "integrations/deployment-slack",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "workspace_admin",
            "workspace_member",
          ]}
        >
          <SlackForDeploymentsPage />
        </RoleProtection>
      ),
    },
    {
      path: "integrations/webhooks/:endpointId",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "workspace_admin",
            "workspace_member",
          ]}
        >
          <WebhookEndpointPage />
        </RoleProtection>
      ),
    },
    {
      path: "developer",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "Operator",
            "Viewer",
            "workspace_admin",
            "workspace_member",
            "workspace_operator",
            "workspace_viewer",
          ]}
        >
          <DeveloperSettingsPage />
        </RoleProtection>
      ),
    },
    {
      path: "mcp-server",
      element: (
        <RoleProtection allowedRoles={["Owner", "Admin"]}>
          <MCPServerPage />
        </RoleProtection>
      ),
    },
    // Legacy settings connector paths redirect to AI Gateway Connectors.
    {
      path: "falcon-ai-connectors",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "workspace_admin",
            "workspace_member",
          ]}
        >
          <LegacyConnectorsRedirect />
        </RoleProtection>
      ),
    },
    {
      path: "connectors",
      element: (
        <RoleProtection
          allowedRoles={[
            "Owner",
            "Admin",
            "Member",
            "workspace_admin",
            "workspace_member",
          ]}
        >
          <LegacyConnectorsRedirect />
        </RoleProtection>
      ),
    },
  ];

  // Billing routes:
  // - Hidden entirely in OSS mode (no billing infrastructure)
  // - In Cloud mode registered for every role: pages that everybody sees link
  //   here, and RoleProtection tells the others whom to ask instead of a 404
  const billingAllowedRoles = ["Owner", "Admin", "workspace_admin"];
  const hasBillingAccess =
    isCloud && (isOwner || billingAllowedRoles.includes(effectiveWsRole));

  if (isCloud) {
    settingsRoute.push(
      ...[
        {
          path: "billing",
          element: (
            <RoleProtection allowedRoles={billingAllowedRoles}>
              <BillingPageV2 />
            </RoleProtection>
          ),
        },
        {
          path: "ee-licenses",
          element: (
            <RoleProtection allowedRoles={billingAllowedRoles}>
              <LicensePage />
            </RoleProtection>
          ),
        },
        {
          path: "pricing",
          element: (
            <RoleProtection allowedRoles={billingAllowedRoles}>
              <PricingPage />
            </RoleProtection>
          ),
        },
        {
          path: "payment-success",
          element: (
            <RoleProtection allowedRoles={["Owner"]}>
              <Success />
            </RoleProtection>
          ),
        },
        {
          path: "payment-cancel",
          element: (
            <RoleProtection allowedRoles={["Owner"]}>
              <Cancel />
            </RoleProtection>
          ),
        },
      ],
    );
  }

  // License management is available on self-hosted (EE) deployments too. The
  // nav shows Settings → License for org admins off-cloud, so the route must
  // register there or it 404s. (billing/pricing above stay cloud-only.)
  const gatewayBillingTarget =
    hasBillingAccess && !isGatewayControlHidden("managedCredits")
      ? paths.dashboard.settings.billing
      : paths.dashboard.gateway.overview;

  const hasLicenseAccess =
    !isCloud && (isOwner || billingAllowedRoles.includes(effectiveWsRole));
  if (hasLicenseAccess) {
    settingsRoute.push({
      path: "ee-licenses",
      element: (
        <RoleProtection allowedRoles={billingAllowedRoles}>
          <LicensePage />
        </RoleProtection>
      ),
    });
  }

  if (user === null || user?.ws_enabled) {
    settingsRoute.push({
      path: "workspace",
      children: [
        {
          index: true,
          element: (
            <RoleProtection allowedRoles={["Owner", "Admin"]}>
              <WorkSpaceManagement />
            </RoleProtection>
          ),
        },
        {
          path: ":workspaceId",
          children: [
            {
              index: true,
              element: <Navigate to="general" replace />,
            },
            {
              path: "general",
              element: (
                <WorkspaceRoleProtection
                  allowedRoles={[
                    "workspace_admin",
                    "workspace_member",
                    "workspace_operator",
                    "workspace_viewer",
                  ]}
                >
                  <WorkspaceGeneral />
                </WorkspaceRoleProtection>
              ),
            },
            {
              path: "usage",
              element: <WorkspaceUsageRedirect />,
            },
            {
              path: "members",
              element: (
                <WorkspaceRoleProtection allowedRoles={["workspace_admin"]}>
                  <WorkspaceMembers />
                </WorkspaceRoleProtection>
              ),
            },
            {
              path: "integrations",
              element: (
                <WorkspaceRoleProtection
                  allowedRoles={["workspace_admin", "workspace_member"]}
                >
                  <WorkspaceIntegrations />
                </WorkspaceRoleProtection>
              ),
            },
            {
              path: "integrations/:connectionId",
              element: (
                <WorkspaceRoleProtection
                  allowedRoles={["workspace_admin", "workspace_member"]}
                >
                  <IntegrationDetailPage />
                </WorkspaceRoleProtection>
              ),
            },
            {
              path: "integrations/webhooks/:endpointId",
              element: (
                <WorkspaceRoleProtection
                  allowedRoles={["workspace_admin", "workspace_member"]}
                >
                  <WebhookEndpointPage />
                </WorkspaceRoleProtection>
              ),
            },
            {
              path: "ai-providers",
              element: (
                <WorkspaceRoleProtection
                  allowedRoles={["workspace_admin", "workspace_member"]}
                >
                  <WorkspaceAIProviders />
                </WorkspaceRoleProtection>
              ),
            },
            {
              path: "audit-log",
              element: (
                <WorkspaceRoleProtection allowedRoles={["workspace_admin"]}>
                  <WorkspaceAuditLog />
                </WorkspaceRoleProtection>
              ),
            },
          ],
        },
      ],
    });
  }

  const dashboardChildren = [
    {
      index: true,
      element: <Navigate to="/dashboard/develop" replace />,
    },
    {
      path: "/dashboard/get-started",
      children: [
        {
          index: true,
          element: <GetStarted />,
        },
      ],
    },
    {
      path: "models",
      children: [
        { element: <Models />, index: true },
        {
          path: ":id",
          element: (
            <DatasetContextProvider>
              <ModelDetail />
            </DatasetContextProvider>
          ),
          children: [
            { index: true, element: <ModelDetailDefaultRedirect /> },
            { path: "performance", element: <Performance /> },
            { path: "custom-metrics", element: <CustomMetric /> },
            {
              path: "datasets",
              children: [
                { index: true, element: <Datasets /> },
                {
                  path: ":dataset",
                  element: <DatasetDetail />,
                },
              ],
            },
            {
              path: "optimize",
              children: [
                { index: true, element: <OptimizeList /> },
                {
                  path: ":optimizeId",
                  element: <OptimizeDetail />,
                },
              ],
            },
            { path: "report", element: <PerformanceReport /> },
            { path: "config", element: <ModeConfig /> },
          ],
        },
      ],
    },

    {
      path: "falcon-ai/:conversationId?",
      element: <FalconAIPage />,
    },
    {
      path: "tasks",
      children: [
        { index: true, element: <TasksPage /> },
        { path: "create", element: <TaskCreate /> },
        { path: ":taskId", element: <TaskDetail /> },
      ],
    },
    {
      path: "users",
      element: <UserList />,
    },
    // {
    //   path: "feed",
    //   element: <TasksPage />,
    // },
    {
      path: "users/:userId",
      element: <CrossProjectUserDetailPage />,
    },
    // {
    //   path: "prototype",
    //   element: <Typography>Coming Soon...</Typography>,
    // },
    {
      path: "annotations",
      children: [
        {
          index: true,
          element: <Navigate to="queues" replace />,
        },
        {
          path: "labels",
          element: <AnnotationLabelsPage />,
        },
        {
          path: "queues",
          element: <AnnotationQueuesPage />,
        },
        {
          path: "queues/:queueId",
          element: <QueueDetailPage />,
        },
        {
          path: "queues/:queueId/annotate",
          element: <AnnotateWorkspacePage />,
        },
      ],
    },
    // {
    //   path: "evaluations",
    //   element: <Evals />,
    // },
    {
      path: "evaluate",
      element: <Navigate to="/dashboard/evaluations" replace />,
    },
    {
      path: "evaluate/*",
      element: <Navigate to="/dashboard/evaluations" replace />,
    },
    {
      path: "evaluations",
      children: [
        {
          element: <Evals />,
          children: [
            {
              index: true,
              element: null,
            },
            {
              path: "create",
              element: <EvalCreate />,
            },
            {
              path: "create/:draftId",
              element: <EvalCreate />,
            },
            {
              path: ":evalId",
              element: <EvalDetail />,
            },
          ],
        },
        {
          path: "usage",
          element: <EvalsUsage />,
        },
        {
          path: "groups",
          element: <EvalGroups />,
        },
        {
          path: "groups/:id", // child of "groups"
          element: <EvalsIndividualGroup />,
        },
      ],
    },
    // {
    //   path: "sync",
    //   element: <SyncData />,
    //   children: [
    //     {
    //       index: true,
    //       element: <Navigate to="/dashboard/sync/connectors" replace />,
    //     },
    //     {
    //       path: "connectors",
    //       children: [
    //         { index: true, element: <ConnectorView /> },
    //         {
    //           path: "big-query",
    //           element: <BigQueryWizard />,
    //         },
    //         {
    //           path: "upload-file",
    //           element: <UploadFileWizard />,
    //         },
    //       ],
    //     },
    //     {
    //       path: "job-status",
    //       element: <JobStatusView />,
    //     },
    //   ],
    // },
    // {
    //   path: "prototype",
    //   element: <ProjectWrapper />,
    //   children: [
    //     {
    //       index: true,
    //       element: <ProjectList />,
    //     },
    //   ],
    // },
    // {
    //   path: "prototype/:projectId",
    //   children: [
    //     {
    //       index: true,
    //       element: <ProjectDetail />,
    //     },
    //     {
    //       path: ":runId",
    //       element: <RunInsidePage />,
    //     },
    //   ],
    // },
    // {
    //   path: "projects",
    //   element: <ProjectWrapper />,
    //   children: [
    //     {
    //       index: true,
    //       element: <Navigate to="/dashboard/projects/experiment" replace />,
    //     },
    //     {
    //       path: "experiment",
    //       element: <ProjectList />,
    //     },
    // {
    //   path: "observe",
    //   element: <ObserveList />,
    // },
    // ],
    // },
    // {
    //   path: "project",
    //   children: [
    //     {
    //       index: true,
    //       element: <Navigate to="/dashboard/projects/experiment" replace />,
    //     },
    //     {
    // path: "runID",
    //       element: <RunInsidePage />,
    //     },
    //     {
    //       path: ":projectId",
    //       element: <ProjectDetail />,
    //     },
    //     {
    //       path: ":projectId/:runId",
    //       element: <RunInsidePage />,
    //     },
    //   ],
    // },
    {
      path: "observe",
      element: <ProjectWrapper />,
      children: [
        {
          index: true,
          element: <ObserveList />,
        },
      ],
    },
    {
      path: "observe/:observeId/trace/:traceId",
      element: <TraceFullPage />,
    },
    {
      path: "observe/:observeId/session/:sessionId",
      element: <SessionFullPage />,
    },
    {
      path: "observe/:observeId/voice/:callId",
      element: <VoiceFullPage />,
    },
    {
      path: "observe/:observeId",
      // With the Insights hub on, its Ask and Insights pages open the hub.
      element: (
        <ObserveToHub>
          <ObserverWrapper />
        </ObserveToHub>
      ),
      children: [
        {
          index: true,
          element: <Navigate to="llm-tracing" replace />,
        },
        // {
        //   path: "logs",
        //   element: <LogsView />,
        // },
        {
          path: "query",
          element: <SQLQueryView />,
        },
        {
          path: "score-analytics",
          element: <ScoreAnalyticsView />,
        },
        {
          path: "downloads",
          element: <DownloadsView />,
        },
        {
          path: "llm-tracing",
          element: <LLMTracingView />,
        },
        {
          path: "voice",
          element: <EmptyContent title="Voice observability coming soon" />,
        },
        {
          path: "sessions",
          element: <SessionsView />,
        },
        {
          path: "users",
          element: <UsersView />,
        },
        // Insights and Instant eval are Enterprise: without the capability
        // (e.g. open source) the route shows the upgrade gate, as Error Feed.
        // With the Insights hub on, both open the project's hub tab instead
        // (ObserveToHub, around this project's routes).
        {
          path: "insights",
          element: (
            <CapabilityGate feature={CAPABILITY.INSIGHTS}>
              <InsightsView />
            </CapabilityGate>
          ),
        },
        // Instant eval: a question answered for every row of a view.
        {
          path: "ask",
          element: (
            <CapabilityGate feature={CAPABILITY.INSTANT_EVAL}>
              <AskPage />
            </CapabilityGate>
          ),
        },
      ],
    },
    {
      path: "develop",
      children: [
        {
          index: true,
          element: (
            <DatasetListPageGate>
              <Develop />
            </DatasetListPageGate>
          ),
        },
        // Synthetic data ships open on self-hosted; cloud plans enforce via
        // the backend capability check. Gate the routes too (not just the
        // AddDatasetDrawer tile) so a deep-link on a deployment/plan without
        // it shows the upgrade screen instead of a page that 402s on generate.
        {
          path: "create-synthetic-dataset",
          element: (
            <CapabilityGate feature={CAPABILITY.SYNTHETIC_DATA}>
              <CreateSyntheticData />
            </CapabilityGate>
          ),
        },
        {
          path: "edit-synthetic-dataset/:dataset",
          element: (
            <CapabilityGate feature={CAPABILITY.SYNTHETIC_DATA}>
              <EditSyntheticDataDrawer />
            </CapabilityGate>
          ),
        },

        {
          path: ":dataset/compare/tasks",
          element: <TaskCompare />,
        },
        {
          path: ":dataset/compare",
          element: <DatasetCompare />,
          children: [
            { index: true, element: <CompareIndexRedirect /> },
            { path: "data", element: null },
            { path: "matrix", element: null },
            { path: "paths", element: null },
            { path: "summary", element: null },
          ],
        },
        // Keep the deep-link routes ahead of the dataset wildcard. When the
        // launch surface is off, redirect at the route boundary so the page
        // never mounts and cannot start Leaderboards queries.
        {
          path: "leaderboards",
          element: isSurfaceShown("exp.leaderboards") ? (
            <Leaderboards />
          ) : (
            <Navigate to="/404" replace />
          ),
        },
        {
          path: "leaderboards/:leaderboardId",
          element: isSurfaceShown("exp.leaderboards") ? (
            <Leaderboards />
          ) : (
            <Navigate to="/404" replace />
          ),
        },
        {
          path: ":dataset/review/:queueId",
          element: <DatasetReview />,
        },
        {
          path: ":dataset",
          element: (
            <DatasetTabGate>
              <DevelopDetail />
            </DatasetTabGate>
          ),
          children: [
            {
              path: "preview/:id",
              element: <PreviewScreen />,
            },
          ],
        },
        {
          path: "experiment/:experimentId",
          element: <ExperimentWrapper />,
          children: [
            {
              index: true,
              element: <Navigate to="data" replace />,
            },
            {
              path: "data",
              element: <ExperimentData />,
            },
            {
              path: "matrix",
              element: <ExperimentMatrix />,
            },
            {
              path: "paths",
              element: <ExperimentPaths />,
            },
            {
              path: "summary",
              element: <ExperimentSummary />,
            },
            {
              path: "traces",
              element: <ExperimentTraces />,
            },
          ],
        },
        {
          path: "individual-experiment/:individualExperimentId",
          element: <IndividualExperimentWrapper />,
          children: [
            {
              index: true,
              element: <Navigate to="data" replace />,
            },
            {
              path: "data",
              element: <IndividualExperimentData />,
            },
            {
              path: "summary",
              element: <IndividualExperimentSummary />,
            },
          ],
        },
      ],
    },
    {
      path: "knowledge-base",
      element: <Navigate to="/dashboard/knowledge" replace />,
    },
    {
      path: "knowledge-base/*",
      element: <Navigate to="/dashboard/knowledge" replace />,
    },
    {
      path: "knowledge",
      children: [
        {
          index: true,
          element: <KnowledgeBase />,
        },
        {
          path: ":knowledgeId",
          element: <KnowledgeBaseDetailView />,
        },
      ],
    },
    {
      path: "prompt",
      children: [
        {
          index: true,
          element: <Navigate to="/dashboard/workbench" replace />,
        },
        {
          path: "add/:id",
          element: <LegacyPromptAddRedirect />,
        },
      ],
    },
    {
      path: "skills",
      element: <SkillsWorkspaceLayout />,
      children: [
        { index: true, element: <SkillsLibraryPage /> },
        { path: "new", element: <SkillsLibraryPage /> },
        { path: "contexts", element: <ContextLibraryPage /> },
        { path: "contexts/rollouts", element: <ContextCampaignPage /> },
        {
          path: "contexts/rollouts/:campaignId",
          element: <ContextCampaignPage />,
        },
        { path: "contexts/:contextId/review", element: <ContextReviewPage /> },
        { path: "contexts/:contextId/edit", element: <ContextEditorPage /> },
        { path: "contexts/:contextId", element: <ContextDetailPage /> },
        { path: "reviews", element: <SkillsReviewsPage /> },
        { path: "archived", element: <ArchivedSkillsPage /> },
        { path: "allowance", element: <SkillsSpendPolicyPage /> },
        { path: "webhooks", element: <SkillsWebhooksPage /> },
        { path: ":skillId", element: <SkillDetailPage /> },
        { path: ":skillId/edit", element: <SkillEditorPage /> },
        { path: ":skillId/compare", element: <SkillComparePage /> },
      ],
    },
    {
      path: "workbench",
      children: [
        {
          element: <PromptDir />, // 👈 wrapper (with sidebar)
          children: [
            {
              index: true,
              element: <Navigate to={"all"} replace />,
            },
            {
              path: ":folder",
              element: <FolderView />,
            },
          ],
        },
        {
          path: "create/:id",
          element: <CreatePrompt />,
        },
      ],
    },
    {
      path: "agents",
      children: [
        {
          element: <Agents />,
          children: [
            { index: true, element: <AgentsIndexRedirect /> },
            { path: "connected", element: <ConnectedAgentsTab /> },
            { path: "playground", element: <PlaygroundAgentsTab /> },
          ],
        },
        { path: "connect", element: <ConnectAgentPage /> },
        {
          path: "connected/:agentId",
          element: <AgentDetailLayout />,
          children: [
            { index: true, element: <AgentDetailIndexRedirect /> },
            { path: "overview", element: <AgentOverviewTab /> },
            { path: "skills", element: <AgentSkillsTab /> },
            { path: "definition", element: <AgentDefinitionTab /> },
            {
              path: "values",
              element: <Navigate to="../definition" replace />,
            },
            { path: "versions", element: <AgentVersionsTab /> },
            { path: "environments", element: <AgentEnvironmentsTab /> },
            {
              path: "epochs",
              element: (
                <CapabilityGate
                  feature={CAPABILITY.FIX_MY_AGENT}
                  label="Epochs"
                >
                  <AgentEpochsTab />
                </CapabilityGate>
              ),
            },
            {
              path: "constraints",
              element: (
                <CapabilityGate
                  feature={CAPABILITY.FIX_MY_AGENT}
                  label="Constraints"
                >
                  <AgentConstraintsTab />
                </CapabilityGate>
              ),
            },
            { path: "connections", element: <AgentConnectionsTab /> },
          ],
        },
        {
          path: "playground/:agentId",
          element: <AgentPlayground />,
          children: [
            {
              index: true,
              element: <Navigate to="build" replace />,
            },
            {
              path: "build",
              element: <AgentBuilder />,
            },
            {
              path: "changelog",
              element: <Overview />,
            },
            {
              path: "executions",
              element: <Executions />,
            },
          ],
        },
      ],
    },
    {
      path: "alerts",
      element: <AlertMainView />,
    },
    {
      path: "feed",
      children: [
        {
          index: true,
          element: <Navigate to="/dashboard/error-feed" replace />,
        },
        {
          path: ":id",
          element: <LegacyFeedDetailRedirect />,
        },
      ],
    },
    {
      path: "error-feed",
      children: [
        {
          index: true,
          element: (
            <CapabilityGate feature={CAPABILITY.ERROR_FEED}>
              <ErrorFeed />
            </CapabilityGate>
          ),
        },
        {
          path: "alerts",
          element: (
            <CapabilityGate feature={CAPABILITY.ERROR_FEED}>
              <ErrorFeedAlerts />
            </CapabilityGate>
          ),
        },
        {
          path: ":id",
          element: (
            <CapabilityGate feature={CAPABILITY.ERROR_FEED}>
              <ErrorFeedDetail />
            </CapabilityGate>
          ),
        },
      ],
    },
    ...[
      "topics",
      "topics/:observeId",
      "topics/:observeId/topic/:lens/:topicId",
      "topics/:observeId/changes",
      "topics/:observeId/changes/:explanationId",
    ].map((path) => ({ path, element: <TopicPreviewRedirect /> })),
    // The Insights hub: Topics, Ask and Reports for any
    // project. With the insightsHub flag off every path here opens Observe.
    // The tabs mount the same pages, in the same gates, as the Observe routes.
    {
      path: "insights",
      element: <InsightsHubGate />,
      children: [
        { index: true, element: <InsightsHubLanding /> },
        // Topics needs the topicsTab flag too (PickProject, InsightsHubPage).
        {
          path: HUB_TABS.TOPICS,
          element: <InsightsHubPickProject tab={HUB_TABS.TOPICS} />,
        },
        {
          path: HUB_TABS.ASK,
          element: <InsightsHubPickProject tab={HUB_TABS.ASK} />,
        },
        {
          path: HUB_TABS.REPORTS,
          element: <InsightsHubPickProject tab={HUB_TABS.REPORTS} />,
        },
        {
          path: ":observeId",
          element: <InsightsHubPage />,
          children: [
            {
              path: HUB_TABS.TOPICS,
              element: (
                <CapabilityGate feature={CAPABILITY.INSIGHTS} preview="topics">
                  <TopicsOverview />
                </CapabilityGate>
              ),
            },
            {
              path: `${HUB_TABS.TOPICS}/:lens/:topicId`,
              element: (
                <CapabilityGate feature={CAPABILITY.INSIGHTS} preview="topics">
                  <TopicPage />
                </CapabilityGate>
              ),
            },
            {
              path: HUB_TABS.ASK,
              element: (
                <CapabilityGate feature={CAPABILITY.INSTANT_EVAL}>
                  <AskPage />
                </CapabilityGate>
              ),
            },
            {
              path: HUB_TABS.REPORTS,
              element: (
                <CapabilityGate feature={CAPABILITY.INSIGHTS}>
                  <InsightsView />
                </CapabilityGate>
              ),
            },
            // The saved change explanations and each one, pages of Reports
            // in the same Insights gate.
            ...(whyExplainer
              ? [
                  {
                    path: `${HUB_TABS.REPORTS}/why`,
                    element: (
                      <CapabilityGate feature={CAPABILITY.INSIGHTS}>
                        <WhyListPage />
                      </CapabilityGate>
                    ),
                  },
                  {
                    path: `${HUB_TABS.REPORTS}/why/:explanationId`,
                    element: (
                      <CapabilityGate feature={CAPABILITY.INSIGHTS}>
                        <WhyPage />
                      </CapabilityGate>
                    ),
                  },
                ]
              : []),
          ],
        },
      ],
    },
    {
      path: "huggingface",
      element: <HuggingFacePage />,
    },
    {
      path: "loremipsum",
      element: <ErrorFallbackView />,
    },
    {
      path: "simulate",
      children: [
        {
          index: true,
          element: (
            <Navigate to={paths.dashboard.simulate.environments.root} replace />
          ),
        },
        {
          path: "environments",
          element: <SimulateEnvironmentsHome />,
        },
        {
          path: "environments/templates",
          element: <SimulatePrebuiltEnvironments />,
        },
        {
          path: "improvements",
          element: (
            <CapabilityGate feature={CAPABILITY.FIX_MY_AGENT} label="Epochs">
              <SimulateEpochs />
            </CapabilityGate>
          ),
        },
        // No capability of its own: shown wherever Environment is.
        { path: "rl-training", element: <SimulateRlTraining /> },
        {
          // Build is no longer a page of its own — the source panels create the
          // job and route straight to the workspace, which hosts the build. An
          // old /build link lands back on the Build entry tab.
          path: "environments/build",
          element: (
            <Navigate
              to={`${paths.dashboard.simulate.environments.root}?tab=build`}
              replace
            />
          ),
        },
        {
          path: "environments/design/:draftId",
          element: <SimulateEnvironmentDesign />,
        },
        {
          path: "environments/submissions/:id",
          element: <SimulateEnvHubSubmissionStatus />,
        },
        {
          path: "environments/:envId",
          element: <SimulateEnvironmentWorkspace />,
          children: [
            {
              path: "improvements/:fixId",
              element: (
                <CapabilityGate
                  feature={CAPABILITY.FIX_MY_AGENT}
                  label="Epochs"
                >
                  <WorkspaceImprovementDetail />
                </CapabilityGate>
              ),
            },
            { path: "compare", element: <WorkspaceRunCompare /> },
            {
              path: "runs/:testId/:executionId",
              element: <WorkspaceExecutionDetail />,
              children: [
                {
                  index: true,
                  element: <Navigate to="call-details" replace />,
                },
                {
                  path: "call-details",
                  element: <TestExecutionCallDetail />,
                },
                {
                  path: "performance",
                  element: <TestExecutionPerformanceDetail />,
                },
                {
                  path: "analytics",
                  element: <TestExecutionAnalyticsDetail />,
                },
                {
                  path: "optimization_runs",
                  element: <TestExecutionOptimizationRunsDetail />,
                },
              ],
            },
          ],
        },
        {
          // The harness pages were the first version of Environments.
          path: "harness",
          children: [
            {
              index: true,
              element: (
                <Navigate
                  to={paths.dashboard.simulate.environments.root}
                  replace
                />
              ),
            },
            {
              path: "new",
              element: (
                <Navigate
                  to={`${paths.dashboard.simulate.environments.root}?tab=build`}
                  replace
                />
              ),
            },
            { path: ":jobId", element: <HarnessToEnvironment /> },
            {
              path: "*",
              element: (
                <Navigate
                  to={paths.dashboard.simulate.environments.root}
                  replace
                />
              ),
            },
          ],
        },
        {
          path: "simulator-agent",
          element: (
            <Navigate to={paths.dashboard.simulate.environments.root} replace />
          ),
        },
        // Agent Definition is retiring: its old list link opens Connected
        // agents. The agent and version pages under it still work.
        {
          path: "agent-definitions",
          element: <Navigate to={CONNECTED_AGENTS_PATH} replace />,
        },
        // Personas is a tab on Environments.
        {
          path: "personas",
          element: (
            <Navigate
              to={`${paths.dashboard.simulate.environments.root}?tab=personas`}
              replace
            />
          ),
        },
        ...(restrictSimulateToEnvironments
          ? []
          : [
              {
                path: "agent-definitions/create-new-agent-definition",
                element: <CreateNewAgentDefinition />,
              },
              {
                path: "agent-definitions/:agentDefinitionId",
                element: <AgentDetails />,
              },
              {
                path: "scenarios",
                children: [
                  {
                    index: true,
                    element: <Scenarios />,
                  },
                  {
                    path: "create",
                    element: <CreateScenario />,
                  },
                ],
              },
              {
                path: "scenarios/:scenarioId",
                element: <ScenarioDatasetView />,
              },
              {
                path: "test",
                element: <RunTests />,
              },
              {
                path: "test/:testId",
                element: <RunTestDetail />,

                children: [
                  {
                    index: true,
                    element: <Navigate to="runs" replace />,
                  },
                  {
                    path: "runs",
                    element: <TestRuns />,
                  },
                  {
                    path: "call-logs",
                    element: <CallLogs />,
                  },
                  {
                    path: "analytics",
                    element: <TestAnalytics />,
                  },
                ],
              },
              {
                path: "test/:testId/:executionId",
                element: <TestDetail />,
                children: [
                  {
                    index: true,
                    element: <Navigate to="call-details" replace />,
                  },
                  {
                    path: "call-details",
                    element: <TestExecutionCallDetail />,
                  },
                  {
                    path: "performance",
                    element: <TestExecutionPerformanceDetail />,
                  },
                  {
                    path: "analytics",
                    element: <TestExecutionAnalyticsDetail />,
                  },
                  {
                    path: "optimization_runs",
                    element: <TestExecutionOptimizationRunsDetail />,
                  },
                ],
              },
              {
                path: "test/:testId/:executionId/:optimizationId",
                element: <TestExecutionOptimizationDetail />,
              },
              {
                path: "test/:testId/:executionId/:optimizationId/:trialId",
                element: <TestExecutionOptimizationTrialDetail />,
              },
            ]),
      ],
    },
    {
      path: "settings",
      element: <SettingsLayout />,
      children: [...settingsRoute, ...omegaSettingsRoutes(omega)],
    },
    ...omegaDashboardRoutes(omega),
    {
      path: "gateway",
      element: <GatewayProvider />,
      children: [
        {
          path: "billing",
          element: <GatewayRedirect to={gatewayBillingTarget} />,
        },
        {
          path: "billing/*",
          element: <GatewayRedirect to={gatewayBillingTarget} />,
        },
        { path: "playground", element: <GatewayPlayground /> },
        {
          element: (
            <GatewayGuard>
              <Outlet />
            </GatewayGuard>
          ),
          children: [
            { index: true, element: <GatewayOverview /> },
            {
              path: "overview",
              element: <Navigate to={paths.dashboard.gateway.root} replace />,
            },
            { path: "models", element: <GatewayModels /> },
            { path: "models/auto", element: <GatewayModels /> },
            { path: "models/catalog", element: <GatewayModels /> },
            { path: "models/your", element: <GatewayModels /> },
            { path: "models/:id", element: <GatewayModels /> },
            { path: "models/:provider/:model", element: <GatewayModels /> },
            {
              path: "capabilities",
              element: isGatewayPageHidden("capabilities") ? (
                <CapabilitiesRedirect />
              ) : (
                <GatewayCapabilities />
              ),
            },
            { path: "keys", element: <GatewayKeys /> },
            { path: "providers", element: <GatewayProviders /> },
            { path: "providers/:tab", element: <GatewayProviders /> },
            { path: "accounts", element: <GatewayConnectedAccounts /> },
            { path: "connectors", element: <GatewayIntegrations /> },
            { path: "connectors/:appId", element: <GatewayManagedMcp /> },
            { path: "integrations", element: <ConnectorCatalogAlias /> },
            { path: "guardrails", element: <GatewayGuardrails /> },
            { path: "guardrails/:tab", element: <GatewayGuardrails /> },
            { path: "budgets", element: <GatewayBudgets /> },
            { path: "budgets/:tab", element: <BudgetsTabRedirect /> },
            { path: "monitoring", element: <GatewayMonitoring /> },
            { path: "monitoring/:tab", element: <GatewayMonitoring /> },
            { path: "logs", element: <GatewayLogs /> },
            { path: "analytics", element: <GatewayAnalytics /> },
            { path: "analytics/:tab", element: <GatewayAnalytics /> },
            { path: "webhooks", element: <GatewayWebhooks /> },
            { path: "webhooks/:tab", element: <GatewayWebhooks /> },
            { path: "sessions", element: <GatewaySessions /> },
            { path: "runs", element: gatewayPage("runs", <GatewayRuns />) },
            {
              path: "runs/:runId",
              element: gatewayPage("runs", <GatewayRunDetail />),
            },
            { path: "custom-properties", element: <GatewayCustomProperties /> },
            { path: "fallbacks", element: <GatewayFallbacks /> },
            {
              path: "policies",
              element: gatewayPage("policies", gatewayPoliciesPage),
            },
            {
              path: "policies/:tab",
              element: gatewayPage("policies", gatewayPoliciesPage),
            },
            {
              path: "mcp",
              element: gatewayPage("mcp", <McpUnifiedHubRedirect />),
            },
            {
              path: "mcp-tools",
              element: <McpUnifiedHubRedirect />,
            },
            {
              path: "mcp/:tab",
              element: gatewayPage("mcp", <McpUnifiedHubRedirect />),
            },
            // { path: "experiments", element: <GatewayExperiments /> },
            // {
            //   path: "experiments/:experimentId",
            //   element: <GatewayExperiments />,
            // },
            { path: "settings", element: <GatewaySettings /> },
            { path: "settings/:tab", element: <GatewaySettings /> },
          ],
        },
        { path: "*", element: <GatewayNotFound /> },
      ],
    },
    {
      path: "metrics",
      element: (
        <MetricsGate>
          <Outlet />
        </MetricsGate>
      ),
      children: [
        { index: true, element: <MetricsListPage /> },
        { path: "new", element: <MetricBuilderPage /> },
        { path: ":metricId", element: <MetricDetailPage /> },
        { path: ":metricId/edit", element: <MetricBuilderPage /> },
      ],
    },
    {
      path: "derived-metrics/*",
      element: (
        <MetricsGate>
          <LegacyMetricsRedirect />
        </MetricsGate>
      ),
    },
    {
      path: "dashboards",
      element: <DashboardsListView />,
    },
    {
      path: "dashboards/:dashboardId",
      element: <DashboardDetailView />,
    },
    {
      path: "dashboards/:dashboardId/widget/:widgetId",
      element: <WidgetEditorView />,
    },
  ];

  if (isOwner || isAdmin) {
    dashboardChildren.push({
      path: "keys",
      element: <DevKeysPage />,
    });
  }
  dashboardChildren.push(
    {
      path: "connectors",
      element: <ConnectorCatalogAlias />,
    },
    {
      path: "mcp",
      element: <McpConsoleAlias />,
    },
  );

  return [
    {
      path: "dashboard",
      element: <DashboardRoutes />,
      children: dashboardChildren,
    },
  ];
};

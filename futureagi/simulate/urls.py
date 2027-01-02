from django.urls import include, path
from rest_framework.routers import DefaultRouter

from simulate.rl_root_urls import build_rl_urlpatterns
from simulate.views.agent_fix import (
    AgentFixEngineViewSet,
    AgentFixModelView,
    AgentFixRunViewSet,
)
from simulate.views.agent_fix_issue import AgentFixIssueJobViewSet
from simulate.views.agent_prompt_optimiser import AgentPromptOptimiserRunViewSet
from simulate.views.call_transcript import (
    CallBranchAnalysisView,
    CallTranscriptView,
    TestExecutionTranscriptsView,
)
from simulate.views.chat_simulation import (
    ChatSDKCodeView,
    ChatSendMessageView,
    RunTestChatExecutionView,
    RunTestNameView,
    TestExecutionChatBatchView,
)
from simulate.views.debug_analysis import TestExecutionDebugAnalysisView
from simulate.views.env_hub import (
    EnvHubEnvironmentForkView,
    EnvHubEnvironmentModerateView,
    EnvHubEnvironmentPullView,
    EnvHubEvidenceView,
    EnvHubPublicEnvironmentDetailView,
    EnvHubPublicEnvironmentListView,
    EnvHubPublicEnvironmentReplaysView,
    EnvHubPublicEnvironmentTasksView,
    EnvHubPublisherClaimView,
    EnvHubSubmissionDetailView,
    EnvHubSubmissionReviewView,
    EnvHubSubmissionView,
)
from simulate.views.harness_named_suites import HarnessNamedSuiteViewSet
from simulate.views.harness_quality_review import (
    HarnessScenarioQualityReviewBulkView,
    HarnessScenarioQualityReviewView,
)
from simulate.views.harness_release_publishing import (
    HarnessReleasePublishingViewSet,
)
from simulate.views.harness_scenario_tags import HarnessScenarioTagViewSet
from simulate.views.preview_pagination import (
    RunTestPreviewExecutionsView,
    TestExecutionPreviewCallsView,
)
from simulate.views.prompt_simulation import (
    ExecutePromptSimulationView,
    PromptSimulationDetailView,
    PromptSimulationListCreateView,
    PromptSimulationScenariosView,
)
from simulate.views.reading_model import AgentReadingModelView
from simulate.views.rl_front_door import (
    HarnessCorporaView,
    ReadyRlAccessView,
    RlAccessView,
)
from simulate.views.rl_ui import (
    RlUiAttemptDetailView,
    RlUiAttemptLogView,
    RlUiAttemptsView,
    RlUiCompareView,
    RlUiHeldOutDetailView,
    RlUiHeldOutView,
    RlUiLocksView,
    RlUiPassRulesView,
    RlUiRunDetailView,
    RlUiRunLogsView,
    RlUiRunsView,
    RlUiScenariosView,
    RlUiSupportView,
    RlUiWorkspaceRunsDeleteView,
    RlUiWorkspaceRunsView,
)
from simulate.views.run_calibration import (
    RunGraderAgreementView,
    RunGraderRegradeView,
    RunVerdictOverrideView,
)
from simulate.views.run_test import (
    AddEvalConfigView,
    AllActiveTestsView,
    CallExecutionAPIView,
    CallExecutionDeleteView,
    CallExecutionDetailView,
    CallExecutionErrorLocalizerTasksView,
    CallExecutionLogsView,
    CallExecutionRerunView,
    CSVExportView,
    DeleteEvalConfigView,
    ExecutionStatusOnlyView,
    GetEvalConfigStructureView,
    PerformanceSummaryView,
    RunNewEvalsOnTestExecutionView,
    RunTestAnalyticsView,
    RunTestAPIView,
    RunTestCallExecutionsView,
    RunTestComponentsUpdateView,
    RunTestDeleteView,
    RunTestEvalExplanationSummaryRefreshView,
    RunTestEvalExplanationSummaryView,
    RunTestEvalSummaryComparisonView,
    RunTestEvalSummaryView,
    RunTestExecutionsView,
    RunTestExecutionView,
    RunTestKPIsView,
    RunTestScenariosView,
    TestExecutionAnalyticsView,
    TestExecutionAPIView,
    TestExecutionBulkDeleteView,
    TestExecutionCancelView,
    TestExecutionColumnOrderView,
    TestExecutionDeleteView,
    TestExecutionDetailView,
    TestExecutionOptimiserAnalysisRefreshView,
    TestExecutionOptimiserAnalysisView,
    TestExecutionRerunView,
    TestExecutionStatusView,
    UpdateEvalConfigView,
)
from simulate.views.session_comparison_chat_sim import SessionComparisonChatSimView
from simulate.views.suite_schedules import (
    suite_schedule_collection,
    suite_schedule_detail,
    suite_schedule_history,
    suite_schedule_pause,
    suite_schedule_resume,
)
from tracer.views.run_insights import (
    RunInsightAskView,
    RunInsightConfigDetailView,
    RunInsightConfigsView,
    RunInsightEstimateView,
    RunInsightPreviewView,
    RunInsightRunDetailView,
    RunInsightRunsView,
    RunInsightUnitsView,
)

from .views import (
    AddScenarioColumnsView,
    AddScenarioRowsView,
    AgentDefinitionDetailView,
    AgentDefinitionOperationsViewSet,
    AgentDefinitionView,
    AgentRunsView,
    CreateAgentDefinitionView,
    CreateRunTestView,
    CreateScenarioView,
    CreateSimulatorAgentView,
    DeleteAgentDefinitionView,
    DeleteScenarioView,
    DeleteSimulatorAgentView,
    EditAgentDefinitionView,
    EditScenarioView,
    EditSimulatorAgentView,
    RunTestDetailView,
    RunTestListView,
    ScenarioDetailView,
    ScenarioMultiDatasetColumnsView,
    ScenariosListView,
    SimulatorAgentDetailView,
    SimulatorAgentListView,
)
from .views.agent_code import (
    AgentCodeChangesView,
    AgentCodeCompareView,
    AgentCodeFileView,
    AgentCodePatchesView,
    AgentCodeTreeView,
)
from .views.agent_connect import (
    AgentConnectAvailabilityView,
    AgentConnectView,
    AgentFoundCheckView,
    AgentScanDetailView,
    AgentScanStopView,
    AgentScanView,
    ConnectedAgentView,
)
from .views.agent_setup import StoredAgentView
from .views.agent_tracing_pr import AgentTracingPullRequestView
from .views.agent_version import (
    ActivateAgentVersionView,
    AgentVersionCallExecutionView,
    AgentVersionDetailView,
    AgentVersionEvalSummaryView,
    AgentVersionListView,
    CreateAgentVersionView,
    RestoreAgentVersionView,
)
from .views.agent_version_diff import (
    AgentVersionChangelogView,
    AgentVersionDiffView,
)
from .views.agent_versions import (
    AgentBuildPreflightView,
    AgentVersionChangeView,
    AgentVersionCompatibilityView,
    AgentVersionDiscardView,
    AgentVersionProductionView,
    AgentVersionRetryView,
    AgentVersionValuesView,
    RemovedAgentVersionDeleteView,
)
from .views.alk_simulate_ingestion import ALKSimulateIngestionViewSet
from .views.certification import CertificationCampaignViewSet
from .views.harness_benchmark import HarnessBenchmarkViewSet
from .views.harness_environment import HarnessEnvironmentViewSet
from .views.harness_github_webhook import HarnessGitHubWebhookView
from .views.harness_image_world import HarnessImageWorldViewSet
from .views.harness_job import HarnessJobViewSet
from .views.harness_release import (
    HarnessAdaptationViewSet,
    HarnessDesignViewSet,
    HarnessHostedAgentViewSet,
    HarnessReleaseViewSet,
)
from .views.harness_source_review import HarnessSourceReviewViewSet
from .views.hosted_harness import (
    HostedHarnessAttemptViewSet,
    HostedHarnessIngressProxyView,
)
from .views.hosted_harness_conversation import HostedHarnessConversationViewSet
from .views.livekit_api import (
    CallConfigView,
    CallExecutionUpdateView,
    LiveCallListenerTokenView,
    LiveKitWebhookView,
    PhoneResolutionView,
    TemporalSignalView,
    TranscriptsView,
    ValidateLiveKitCredentialsView,
)
from .views.persona import PersonaDuplicateView, PersonaViewSet
from .views.run_asks import (
    RunAskCheckView,
    RunAskDetailView,
    RunAskEvaluationsView,
    RunAskStopView,
    RunAsksView,
)
from .views.run_live import (
    RunCostView,
    RunLiveEventsView,
    RunLiveSnapshotView,
    RunLiveTrialView,
    RunResumePlanView,
    RunShareView,
    SharedRunReportView,
    SimulationRunGroupDetailView,
    SimulationRunGroupListCreateView,
)
from .views.run_policy import SimulationRunPolicyView
from .views.run_results_v3 import (
    CallExecutionV3DetailView,
    CallExecutionV3WorkersView,
    RunAnalyticsV3View,
    RunCallsV3View,
    RunExportV3View,
    RunReliabilityV3View,
    RunTracesV3View,
    RunTrialRoutesV3View,
)
from .views.sandbox_logs import (
    AgentScanLogsView,
    AgentVersionPreflightLogsView,
    CallSandboxLogsV3View,
    RunSandboxLogsV3View,
)
from .views.scenarios import EditScenarioPromptsView

app_name = "simulate"

# The Open Reward Standard routes. A stock client calls environment routes bare or under the
# environment's name, with or without a trailing slash.
_RL = r"^api/rl/v1/"

# Set up router for API endpoints
router = DefaultRouter()
router.register(r"personas", PersonaViewSet, basename="persona")
router.register(
    r"agent-definition-operations",
    AgentDefinitionOperationsViewSet,
    basename="agent-definition-operations",
)
router.register(r"agent-prompt-optimiser", AgentPromptOptimiserRunViewSet)
router.register(r"agent-fix-runs", AgentFixRunViewSet, basename="agent-fix-run")
router.register(
    r"agent-fix-issues", AgentFixIssueJobViewSet, basename="agent-fix-issue"
)
router.register(r"agent-fix-engine", AgentFixEngineViewSet, basename="agent-fix-engine")
router.register(
    r"alk-simulate", ALKSimulateIngestionViewSet, basename="alk-simulate-ingestion"
)
router.register(r"harness-jobs", HarnessJobViewSet, basename="harness-job")
router.register(
    r"harness-environments/(?P<environment_id>[^/.]+)/scenario-tags",
    HarnessScenarioTagViewSet,
    basename="harness-scenario-tags",
)
router.register(
    r"harness-environments/(?P<environment_id>[^/.]+)/named-suites",
    HarnessNamedSuiteViewSet,
    basename="harness-named-suites",
)
router.register(
    r"harness-environments",
    HarnessEnvironmentViewSet,
    basename="harness-environment",
)
router.register(
    r"harness-benchmarks", HarnessBenchmarkViewSet, basename="harness-benchmark"
)
router.register(r"harness-releases", HarnessReleaseViewSet, basename="harness-release")
router.register(
    r"harness-adaptations", HarnessAdaptationViewSet, basename="harness-adaptation"
)
router.register(
    r"harness-hosted-agents", HarnessHostedAgentViewSet, basename="harness-hosted-agent"
)
router.register(
    r"harness-environment-designs", HarnessDesignViewSet, basename="harness-design"
)
router.register(
    r"harness-source-reviews",
    HarnessSourceReviewViewSet,
    basename="harness-source-review",
)
router.register(
    r"harness-image-worlds",
    HarnessImageWorldViewSet,
    basename="harness-image-world",
)
router.register(
    r"harness/attempts",
    HostedHarnessAttemptViewSet,
    basename="hosted-harness-attempt",
)
router.register(
    r"harness/conversations",
    HostedHarnessConversationViewSet,
    basename="hosted-harness-conversation",
)
router.register(
    r"certification-campaigns",
    CertificationCampaignViewSet,
    basename="certification-campaign",
)

urlpatterns = [
    path(
        "api/harness-environments/<uuid:environment_id>/scenarios/quality-review/bulk/",
        HarnessScenarioQualityReviewBulkView.as_view(),
        name="harness-scenario-quality-review-bulk",
    ),
    path(
        "api/harness-environments/<uuid:environment_id>/scenarios/<str:scenario_key>/quality-review/",
        HarnessScenarioQualityReviewView.as_view(),
        name="harness-scenario-quality-review",
    ),
    path("api/", include(router.urls)),
    path(
        "api/run-policy/",
        SimulationRunPolicyView.as_view(),
        name="simulation-run-policy",
    ),
    path(
        "api/agent-fix-engine/<uuid:pk>/v1/chat/completions",
        AgentFixModelView.as_view(),
        name="agent-fix-engine-model",
    ),
    # A reading or scenario-writer sandbox's model calls, on its run's token, at the
    # paths a gateway client builds from its base URL (no trailing slash).
    path(
        "api/agent-reading-model/v1/messages",
        AgentReadingModelView.as_view(),
        {"endpoint": "messages"},
        name="agent-reading-model-messages",
    ),
    path(
        "api/agent-reading-model/v1/messages/count_tokens",
        AgentReadingModelView.as_view(),
        {"endpoint": "count_tokens"},
        name="agent-reading-model-count-tokens",
    ),
    path(
        "api/agent-reading-model/v1/chat/completions",
        AgentReadingModelView.as_view(),
        {"endpoint": "chat_completions"},
        name="agent-reading-model-chat-completions",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/debug-analysis/",
        TestExecutionDebugAnalysisView.as_view(),
        name="test-execution-debug-analysis",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/calls/",
        RunCallsV3View.as_view(),
        name="v3-test-execution-calls",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/traces/",
        RunTracesV3View.as_view(),
        name="v3-test-execution-traces",
    ),
    path(
        "v3/call-executions/<uuid:call_execution_id>/",
        CallExecutionV3DetailView.as_view(),
        name="v3-call-execution-detail",
    ),
    path(
        "v3/call-executions/<uuid:call_execution_id>/workers/",
        CallExecutionV3WorkersView.as_view(),
        name="v3-call-execution-workers",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/trial-routes/",
        RunTrialRoutesV3View.as_view(),
        name="v3-test-execution-trial-routes",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/analytics/",
        RunAnalyticsV3View.as_view(),
        name="v3-test-execution-analytics",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/reliability/",
        RunReliabilityV3View.as_view(),
        name="v3-test-execution-reliability",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/export/",
        RunExportV3View.as_view(),
        name="v3-test-execution-export",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/sandbox-logs/",
        RunSandboxLogsV3View.as_view(),
        name="v3-test-execution-sandbox-logs",
    ),
    path(
        "v3/call-executions/<uuid:call_execution_id>/sandbox-logs/",
        CallSandboxLogsV3View.as_view(),
        name="v3-call-execution-sandbox-logs",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/asks/",
        RunAsksView.as_view(),
        name="v3-test-execution-asks",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/asks/check/",
        RunAskCheckView.as_view(),
        name="v3-test-execution-ask-check",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/asks/evaluations/",
        RunAskEvaluationsView.as_view(),
        name="v3-test-execution-ask-evaluations",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/asks/<uuid:ask_id>/",
        RunAskDetailView.as_view(),
        name="v3-test-execution-ask-detail",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/asks/<uuid:ask_id>/stop/",
        RunAskStopView.as_view(),
        name="v3-test-execution-ask-stop",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/live/",
        RunLiveSnapshotView.as_view(),
        name="v3-test-execution-live",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/live/events/",
        RunLiveEventsView.as_view(),
        name="v3-test-execution-live-events",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/live/trials/<uuid:call_execution_id>/",
        RunLiveTrialView.as_view(),
        name="v3-test-execution-live-trial",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/resume-plan/",
        RunResumePlanView.as_view(),
        name="v3-test-execution-resume-plan",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/cost/",
        RunCostView.as_view(),
        name="v3-test-execution-cost",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/share/",
        RunShareView.as_view(),
        name="v3-test-execution-share",
    ),
    path(
        "v3/shared-runs/<str:token>/",
        SharedRunReportView.as_view(),
        name="v3-shared-run-detail",
    ),
    path(
        "api/run-groups/",
        SimulationRunGroupListCreateView.as_view(),
        name="api-run-groups-create",
    ),
    path(
        "api/run-groups/<uuid:group_id>/",
        SimulationRunGroupDetailView.as_view(),
        name="api-run-groups-detail",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/insights/configs/",
        RunInsightConfigsView.as_view(),
        name="v3-test-execution-insight-configs",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/insights/configs/<uuid:config_id>/",
        RunInsightConfigDetailView.as_view(),
        name="v3-test-execution-insight-config-detail",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/insights/preview/",
        RunInsightPreviewView.as_view(),
        name="v3-test-execution-insight-preview",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/insights/estimate/",
        RunInsightEstimateView.as_view(),
        name="v3-test-execution-insight-estimate",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/insights/runs/",
        RunInsightRunsView.as_view(),
        name="v3-test-execution-insight-runs",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/insights/runs/<uuid:run_id>/",
        RunInsightRunDetailView.as_view(),
        name="v3-test-execution-insight-run-detail",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/insights/runs/<uuid:run_id>/units/",
        RunInsightUnitsView.as_view(),
        name="v3-test-execution-insight-run-units",
    ),
    path(
        "v3/test-executions/<uuid:test_execution_id>/insights/runs/<uuid:run_id>/ask/",
        RunInsightAskView.as_view(),
        name="v3-test-execution-insight-run-ask",
    ),
    path(
        "api/harness/ingress/<str:token>/",
        HostedHarnessIngressProxyView.as_view(),
        name="hosted-harness-ingress-proxy",
    ),
    path(
        "api/harness/ingress/<str:token>/<path:target_path>",
        HostedHarnessIngressProxyView.as_view(),
        name="hosted-harness-ingress-proxy-path",
    ),
    *build_rl_urlpatterns(_RL),
    path(
        "api/harness-corpora/",
        HarnessCorporaView.as_view(),
        name="harness-corpora",
    ),
    path(
        "api/rl-access/<uuid:environment_id>/",
        RlAccessView.as_view(),
        name="rl-access",
    ),
    path(
        "api/rl-access/ready/<uuid:suite_release_id>/",
        ReadyRlAccessView.as_view(),
        name="rl-access-ready",
    ),
    path(
        "api/rl-ui/workspace/runs/",
        RlUiWorkspaceRunsView.as_view(),
        name="rl-ui-workspace-runs",
    ),
    path(
        "api/rl-ui/workspace/runs/delete/",
        RlUiWorkspaceRunsDeleteView.as_view(),
        name="rl-ui-workspace-runs-delete",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/locks/",
        RlUiLocksView.as_view(),
        name="rl-ui-locks",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/runs/",
        RlUiRunsView.as_view(),
        name="rl-ui-ready-runs",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/runs/<str:run_ref>/",
        RlUiRunDetailView.as_view(),
        name="rl-ui-ready-run-detail",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/held-out/",
        RlUiHeldOutView.as_view(),
        name="rl-ui-ready-held-out",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/held-out/<uuid:evaluation_id>/",
        RlUiHeldOutDetailView.as_view(),
        name="rl-ui-ready-held-out-detail",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/compare/",
        RlUiCompareView.as_view(),
        name="rl-ui-ready-compare",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/runs/",
        RlUiRunsView.as_view(),
        name="rl-ui-runs",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/runs/<str:run_ref>/",
        RlUiRunDetailView.as_view(),
        name="rl-ui-run-detail",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/held-out/",
        RlUiHeldOutView.as_view(),
        name="rl-ui-held-out",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/held-out/<uuid:evaluation_id>/",
        RlUiHeldOutDetailView.as_view(),
        name="rl-ui-held-out-detail",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/compare/",
        RlUiCompareView.as_view(),
        name="rl-ui-compare",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/support/",
        RlUiSupportView.as_view(),
        name="rl-ui-support",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/support/",
        RlUiSupportView.as_view(),
        name="rl-ui-ready-support",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/scenarios/",
        RlUiScenariosView.as_view(),
        name="rl-ui-scenarios",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/scenarios/",
        RlUiScenariosView.as_view(),
        name="rl-ui-ready-scenarios",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/pass-rules/",
        RlUiPassRulesView.as_view(),
        name="rl-ui-pass-rules",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/pass-rules/",
        RlUiPassRulesView.as_view(),
        name="rl-ui-ready-pass-rules",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/attempts/",
        RlUiAttemptsView.as_view(),
        name="rl-ui-attempts",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/attempts/",
        RlUiAttemptsView.as_view(),
        name="rl-ui-ready-attempts",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/attempts/<str:attempt_ref>/",
        RlUiAttemptDetailView.as_view(),
        name="rl-ui-attempt-detail",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/attempts/<str:attempt_ref>/",
        RlUiAttemptDetailView.as_view(),
        name="rl-ui-ready-attempt-detail",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/attempts/<str:attempt_ref>/log/",
        RlUiAttemptLogView.as_view(),
        name="rl-ui-attempt-log",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/attempts/<str:attempt_ref>/log/",
        RlUiAttemptLogView.as_view(),
        name="rl-ui-ready-attempt-log",
    ),
    path(
        "api/rl-ui/<uuid:environment_id>/runs/<str:run_ref>/logs/",
        RlUiRunLogsView.as_view(),
        name="rl-ui-run-logs",
    ),
    path(
        "api/rl-ui/ready/<uuid:suite_release_id>/runs/<str:run_ref>/logs/",
        RlUiRunLogsView.as_view(),
        name="rl-ui-ready-run-logs",
    ),
    path(
        "api/harness/github/webhook/",
        HarnessGitHubWebhookView.as_view(),
        name="hosted-harness-github-webhook",
    ),
    # Persona duplicate endpoint with custom URL pattern
    path(
        "api/personas/duplicate/<uuid:persona_id>/",
        PersonaDuplicateView.as_view(),
        name="persona-duplicate",
    ),
    # Scenarios API endpoints
    path("scenarios/", ScenariosListView.as_view(), name="scenarios-list"),
    path(
        "scenarios/get-columns/",
        ScenarioMultiDatasetColumnsView.as_view(),
        name="get-columns",
    ),
    path("scenarios/create/", CreateScenarioView.as_view(), name="scenarios-create"),
    path(
        "scenarios/<uuid:scenario_id>/",
        ScenarioDetailView.as_view(),
        name="scenarios-detail",
    ),
    path(
        "scenarios/<uuid:scenario_id>/edit/",
        EditScenarioView.as_view(),
        name="scenarios-edit",
    ),
    path(
        "scenarios/<uuid:scenario_id>/prompts/",
        EditScenarioPromptsView.as_view(),
        name="scenarios-edit-prompts",
    ),
    path(
        "scenarios/<uuid:scenario_id>/delete/",
        DeleteScenarioView.as_view(),
        name="scenarios-delete",
    ),
    path(
        "scenarios/<uuid:scenario_id>/add-rows/",
        AddScenarioRowsView.as_view(),
        name="scenarios-add-rows",
    ),
    path(
        "scenarios/<uuid:scenario_id>/add-columns/",
        AddScenarioColumnsView.as_view(),
        name="scenarios-add-columns",
    ),
    # Agent Definition API endpoints
    path(
        "agent-definitions/",
        AgentDefinitionView.as_view(),
        name="agent-definitions-list",
    ),
    path(
        "agent-definitions/create/",
        CreateAgentDefinitionView.as_view(),
        name="agent-definitions-create",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/",
        AgentDefinitionDetailView.as_view(),
        name="agent-definitions-detail",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/runs/",
        AgentRunsView.as_view(),
        name="agent-definitions-runs",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/edit/",
        EditAgentDefinitionView.as_view(),
        name="agent-definitions-edit",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/delete/",
        DeleteAgentDefinitionView.as_view(),
        name="agent-definitions-delete",
    ),
    # Agent Version API endpoints
    path(
        "agent-definitions/<uuid:agent_id>/versions/",
        AgentVersionListView.as_view(),
        name="agent-versions-list",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/create/",
        CreateAgentVersionView.as_view(),
        name="agent-versions-create",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/",
        AgentVersionDetailView.as_view(),
        name="agent-versions-detail",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/delete/",
        RemovedAgentVersionDeleteView.as_view(),
        name="agent-versions-delete",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/activate/",
        ActivateAgentVersionView.as_view(),
        name="agent-versions-activate",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/change/",
        AgentVersionChangeView.as_view(),
        name="agent-versions-change",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/production/",
        AgentVersionProductionView.as_view(),
        name="agent-versions-production",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/retry/",
        AgentVersionRetryView.as_view(),
        name="agent-versions-retry",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/discard/",
        AgentVersionDiscardView.as_view(),
        name="agent-versions-discard",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/compatibility/",
        AgentVersionCompatibilityView.as_view(),
        name="agent-versions-compatibility",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/values/",
        AgentVersionValuesView.as_view(),
        name="agent-versions-values",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/build-preflight/",
        AgentBuildPreflightView.as_view(),
        name="agent-build-preflight",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/found-check/",
        AgentFoundCheckView.as_view(),
        name="agent-found-check",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/tracing-pr/",
        AgentTracingPullRequestView.as_view(),
        name="agent-tracing-pr",
    ),
    path("agents/scan/", AgentScanView.as_view(), name="agents-scan"),
    path(
        "agents/scan/<uuid:scan_id>/",
        AgentScanDetailView.as_view(),
        name="agents-scan-detail",
    ),
    path(
        "agents/scan/<uuid:scan_id>/stop/",
        AgentScanStopView.as_view(),
        name="agents-scan-stop",
    ),
    path(
        "agents/scan/<uuid:scan_id>/logs/",
        AgentScanLogsView.as_view(),
        name="agents-scan-logs",
    ),
    path("agents/connect/", AgentConnectView.as_view(), name="agents-connect"),
    path("agents/connected/", ConnectedAgentView.as_view(), name="agents-connected"),
    path(
        "agents/connect/availability/",
        AgentConnectAvailabilityView.as_view(),
        name="agents-connect-availability",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/code/tree/",
        AgentCodeTreeView.as_view(),
        name="agent-code-tree",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/code/file/",
        AgentCodeFileView.as_view(),
        name="agent-code-file",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/code/changes/",
        AgentCodeChangesView.as_view(),
        name="agent-code-changes",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/code/compare/",
        AgentCodeCompareView.as_view(),
        name="agent-code-compare",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/code/compare/patches/",
        AgentCodePatchesView.as_view(),
        name="agent-code-compare-patches",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/restore/",
        RestoreAgentVersionView.as_view(),
        name="agent-versions-restore",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/eval-summary/",
        AgentVersionEvalSummaryView.as_view(),
        name="agent-versions-eval-summary",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/call-executions/",
        AgentVersionCallExecutionView.as_view(),
        name="agent-versions-call-executions",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/agent/",
        StoredAgentView.as_view(),
        name="agent-versions-stored-agent",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/logs/",
        AgentVersionPreflightLogsView.as_view(),
        name="agent-version-preflight-logs",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/diff/",
        AgentVersionDiffView.as_view(),
        name="agent-versions-diff",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/<uuid:version_id>/diff/<uuid:target_version_id>/",
        AgentVersionDiffView.as_view(),
        name="agent-versions-diff-direct",
    ),
    path(
        "agent-definitions/<uuid:agent_id>/versions/changelog/",
        AgentVersionChangelogView.as_view(),
        name="agent-versions-changelog",
    ),
    # Simulator Agent API endpoints
    path(
        "simulator-agents/",
        SimulatorAgentListView.as_view(),
        name="simulator-agents-list",
    ),
    path(
        "simulator-agents/create/",
        CreateSimulatorAgentView.as_view(),
        name="simulator-agents-create",
    ),
    path(
        "simulator-agents/<uuid:agent_id>/",
        SimulatorAgentDetailView.as_view(),
        name="simulator-agents-detail",
    ),
    path(
        "simulator-agents/<uuid:agent_id>/edit/",
        EditSimulatorAgentView.as_view(),
        name="simulator-agents-edit",
    ),
    path(
        "simulator-agents/<uuid:agent_id>/delete/",
        DeleteSimulatorAgentView.as_view(),
        name="simulator-agents-delete",
    ),
    # Run Test API endpoints
    path("run-tests/", RunTestListView.as_view(), name="run-tests-list"),
    path("run-tests/create/", CreateRunTestView.as_view(), name="run-tests-create"),
    path(
        "run-tests/<uuid:run_test_id>/",
        RunTestDetailView.as_view(),
        name="run-tests-detail",
    ),
    path(
        "run-tests/<uuid:run_test_id>/scenarios/",
        RunTestScenariosView.as_view(),
        name="run-tests-scenarios",
    ),
    path(
        "run-tests/<uuid:run_test_id>/eval-configs/",
        AddEvalConfigView.as_view(),
        name="run-tests-add-eval-configs",
    ),
    path(
        "run-tests/<uuid:run_test_id>/eval-configs/<uuid:eval_config_id>/",
        DeleteEvalConfigView.as_view(),
        name="run-tests-delete-eval-configs",
    ),
    path(
        "run-tests/<uuid:run_test_id>/eval-configs/<uuid:eval_config_id>/get-structure/",
        GetEvalConfigStructureView.as_view(),
        name="run-tests-get-eval-config-structure",
    ),
    path(
        "run-tests/<uuid:run_test_id>/eval-configs/<uuid:eval_config_id>/update/",
        UpdateEvalConfigView.as_view(),
        name="run-tests-update-eval-config",
    ),
    path(
        "run-tests/<uuid:run_test_id>/executions/",
        RunTestExecutionsView.as_view(),
        name="run-tests-executions",
    ),
    path(
        "run-tests/<uuid:run_test_id>/preview-executions/",
        RunTestPreviewExecutionsView.as_view(),
        name="run-tests-preview-executions",
    ),
    path(
        "run-tests/<uuid:run_test_id>/eval-summary/",
        RunTestEvalSummaryView.as_view(),
        name="run-tests-eval-summary",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/eval-explanation-summary/",
        RunTestEvalExplanationSummaryView.as_view(),
        name="test-execution-eval-explanation-summary",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/eval-explanation-summary/refresh/",
        RunTestEvalExplanationSummaryRefreshView.as_view(),
        name="test-execution-eval-explanation-summary-refresh",
    ),
    # Agent Optimiser Analysis APIs
    path(
        "test-executions/<uuid:test_execution_id>/optimiser-analysis/",
        TestExecutionOptimiserAnalysisView.as_view(),
        name="test-execution-optimiser-analysis",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/optimiser-analysis/refresh/",
        TestExecutionOptimiserAnalysisRefreshView.as_view(),
        name="test-execution-optimiser-analysis-refresh",
    ),
    path(
        "run-tests/<uuid:run_test_id>/eval-summary-comparison/",
        RunTestEvalSummaryComparisonView.as_view(),
        name="run-tests-eval-summary-comparison",
    ),
    # Test Execution API endpoints
    path(
        "run-tests/<uuid:run_test_id>/execute/",
        RunTestExecutionView.as_view(),
        name="run-test-execute",
    ),
    path(
        "run-tests/get-id-by-name/<path:run_test_name>/",
        RunTestNameView.as_view(),
        name="run-test-get-id-by-name",
    ),
    path(
        "run-tests/<uuid:run_test_id>/chat-execute/",
        RunTestChatExecutionView.as_view(),
        name="run-test-execute-chat",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/chat/call-executions/batch/",
        TestExecutionChatBatchView.as_view(),
        name="test-execution-chat-batch",
    ),
    path(
        "call-executions/<uuid:call_execution_id>/chat/send-message/",
        ChatSendMessageView.as_view(),
        name="call-execution-chat-send-message",
    ),
    path(
        "run-tests/<uuid:run_test_id>/sdk-code/",
        ChatSDKCodeView.as_view(),
        name="run-test-sdk-code",
    ),
    path(
        "run-tests/<uuid:run_test_id>/status/",
        TestExecutionStatusView.as_view(),
        name="test-execution-status",
    ),
    # Call Execution Rerun endpoint
    path(
        "test-executions/<uuid:test_execution_id>/rerun-calls/",
        CallExecutionRerunView.as_view(),
        name="call-execution-rerun",
    ),
    # Bulk Test Execution Rerun endpoint
    path(
        "run-tests/<uuid:run_test_id>/rerun-test-executions/",
        TestExecutionRerunView.as_view(),
        name="test-execution-rerun",
    ),
    # Run New Evaluations endpoint
    path(
        "run-tests/<uuid:run_test_id>/run-new-evals/",
        RunNewEvalsOnTestExecutionView.as_view(),
        name="run-new-evals-on-test-execution",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/cancel/",
        TestExecutionCancelView.as_view(),
        name="test-execution-cancel-by-id",
    ),
    path("run-tests/active/", AllActiveTestsView.as_view(), name="all-active-tests"),
    # Call Transcript API endpoints
    path(
        "call-executions/<uuid:call_execution_id>/transcripts/",
        CallTranscriptView.as_view(),
        name="call-transcripts",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/transcripts/",
        TestExecutionTranscriptsView.as_view(),
        name="test-execution-transcripts",
    ),
    # Branch Analysis API endpoints
    path(
        "call-executions/<uuid:call_execution_id>/branch-analysis/",
        CallBranchAnalysisView.as_view(),
        name="call-branch-analysis",
    ),
    # New API endpoints for listing data
    path("api/run-tests/", RunTestAPIView.as_view(), name="api-run-tests"),
    path(
        "api/test-executions/",
        TestExecutionAPIView.as_view(),
        name="api-test-executions",
    ),
    path(
        "api/call-executions/",
        CallExecutionAPIView.as_view(),
        name="api-call-executions",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/status/",
        ExecutionStatusOnlyView.as_view(),
        name="test-execution-status-only",
    ),
    # New endpoints for individual details
    path(
        "test-executions/<uuid:test_execution_id>/",
        TestExecutionDetailView.as_view(),
        name="test-execution-detail",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/preview-calls/",
        TestExecutionPreviewCallsView.as_view(),
        name="test-execution-preview-calls",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/column-order/",
        TestExecutionColumnOrderView.as_view(),
        name="test-execution-column-order",
    ),
    path(
        "call-executions/<uuid:call_execution_id>/",
        CallExecutionDetailView.as_view(),
        name="call-execution-detail",
    ),
    path(
        "call-executions/<uuid:call_execution_id>/session-comparison/",
        SessionComparisonChatSimView.as_view(),
        name="call-execution-session-comparison",
    ),
    path(
        "call-executions/<uuid:call_execution_id>/logs/",
        CallExecutionLogsView.as_view(),
        name="call-execution-logs",
    ),
    path(
        "run-tests/<uuid:run_test_id>/call-executions/",
        RunTestCallExecutionsView.as_view(),
        name="run-test-call-executions",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/kpis/",
        RunTestKPIsView.as_view(),
        name="test-execution-kpis",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/performance-summary/",
        PerformanceSummaryView.as_view(),
        name="test-execution-performance-summary",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/analytics/",
        TestExecutionAnalyticsView.as_view(),
        name="test-execution-analytics",
    ),
    path(
        "run-tests/<uuid:run_test_id>/analytics/",
        RunTestAnalyticsView.as_view(),
        name="run-test-analytics",
    ),
    # Delete endpoints
    path(
        "run-tests/<uuid:run_test_id>/delete/",
        RunTestDeleteView.as_view(),
        name="run-test-delete",
    ),
    path(
        "run-tests/<uuid:run_test_id>/delete-test-executions/",
        TestExecutionBulkDeleteView.as_view(),
        name="test-execution-bulk-delete",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/delete/",
        TestExecutionDeleteView.as_view(),
        name="test-execution-delete",
    ),
    path(
        "call-executions/<uuid:call_execution_id>/delete/",
        CallExecutionDeleteView.as_view(),
        name="call-execution-delete",
    ),
    # Error Localizer endpoints
    path(
        "call-executions/<uuid:call_execution_id>/error-localizer-tasks/",
        CallExecutionErrorLocalizerTasksView.as_view(),
        name="call-execution-error-localizer-tasks",
    ),
    # CSV Export endpoints
    path("export/<uuid:item_id>/", CSVExportView.as_view(), name="csv-export"),
    path(
        "run-tests/<uuid:run_test_id>/components/",
        RunTestComponentsUpdateView.as_view(),
        name="update-components",
    ),
    # Prompt Simulation API endpoints (for Prompt Workbench)
    path(
        "prompt-simulations/scenarios/",
        PromptSimulationScenariosView.as_view(),
        name="prompt-simulations-scenarios",
    ),
    path(
        "prompt-templates/<uuid:prompt_template_id>/simulations/",
        PromptSimulationListCreateView.as_view(),
        name="prompt-simulations-list-create",
    ),
    path(
        "prompt-templates/<uuid:prompt_template_id>/simulations/<uuid:run_test_id>/",
        PromptSimulationDetailView.as_view(),
        name="prompt-simulations-detail",
    ),
    path(
        "prompt-templates/<uuid:prompt_template_id>/simulations/<uuid:run_test_id>/execute/",
        ExecutePromptSimulationView.as_view(),
        name="prompt-simulations-execute",
    ),
    # LiveKit agent worker internal API
    path(
        "api/livekit/call-config/<uuid:call_id>/",
        CallConfigView.as_view(),
        name="livekit-call-config",
    ),
    path(
        "api/livekit/transcripts/<uuid:call_id>/",
        TranscriptsView.as_view(),
        name="livekit-transcripts",
    ),
    path(
        "api/livekit/phone-resolution/<str:phone_number>/",
        PhoneResolutionView.as_view(),
        name="livekit-phone-resolution",
    ),
    path(
        "api/livekit/call-execution/<uuid:call_id>/",
        CallExecutionUpdateView.as_view(),
        name="livekit-call-execution-update",
    ),
    path(
        "api/livekit/temporal-signal/",
        TemporalSignalView.as_view(),
        name="livekit-temporal-signal",
    ),
    path(
        "api/livekit/webhook/",
        LiveKitWebhookView.as_view(),
        name="livekit-webhook",
    ),
    path(
        "api/livekit/listener-token/<uuid:call_id>/",
        LiveCallListenerTokenView.as_view(),
        name="livekit-listener-token",
    ),
    path(
        "api/livekit/validate-credentials/",
        ValidateLiveKitCredentialsView.as_view(),
        name="livekit-validate-credentials",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/verdict-overrides/",
        RunVerdictOverrideView.as_view(),
        name="test-execution-verdict-overrides",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/grader-agreement/",
        RunGraderAgreementView.as_view(),
        name="test-execution-grader-agreement",
    ),
    path(
        "test-executions/<uuid:test_execution_id>/grader-agreement/regrade/",
        RunGraderRegradeView.as_view(),
        name="test-execution-grader-regrade",
    ),
]

_SUITE_SCHEDULES = "api/harness-environments/<uuid:environment_id>/suite-schedules/"
urlpatterns += [
    path(
        _SUITE_SCHEDULES,
        suite_schedule_collection,
        name="harness-suite-schedules",
    ),
    path(
        _SUITE_SCHEDULES + "<uuid:schedule_id>/",
        suite_schedule_detail,
        name="harness-suite-schedule-detail",
    ),
    path(
        _SUITE_SCHEDULES + "<uuid:schedule_id>/pause/",
        suite_schedule_pause,
        name="harness-suite-schedule-pause",
    ),
    path(
        _SUITE_SCHEDULES + "<uuid:schedule_id>/resume/",
        suite_schedule_resume,
        name="harness-suite-schedule-resume",
    ),
    path(
        _SUITE_SCHEDULES + "<uuid:schedule_id>/history/",
        suite_schedule_history,
        name="harness-suite-schedule-history",
    ),
]

_RELEASE_PUBLISHING = "api/harness-releases/publishing/"
urlpatterns += [
    path(
        _RELEASE_PUBLISHING + "publish/",
        HarnessReleasePublishingViewSet.as_view({"post": "publish"}),
        name="harness-release-publish",
    ),
    path(
        _RELEASE_PUBLISHING + "versions/",
        HarnessReleasePublishingViewSet.as_view({"get": "versions"}),
        name="harness-release-versions",
    ),
    path(
        _RELEASE_PUBLISHING + "install/",
        HarnessReleasePublishingViewSet.as_view({"post": "install"}),
        name="harness-release-install",
    ),
    path(
        _RELEASE_PUBLISHING + "installs/",
        HarnessReleasePublishingViewSet.as_view({"get": "installs"}),
        name="harness-release-installs",
    ),
]

_ENV_HUB = "api/hub/"
urlpatterns += [
    path(
        _ENV_HUB + "submissions/",
        EnvHubSubmissionView.as_view(),
        name="env-hub-submissions",
    ),
    path(
        _ENV_HUB + "submissions/<uuid:submission_id>/",
        EnvHubSubmissionDetailView.as_view(),
        name="env-hub-submission-detail",
    ),
    path(
        _ENV_HUB + "submissions/<uuid:submission_id>/review/",
        EnvHubSubmissionReviewView.as_view(),
        name="env-hub-submission-review",
    ),
    path(
        _ENV_HUB + "environments/<str:handle>/<str:name>/pull/",
        EnvHubEnvironmentPullView.as_view(),
        name="env-hub-environment-pull",
    ),
    path(
        _ENV_HUB + "environments/<str:handle>/<str:name>/fork/",
        EnvHubEnvironmentForkView.as_view(),
        name="env-hub-environment-fork",
    ),
    path(
        _ENV_HUB + "environments/<str:handle>/<str:name>/moderate/",
        EnvHubEnvironmentModerateView.as_view(),
        name="env-hub-environment-moderate",
    ),
    path(
        _ENV_HUB + "publishers/",
        EnvHubPublisherClaimView.as_view(),
        name="env-hub-publishers",
    ),
]

_ENV_HUB_PUBLIC = "api/hub/public/"
urlpatterns += [
    path(
        _ENV_HUB_PUBLIC + "environments/",
        EnvHubPublicEnvironmentListView.as_view(),
        name="env-hub-public-environments",
    ),
    path(
        _ENV_HUB_PUBLIC + "environments/<str:handle>/<str:name>/",
        EnvHubPublicEnvironmentDetailView.as_view(),
        name="env-hub-public-environment-detail",
    ),
    path(
        _ENV_HUB_PUBLIC + "environments/<str:handle>/<str:name>/tasks/",
        EnvHubPublicEnvironmentTasksView.as_view(),
        name="env-hub-public-environment-tasks",
    ),
    path(
        _ENV_HUB_PUBLIC + "environments/<str:handle>/<str:name>/replays/",
        EnvHubPublicEnvironmentReplaysView.as_view(),
        name="env-hub-public-environment-replays",
    ),
    path(
        "api/hub/evidence/",
        EnvHubEvidenceView.as_view(),
        name="env-hub-evidence",
    ),
]

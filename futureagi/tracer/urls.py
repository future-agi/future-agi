from django.urls import include, path, re_path  # type: ignore
from rest_framework.routers import DefaultRouter

from tracer.views.alerts import (
    AlertDetailView,
    AlertOptionsView,
    AlertView,
    ErrorFeedAlertTestView,
)
from tracer.views.annotation import (
    BulkAnnotationView,
    GetAnnotationLabelsView,
    TraceAnnotationView,
)
from tracer.views.bulk_export import BulkExportCreateView, BulkExportDetailView
from tracer.views.charts import ChartsView
from tracer.views.custom_eval_config import CustomEvalConfigView
from tracer.views.dashboard import DashboardViewSet, DashboardWidgetViewSet
from tracer.views.dataset import DatasetView
from tracer.views.embedding_projection import EmbeddingProjectionView
from tracer.views.error_analysis import (
    TraceErrorAnalysisView,
    TraceErrorTaskView,
)
from tracer.views.derived_metric import (
    DerivedMetricRunViewSet,
    DerivedMetricViewSet,
)
from tracer.views.eval_task import EvalTaskView
from tracer.views.eval_task_dataset_source import (
    EvalTaskDatasetProgressView,
    EvalTaskDatasetRunView,
    EvalTaskDatasetSourceCreateView,
)
from tracer.views.export_schedule import (
    ExportScheduleConnectionTestView,
    ExportScheduleDetailView,
    ExportScheduleListView,
)
from tracer.views.feed import (
    CreateLinearIssueView,
    FeedDeepAnalysisView,
    FeedDetailView,
    FeedListView,
    FeedOverviewView,
    FeedRedirectView,
    FeedRootCauseView,
    FeedSidebarView,
    FeedStatsView,
    FeedTracesView,
    FeedTrendsView,
    LinearTeamsView,
)
from tracer.views.feed.escalation_settings import FeedEscalationSettingsView
from tracer.views.imagine_analysis import ImagineAnalysisView
from tracer.views.insights import (
    InsightConfigDetailView,
    InsightConfigListView,
    InsightDraftView,
    InsightEstimateView,
    InsightPreviewView,
    InsightRunAskView,
    InsightRunCreateView,
    InsightRunDetailView,
    InsightRunMediaView,
    InsightRunStopView,
    InsightRunUnitsView,
)
from tracer.views.insights_evidence import InsightEvidenceView
from tracer.views.instant_eval import InstantEvalRunsView
from tracer.views.instant_eval_scale import (
    InstantEvalControlView,
    InstantEvalEstimateView,
    InstantEvalExportView,
    InstantEvalRowsView,
    InstantEvalStartView,
    InstantEvalSummaryView,
)
from tracer.views.monitor import UserAlertMonitorLogView, UserAlertMonitorView
from tracer.views.observability_provider import ObservabilityProviderViewSet
from tracer.views.observation_span import ObservationSpanView
from tracer.views.observe_comment import (
    ObserveCommentCountsView,
    ObserveCommentDetailView,
    ObserveCommentListView,
)
from tracer.views.observe_media import ObserveMediaCollectorView, ObserveMediaUrlView
from tracer.views.omega_run_events import OmegaRunEventsView
from tracer.views.otlp import OTLPHealthView
from tracer.views.otlp_forwarding import (
    ProjectOtlpForwardingTestView,
    ProjectOtlpForwardingView,
)
from tracer.views.project import ProjectView
from tracer.views.project_version import ProjectVersionView
from tracer.views.public_annotation_queues import (
    PublicAnnotationQueueListView,
    PublicQueueItemCompleteView,
    PublicQueueItemsView,
)
from tracer.views.public_automation_rules import (
    PublicAutomationRuleDetailView,
    PublicAutomationRuleDisableView,
    PublicAutomationRuleEnableView,
    PublicAutomationRuleListView,
)
from tracer.views.public_dataset_items import PublicDatasetItemsView
from tracer.views.public_eval_tasks import (
    PublicEvalTaskDetailView,
    PublicEvalTaskListView,
    PublicEvalTaskPauseView,
    PublicEvalTaskResumeView,
)
from tracer.views.public_export_schedules import (
    PublicExportScheduleDetailView,
    PublicExportScheduleListView,
    PublicExportSchedulePauseView,
    PublicExportScheduleResumeView,
)
from tracer.views.public_media import PublicMediaView
from tracer.views.public_model_prices import (
    PublicModelPriceDetailView,
    PublicModelPriceListView,
)
from tracer.views.public_monitors import (
    PublicMonitorDetailView,
    PublicMonitorListView,
    PublicMonitorMuteView,
    PublicMonitorUnmuteView,
)
from tracer.views.public_query import (
    PublicCommentListView,
    PublicDailyMetricsView,
    PublicExportDetailView,
    PublicExportStartView,
    PublicMetricsView,
    PublicProjectListView,
    PublicRunDetailView,
    PublicRunListView,
    PublicScoreListView,
    PublicSessionDeleteView,
    PublicThreadDetailView,
    PublicThreadListView,
    PublicTraceBulkDeleteView,
    PublicTraceDetailNoSlashView,
    PublicTraceDetailView,
    PublicTraceListView,
    PublicTraceTagsView,
    PublicUserListView,
)
from tracer.views.public_score_configs import (
    PublicScoreConfigDetailView,
    PublicScoreConfigListView,
)
from tracer.views.replay_session import ReplaySessionView
from tracer.views.run_summary import (
    ProjectRunSummaryBatchView,
    ProjectRunSummaryView,
)
from tracer.views.saved_view import SavedViewViewSet
from tracer.views.score_analytics import ScoreAnalyticsView
from tracer.views.shared_link import (
    SharedIssueSidebarView,
    SharedLinkViewSet,
    resolve_shared_issue_trace,
    resolve_shared_link,
)
from tracer.views.sql_query import SavedSQLQueryViewSet, SQLQueryViewSet
from tracer.views.trace import GetUserCodeExampleView, TraceView, UsersView
from tracer.views.trace_delete import ProjectTraceDeleteView
from tracer.views.trace_grouping import (
    AcknowledgeGroupingOutboxView,
    ClaimGroupingFeaturesView,
    ClaimGroupingView,
    CompleteGroupingFeatureView,
    GroupingCheckpointView,
    GroupingOutboxView,
    PublishGroupingView,
    RenewGroupingFeatureView,
    ReserveGroupingCallView,
    SettleGroupingCallView,
    UpdateGroupingAttemptView,
)
from tracer.views.trace_investigation import (
    ClaimInvestigationsView,
    ConversationEvidenceView,
    PublishInvestigationView,
    RecordTraceNotificationsView,
    SimulationEvidenceView,
    UpdateInvestigationAttemptView,
)
from tracer.views.trace_session import TraceSessionView
from tracer.views.trace_severity import (
    ClaimSeverityView,
    PublishSeverityView,
    RenewSeverityView,
    ReserveSeverityView,
    SettleSeverityView,
)
from tracer.views.trace_skills import TraceSkillsView
from tracer.views.why import (
    WhyChangePointsView,
    WhyCompareView,
    WhyEventsView,
    WhySeriesView,
)

router = DefaultRouter()

router.register(r"sql-query", SQLQueryViewSet, basename="sql-query")
router.register(r"saved-sql-query", SavedSQLQueryViewSet, basename="saved-sql-query")

router.register(r"project", ProjectView, basename="project")
router.register(r"project-version", ProjectVersionView, basename="project-version")
router.register(r"trace", TraceView, basename="trace")
router.register(r"observation-span", ObservationSpanView, basename="observation-span")
router.register(r"trace-session", TraceSessionView, basename="trace-session")
router.register(r"eval-task", EvalTaskView, basename="eval-task")
router.register(r"user-alerts", UserAlertMonitorView, basename="user-alerts")
router.register(r"user-alert-logs", UserAlertMonitorLogView, basename="user-alert-logs")
router.register(
    r"custom-eval-config", CustomEvalConfigView, basename="custom-eval-config"
)
router.register(r"dataset", DatasetView, basename="dataset")
router.register(r"trace-annotation", TraceAnnotationView, basename="trace-annotation")
router.register(r"charts", ChartsView, basename="charts")
router.register(
    r"observability-provider",
    ObservabilityProviderViewSet,
    basename="observability-provider",
)
router.register(r"replay-session", ReplaySessionView, basename="replay-session")
router.register(r"saved-views", SavedViewViewSet, basename="saved-view")
router.register(r"shared-links", SharedLinkViewSet, basename="shared-link")
router.register(r"dashboard", DashboardViewSet, basename="dashboard")
router.register(r"derived-metrics", DerivedMetricViewSet, basename="derived-metric")
router.register(
    r"derived-metric-runs", DerivedMetricRunViewSet, basename="derived-metric-run"
)

urlpatterns = [
    path(
        "trace/skill-projection/",
        TraceSkillsView.as_view(),
        name="trace-skill-projection",
    ),
    path("", include("tracer.views.omega_agent_curves")),
    path("", include("tracer.views.omega_deployments")),
    path("", include("tracer.views.omega_agents")),
    path(
        "omega/deployments/<str:deployment_id>/run-events/",
        OmegaRunEventsView.as_view(),
        name="omega-deployment-run-events",
    ),
    path("score-analytics/", ScoreAnalyticsView.as_view(), name="score-analytics"),
    path(
        "observe-comments/",
        ObserveCommentListView.as_view(),
        name="observe-comment-list",
    ),
    path(
        "observe-comments/counts/",
        ObserveCommentCountsView.as_view(),
        name="observe-comment-counts",
    ),
    path(
        "observe-comments/<uuid:comment_id>/",
        ObserveCommentDetailView.as_view(),
        name="observe-comment-detail",
    ),
    path(
        "observe-media/<uuid:media_id>/url/",
        ObserveMediaUrlView.as_view(),
        name="observe-media-url",
    ),
    path(
        "project/<uuid:project_id>/otlp-forwarding/",
        ProjectOtlpForwardingView.as_view(),
        name="project-otlp-forwarding",
    ),
    path(
        "project/<uuid:project_id>/otlp-forwarding/test/",
        ProjectOtlpForwardingTestView.as_view(),
        name="project-otlp-forwarding-test",
    ),
    path(
        "project/<uuid:project_id>/traces/delete/",
        ProjectTraceDeleteView.as_view(),
        name="project-traces-delete",
    ),
    path(
        "project/run-summary/",
        ProjectRunSummaryBatchView.as_view(),
        name="project-run-summary-batch",
    ),
    path(
        "project/<uuid:project_id>/run-summary/",
        ProjectRunSummaryView.as_view(),
        name="project-run-summary",
    ),
    path(
        "internal/observe-media/",
        ObserveMediaCollectorView.as_view(),
        name="observe-media-collector",
    ),
    path(
        "export-schedules/",
        ExportScheduleListView.as_view(),
        name="export-schedule-list",
    ),
    path(
        "export-schedules/test-connection/",
        ExportScheduleConnectionTestView.as_view(),
        name="export-schedule-test-connection",
    ),
    path(
        "export-schedules/<uuid:schedule_id>/",
        ExportScheduleDetailView.as_view(),
        name="export-schedule-detail",
    ),
    path("bulk-exports/", BulkExportCreateView.as_view(), name="bulk-export-create"),
    path(
        "bulk-exports/<uuid:job_id>/",
        BulkExportDetailView.as_view(),
        name="bulk-export-detail",
    ),
    path(
        "embedding-projection/",
        EmbeddingProjectionView.as_view(),
        name="embedding-projection",
    ),
    path("alerts/", AlertView.as_view(), name="alerts"),
    path("alerts/options/", AlertOptionsView.as_view(), name="alert-options"),
    path(
        "alerts/error_feed/<uuid:alert_id>/test/",
        ErrorFeedAlertTestView.as_view(),
        name="error-feed-alert-test",
    ),
    path(
        "alerts/<str:kind>/<uuid:alert_id>/",
        AlertDetailView.as_view(),
        name="alert-detail",
    ),
    path(
        "internal/error-feed-v2/grouping/severity/claims/",
        ClaimSeverityView.as_view(),
        name="grouping-severity-claims",
    ),
    path(
        "internal/error-feed-v2/grouping/severity/attempts/<uuid:job_id>/",
        RenewSeverityView.as_view(),
        name="grouping-severity-renew",
    ),
    path(
        "internal/error-feed-v2/grouping/severity/attempts/<uuid:job_id>/reserve/",
        ReserveSeverityView.as_view(),
        name="grouping-severity-reserve",
    ),
    path(
        "internal/error-feed-v2/grouping/severity/attempts/<uuid:job_id>/settle/",
        SettleSeverityView.as_view(),
        name="grouping-severity-settle",
    ),
    path(
        "internal/error-feed-v2/grouping/severity/attempts/<uuid:job_id>/publish/",
        PublishSeverityView.as_view(),
        name="grouping-severity-publish",
    ),
    path(
        "internal/error-feed-v2/grouping/outbox/",
        GroupingOutboxView.as_view(),
        name="grouping-outbox",
    ),
    path(
        "internal/error-feed-v2/grouping/outbox/<uuid:event_id>/ack/",
        AcknowledgeGroupingOutboxView.as_view(),
        name="grouping-outbox-ack",
    ),
    path(
        "internal/error-feed-v2/grouping/feature-claims/",
        ClaimGroupingFeaturesView.as_view(),
        name="grouping-feature-claims",
    ),
    path(
        "internal/error-feed-v2/grouping/feature-attempts/<uuid:feature_job_id>/",
        RenewGroupingFeatureView.as_view(),
        name="grouping-feature-renew",
    ),
    path(
        "internal/error-feed-v2/grouping/feature-attempts/<uuid:feature_job_id>/complete/",
        CompleteGroupingFeatureView.as_view(),
        name="grouping-feature-complete",
    ),
    path(
        "internal/error-feed-v2/grouping/claims/",
        ClaimGroupingView.as_view(),
        name="grouping-claims",
    ),
    path(
        "internal/error-feed-v2/grouping/attempts/<uuid:attempt_id>/",
        UpdateGroupingAttemptView.as_view(),
        name="grouping-attempt",
    ),
    path(
        "internal/error-feed-v2/grouping/attempts/<uuid:attempt_id>/checkpoint/",
        GroupingCheckpointView.as_view(),
        name="grouping-checkpoint",
    ),
    path(
        "internal/error-feed-v2/grouping/attempts/<uuid:attempt_id>/reserve/",
        ReserveGroupingCallView.as_view(),
        name="grouping-call-reserve",
    ),
    path(
        "internal/error-feed-v2/grouping/attempts/<uuid:attempt_id>/settle/",
        SettleGroupingCallView.as_view(),
        name="grouping-call-settle",
    ),
    path(
        "internal/error-feed-v2/grouping/attempts/<uuid:attempt_id>/publish/",
        PublishGroupingView.as_view(),
        name="grouping-publish",
    ),
    path(
        "internal/error-feed-v2/notifications/",
        RecordTraceNotificationsView.as_view(),
        name="error-feed-v2-notifications",
    ),
    path(
        "internal/error-feed-v2/claims/",
        ClaimInvestigationsView.as_view(),
        name="error-feed-v2-claims",
    ),
    path(
        "internal/error-feed-v2/attempts/<uuid:attempt_id>/",
        UpdateInvestigationAttemptView.as_view(),
        name="error-feed-v2-attempt",
    ),
    path(
        "internal/error-feed-v2/attempts/<uuid:attempt_id>/conversation-evidence/",
        ConversationEvidenceView.as_view(),
        name="error-feed-v2-conversation-evidence",
    ),
    path(
        "internal/error-feed-v2/attempts/<uuid:attempt_id>/simulation-evidence/",
        SimulationEvidenceView.as_view(),
        name="error-feed-v2-simulation-evidence",
    ),
    path(
        "internal/error-feed-v2/reports/",
        PublishInvestigationView.as_view(),
        name="error-feed-v2-reports",
    ),
    # Public, API-key Observe query API (read-only, project scoped).
    path(
        "public/v1/projects/",
        PublicProjectListView.as_view(),
        name="public-query-projects",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/runs/",
        PublicRunListView.as_view(),
        name="public-query-runs",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/runs/<str:run_id>/",
        PublicRunDetailView.as_view(),
        name="public-query-run-detail",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/traces/",
        PublicTraceListView.as_view(),
        name="public-query-traces",
    ),
    # Public, API-key trace deletion (soft delete, audited, rate limited).
    # The bulk route comes before the detail route so "delete" is never read as
    # a trace id. Single delete is DELETE on the detail route below.
    re_path(
        r"^public/v1/projects/(?P<project_id>[0-9a-fA-F-]{32,36})/traces/delete/?$",
        PublicTraceBulkDeleteView.as_view(),
        name="public-trace-bulk-delete",
    ),
    # Public, API-key bulk tagging (add/remove, audited, rate limited); before
    # the detail routes so "tags" is never read as a trace id.
    re_path(
        r"^public/v1/projects/(?P<project_id>[0-9a-fA-F-]{32,36})/traces/tags/?$",
        PublicTraceTagsView.as_view(),
        name="public-trace-tags",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/traces/<str:trace_id>/",
        PublicTraceDetailView.as_view(),
        name="public-query-trace-detail",
    ),
    re_path(
        r"^public/v1/projects/(?P<project_id>[0-9a-fA-F-]{32,36})/traces/"
        r"(?P<trace_id>[^/]{1,128})$",
        PublicTraceDetailNoSlashView.as_view(),
        name="public-query-trace-detail-no-slash",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/threads/",
        PublicThreadListView.as_view(),
        name="public-query-threads",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/threads/<str:session_id>/delete/",
        PublicSessionDeleteView.as_view(),
        name="public-session-delete",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/threads/<str:session_id>/",
        PublicThreadDetailView.as_view(),
        name="public-query-thread-detail",
    ),
    # Public, API-key bulk trace export: start (write key) and poll.
    path(
        "public/v1/projects/<uuid:project_id>/exports/",
        PublicExportStartView.as_view(),
        name="public-export-start",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/exports/<uuid:export_id>/",
        PublicExportDetailView.as_view(),
        name="public-export-detail",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/export-schedules/",
        PublicExportScheduleListView.as_view(),
        name="public-export-schedule-list",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/export-schedules/<uuid:schedule_id>/",
        PublicExportScheduleDetailView.as_view(),
        name="public-export-schedule-detail",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/export-schedules/<uuid:schedule_id>/pause/",
        PublicExportSchedulePauseView.as_view(),
        name="public-export-schedule-pause",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/export-schedules/<uuid:schedule_id>/resume/",
        PublicExportScheduleResumeView.as_view(),
        name="public-export-schedule-resume",
    ),
    # Public, API-key automation rules: list and read, enable and disable.
    path(
        "public/v1/projects/<uuid:project_id>/automation-rules/",
        PublicAutomationRuleListView.as_view(),
        name="public-automation-rule-list",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/automation-rules/<uuid:rule_id>/",
        PublicAutomationRuleDetailView.as_view(),
        name="public-automation-rule-detail",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/automation-rules/<uuid:rule_id>/enable/",
        PublicAutomationRuleEnableView.as_view(),
        name="public-automation-rule-enable",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/automation-rules/<uuid:rule_id>/disable/",
        PublicAutomationRuleDisableView.as_view(),
        name="public-automation-rule-disable",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/eval-tasks/",
        PublicEvalTaskListView.as_view(),
        name="public-eval-tasks",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/eval-tasks/<uuid:task_id>/",
        PublicEvalTaskDetailView.as_view(),
        name="public-eval-task-detail",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/eval-tasks/<uuid:task_id>/pause/",
        PublicEvalTaskPauseView.as_view(),
        name="public-eval-task-pause",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/eval-tasks/<uuid:task_id>/resume/",
        PublicEvalTaskResumeView.as_view(),
        name="public-eval-task-resume",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/metrics/daily/",
        PublicDailyMetricsView.as_view(),
        name="public-query-metrics-daily",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/metrics/",
        PublicMetricsView.as_view(),
        name="public-query-metrics",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/scores/",
        PublicScoreListView.as_view(),
        name="public-query-scores",
    ),
    # Public, API-key dataset items from traces or spans (idempotent, audited).
    path(
        "public/v1/projects/<uuid:project_id>/datasets/<uuid:dataset_id>/items/",
        PublicDatasetItemsView.as_view(),
        name="public-dataset-items",
    ),
    # GET lists a project's comments; POST adds one (write-scoped key).
    path(
        "public/v1/projects/<uuid:project_id>/comments/",
        PublicCommentListView.as_view(),
        name="public-comments",
    ),
    # Public, API-key monitors: list, read, mute and unmute (write-scoped).
    path(
        "public/v1/projects/<uuid:project_id>/monitors/",
        PublicMonitorListView.as_view(),
        name="public-monitors",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/monitors/<uuid:monitor_id>/",
        PublicMonitorDetailView.as_view(),
        name="public-monitor-detail",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/monitors/<uuid:monitor_id>/mute/",
        PublicMonitorMuteView.as_view(),
        name="public-monitor-mute",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/monitors/<uuid:monitor_id>/unmute/",
        PublicMonitorUnmuteView.as_view(),
        name="public-monitor-unmute",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/users/",
        PublicUserListView.as_view(),
        name="public-query-users",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/media/<uuid:media_id>/",
        PublicMediaView.as_view(),
        name="public-media",
    ),
    # Public, API-key custom model prices (append-only history; no delete).
    path(
        "public/v1/model-prices/",
        PublicModelPriceListView.as_view(),
        name="public-model-prices",
    ),
    path(
        "public/v1/model-prices/<uuid:model_id>/",
        PublicModelPriceDetailView.as_view(),
        name="public-model-price-detail",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/annotation-queues/",
        PublicAnnotationQueueListView.as_view(),
        name="public-annotation-queues",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/annotation-queues/<uuid:queue_id>/items/",
        PublicQueueItemsView.as_view(),
        name="public-annotation-queue-items",
    ),
    path(
        "public/v1/projects/<uuid:project_id>/annotation-queues/"
        "<uuid:queue_id>/items/<uuid:item_id>/complete/",
        PublicQueueItemCompleteView.as_view(),
        name="public-annotation-queue-item-complete",
    ),
    # Public, API-key score configs (annotation labels; no update or delete).
    path(
        "public/v1/score-configs/",
        PublicScoreConfigListView.as_view(),
        name="public-score-configs",
    ),
    path(
        "public/v1/score-configs/<uuid:label_id>/",
        PublicScoreConfigDetailView.as_view(),
        name="public-score-config-detail",
    ),
    # Imagine analysis — trigger + poll for dynamic analysis results
    path("imagine-analysis/", ImagineAnalysisView.as_view(), name="imagine-analysis"),
    path(
        "insights/configs/",
        InsightConfigListView.as_view(),
        name="insight-configs",
    ),
    path(
        "insights/configs/<uuid:config_id>/",
        InsightConfigDetailView.as_view(),
        name="insight-config-detail",
    ),
    path("insights/draft/", InsightDraftView.as_view(), name="insight-draft"),
    path("insights/preview/", InsightPreviewView.as_view(), name="insight-preview"),
    path("insights/estimate/", InsightEstimateView.as_view(), name="insight-estimate"),
    path("insights/runs/", InsightRunCreateView.as_view(), name="insight-runs"),
    path(
        "insights/runs/<uuid:run_id>/",
        InsightRunDetailView.as_view(),
        name="insight-run-detail",
    ),
    path(
        "insights/runs/<uuid:run_id>/stop/",
        InsightRunStopView.as_view(),
        name="insight-run-stop",
    ),
    path(
        "insights/runs/<uuid:run_id>/units/",
        InsightRunUnitsView.as_view(),
        name="insight-run-units",
    ),
    path(
        "insights/runs/<uuid:run_id>/media/",
        InsightRunMediaView.as_view(),
        name="insight-run-media",
    ),
    path(
        "insights/runs/<uuid:run_id>/ask/",
        InsightRunAskView.as_view(),
        name="insight-run-ask",
    ),
    # The Insights agent's evidence broker (PROTOCOL_V2): no trailing slash,
    # the agent posts to <base>/<op>.
    *(
        path(
            f"internal/insights/evidence/{op}",
            InsightEvidenceView.as_view(op=op),
            name=f"insight-evidence-{op}",
        )
        for op in ("manifest", "fields", "media")
    ),
    path(
        "instant-eval/runs/",
        InstantEvalRunsView.as_view(),
        name="instant-eval-runs",
    ),
    path(
        "instant-eval/estimate/",
        InstantEvalEstimateView.as_view(),
        name="instant-eval-estimate",
    ),
    path(
        "instant-eval/start/",
        InstantEvalStartView.as_view(),
        name="instant-eval-start",
    ),
    path(
        "instant-eval/summary/",
        InstantEvalSummaryView.as_view(),
        name="instant-eval-summary",
    ),
    path(
        "instant-eval/rows/",
        InstantEvalRowsView.as_view(),
        name="instant-eval-rows",
    ),
    path(
        "instant-eval/export/",
        InstantEvalExportView.as_view(),
        name="instant-eval-export",
    ),
    path(
        "instant-eval/control/",
        InstantEvalControlView.as_view(),
        name="instant-eval-control",
    ),
    # Agent graph — explicit path because @action doesn't register reliably with Granian reload
    path(
        "trace/agent_graph/",
        TraceView.as_view({"get": "agent_graph", "post": "agent_graph"}),
        name="trace-agent-graph",
    ),
    # Legacy OTLP endpoints — fi-collector is the primary OTLP ingestion path (June 2026; root-level routes in tfc/urls.py also migrated)
    # path("v1/traces", OTLPTraceView.as_view(), name="otlp-traces"),
    # path("v1/traces/", OTLPTraceView.as_view(), name="otlp-traces-slash"),
    path("v1/health", OTLPHealthView.as_view(), name="otlp-health"),
    # Legacy endpoint (deprecated, use v1/traces)
    # path("otlp/v1/traces", OTLPTraceHTTPView.as_view(), name="otel-traces-http-legacy"),
    path("bulk-annotation/", BulkAnnotationView.as_view(), name="bulk-annotations"),
    path(
        "get-annotation-labels/",
        GetAnnotationLabelsView.as_view(),
        name="get-annotation-labels",
    ),
    path("shared/<str:token>/", resolve_shared_link, name="resolve-shared-link"),
    path(
        "shared/<str:token>/sidebar/",
        SharedIssueSidebarView.as_view(),
        name="resolve-shared-issue-sidebar",
    ),
    path(
        "shared/<str:token>/traces/<str:trace_id>/",
        resolve_shared_issue_trace,
        name="resolve-shared-issue-trace",
    ),
    path("users/", UsersView.as_view(), name="users"),
    path("users/get_code_example/", GetUserCodeExampleView.as_view(), name="users"),
    # Deprecated — replaced by /feed/ endpoints (TH-3816 Phase 5)
    # path(
    #     "trace-error-analysis/clusters/feed/",
    #     ErrorClusterFeedView.as_view(),
    #     name="error-clusters-feed",
    # ),
    # path(
    #     "trace-error-analysis/clusters/<str:cluster_id>/",
    #     ErrorClusterDetailView.as_view(),
    #     name="error-cluster-detail",
    # ),
    path(
        "trace-error-analysis/<str:trace_id>/",
        TraceErrorAnalysisView.as_view(),
        name="trace-error-analysis",
    ),
    path(
        "trace-error-task/<str:project_id>/",
        TraceErrorTaskView.as_view(),
        name="trace-error-task",
    ),
    # Error Feed API
    path(
        "feed/escalation-settings/",
        FeedEscalationSettingsView.as_view(),
        name="feed-escalation-settings",
    ),
    path("feed/issues/", FeedListView.as_view(), name="feed-issues-list"),
    path("feed/issues/stats/", FeedStatsView.as_view(), name="feed-issues-stats"),
    path(
        "feed/issues/<str:cluster_id>/",
        FeedDetailView.as_view(),
        name="feed-issue-detail",
    ),
    path(
        "feed/issues/<str:cluster_id>/redirect/",
        FeedRedirectView.as_view(),
        name="feed-issue-redirect",
    ),
    path(
        "feed/issues/<str:cluster_id>/overview/",
        FeedOverviewView.as_view(),
        name="feed-issue-overview",
    ),
    path(
        "feed/issues/<str:cluster_id>/traces/",
        FeedTracesView.as_view(),
        name="feed-issue-traces",
    ),
    path(
        "feed/issues/<str:cluster_id>/trends/",
        FeedTrendsView.as_view(),
        name="feed-issue-trends",
    ),
    path(
        "feed/issues/<str:cluster_id>/sidebar/",
        FeedSidebarView.as_view(),
        name="feed-issue-sidebar",
    ),
    path(
        "feed/issues/<str:cluster_id>/root-cause/",
        FeedRootCauseView.as_view(),
        name="feed-issue-root-cause",
    ),
    path(
        "feed/issues/<str:cluster_id>/deep-analysis/",
        FeedDeepAnalysisView.as_view(),
        name="feed-issue-deep-analysis",
    ),
    # Linear integration
    path(
        "feed/issues/<str:cluster_id>/create-linear-issue/",
        CreateLinearIssueView.as_view(),
        name="feed-create-linear-issue",
    ),
    path(
        "feed/integrations/linear/teams/",
        LinearTeamsView.as_view(),
        name="feed-linear-teams",
    ),
    # Dashboard widget nested routes
    path(
        "dashboard/<uuid:dashboard_pk>/widgets/",
        DashboardWidgetViewSet.as_view({"get": "list", "post": "create"}),
        name="dashboard-widget-list",
    ),
    path(
        "dashboard/<uuid:dashboard_pk>/widgets/preview/",
        DashboardWidgetViewSet.as_view({"post": "preview_query"}),
        name="dashboard-widget-preview",
    ),
    path(
        "dashboard/<uuid:dashboard_pk>/widgets/reorder/",
        DashboardWidgetViewSet.as_view({"post": "reorder"}),
        name="dashboard-widget-reorder",
    ),
    path(
        "dashboard/<uuid:dashboard_pk>/widgets/<uuid:pk>/",
        DashboardWidgetViewSet.as_view(
            {
                "get": "retrieve",
                "put": "update",
                "patch": "partial_update",
                "delete": "destroy",
            }
        ),
        name="dashboard-widget-detail",
    ),
    path(
        "dashboard/<uuid:dashboard_pk>/widgets/<uuid:pk>/query/",
        DashboardWidgetViewSet.as_view({"post": "execute_query"}),
        name="dashboard-widget-query",
    ),
    path(
        "dashboard/<uuid:dashboard_pk>/widgets/<uuid:pk>/duplicate/",
        DashboardWidgetViewSet.as_view({"post": "duplicate_widget"}),
        name="dashboard-widget-duplicate",
    ),
    path(
        "eval-task/dataset-source/",
        EvalTaskDatasetSourceCreateView.as_view(),
        name="eval-task-dataset-source",
    ),
    path(
        "eval-task/<uuid:task_id>/dataset-progress/",
        EvalTaskDatasetProgressView.as_view(),
        name="eval-task-dataset-progress",
    ),
    path(
        "eval-task/<uuid:task_id>/run-dataset/",
        EvalTaskDatasetRunView.as_view(),
        name="eval-task-dataset-run",
    ),
    path("why/events/", WhyEventsView.as_view(), name="why-events"),
    path("why/series/", WhySeriesView.as_view(), name="why-series"),
    path(
        "why/change-points/",
        WhyChangePointsView.as_view(),
        name="why-change-points",
    ),
    path("why/compare/", WhyCompareView.as_view(), name="why-compare"),
    *router.urls,
]

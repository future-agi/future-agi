from django.urls import include, path
from rest_framework.routers import DefaultRouter

from model_hub.views.ai_eval_writer import AIEvalWriterView
from model_hub.views.ai_filter import AIFilterView
from model_hub.views.annotation_queues import (
    AnnotationQueueViewSet,
    AutomationRuleViewSet,
    QueueItemViewSet,
)
from model_hub.views.best_of import DatasetBestOfView
from model_hub.views.bulk_delete_evals import BulkDeleteEvalsView
from model_hub.views.composite_jury import (
    CompositeJuryConfigView,
    CompositeJuryReportView,
)
from model_hub.views.custom_model import (
    CustomAIModelCreateView,
    CustomAIModelDetailsView,
    CustomAIModelListView,
    CustomAIModelPriceHistoryView,
    CustomAIModelView,
    DeleteCustomAIModelView,
    EditCustomModel,
    UpdateBaselineDatasetCustomAIModelView,
    UpdateMetricCustomAIModelView,
)
from model_hub.views.dataset_audit import DatasetAuditView
from model_hub.views.dataset_classification import DatasetClassificationView
from model_hub.views.dataset_optimization import DatasetOptimizationViewSet
from model_hub.views.dataset_results import DatasetResultsView
from model_hub.views.dataset_runs import DatasetBaselineView
from model_hub.views.dataset_share import (
    DatasetAccessView,
    WorkspaceSharingPolicyView,
)
from model_hub.views.dataset_splits import (
    DatasetSplitDetailView,
    DatasetSplitExportView,
    DatasetSplitMembershipView,
    DatasetSplitsView,
)
from model_hub.views.dataset_version_changes import DatasetVersionChangesView
from model_hub.views.dataset_version_table import DatasetVersionTableView
from model_hub.views.dataset_versions import (
    DatasetVersionDetailView,
    DatasetVersionListView,
    DatasetVersionResolveView,
)
from model_hub.views.datasets.add_rows.existing_dataset import AddRowsFromExistingView
from model_hub.views.datasets.add_rows.huggingface import AddRowsFromHuggingFaceView
from model_hub.views.datasets.add_rows.synthetic import AddSyntheticData
from model_hub.views.datasets.create.dataset_from_experiment import (
    CreateDatasetFromExpView,
)
from model_hub.views.datasets.create.empty_dataset import CreateEmptyDatasetView
from model_hub.views.datasets.create.file_upload import (
    CreateDatasetFromLocalFileView,
    DatasetCreationProgressView,
)
from model_hub.views.datasets.create.huggingface import (
    CreateDatasetFromHuggingFaceView,
    GetHuggingFaceDatasetConfigView,
)
from model_hub.views.datasets.create.synthetic import (
    CreateSyntheticDataset,
    GetSyntheticDatasetConfigView,
    UpdateSyntheticDatasetConfigView,
)
from model_hub.views.derived_metrics import DatasetDerivedMetricsView
from model_hub.views.derived_variables import (
    extract_derived_variables,
    get_dataset_derived_variables_view,
    get_derived_variable_schema_view,
    get_prompt_derived_variables,
    preview_derived_variables,
)
from model_hub.views.develop_annotations import (
    AnnotationsLabelsViewSet,
    AnnotationSummaryView,
    AnnotationsViewSet,
    AnnotationTaskViewSet,
    UserViewSet,
)
from model_hub.views.develop_dataset import *  # noqa: F403
from model_hub.views.develop_dataset import (
    ColumnConfigView,
    GetCellDataView,
    GetDatasetsView,
    GetEmbeddingsListView,
    GetEvalConfigView,
    GetJsonColumnSchemaView,
    SingleRowEvaluationView,
    StopUserEvalView,
)
from model_hub.views.develop_optimisation import (
    OptimisationCreateView,
    OptimizationDatasetDetailView,
    OptimizationDatasetListView,
    get_metrics_by_column,
)
from model_hub.views.develop_optimiser import OptimizationDetailView
from model_hub.views.dynamic_columns import (
    AddApiColumnView,
    AddVectorDBColumnView,
    ClassifyColumnView,
    ConditionalColumnView,
    ExtractEntitiesView,
    ExtractJsonColumnView,
    GetOperationConfigView,
    PreviewDatasetOperationView,
    RerunOperationView,
)
from model_hub.views.eval_agreement import EvalAgreementView
from model_hub.views.eval_group import EvalGroupView
from model_hub.views.eval_improve import EvalImproveView
from model_hub.views.eval_runner import (
    CustomEvalTemplateCreateView,
    DatasetEvalStatsView,
    EvalTemplateCreateView,
    EvalUserTemplateCreateView,
)
from model_hub.views.eval_summary_templates import (
    EvalSummaryTemplateDetailView,
    EvalSummaryTemplateListView,
)
from model_hub.views.eval_version_impact import EvalVersionImpactView
from model_hub.views.experiment_ci_summary import (
    ExperimentCICommentView,
    ExperimentCISummaryView,
)
from model_hub.views.experiment_feedback_v2 import (
    ExperimentFeedbackCreateV2View,
    ExperimentFeedbackDetailsV2View,
    ExperimentFeedbackGetTemplateV2View,
    ExperimentFeedbackSubmitV2View,
)
from model_hub.views.experiment_frozen_results import (
    ExperimentFrozenResultsDetailView,
    ExperimentFrozenResultsListView,
)
from model_hub.views.experiment_run_traces import ExperimentRunTracesView
from model_hub.views.experiment_schedules import ExperimentScheduleView
from model_hub.views.experiment_summary import SummaryBindingView, SummaryScoresView
from model_hub.views.experiments import (
    AddExperimentEvalView,
    DatasetExperimentsView,
    DownloadExperimentsView,
    ExperimentComparisonDetailsView,
    ExperimentDatasetComparisonV2View,
    ExperimentDatasetComparisonView,
    ExperimentDeleteV2View,
    ExperimentDeleteView,
    ExperimentDerivedVariablesView,
    ExperimentEvaluationStatsView,
    ExperimentJsonSchemaView,
    ExperimentListAPIView,
    ExperimentListV2APIView,
    ExperimentNameSuggestionView,
    ExperimentNameValidationView,
    ExperimentRerunCellsV2View,
    ExperimentRerunV2View,
    ExperimentRerunView,
    ExperimentsTableDetailView,
    ExperimentsTableV2CarryOverPreviewView,
    ExperimentsTableV2CreateView,
    ExperimentsTableV2DetailView,
    ExperimentsTableView,
    ExperimentStatsV2View,
    ExperimentStatsView,
    ExperimentStopV2View,
    GetRowDiffV2View,
    GetRowDiffView,
    RunAdditionalEvaluationsView,
)
from model_hub.views.expression_columns import ExpressionColumnView
from model_hub.views.judge_agreement import JudgeAgreementView
from model_hub.views.kb import KnowledgeBaseViewSet
from model_hub.views.knowledge_base import KnowledgeBaseView
from model_hub.views.leaderboards import (
    LeaderboardDetailView,
    LeaderboardsView,
)
from model_hub.views.metric import (
    AllMetricApiView,
    CreateMetricApiView,
    EditMetricApiView,
    GetMetricTagOptions,
    MetricApiView,
    TestMetric,
)
from model_hub.views.optimize_dataset import (
    OptimizeDatasetColumnConfig,
    OptimizeDatasetGet,
    OptimizeDatasetList,
    OptimizeDatasetPromptExploreColumnConfig,
    OptimizeDatasetRightColumnConfig,
    OptimizedDatasetKbView,
    OptimizedDatasetView,
    OptimizeDetailView,
    RightAnswerResultsView,
    TemplateExploreView,
    TemplateResultsView,
)
from model_hub.views.overview import OverviewView
from model_hub.views.pairwise_judges import (
    PairwiseJudgeCancelView,
    PairwiseJudgeCreateView,
    PairwiseJudgeDetailView,
)
from model_hub.views.pairwise_preferences import PairwisePreferenceView
from model_hub.views.performance import (
    GetPerformanceOptionsView,
    GetPerformanceTagDistributionView,
    PerformanceDetailsExport,
    PerformanceDetailsView,
    PerformanceView,
)
from model_hub.views.performance_report import (
    PerformanceReportApiView,
    PerformanceReportDetailApiView,
)
from model_hub.views.project_automation import ProjectAutomationRuleViewSet
from model_hub.views.prompt_base_template import PromptBaseTemplateViewSet
from model_hub.views.prompt_folder import PromptFolderViewSet
from model_hub.views.prompt_labels import PromptLabelViewSet
from model_hub.views.prompt_metrics import (
    FetchPromptMetricsNullView,
    FetchPromptMetricsSpanView,
    FetchPromptObserveMetricsView,
)
from model_hub.views.prompt_template import (  # UserResponseSchemaView,
    ColumnValuesAPIView,
    PromptExecutionViewSet,
    PromptHistoryExecutionViewSet,
    PromptTemplateViewSet,
    UploadFileView,
    UserResponseSchemaViewSet,
)
from model_hub.views.result_columns import ResultColumnsView, ResultColumnValuesView
from model_hub.views.results_analysis import ResultsAnalysisView
from model_hub.views.results_runs import ResultsRunsView
from model_hub.views.results_to_dataset import (
    NewResultsToDatasetView,
    ResultsToDatasetView,
)
from model_hub.views.row_activity import RowActivityView
from model_hub.views.row_runs import DatasetRowRunsView
from model_hub.views.run_comparison import RunComparisonView
from model_hub.views.run_prompt import *  # noqa: F403
from model_hub.views.run_prompt import (
    ApiKeyViewSet,
    LitellmAPIView,
    LiteLLMModelListView,
)
from model_hub.views.scores import ScoreViewSet
from model_hub.views.secrets import SecretViewSet
from model_hub.views.separate_evals import (
    CellErrorLocalizerView,
    CompositeEvalAdhocExecuteView,
    CompositeEvalCreateView,
    CompositeEvalDetailView,
    CompositeEvalExecuteView,
    DeleteEvalTemplateView,
    DuplicateEvalTemplateView,
    EvalCodeSnippetAPIView,
    EvalFeedbackListView,
    EvalMetricView,
    EvalPlayGroundAPIView,
    EvalPlayGroundFeedbackAPIView,
    EvalTemplateBulkDeleteView,
    EvalTemplateCreateV2View,
    EvalTemplateDetailView,
    EvalTemplateExportView,
    EvalTemplateImportView,
    EvalTemplateListChartsView,
    EvalTemplateListView,
    EvalTemplateVersionCreateView,
    EvalTemplateVersionListView,
    EvalUsageStatsView,
    GetAPICallLogDetailsView,
    GetAPICallLogView,
    GetEvalTemplateNameView,
    GetEvalTemplates,
    GroundTruthDataView,
    GroundTruthDeleteView,
    GroundTruthListView,
    GroundTruthSetupView,
    GroundTruthStatusView,
    GroundTruthTriggerEmbeddingView,
    GroundTruthUploadView,
    RestoreVersionView,
    SetDefaultVersionView,
    TestEvaluationTemplateAPIView,
    UpdateEvalTemplateView,
)
from model_hub.views.separate_evals import (
    EvalTemplateUpdateView as EvalTemplateUpdateViewV2,
)
from model_hub.views.task_comparison import (
    ResultsMatchView,
    TaskCompareView,
    TaskReviewView,
)
from model_hub.views.tools import ToolsViewSet
from model_hub.views.tts_voices import TTSVoiceViewSet
from model_hub.views.workspace_tags import (
    ExperimentTagsView,
    WorkspaceTagDetailView,
    WorkspaceTagsView,
)

# isort: split

from model_hub.views.dataset_collab_comments import (
    DatasetCommentsView,
    DatasetRowCommentsView,
    DatasetRowCommentView,
)
from model_hub.views.dataset_preview_promote import DatasetPreviewPromoteRunView
from model_hub.views.dataset_quick_tests import DatasetQuickTestsView
from model_hub.views.dataset_result_reviews import (
    DatasetResultReviewsView,
    PublicReviewItemView,
    PublicReviewView,
    QueueReviewInviteDetailView,
    QueueReviewInvitesView,
)
from model_hub.views.dataset_row_read import DatasetRowReadView
from model_hub.views.dataset_runs import DatasetExperimentRunsView
from model_hub.views.dataset_schema import DatasetSchemaView
from model_hub.views.dataset_views import (
    DatasetSavedViewDetailView,
    DatasetSavedViewsView,
)
from model_hub.views.dataset_voice_summary import DatasetVoiceSummaryView
from model_hub.views.develop_dataset import UserEvalStatusView
from model_hub.views.eval_mapping_preview import EvalMappingPreviewView
from model_hub.views.execute_code import SandboxedExecutePythonCodeView
from model_hub.views.experiment_iterate import IterateRunsView, IterateSessionView
from model_hub.views.experiment_recording import ExperimentRunRecordView
from model_hub.views.experiment_run_api import (
    ExperimentRunDetailView,
    ExperimentRunItemsView,
    ExternalRunCreateView,
    ExternalRunEvaluationView,
    ExternalRunResultsView,
)
from model_hub.views.experiment_run_control import (
    ExperimentResumeV2View,
    ExperimentRunControlView,
)
from model_hub.views.experiment_run_trace_source import TraceRunCreateView
from model_hub.views.experiment_trend import ExperimentTrendView
from model_hub.views.external_metrics import ExternalMetricsView
from model_hub.views.http_endpoint_test import HttpEndpointTestView
from model_hub.views.mcp_tool_test import McpToolCallView, McpToolListView
from model_hub.views.run_paths import RunPathsView
from model_hub.views.separate_evals import VersionCompareView
from model_hub.views.version_evaluations import (
    EndpointOriginView,
    VersionEvaluationCancelView,
    VersionEvaluationCreateView,
    VersionEvaluationDetailView,
    VersionEvaluationVerdictsView,
)

router = DefaultRouter()
router.register(r"kb", KnowledgeBaseViewSet, basename="knowledge-base")
router.register(r"api-keys", ApiKeyViewSet, basename="api-key")
router.register(r"tools", ToolsViewSet, basename="tool")
router.register(r"tts-voices", TTSVoiceViewSet, basename="tts-voices")
router.register(r"prompt-labels", PromptLabelViewSet, basename="prompt-label")
router.register(r"prompt-folders", PromptFolderViewSet, basename="prompt-folder")
router.register(r"eval-groups", EvalGroupView, basename="eval-groups")
router.register(
    r"prompt-base-templates", PromptBaseTemplateViewSet, basename="prompt-base-template"
)
router.register(r"secrets", SecretViewSet, basename="secret")
router.register(r"prompt-templates", PromptTemplateViewSet, basename="prompt-templates")
router.register(
    r"prompt-executions", PromptExecutionViewSet, basename="prompt-executions"
)
router.register(
    r"prompt-history-executions",
    PromptHistoryExecutionViewSet,
    basename="prompt-history-executions",
)
router.register(r"feedback", FeedbackViewSet, basename="feedback")  # noqa: F405
router.register(r"annotation-tasks", AnnotationTaskViewSet, basename="annotation-tasks")
router.register(r"annotations", AnnotationsViewSet, basename="annotations")
router.register(
    r"annotations-labels", AnnotationsLabelsViewSet, basename="annotations-labels"
)
router.register(
    r"annotation-queues", AnnotationQueueViewSet, basename="annotation-queues"
)
router.register(
    r"projects/(?P<project_id>[^/.]+)/automation-rules",
    ProjectAutomationRuleViewSet,
    basename="project-automation-rules",
)
router.register(r"scores", ScoreViewSet, basename="scores")
router.register(
    r"organizations/(?P<organization_id>[^/.]+)/users", UserViewSet, basename="user"
)
router.register(
    r"response_schema", UserResponseSchemaViewSet, basename="response_schema"
)
router.register(
    r"dataset-optimization", DatasetOptimizationViewSet, basename="dataset-optimization"
)


queue_items_router = DefaultRouter()
queue_items_router.register(r"items", QueueItemViewSet, basename="queue-items")
queue_items_router.register(
    r"automation-rules", AutomationRuleViewSet, basename="automation-rules"
)

urlpatterns = [
    path("skills/", include("model_hub.urls_skills_hub")),
    path("", include(router.urls)),
    path(
        "annotation-queues/<uuid:queue_id>/",
        include(queue_items_router.urls),
    ),
    path("upload-file/", UploadFileView.as_view(), name="upload-file"),
    # Custom Models
    path("custom-models/", CustomAIModelView.as_view(), name="custom-model-view"),
    path(
        "custom-models/list/", CustomAIModelListView.as_view(), name="custom-model-list"
    ),
    path(
        "custom-models/<uuid:id>/",
        CustomAIModelDetailsView.as_view(),
        name="custom-model-detail",
    ),
    path(
        "custom_models/create/",
        CustomAIModelCreateView.as_view(),
        name="custom-model-create",
    ),
    path(
        "custom_models/update-baseline/<uuid:id>/",
        UpdateBaselineDatasetCustomAIModelView.as_view(),
        name="update-custom-model-baseline",
    ),
    path(
        "custom_models/update-metric/<uuid:id>/",
        UpdateMetricCustomAIModelView.as_view(),
        name="update-custom-model-metric",
    ),
    path("custom_models/edit/", EditCustomModel.as_view(), name="edit-cutom-model"),
    path(
        "custom_models/<uuid:id>/prices/",
        CustomAIModelPriceHistoryView.as_view(),
        name="custom-model-prices",
    ),
    path(
        "custom_models/delete/",
        DeleteCustomAIModelView.as_view(),
        name="delete-custom-model",
    ),
    # ==========================================================================
    path(
        "performance/<uuid:id>/",
        PerformanceView.as_view(),
        name="ai-model-performance",
    ),
    path(
        "performance/options/<uuid:model_id>/",
        GetPerformanceOptionsView.as_view(),
        name="get-performance-options",
    ),
    path(
        "performance/tag-distribution/<uuid:model_id>/",
        GetPerformanceTagDistributionView.as_view(),
        name="get-performance-tag-distribution",
    ),
    path(
        "performance/report/<uuid:model_id>/",
        PerformanceReportApiView.as_view(),
        name="performance-report",
    ),
    path(
        "performance/report/<uuid:model_id>/<uuid:report_id>/",
        PerformanceReportDetailApiView.as_view(),
        name="performance-report-detail",
    ),
    path(
        "performance/detail/<uuid:id>/",
        PerformanceDetailsView.as_view(),
        name="ai-model-performance-detail",
    ),
    path(
        "performance/export/<uuid:id>/",
        PerformanceDetailsExport.as_view(),
        name="ai-model-performance-export",
    ),
    path(
        "dataset/columns/<uuid:dataset_id>/",
        GetColumnDetailView.as_view(),  # noqa: F405
        name="get-dataset-column-details",
    ),
    path(
        "datasets/explanation-summary/<uuid:dataset_id>/",
        GetDatasetExplanationSummary.as_view(),
        name="get-dataset-explanation-summary",
    ),
    path(
        "datasets/explanation-summary/<uuid:dataset_id>/refresh/",
        RefreshDatasetExplanationSummary.as_view(),
        name="refresh-dataset-explanation-summary",
    ),
    path(
        "dataset/<uuid:dataset_id>/json-schema/",
        GetJsonColumnSchemaView.as_view(),
        name="get-json-column-schema",
    ),
    path(
        "custom-metric/<uuid:model_id>/",
        MetricApiView.as_view(),
        name="get-custom-metric",
    ),
    path("custom-metric/test/", TestMetric.as_view(), name="test-metric"),
    path(
        "custom-metric/create/",
        CreateMetricApiView.as_view(),
        name="create-custom-metric",
    ),
    path(
        "custom-metric/update/",
        EditMetricApiView.as_view(),
        name="update-custom-metric",
    ),
    path(
        "custom-metric/all/<uuid:model_id>/",
        AllMetricApiView.as_view(),
        name="get-all-custom-metric",
    ),
    path(
        "custom-metric/tag-options/<uuid:metric_id>/",
        GetMetricTagOptions.as_view(),
        name="custom-metric-tag-options",
    ),
    path("overview/", OverviewView.as_view(), name="overview"),
    path(
        "optimize-dataset/<uuid:model_id>/",
        OptimizedDatasetView.as_view(),
        name="optimize-dataset-view",
    ),
    path(
        "optimize-dataset/knowledge-base/",
        OptimizedDatasetKbView.as_view(),
        name="optimize-dataset-kb-view",
    ),
    path(
        "optimize-dataset/<uuid:model_id>/<uuid:optimization_id>/",
        OptimizeDetailView.as_view(),
        name="optimize-dataset-view",
    ),
    path(
        "optimize-dataset/<uuid:model_id>/right-answers/<uuid:optimization_id>/",
        RightAnswerResultsView.as_view(),
        name="get-results-optimize-right-answer",
    ),
    path(
        "optimize-dataset/<uuid:model_id>/prompt-template-result/<uuid:optimization_id>/",
        TemplateResultsView.as_view(),
        name="get-results-optimize-template",
    ),
    path(
        "optimize-dataset/<uuid:model_id>/prompt-template-explore/<uuid:optimization_id>/",
        TemplateExploreView.as_view(),
        name="get-explore-optimize-template",
    ),
    path(
        "optimize-dataset/<uuid:model_id>/column-config/",
        OptimizeDatasetColumnConfig.as_view(),
        name="optimize-dataset-column-config",
    ),
    path(
        "optimize-dataset/",
        OptimizeDatasetList.as_view(),
        name="optimize-dataset-list",
    ),
    path(
        "optimize-dataset/kb/<uuid:optim_id>/",
        OptimizeDatasetGet.as_view(),
        name="optimize-dataset-get",
    ),
    path(
        "optimize-dataset/<uuid:model_id>/column-config/right-answers/<uuid:optimization_id>/",
        OptimizeDatasetRightColumnConfig.as_view(),
        name="optimize-dataset-right-answer-column-config",
    ),
    path(
        "optimize-dataset/<uuid:model_id>/column-config/prompt-template-explore/<uuid:optimization_id>/",
        OptimizeDatasetPromptExploreColumnConfig.as_view(),
        name="optimize-dataset-prompt-template-explore-column-config",
    ),
    path(
        "kb/supported-embedding-models",
        KnowledgeBaseViewSet.as_view({"get": "supported_embedding_models"}),
        name="supported-embedding-models",
    ),
    path(
        "develops/create-dataset-from-local-file/",
        CreateDatasetFromLocalFileView.as_view(),
        name="create-dataset-from-local-file",
    ),
    path(
        "develops/dataset-creation-progress/<uuid:dataset_id>/",
        DatasetCreationProgressView.as_view(),
        name="dataset-creation-progress",
    ),
    path(
        "develops/<uuid:dataset_id>/extract-json-column/",
        ExtractJsonColumnView.as_view(),
        name="extract_json_column",
    ),
    path("embeddings/", GetEmbeddingsListView.as_view(), name="get-embeddings-list"),
    path(
        "embeddings/<str:type>/",
        GetEmbeddingsListView.as_view(),
        name="get-embedding-details",
    ),
    path(
        "datasets/<uuid:dataset_id>/add_vector_db_column/",
        AddVectorDBColumnView.as_view(),
        name="add_vector_db_column",
    ),
    path(
        "datasets/<str:dataset_id>/conditional-column/",
        ConditionalColumnView.as_view(),
        name="conditional-column",
    ),
    # path(
    #     "datasets/<uuid:dataset_id>/execute-code/",
    #     ExecutePythonCodeView.as_view(),
    #     name="execute-python",
    # ),
    path(
        "datasets/<uuid:dataset_id>/add-api-column/",
        AddApiColumnView.as_view(),
        name="add-api-column",
    ),
    path(
        "datasets/<uuid:dataset_id>/extract-entities/",
        ExtractEntitiesView.as_view(),
        name="extract-entities",
    ),
    path(
        "datasets/<uuid:dataset_id>/classify-column/",
        ClassifyColumnView.as_view(),
        name="classify-column",
    ),
    path(
        "datasets/<uuid:dataset_id>/preview/<str:operation_type>/",
        PreviewDatasetOperationView.as_view(),
        name="preview-dataset-operation",
    ),
    path(
        "develops/create-dataset-from-huggingface/",
        CreateDatasetFromHuggingFaceView.as_view(),
        name="create-dataset-from-huggingface",
    ),
    path(
        "develops/create-synthetic-dataset/",
        CreateSyntheticDataset.as_view(),
        name="create-synthetic-dataset",
    ),
    path(
        "develops/<uuid:dataset_id>/synthetic-config/",
        GetSyntheticDatasetConfigView.as_view(),
        name="get-synthetic-dataset-config",
    ),
    path(
        "develops/<uuid:dataset_id>/update-synthetic-config/",
        UpdateSyntheticDatasetConfigView.as_view(),
        name="update-synthetic-dataset-config",
    ),
    path(
        "develops/get-huggingface-dataset-config/",
        GetHuggingFaceDatasetConfigView.as_view(),
        name="get-huggingface-dataset-config",
    ),
    path(
        "datasets/huggingface/list/",
        GetHuggingFaceDatasetListView.as_view(),  # noqa: F405
        name="huggingface-dataset-list",
    ),
    path(
        "datasets/huggingface/detail/",
        GetHuggingFaceDatasetDetailView.as_view(),  # noqa: F405
        name="huggingface-dataset-detail",
    ),
    path(
        "develops/clone-dataset/<uuid:dataset_id>/",
        CloneDatasetView.as_view(),  # noqa: F405
        name="clone-dataset",
    ),
    path(
        "develops/add-as-new/",
        AddAsNewDataset.as_view(),  # noqa: F405
        name="add-as-new",
    ),
    path("develops/get-datasets/", GetDatasetsView.as_view(), name="get-datasets"),
    path(
        "develops/<uuid:dataset_id>/stop_user_eval/<uuid:eval_id>/",
        StopUserEvalView.as_view(),
        name="stop-user-eval",
    ),
    path(
        "develops/<uuid:dataset_id>/get-dataset-table/",
        GetDatasetTableView.as_view(),  # noqa: F405
        name="get-dataset-table",
    ),
    path(
        "develops/<uuid:experiment_dataset_id>/get-experiment-dataset-table/",
        GetExperimentDatasetTableView.as_view(),  # noqa: F405
        name="get-experiment-dataset-table",
    ),
    path(
        "develops/<uuid:exp_dataset_id>/create-dataset/",
        CreateDatasetFromExpView.as_view(),
        name="create-dataset",
    ),
    path(
        "develops/get-derived-datasets/<uuid:dataset_id>/",
        GetDerivedDatasets.as_view(),  # noqa: F405
        name="get-dataset-table",
    ),
    path("run-prompt/", LitellmAPIView.as_view(), name="litellm-api"),
    # path('set-api-key/', ApiKeyCreateView.as_view(), name='key-api'),
    path(
        "dataset/<str:dataset_id>/eval-stats/",
        DatasetEvalStatsView.as_view(),
        name="dataset-eval-stats",
    ),
    path(
        "dataset/<str:dataset_id>/annotation-summary/",
        AnnotationSummaryView.as_view(),
        name="dataset-eval-stats",
    ),
    path(
        "datasets/<uuid:dataset_id>/merge/",
        MergeDatasetView.as_view(),  # noqa: F405
        name="merge-dataset",
    ),
    path(
        "datasets/<uuid:dataset_id>/duplicate-rows/",
        DuplicateRowsView.as_view(),  # noqa: F405
        name="duplicate-rows",
    ),
    path(
        "datasets/<uuid:dataset_id>/duplicate/",
        DuplicateDatasetView.as_view(),  # noqa: F405
        name="duplicate-dataset",
    ),
    # Dataset version identity and source provenance (M1 compatibility API)
    path(
        "datasets/<uuid:dataset_id>/versions/",
        DatasetVersionListView.as_view(),
        name="dataset-version-list",
    ),
    path(
        "datasets/<uuid:dataset_id>/versions/resolve/",
        DatasetVersionResolveView.as_view(),
        name="dataset-version-resolve",
    ),
    path(
        "datasets/<uuid:dataset_id>/versions/<uuid:version_id>/",
        DatasetVersionDetailView.as_view(),
        name="dataset-version-detail",
    ),
    path(
        "datasets/<uuid:dataset_id>/versions/<uuid:version_id>/changes/",
        DatasetVersionChangesView.as_view(),
        name="dataset-version-changes",
    ),
    path(
        "datasets/<uuid:dataset_id>/versions/<uuid:version_id>/table/",
        DatasetVersionTableView.as_view(),
        name="dataset-version-table",
    ),
    # A dataset's live splits, their row membership and a split's export.
    path(
        "datasets/<uuid:dataset_id>/splits/",
        DatasetSplitsView.as_view(),
        name="dataset-splits",
    ),
    path(
        "datasets/<uuid:dataset_id>/splits/membership/",
        DatasetSplitMembershipView.as_view(),
        name="dataset-split-membership",
    ),
    path(
        "datasets/<uuid:dataset_id>/splits/export/",
        DatasetSplitExportView.as_view(),
        name="dataset-split-export",
    ),
    path(
        "datasets/<uuid:dataset_id>/splits/<uuid:split_id>/",
        DatasetSplitDetailView.as_view(),
        name="dataset-split-detail",
    ),
    path(
        "dataset/<str:dataset_id>/run-prompt-stats/",
        DatasetRunPromptStatsView.as_view(),  # noqa: F405
        name="dataset-run-prompt-stats",
    ),
    path(
        "eval-template/create/",
        EvalTemplateCreateView.as_view(),
        name="eval_template_create",
    ),
    path(
        "eval-user-template/create/",
        EvalUserTemplateCreateView.as_view(),
        name="eval_template_create",
    ),
    path(
        "optimisation/create/",
        OptimisationCreateView.as_view(),
        name="optimisation_create",
    ),
    path(
        "optimisation/update/<uuid:pk>/",
        OptimisationCreateView.as_view(),
        name="optimisation_update",
    ),
    path(
        "optimisation/",
        OptimizationDatasetListView.as_view(),
        name="optimization-dataset-list",
    ),
    path(
        "optimisation/<uuid:pk>/",
        OptimizationDatasetDetailView.as_view(),
        name="optimization-dataset-detail",
    ),
    path(
        "optimisation/<uuid:pk>/details/",
        OptimizationDetailView.as_view(),
        name="optimisation-details",
    ),
    path("metrics/by-column/", get_metrics_by_column, name="metrics-by-column"),
    path(
        "column-config/<uuid:column_id>/",
        ColumnConfigView.as_view(),
        name="column-config",
    ),
    path(
        "experiments/<uuid:experiment_id>/",
        DatasetExperimentsView.as_view(),
        name="experiments-list",
    ),
    path(
        "experiments/<uuid:experiment_id>/<uuid:row_id>/",
        DatasetExperimentsView.as_view(),
        name="experiments-row",
    ),
    # datasets/<uuid:dataset_id>/experiments/
    path(
        "experiment-detail/",
        ExperimentsTableDetailView.as_view(),
        name="experiments-detail",
    ),
    path(
        "experiments/",
        ExperimentsTableView.as_view(),
        name="experiments-create",
    ),
    path(
        "experiments/delete/", ExperimentDeleteView.as_view(), name="experiment-delete"
    ),
    path("experiments/re-run/", ExperimentRerunView.as_view(), name="experiment-rerun"),
    path(
        "experiments/<uuid:experiment_id>/comparisons/",
        ExperimentComparisonDetailsView.as_view(),
        name="experiment-comparisons",
    ),
    path(
        "experiments/<str:experiment_id>/run-evaluations/",
        RunAdditionalEvaluationsView.as_view(),
        name="run-additional-evaluations",
    ),
    path(
        "experiments/<uuid:experiment_id>/add-eval/",
        AddExperimentEvalView.as_view(),
        name="add-experiment-eval",
    ),
    path(
        "experiments/data/",
        ExperimentListAPIView.as_view(),
        name="api-experiments-list",
    ),
    path(
        "experiments/<str:experiment_id>/stats/",
        ExperimentStatsView.as_view(),
        name="experiment-stats",
    ),
    path(
        "experiments/<str:experiment_id>/download/",
        DownloadExperimentsView.as_view(),
        name="experiment-stats",
    ),
    path(
        "experiments/<str:experiment_id>/compare-experiments/",
        ExperimentDatasetComparisonView.as_view(),
        name="compare-experiment-datasets",
    ),
    path(
        "experiments/<uuid:experiment_id>/evaluations/<uuid:evaluation_id>/stats/",
        ExperimentEvaluationStatsView.as_view(),
        name="experiment-evaluation-stats",
    ),
    path(
        "datasets/get-base-columns/",
        GetBaseColumnsView.as_view(),  # noqa: F405
        name="get-base-columns",
    ),
    path(
        "datasets/get-compare-row/<uuid:compare_id>/<uuid:row_id>/",
        GetCompareDatasetRow.as_view(),  # noqa: F405
        name="get-compare-row",
    ),
    path(
        "datasets/delete-compare/<uuid:compare_id>/",
        GetCompareDatasetRow.as_view(),  # noqa: F405
        name="delete-compare",
    ),
    path(
        "datasets/<uuid:dataset_id>/compare-datasets/",
        CompareDatasetsView.as_view(),  # noqa: F405
        name="compare-datasets",
    ),
    path(
        "datasets/<uuid:dataset_id>/compare-datasets/add-eval/",
        AddCompareExperimentEvalView.as_view(),  # noqa: F405
        name="add-compare-experiment-eval",
    ),
    path(
        "datasets/compare/get-evals-list/",
        GetCompareEvalsListView.as_view(),  # noqa: F405
        name="compare-evals-list",
    ),
    path(
        "datasets/compare/preview-run-eval/",
        ComparePreviewRunEvalView.as_view(),  # noqa: F405
        name="compare-preview-run-eval",
    ),
    path(
        "datasets/<uuid:dataset_id>/compare-stats/",
        CompareDatasetsStatsView.as_view(),  # noqa: F405
        name="compare-datasets-stats",
    ),
    path(
        "datasets/<uuid:dataset_id>/compare-datasets/download/",
        DownloadComparisonDatasetView.as_view(),  # noqa: F405
        name="compare-datasets-download",
    ),
    path(
        "datasets/<uuid:dataset_id>/compare-datasets/start-eval/",
        CompareDatasetsStartEvalsProcess.as_view(),  # noqa: F405
        name="compare-datasets-start-eval",
    ),
    path(
        "develops/create-empty-dataset/",
        CreateEmptyDatasetView.as_view(),
        name="create-empty-dataset",
    ),
    path(
        "develops/get-datasets-names/",
        GetDatasetsNamesView.as_view(),  # noqa: F405
        name="get-datasets-names",
    ),
    path(
        "develops/<uuid:dataset_id>/add_expression_column/",
        ExpressionColumnView.as_view(),
        name="add-expression-column",
    ),
    path(
        "develops/<uuid:dataset_id>/add_static_column/",
        AddStaticColumnView.as_view(),  # noqa: F405
        name="add-static-column",
    ),
    path(
        "develops/<uuid:dataset_id>/add_multiple_static_columns/",
        AddMultipleStaticColumnsView.as_view(),  # noqa: F405
        name="add-multiple-static-columns",
    ),
    path(
        "develops/<uuid:dataset_id>/add_columns/",
        AddColumnsView.as_view(),  # noqa: F405
        name="add-columns",
    ),
    path(
        "develops/<uuid:dataset_id>/add_empty_columns/",
        AddEmptyColumnsView.as_view(),  # noqa: F405
        name="add-columns",
    ),
    path(
        "develops/<uuid:dataset_id>/add_empty_rows/",
        AddEmptyRowsView.as_view(),  # noqa: F405
        name="add-empty-rows",
    ),
    path(
        "develops/<uuid:dataset_id>/add_rows/",
        AddDataRowsView.as_view(),  # noqa: F405
        name="add-rows",
    ),
    path(
        "develops/create-dataset-manually/",
        ManuallyCreateDatasetView.as_view(),  # noqa: F405
        name="create-dataset-manually",
    ),
    path(
        "develops/add_rows_sdk/",
        AddSDKRowsView.as_view(),  # noqa: F405
        name="add-rows-sdk",
    ),
    path(
        "develops/add_rows_from_file/",
        AddRowsFromFile.as_view(),  # noqa: F405
        name="add-rows-file",
    ),
    path(
        "develops/<uuid:dataset_id>/add_rows_from_existing_dataset/",
        AddRowsFromExistingView.as_view(),
        name="add-rows-dataset",
    ),
    path(
        "develops/<uuid:dataset_id>/add_synthetic_data/",
        AddSyntheticData.as_view(),
        name="add-rows-dataset",
    ),
    path(
        "develops/<uuid:dataset_id>/add_rows_from_huggingface/",
        AddRowsFromHuggingFaceView.as_view(),
        name="add-rows-dataset",
    ),
    path(
        "develops/<uuid:dataset_id>/delete_column/<uuid:column_id>/",
        DeleteColumnView.as_view(),  # noqa: F405
        name="delete-column",
    ),
    path(
        "develops/<uuid:dataset_id>/delete_row/",
        DeleteRowView.as_view(),  # noqa: F405
        name="delete-row",
    ),
    path(
        "develops/delete_dataset/",
        DeleteDatasetView.as_view(),  # noqa: F405
        name="delete-dataset",
    ),
    path(
        "develops/<uuid:dataset_id>/update_column_name/<uuid:column_id>/",
        UpdateColumnNameView.as_view(),  # noqa: F405
        name="update-column-name",
    ),
    path(
        "develops/<uuid:dataset_id>/edit_dataset_behavior/",
        EditDatasetBehaviorView.as_view(),  # noqa: F405
        name="edit-dataset-behavior",
    ),
    path(
        "develops/<uuid:dataset_id>/update_cell_value/",
        UpdateCellValueView.as_view(),  # noqa: F405
        name="update-cell-value",
    ),
    path(
        "develops/<uuid:dataset_id>/update_column_type/<uuid:column_id>/",
        UpdateColumnTypeView.as_view(),  # noqa: F405
        name="update_column_type",
    ),
    path(
        "develops/<uuid:dataset_id>/download_dataset/",
        DownloadDatasetView.as_view(),  # noqa: F405
        name="download-dataset",
    ),
    # Evals endpoints
    path(
        "develops/<uuid:dataset_id>/add_user_eval/",
        AddUserEvalView.as_view(),  # noqa: F405
        name="add_user_eval",
    ),
    path(
        "create_custom_evals/",
        CustomEvalTemplateCreateView.as_view(),
        name="custom-eval-template-create",
    ),
    path(
        "develops/<uuid:dataset_id>/get_eval_structure/<uuid:eval_id>/",
        GetEvalStructureView.as_view(),  # noqa: F405
        name="get-eval-structure",
    ),
    path(
        "develops/<uuid:dataset_id>/column-runs/status/",
        DatasetColumnRunsStatusView.as_view(),  # noqa: F405
        name="dataset-column-runs-status",
    ),
    path(
        "develops/<uuid:dataset_id>/get_evals_list/",
        GetEvalsListView.as_view(),  # noqa: F405
        name="get-evals-list",
    ),
    path(
        "develops/get_function_list/",
        GetFunctionList.as_view(),  # noqa: F405
        name="get-function-list",
    ),
    path(
        "develops/<uuid:dataset_id>/start_evals_process/",
        StartEvalsProcess.as_view(),  # noqa: F405
        name="start-evals-process",
    ),
    path(
        "develops/<uuid:dataset_id>/delete_user_eval/<uuid:eval_id>/",
        DeleteEvalsView.as_view(),  # noqa: F405
        name="delete-evals",
    ),
    path(
        "develops/<uuid:dataset_id>/bulk_delete_user_evals/",
        BulkDeleteEvalsView.as_view(),
        name="bulk-delete-evals",
    ),
    path(
        "develops/<uuid:dataset_id>/delete_template_eval/<uuid:eval_id>/",
        DeleteTemplateEvalsView.as_view(),  # noqa: F405
        name="delete-template-evals",
    ),
    path(
        "develops/<uuid:dataset_id>/edit_and_run_user_eval/<uuid:eval_id>/",
        EditAndRunUserEvalView.as_view(),  # noqa: F405
        name="edit-and-run-column",
    ),
    path(
        "develops/<uuid:dataset_id>/preview_run_eval/",
        PreviewRunEvalView.as_view(),  # noqa: F405
        name="preview-run-eval",
    ),
    path(
        "develops/add_run_prompt_column/",
        AddRunPromptColumnView.as_view(),  # noqa: F405
        name="add-run-prompt-column",
    ),
    path(
        "develops/retrieve_run_prompt_column_config/",
        RetrieveRunPromptColumnConfigView.as_view(),  # noqa: F405
        name="retrieve-run-prompt-column-config",
    ),
    path(
        "develops/edit_run_prompt_column/",
        EditRunPromptColumnView.as_view(),  # noqa: F405
        name="edit-run-prompt-column",
    ),
    path(
        "develops/preview_run_prompt_column/",
        PreviewRunPromptColumnView.as_view(),  # noqa: F405
        name="preview-run-prompt-column",
    ),
    path(
        "develops/provider-status/",
        GetProviderStatusView.as_view(),  # noqa: F405
        name="provider-status",
    ),
    path("get-column-values/", ColumnValuesAPIView.as_view(), name="get-column-values"),
    path(
        "prompt/metrics/",
        FetchPromptObserveMetricsView.as_view(),
        name="fetch-prompt-observe-metrics",
    ),
    path(
        "prompt/span-metrics/",
        FetchPromptMetricsSpanView.as_view(),
        name="fetch-prompt-span-metrics",
    ),
    path(
        "prompt/metrics/empty-screen",
        FetchPromptMetricsNullView.as_view(),
        name="fetch-prompt-span-metrics-empty-screen",
    ),
    path(
        "develops/retrieve_run_prompt_options/",
        RetrieveRunPromptOptionsView.as_view(),  # noqa: F405
        name="retrieve-run-prompt-options",
    ),
    path("api/models_list/", LiteLLMModelListView.as_view(), name="model-list"),
    path("api/model_voices/", LiteLLMModelVoicesView.as_view(), name="model-voices"),
    path(
        "api/model_parameters/", ModelParametersView.as_view(), name="model-parameters"
    ),
    path("evaluate-rows/", SingleRowEvaluationView.as_view(), name="evaluate-rows"),
    path(
        "run-prompt-for-rows/",
        RunPromptForRowsView.as_view(),  # noqa: F405
        name="run_prompt_for_rows",
    ),
    path(
        "develops/<uuid:dataset_id>/get-row-data/",
        GetRowDataView.as_view(),  # noqa: F405
        name="get-row-data",
    ),
    path("develops/get-cell-data/", GetCellDataView.as_view(), name="get-cell-data"),
    path("develops/get-row-diff/", GetRowDiffView.as_view(), name="get-row-diff"),
    path("get-eval-logs", GetAPICallLogView.as_view(), name="get-eval-logs"),
    path(
        "cells/<uuid:cell_id>/run-error-localizer/",
        CellErrorLocalizerView.as_view(),
        name="cell-run-error-localizer",
    ),
    path(
        "get-eval-logs-details",
        GetAPICallLogDetailsView.as_view(),
        name="get-eval-logs-details",
    ),
    path("get-eval-metrics", EvalMetricView.as_view(), name="get-eval-metrics"),
    path(
        "get-eval-templates", GetEvalTemplates.as_view(), name="get-base-eval-templates"
    ),
    path(
        "get-eval-template-names",
        GetEvalTemplateNameView.as_view(),
        name="get-eval-template-names",
    ),
    path("get-eval-config", GetEvalConfigView.as_view(), name="get-eval-config"),
    path("knowledge-base/", KnowledgeBaseView.as_view(), name="knowledge-base"),
    path(
        "knowledge-base/list/",
        ListKnowledgeBaseDetailsView.as_view(),  # noqa: F405
        name="list-knowledge-base",
    ),
    path(
        "knowledge-base/get/",
        GetKnowledgeBaseDetailsView.as_view(),  # noqa: F405
        name="get-knowledge-base",
    ),
    path(
        "knowledge-base/files/",
        ExistingKnowledgeBaseView.as_view(),  # noqa: F405
        name="knowledge-base-files",
    ),
    path(
        "knowledge-base/readiness/",
        KnowledgeBaseReadinessView.as_view(),  # noqa: F405
        name="knowledge-base-readiness",
    ),
    path(
        "knowledge-base/files/retry/",
        KnowledgeBaseRetryIndexingView.as_view(),  # noqa: F405
        name="knowledge-base-files-retry",
    ),
    path("eval-playground/", EvalPlayGroundAPIView.as_view(), name="eval-playground"),
    path("eval-sdk-code/", EvalCodeSnippetAPIView.as_view(), name="eval-playground"),
    path(
        "eval-playground/feedback/",
        EvalPlayGroundFeedbackAPIView.as_view(),
        name="eval-playground-feedback",
    ),
    path(
        "update-eval-template/",
        UpdateEvalTemplateView.as_view(),
        name="update-eval-template",
    ),
    path(
        "delete-eval-template/",
        DeleteEvalTemplateView.as_view(),
        name="delete-eval-template",
    ),
    path(
        "duplicate-eval-template/",
        DuplicateEvalTemplateView.as_view(),
        name="duplicate-eval-template",
    ),
    path(
        "test-evaluation/",
        TestEvaluationTemplateAPIView.as_view(),
        name="test-evaluation-template",
    ),
    path("ai-filter/", AIFilterView.as_view(), name="ai-filter"),
    path("ai-eval-writer/", AIEvalWriterView.as_view(), name="ai-eval-writer"),
    path(
        "eval-summary-templates/",
        EvalSummaryTemplateListView.as_view(),
        name="eval-summary-templates",
    ),
    path(
        "eval-summary-templates/<uuid:template_id>/",
        EvalSummaryTemplateDetailView.as_view(),
        name="eval-summary-template-detail",
    ),
    # --- Evals Revamp endpoints (Phase 1-19) ---
    path(
        "eval-templates/list/",
        EvalTemplateListView.as_view(),
        name="eval-template-list",
    ),
    path(
        "eval-templates/list-charts/",
        EvalTemplateListChartsView.as_view(),
        name="eval-template-list-charts",
    ),
    path(
        "eval-templates/bulk-delete/",
        EvalTemplateBulkDeleteView.as_view(),
        name="eval-template-bulk-delete",
    ),
    path(
        "eval-templates/create-v2/",
        EvalTemplateCreateV2View.as_view(),
        name="eval-template-create-v2",
    ),
    path(
        "eval-templates/create-composite/",
        CompositeEvalCreateView.as_view(),
        name="eval-template-create-composite",
    ),
    path(
        "eval-templates/<uuid:template_id>/export/",
        EvalTemplateExportView.as_view(),
        name="eval-template-export",
    ),
    path(
        "eval-templates/import/",
        EvalTemplateImportView.as_view(),
        name="eval-template-import",
    ),
    path(
        "eval-templates/<uuid:template_id>/detail/",
        EvalTemplateDetailView.as_view(),
        name="eval-template-detail",
    ),
    path(
        "eval-templates/<uuid:template_id>/update/",
        EvalTemplateUpdateViewV2.as_view(),
        name="eval-template-update-v2",
    ),
    path(
        "eval-templates/<uuid:template_id>/versions/",
        EvalTemplateVersionListView.as_view(),
        name="eval-template-version-list",
    ),
    path(
        "eval-templates/<uuid:template_id>/versions/create/",
        EvalTemplateVersionCreateView.as_view(),
        name="eval-template-version-create",
    ),
    path(
        "eval-templates/<uuid:template_id>/versions/<uuid:version_id>/set-default/",
        SetDefaultVersionView.as_view(),
        name="eval-template-version-set-default",
    ),
    path(
        "eval-templates/<uuid:template_id>/versions/<uuid:version_id>/restore/",
        RestoreVersionView.as_view(),
        name="eval-template-version-restore",
    ),
    path(
        "eval-templates/<uuid:template_id>/versions/<str:version>/preview/",
        EvalVersionImpactView.as_view(),
        name="eval-template-version-impact",
    ),
    path(
        "eval-templates/<uuid:template_id>/usage/",
        EvalUsageStatsView.as_view(),
        name="eval-template-usage",
    ),
    path(
        "eval-templates/<uuid:template_id>/feedback-list/",
        EvalFeedbackListView.as_view(),
        name="eval-template-feedback-list",
    ),
    path(
        "eval-templates/<uuid:template_id>/judge-agreement/",
        JudgeAgreementView.as_view(),
        name="eval-template-judge-agreement",
    ),
    path(
        "eval-templates/<uuid:template_id>/composite/",
        CompositeEvalDetailView.as_view(),
        name="eval-template-composite-detail",
    ),
    path(
        "eval-templates/<uuid:template_id>/composite/execute/",
        CompositeEvalExecuteView.as_view(),
        name="eval-template-composite-execute",
    ),
    path(
        "eval-templates/composite/execute-adhoc/",
        CompositeEvalAdhocExecuteView.as_view(),
        name="eval-template-composite-execute-adhoc",
    ),
    path(
        "eval-templates/<uuid:template_id>/composite/jury/config/",
        CompositeJuryConfigView.as_view(),
        name="eval-template-composite-jury-config",
    ),
    path(
        "eval-templates/<uuid:template_id>/composite/jury/",
        CompositeJuryReportView.as_view(),
        name="eval-template-composite-jury-report",
    ),
    path(
        "eval-templates/<uuid:template_id>/agreement/",
        EvalAgreementView.as_view(),
        name="eval-agreement",
    ),
    path(
        "eval-templates/<uuid:template_id>/improve/",
        EvalImproveView.as_view(),
        name="eval-improve",
    ),
    path(
        "eval-templates/<uuid:template_id>/ground-truth/",
        GroundTruthListView.as_view(),
        name="eval-template-ground-truth-list",
    ),
    path(
        "eval-templates/<uuid:template_id>/ground-truth/upload/",
        GroundTruthUploadView.as_view(),
        name="eval-template-ground-truth-upload",
    ),
    path(
        "ground-truth/<uuid:ground_truth_id>/setup/",
        GroundTruthSetupView.as_view(),
        name="ground-truth-setup",
    ),
    path(
        "ground-truth/<uuid:ground_truth_id>/data/",
        GroundTruthDataView.as_view(),
        name="ground-truth-data",
    ),
    path(
        "ground-truth/<uuid:ground_truth_id>/status/",
        GroundTruthStatusView.as_view(),
        name="ground-truth-status",
    ),
    path(
        "ground-truth/<uuid:ground_truth_id>/embed/",
        GroundTruthTriggerEmbeddingView.as_view(),
        name="ground-truth-embed",
    ),
    path(
        "ground-truth/<uuid:ground_truth_id>/",
        GroundTruthDeleteView.as_view(),
        name="ground-truth-delete",
    ),
    # --- End Evals Revamp endpoints ---
    path(
        "columns/<uuid:column_id>/operation-config/",
        GetOperationConfigView.as_view(),
        name="get-operation-config",
    ),
    path(
        "columns/<uuid:column_id>/rerun-operation/",
        RerunOperationView.as_view(),
        name="rerun-operation",
    ),
    # Derived Variables endpoints
    path(
        "prompt-templates/<uuid:prompt_id>/derived-variables/",
        get_prompt_derived_variables,
        name="get-prompt-derived-variables",
    ),
    path(
        "prompt-templates/<uuid:prompt_id>/derived-variables/<str:column_name>/schema/",
        get_derived_variable_schema_view,
        name="get-derived-variable-schema",
    ),
    path(
        "prompt-templates/<uuid:prompt_id>/derived-variables/extract/",
        extract_derived_variables,
        name="extract-derived-variables",
    ),
    path(
        "prompt-templates/derived-variables/preview/",
        preview_derived_variables,
        name="preview-derived-variables",
    ),
    path(
        "datasets/<uuid:dataset_id>/derived-variables/",
        get_dataset_derived_variables_view,
        name="get-dataset-derived-variables",
    ),
    # Results reads: the runs catalog, the results grid, the baseline pin and
    # one row across runs.
    path(
        "datasets/<uuid:dataset_id>/runs/",
        ResultsRunsView.as_view(),
        name="dataset-results-runs",
    ),
    path(
        "datasets/<uuid:dataset_id>/results/",
        DatasetResultsView.as_view(),
        name="dataset-results",
    ),
    path(
        "datasets/<uuid:dataset_id>/baseline/",
        DatasetBaselineView.as_view(),
        name="dataset-baseline",
    ),
    path(
        "datasets/<uuid:dataset_id>/rows/<uuid:row_id>/runs/",
        DatasetRowRunsView.as_view(),
        name="dataset-row-runs",
    ),
    # One task side by side across runs, its per-user review state, and two
    # runs' rows matched by a key across datasets.
    path(
        "datasets/<uuid:dataset_id>/task-compare/",
        TaskCompareView.as_view(),
        name="dataset-task-compare",
    ),
    path(
        "datasets/<uuid:dataset_id>/task-compare/review/",
        TaskReviewView.as_view(),
        name="dataset-task-review",
    ),
    path("results/match/", ResultsMatchView.as_view(), name="results-match"),
    # Selected result copies; the new target is deliberately not a UUID.
    path(
        "datasets/new/rows/from-results/",
        NewResultsToDatasetView.as_view(),
        name="dataset-new-rows-from-results",
    ),
    path(
        "datasets/<uuid:dataset_id>/rows/from-results/",
        ResultsToDatasetView.as_view(),
        name="dataset-rows-from-results",
    ),
    # Experiment-level summary evaluators and their per-run scores.
    path(
        "experiments/v2/<uuid:experiment_id>/summary-evaluators/",
        SummaryBindingView.as_view(),
        name="experiment-summary-evaluators",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/runs/<uuid:run_id>/summary-scores/",
        SummaryScoresView.as_view(),
        name="experiment-summary-scores",
    ),
    # CI verdict of a run against the dataset's pinned baseline, and the same
    # verdict as a Markdown comment body.
    path(
        "experiments/v2/<uuid:experiment_id>/ci-summary/",
        ExperimentCISummaryView.as_view(),
        name="experiment-ci-summary",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/ci-summary/comment/",
        ExperimentCICommentView.as_view(),
        name="experiment-ci-comment",
    ),
    # Datasets V2 results analysis, classification, derived metrics,
    # best-of and result columns.
    path(
        "datasets/<uuid:dataset_id>/results/analysis/",
        ResultsAnalysisView.as_view(),
        name="dataset-results-analysis",
    ),
    path(
        "datasets/<uuid:dataset_id>/classification/",
        DatasetClassificationView.as_view(),
        name="dataset-classification",
    ),
    path(
        "datasets/<uuid:dataset_id>/derived-metrics/",
        DatasetDerivedMetricsView.as_view(),
        name="dataset-derived-metrics",
    ),
    path(
        "datasets/<uuid:dataset_id>/best-of/",
        DatasetBestOfView.as_view(),
        name="dataset-best-of",
    ),
    path(
        "datasets/<uuid:dataset_id>/result-columns/",
        ResultColumnsView.as_view(),
        name="dataset-result-columns",
    ),
    path(
        "datasets/<uuid:dataset_id>/result-columns/values/",
        ResultColumnValuesView.as_view(),
        name="dataset-result-column-values",
    ),
    # V2 Experiment APIs
    path(
        "experiments/v2/",
        ExperimentsTableV2CreateView.as_view(),
        name="experiments-v2-create",
    ),
    path(
        "experiments/v2/carry-over-preview/",
        ExperimentsTableV2CarryOverPreviewView.as_view(),
        name="experiments-v2-carry-over-preview",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/",
        ExperimentsTableV2DetailView.as_view(),
        name="experiments-v2-detail",
    ),
    path(
        "experiments/v2/list/",
        ExperimentListV2APIView.as_view(),
        name="experiments-v2-list",
    ),
    path(
        "experiments/v2/delete/",
        ExperimentDeleteV2View.as_view(),
        name="experiments-v2-delete",
    ),
    path(
        "experiments/v2/re-run/",
        ExperimentRerunV2View.as_view(),
        name="experiments-v2-rerun",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/rerun-cells/",
        ExperimentRerunCellsV2View.as_view(),
        name="experiments-v2-rerun-cells",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/stop/",
        ExperimentStopV2View.as_view(),
        name="experiments-v2-stop",
    ),
    path(
        "experiments/v2/suggest-name/<uuid:dataset_id>/",
        ExperimentNameSuggestionView.as_view(),
        name="experiments-v2-suggest-name",
    ),
    path(
        "experiments/v2/validate-name/",
        ExperimentNameValidationView.as_view(),
        name="experiments-v2-validate-name",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/rows/",
        DatasetExperimentsView.as_view(),
        name="experiments-v2-rows",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/rows/<uuid:row_id>/",
        DatasetExperimentsView.as_view(),
        name="experiments-v2-row-detail",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/stats/",
        ExperimentStatsV2View.as_view(),
        name="experiments-v2-stats",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/evaluations/<uuid:evaluation_id>/stats/",
        ExperimentEvaluationStatsView.as_view(),
        name="experiments-v2-eval-stats",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/compare-experiments/",
        ExperimentDatasetComparisonV2View.as_view(),
        name="experiments-v2-compare",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/comparisons/",
        ExperimentComparisonDetailsView.as_view(),
        name="experiments-v2-comparisons",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/download/",
        DownloadExperimentsView.as_view(),
        name="experiments-v2-download",
    ),
    path(
        "experiments/v2/row-diff/",
        GetRowDiffV2View.as_view(),
        name="experiments-v2-row-diff",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/json-schema/",
        ExperimentJsonSchemaView.as_view(),
        name="experiments-v2-json-schema",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/derived-variables/",
        ExperimentDerivedVariablesView.as_view(),
        name="experiments-v2-derived-variables",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/schedule/",
        ExperimentScheduleView.as_view(),
        name="experiment-schedule",
    ),
    # Experiment V2 Feedback
    path(
        "experiments/v2/<uuid:experiment_id>/feedback/get-template/",
        ExperimentFeedbackGetTemplateV2View.as_view(),
        name="experiments-v2-feedback-get-template",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/feedback/",
        ExperimentFeedbackCreateV2View.as_view(),
        name="experiments-v2-feedback-create",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/feedback/get-feedback-details/",
        ExperimentFeedbackDetailsV2View.as_view(),
        name="experiments-v2-feedback-details",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/feedback/submit-feedback/",
        ExperimentFeedbackSubmitV2View.as_view(),
        name="experiments-v2-feedback-submit",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/pairwise/judges/",
        PairwiseJudgeCreateView.as_view(),
        name="experiment-pairwise-judge-create",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/pairwise/judges/<uuid:job_id>/",
        PairwiseJudgeDetailView.as_view(),
        name="experiment-pairwise-judge-detail",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/pairwise/judges/<uuid:job_id>/cancel/",
        PairwiseJudgeCancelView.as_view(),
        name="experiment-pairwise-judge-cancel",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/pairwise/",
        PairwisePreferenceView.as_view(http_method_names=["post", "options"]),
        name="experiment-pairwise-preference",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/pairwise/summary/",
        PairwisePreferenceView.as_view(http_method_names=["get", "head", "options"]),
        name="experiment-pairwise-summary",
    ),
    path(
        "experiment-runs/compare/",
        RunComparisonView.as_view(),
        name="experiment-run-compare",
    ),
    path(
        "experiment-runs/<uuid:run_id>/traces/",
        ExperimentRunTracesView.as_view(),
        name="experiment-run-traces",
    ),
    # Frozen experiment results snapshots and regression diff comparison.
    path(
        "experiments/v2/<uuid:experiment_id>/frozen-results/",
        ExperimentFrozenResultsListView.as_view(),
        name="experiment-frozen-results-list",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/frozen-results/<str:snapshot_id>/",
        ExperimentFrozenResultsDetailView.as_view(),
        name="experiment-frozen-results-detail",
    ),
]
from model_hub.views.dataset_folders import (  # noqa: E402
    DatasetFoldersView,
    DatasetFolderView,
    MoveDatasetsToFolderView,
)
from model_hub.views.dataset_query import DatasetQueryView  # noqa: E402
from model_hub.views.dataset_stars import DatasetStarView  # noqa: E402

urlpatterns += [
    path(
        "datasets/<uuid:dataset_id>/star/",
        DatasetStarView.as_view(),
        name="dataset-star",
    ),
    path("dataset-folders/", DatasetFoldersView.as_view(), name="dataset-folders"),
    path(
        "dataset-folders/move-datasets/",
        MoveDatasetsToFolderView.as_view(),
        name="dataset-folders-move",
    ),
    path(
        "dataset-folders/<uuid:folder_id>/",
        DatasetFolderView.as_view(),
        name="dataset-folder",
    ),
    path("datasets/query/", DatasetQueryView.as_view(), name="datasets-query"),
    # The workspace tag registry and an experiment's tags.
    path(
        "experiments/v2/<uuid:experiment_id>/tags/",
        ExperimentTagsView.as_view(),
        name="experiment-tags-v2",
    ),
    path("tags/", WorkspaceTagsView.as_view(), name="workspace-tags"),
    path(
        "tags/<uuid:tag_id>/",
        WorkspaceTagDetailView.as_view(),
        name="workspace-tag-detail",
    ),
]

# Dataset imports: production traces, generated rows and saved sources.
from model_hub.views.dataset_imports import (  # noqa: E402
    DatasetImportJobView,
    DatasetImportSourceRefreshView,
    DatasetImportSourcesView,
    DatasetImportSourceView,
    DatasetImportsView,
)

urlpatterns += [
    path("datasets/imports/", DatasetImportsView.as_view(), name="dataset-imports"),
    path(
        "datasets/imports/jobs/<uuid:job_id>/",
        DatasetImportJobView.as_view(),
        name="dataset-import-job",
    ),
    path(
        "datasets/<uuid:dataset_id>/sources/",
        DatasetImportSourcesView.as_view(),
        name="dataset-import-sources",
    ),
    path(
        "datasets/<uuid:dataset_id>/sources/<uuid:source_id>/",
        DatasetImportSourceView.as_view(),
        name="dataset-import-source",
    ),
    path(
        "datasets/<uuid:dataset_id>/sources/<uuid:source_id>/refresh/",
        DatasetImportSourceRefreshView.as_view(),
        name="dataset-import-source-refresh",
    ),
    # Dataset collaboration reads: audit history and row activity.
    path("audit/", DatasetAuditView.as_view(), name="dataset-audit"),
    path(
        "datasets/<uuid:dataset_id>/rows/<uuid:row_id>/activity/",
        RowActivityView.as_view(),
        name="dataset-row-activity",
    ),
    # Dataset access and the workspace's public-link policy.
    path(
        "datasets/<uuid:dataset_id>/access/",
        DatasetAccessView.as_view(),
        name="dataset-access",
    ),
    path(
        "workspaces/<uuid:workspace_id>/sharing-policy/",
        WorkspaceSharingPolicyView.as_view(),
        name="workspace-sharing-policy",
    ),
    # Leaderboards: saved boards that rank runs across datasets.
    path("leaderboards/", LeaderboardsView.as_view(), name="leaderboards"),
    path(
        "leaderboards/<uuid:leaderboard_id>/",
        LeaderboardDetailView.as_view(),
        name="leaderboard-detail",
    ),
]

from model_hub.views.runners_connect import (  # noqa: E402
    RunnerActivityView,
    RunnerControlView,
    RunnerMachinesView,
)

# Connected machines and cooperative stop/resume of local runs.
urlpatterns += [
    path("r4/connect/machines/", RunnerMachinesView.as_view(), name="runners-machines"),
    path(
        "r4/runs/<uuid:run_id>/activity/",
        RunnerActivityView.as_view(),
        name="runners-activity",
    ),
    path(
        "r4/runs/<uuid:run_id>/control/",
        RunnerControlView.as_view(),
        name="runners-control",
    ),
]
from model_hub.views.dataset_transfer import DatasetTransferView  # noqa: E402

urlpatterns += [
    path(
        "datasets/<uuid:dataset_id>/transfer/",
        DatasetTransferView.as_view(),
        name="dataset-transfer",
    ),
]

# Decision-tree evals: author, validate, test on a row, run on a dataset, paths.
from model_hub.views.dag_eval import (  # noqa: E402
    DagCreateView,
    DagDetailView,
    DagExecuteAdhocView,
    DagPathsView,
    DagRunView,
)
from model_hub.views.dag_inputs import DagInputsView  # noqa: E402

urlpatterns += [
    path("eval-templates/create-dag/", DagCreateView.as_view(), name="dag-create"),
    path(
        "eval-templates/dag/execute-adhoc/",
        DagExecuteAdhocView.as_view(),
        name="dag-execute-adhoc",
    ),
    path("eval-templates/dag/inputs/", DagInputsView.as_view(), name="dag-inputs"),
    path(
        "eval-templates/<uuid:template_id>/dag/",
        DagDetailView.as_view(),
        name="dag-detail",
    ),
    path(
        "eval-templates/<uuid:template_id>/dag/runs/",
        DagRunView.as_view(),
        name="dag-runs",
    ),
    path(
        "eval-templates/<uuid:template_id>/dag/paths/",
        DagPathsView.as_view(),
        name="dag-paths",
    ),
]

# Remote scorers: author, test on one row, score a settled run in the background.
from model_hub.views.remote_eval import (  # noqa: E402
    RemoteCreateView,
    RemoteDetailView,
    RemoteJobView,
    RemoteScoreRunView,
    RemoteTestView,
)

urlpatterns += [
    path(
        "eval-templates/create-remote/",
        RemoteCreateView.as_view(),
        name="remote-eval-create",
    ),
    path(
        "eval-templates/<uuid:template_id>/remote/",
        RemoteDetailView.as_view(),
        name="remote-eval-detail",
    ),
    path(
        "eval-templates/remote/test/", RemoteTestView.as_view(), name="remote-eval-test"
    ),
    path(
        "eval-templates/<uuid:template_id>/remote/score-run/",
        RemoteScoreRunView.as_view(),
        name="remote-eval-score-run",
    ),
    path(
        "eval-templates/remote/jobs/<uuid:job_id>/",
        RemoteJobView.as_view(),
        name="remote-eval-job",
    ),
    # Ported datasets views, schema, comments & eval helper routes
    path(
        "r4/endpoints/test/",
        HttpEndpointTestView.as_view(),
        name="http-endpoint-test",
    ),
    path(
        "r4/mcp/list-tools/",
        McpToolListView.as_view(),
        name="r4-mcp-list-tools",
    ),
    path(
        "r4/mcp/call/",
        McpToolCallView.as_view(),
        name="r4-mcp-call",
    ),
    path(
        "develops/<uuid:dataset_id>/user-evals/<uuid:user_eval_id>/status/",
        UserEvalStatusView.as_view(),
        name="user-eval-status",
    ),
    path(
        "eval-templates/<uuid:template_id>/versions/compare/",
        VersionCompareView.as_view(),
        name="eval-template-version-compare",
    ),
    path(
        "datasets/<uuid:dataset_id>/experiment-trend/",
        ExperimentTrendView.as_view(),
        name="dataset-experiment-trend",
    ),
    path(
        "datasets/<uuid:dataset_id>/external-metrics/",
        ExternalMetricsView.as_view(),
        name="dataset-external-metrics",
    ),
    path(
        "r4/runs/<uuid:run_id>/paths/",
        RunPathsView.as_view(),
        name="r4-run-paths",
    ),
    path(
        "r4/datasets/<uuid:dataset_id>/voice-summary/",
        DatasetVoiceSummaryView.as_view(),
        name="dataset-voice-summary",
    ),
    path(
        "r3/saved-views/",
        DatasetSavedViewsView.as_view(),
        name="dataset-saved-views",
    ),
    path(
        "r3/saved-views/<uuid:view_id>/",
        DatasetSavedViewDetailView.as_view(),
        name="dataset-saved-view-detail",
    ),
    path(
        "datasets/<uuid:dataset_id>/schema/",
        DatasetSchemaView.as_view(),
        name="dataset-schema",
    ),
    path(
        "eval-mapping-preview/",
        EvalMappingPreviewView.as_view(),
        name="eval-mapping-preview",
    ),
    path(
        "datasets/<uuid:dataset_id>/rows/<uuid:row_id>/",
        DatasetRowReadView.as_view(),
        name="dataset-row-read",
    ),
    path(
        "datasets/<uuid:dataset_id>/comments/",
        DatasetCommentsView.as_view(),
        name="dataset-comments",
    ),
    path(
        "datasets/<uuid:dataset_id>/rows/<uuid:row_id>/comments/",
        DatasetRowCommentsView.as_view(),
        name="dataset-row-comments",
    ),
    path(
        "datasets/<uuid:dataset_id>/rows/<uuid:row_id>/comments/<uuid:comment_id>/",
        DatasetRowCommentView.as_view(),
        name="dataset-row-comment",
    ),
    # Ported datasets & experiments run/execution routes
    path(
        "datasets/<uuid:dataset_id>/execute-code/",
        SandboxedExecutePythonCodeView.as_view(),
        name="execute-python",
    ),
    path(
        "datasets/<uuid:dataset_id>/experiment-runs/",
        DatasetExperimentRunsView.as_view(),
        name="dataset-experiment-runs",
    ),
    path(
        "datasets/<uuid:dataset_id>/experiment-runs/promote-preview/",
        DatasetPreviewPromoteRunView.as_view(),
        name="dataset-preview-promote-experiment-run",
    ),
    path(
        "datasets/<uuid:dataset_id>/trace-runs/",
        TraceRunCreateView.as_view(),
        name="dataset-trace-runs",
    ),
    path(
        "datasets/<uuid:dataset_id>/quick-tests/",
        DatasetQuickTestsView.as_view(),
        name="dataset-quick-tests",
    ),
    path(
        "datasets/<uuid:dataset_id>/result-reviews/",
        DatasetResultReviewsView.as_view(),
        name="dataset-result-reviews",
    ),
    path(
        "annotation-queues/<uuid:queue_id>/invites/",
        QueueReviewInvitesView.as_view(),
        name="queue-review-invites",
    ),
    path(
        "annotation-queues/<uuid:queue_id>/invites/<uuid:invite_id>/",
        QueueReviewInviteDetailView.as_view(),
        name="queue-review-invite-detail",
    ),
    path(
        "review-links/<str:token>/",
        PublicReviewView.as_view(),
        name="public-review",
    ),
    path(
        "review-links/<str:token>/items/<uuid:item_id>/",
        PublicReviewItemView.as_view(),
        name="public-review-item",
    ),
    path(
        "version-evaluations/",
        VersionEvaluationCreateView.as_view(),
        name="version-evaluations-create",
    ),
    path(
        "version-evaluations/endpoint-origin/",
        EndpointOriginView.as_view(),
        name="version-evaluations-endpoint-origin",
    ),
    path(
        "version-evaluations/<str:evaluation_id>/",
        VersionEvaluationDetailView.as_view(),
        name="version-evaluations-detail",
    ),
    path(
        "version-evaluations/<str:evaluation_id>/verdicts/",
        VersionEvaluationVerdictsView.as_view(),
        name="version-evaluations-verdicts",
    ),
    path(
        "version-evaluations/<str:evaluation_id>/cancel/",
        VersionEvaluationCancelView.as_view(),
        name="version-evaluations-cancel",
    ),
    path(
        "experiment-runs/",
        ExternalRunCreateView.as_view(),
        name="experiment-runs-create",
    ),
    path(
        "experiment-runs/<uuid:run_id>/evaluate/",
        ExternalRunEvaluationView.as_view(),
        name="experiment-run-evaluate",
    ),
    path(
        "experiment-runs/<uuid:run_id>/results/",
        ExternalRunResultsView.as_view(),
        name="experiment-run-results",
    ),
    path(
        "experiment-runs/<uuid:run_id>/",
        ExperimentRunDetailView.as_view(),
        name="experiment-run-detail",
    ),
    path(
        "experiment-runs/<uuid:run_id>/items/",
        ExperimentRunItemsView.as_view(),
        name="experiment-run-items",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/runs/",
        IterateRunsView.as_view(),
        name="experiments-v2-iterate-runs",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/runs/<uuid:run_id>/session/",
        IterateSessionView.as_view(),
        name="experiments-v2-iterate-session",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/runs/<uuid:run_id>/record/",
        ExperimentRunRecordView.as_view(),
        name="experiments-v2-run-record",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/resume/",
        ExperimentResumeV2View.as_view(),
        name="experiments-v2-resume",
    ),
    path(
        "experiments/v2/<uuid:experiment_id>/run-control/",
        ExperimentRunControlView.as_view(),
        name="experiments-v2-run-control",
    ),
]

# Dataset collaboration: assignments, translate and review corrections
from model_hub.views.dataset_collab_assignments import (  # noqa: E402
    DatasetAssignmentDetailView,
    DatasetAssignmentsView,
)
from model_hub.views.dataset_collab_corrections import (  # noqa: E402
    DatasetCorrectionsView,
    DatasetCorrectionView,
)
from model_hub.views.dataset_collab_translate import (  # noqa: E402
    DatasetCollabTranslateView,
)

urlpatterns += [
    path(
        "datasets/<uuid:dataset_id>/assignments/",
        DatasetAssignmentsView.as_view(),
        name="dataset-assignments",
    ),
    path(
        "datasets/<uuid:dataset_id>/assignments/<uuid:assignment_id>/",
        DatasetAssignmentDetailView.as_view(),
        name="dataset-assignment-detail",
    ),
    path(
        "datasets/<uuid:dataset_id>/translate/",
        DatasetCollabTranslateView.as_view(),
        name="dataset-collab-translate",
    ),
    path(
        "datasets/<uuid:dataset_id>/corrections/",
        DatasetCorrectionsView.as_view(),
        name="dataset-corrections",
    ),
    path(
        "datasets/<uuid:dataset_id>/corrections/<uuid:correction_id>/",
        DatasetCorrectionView.as_view(),
        name="dataset-correction",
    ),
]

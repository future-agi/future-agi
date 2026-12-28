"""Server-authorized Insights reads and project-level Topics settings."""

from django.urls import path

from tracer.views.observe_filters import (
    ObserveFilterCountView,
    ObserveFilterValueCountsView,
)
from tracer.views.topics import (
    alerts,
    assignments,
    config,
    cross,
    edit_tools,
    edits,
    enable,
    errors,
    explore,
    grid,
    lenses,
    loop,
    map,
    map_explain,
    map_mini,
    org,
    org_filters,
    overview,
    rate,
    review,
    sessions,
    setup,
    simulations,
    split,
    topic,
    track,
    verdicts,
)

urlpatterns = [
    path(
        "observe/filter-count/",
        ObserveFilterCountView.as_view(),
        name="observe-filter-count",
    ),
    path(
        "observe/filter-value-counts/",
        ObserveFilterValueCountsView.as_view(),
        name="observe-filter-value-counts",
    ),
    path("topics/config/", config.TopicConfigView.as_view(), name="topics-config"),
    path(
        "topics/setup/preview/",
        setup.TopicSetupPreviewView.as_view(),
        name="topics-setup-preview",
    ),
    path(
        "topics/setup/preview/<uuid:preview_id>/",
        setup.TopicSetupPreviewDetailView.as_view(),
        name="topics-setup-preview-detail",
    ),
    path(
        "topics/setup/enable/",
        enable.TopicSetupEnableView.as_view(),
        name="topics-setup-enable",
    ),
    path(
        "topics/setup/disable/",
        enable.TopicSetupDisableView.as_view(),
        name="topics-setup-disable",
    ),
    path(
        "topics/overview/", overview.TopicOverviewView.as_view(), name="topics-overview"
    ),
    path(
        "topics/measures/", overview.TopicMeasuresView.as_view(), name="topics-measures"
    ),
    path("topics/changes/", overview.TopicChangesView.as_view(), name="topics-changes"),
    # The Topics list for your own code (⋯ › Copy API call).
    path(
        "v1/projects/<uuid:project_id>/topics/",
        overview.TopicsApiView.as_view(),
        name="topics-api-list",
    ),
    path(
        "topics/transcript/",
        sessions.TopicTranscriptView.as_view(),
        name="topics-transcript",
    ),
    path(
        "topics/verdicts/",
        verdicts.TopicVerdictsView.as_view(),
        name="topics-verdicts",
    ),
    path("topics/split/", split.TopicSplitView.as_view(), name="topics-split"),
    path(
        "topics/split/suggest/",
        split.TopicSplitSuggestView.as_view(),
        name="topics-split-suggestions",
    ),
    path("topics/cross/", cross.TopicCrossView.as_view(), name="topics-cross"),
    path(
        "topics/cross/cell/",
        cross.TopicCrossCellView.as_view(),
        name="topics-cross-cell",
    ),
    path(
        "topics/explore/<str:view>/",
        explore.TopicExploreView.as_view(),
        name="topics-explore-view",
    ),
    path("topics/grid/", grid.TopicGridView.as_view(), name="topics-grid"),
    path(
        "topics/org-overview/",
        org.TopicsOrgOverviewView.as_view(),
        name="topics-org-overview",
    ),
    path(
        "topics/org-filter-fields/",
        org_filters.TopicsOrgFilterFieldsView.as_view(),
        name="topics-org-filter-fields",
    ),
    path("topics/review/", review.TopicReviewListView.as_view(), name="topics-review"),
    path(
        "topics/review/<uuid:item_id>/",
        review.TopicReviewDecisionView.as_view(),
        name="topics-review-decision",
    ),
    path("topics/edits/", edits.TopicEditsView.as_view(), name="topics-edits"),
    path(
        "topics/split-suggest/",
        edit_tools.TopicSplitSuggestView.as_view(),
        name="topics-split-suggest",
    ),
    path(
        "topics/add-preview/",
        edit_tools.TopicAddPreviewView.as_view(),
        name="topics-add-preview",
    ),
    path("topics/track/", track.TopicTrackView.as_view(), name="topics-track"),
    path("topics/lenses/", lenses.TopicLensCreateView.as_view(), name="topics-lenses"),
    path(
        "topics/lenses/preview/",
        lenses.TopicLensPreviewView.as_view(),
        name="topics-lenses-preview",
    ),
    path(
        "topics/lenses/preview-groups/",
        enable.TopicLensGroupsPreviewView.as_view(),
        name="topics-lenses-preview-groups",
    ),
    path("topics/map/", map.TopicMapView.as_view(), name="topics-map"),
    path(
        "topics/map/explain/",
        map_explain.TopicMapExplainView.as_view(),
        name="topics-map-explain",
    ),
    path(
        "topics/map/mini/", map_mini.TopicMapMiniView.as_view(), name="topics-map-mini"
    ),
    path(
        "topics/assignments/lookup/",
        assignments.TopicAssignmentsLookupView.as_view(),
        name="topics-assignments-lookup",
    ),
    path("topics/rate/", rate.TopicsRateView.as_view(), name="topics-rate"),
    path(
        "topics/simulations/",
        simulations.TopicSimulationsView.as_view(),
        name="topics-simulations",
    ),
    path("topics/pricing/", org.TopicsPricingView.as_view(), name="topics-pricing"),
    path("topics/alerts/", alerts.TopicAlertsView.as_view(), name="topics-alerts"),
    path(
        "topics/alerts/level/",
        alerts.TopicAlertLevelView.as_view(),
        name="topics-alerts-level",
    ),
    path(
        "topics/alerts/<uuid:alert_id>/",
        alerts.TopicAlertDetailView.as_view(),
        name="topics-alerts-detail",
    ),
    path(
        "topics/dashboard-widget/",
        org.TopicsDashboardWidgetView.as_view(),
        name="topics-dashboard-widget",
    ),
    path(
        "topics/<uuid:topic_id>/",
        topic.TopicDetailView.as_view(),
        name="topics-topic-detail",
    ),
    path(
        "topics/<uuid:topic_id>/sessions/",
        sessions.TopicSessionsView.as_view(),
        name="topics-topic-sessions",
    ),
    path(
        "topics/<uuid:topic_id>/root-cause/",
        sessions.TopicRootCauseView.as_view(),
        name="topics-topic-root-cause",
    ),
    path(
        "topics/<uuid:topic_id>/concentration/",
        topic.TopicConcentrationView.as_view(),
        name="topics-topic-concentration",
    ),
    path(
        "topics/<uuid:topic_id>/units/",
        topic.TopicUnitsView.as_view(),
        name="topics-topic-units",
    ),
    path(
        "topics/<uuid:topic_id>/loop/",
        loop.TopicLoopView.as_view(),
        name="topics-topic-loop",
    ),
    path(
        "topics/<uuid:topic_id>/errors/",
        errors.TopicErrorsView.as_view(),
        name="topics-topic-errors",
    ),
]

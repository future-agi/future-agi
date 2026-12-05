"""URL routing for workspace settings as code."""

from django.urls import path

from workspace_config.views import (
    ConfigPlanApplyView,
    ConfigPlanDetailView,
    ConfigPlanListCreateView,
    ConfigPlanRollbackView,
    WorkspaceConfigStateView,
)

urlpatterns = [
    path("state/", WorkspaceConfigStateView.as_view(), name="workspace-config-state"),
    path("plans/", ConfigPlanListCreateView.as_view(), name="workspace-config-plans"),
    path(
        "plans/<str:ref>/",
        ConfigPlanDetailView.as_view(),
        name="workspace-config-plan-detail",
    ),
    path(
        "plans/<str:ref>/apply/",
        ConfigPlanApplyView.as_view(),
        name="workspace-config-plan-apply",
    ),
    path(
        "plans/<str:ref>/rollback/",
        ConfigPlanRollbackView.as_view(),
        name="workspace-config-plan-rollback",
    ),
]

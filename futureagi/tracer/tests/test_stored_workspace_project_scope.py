"""Regression tests for stored-workspace project and worker read scoping."""

from unittest.mock import patch

import pytest

from accounts.models import Organization, Workspace
from model_hub.models.ai_model import AIModel
from model_hub.utils.workspace_scope import stored_workspace_filter
from tracer.models.project import Project
from tracer.tasks.exact_aggregation import _dashboard_payload
from tracer.utils.workspace_scope import project_queryset_for_stored_workspace
from tracer.views.dashboard import _project_queryset_for_dashboard_scope

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


def _make_org_and_workspace(name: str, *, is_default: bool = True):
    org = Organization.objects.create(name=name)
    ws = Workspace.no_workspace_objects.create(
        name=f"{name}-ws",
        organization=org,
        is_default=is_default,
        is_active=True,
    )
    return org, ws


def test_stored_workspace_project_queryset_reloads_and_excludes_inactive_or_moved():
    org_a, ws_a = _make_org_and_workspace("Stored Scope Org A")
    org_b, _ws_b = _make_org_and_workspace("Stored Scope Org B")
    proj_a = Project.no_workspace_objects.create(
        name="Proj A",
        organization=org_a,
        workspace=ws_a,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    stale_ws = Workspace.no_workspace_objects.get(pk=ws_a.pk)

    assert list(project_queryset_for_stored_workspace(stale_ws)) == [proj_a]
    assert list(_project_queryset_for_dashboard_scope(stale_ws)) == [proj_a]

    # Deactivating the workspace in DB causes stored-workspace reads to return empty
    # even when the caller holds an older in-memory Workspace instance.
    Workspace.no_workspace_objects.filter(pk=ws_a.pk).update(is_active=False)
    assert list(project_queryset_for_stored_workspace(stale_ws)) == []
    assert list(_project_queryset_for_dashboard_scope(stale_ws)) == []

    # Reactivating under another organization still returns empty for the stale owner.
    Workspace.no_workspace_objects.filter(pk=ws_a.pk).update(
        is_active=True, organization=org_b, is_default=False
    )
    assert list(project_queryset_for_stored_workspace(stale_ws)) == []
    empty_qs = Project.no_workspace_objects.filter(stored_workspace_filter(None))
    assert list(empty_qs) == []


def test_dashboard_payload_requires_workspace_to_belong_to_identity_organization():
    org_a, ws_a = _make_org_and_workspace("Dashboard Identity Org A")
    org_b, _ws_b = _make_org_and_workspace("Dashboard Identity Org B")

    with (
        patch("tracer.views.dashboard.DashboardWidgetViewSet") as viewset_cls,
        pytest.raises(Workspace.DoesNotExist),
    ):
        _dashboard_payload(
            {
                "organization_id": str(org_b.id),
                "workspace_id": str(ws_a.id),
                "query_config": {},
            }
        )
    viewset_cls.assert_not_called()

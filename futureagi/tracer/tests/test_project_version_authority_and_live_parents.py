"""Tests for ProjectVersion current request authority and live parent enforcement."""

from __future__ import annotations

import pytest
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.serializers.project_version import ProjectVersionSerializer
from tracer.views.project_version import ProjectVersionView


def _make_request(view, method, path, *, user, organization, workspace, data=None):
    factory = APIRequestFactory()
    fn = getattr(factory, method.lower())
    raw_request = fn(path, data or {}, format="json")
    force_authenticate(raw_request, user=user)
    request = view.initialize_request(raw_request)
    request.organization = organization
    request.workspace = workspace
    return request


def _init_view(raw_request, *, action: str):
    view = ProjectVersionView()
    view.action_map = {raw_request.method.lower(): action}
    view.kwargs = {}
    view.format_kwarg = None
    drf_request = view.initialize_request(raw_request)
    view.request = drf_request
    return view, drf_request


@pytest.mark.django_db
def test_soft_deleted_parent_project_hides_versions_from_queryset_and_actions(
    organization, user, workspace
):
    project = Project.no_workspace_objects.create(
        name="deleted-parent-proj",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        deleted=True,
    )
    version = ProjectVersion.no_workspace_objects.create(
        project=project, name="orphan-version", version="v1"
    )
    live_project = Project.no_workspace_objects.create(
        name="live-parent-proj",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        deleted=False,
    )
    live_version = ProjectVersion.no_workspace_objects.create(
        project=live_project, name="live-version", version="v1", config=[]
    )

    raw_get = _make_request(
        "get",
        "/tracer/project-versions/",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    view, _ = _init_view(raw_get, action="list")

    assert not view.get_queryset().filter(id=version.id).exists()
    assert view.get_queryset().filter(id=live_version.id).exists()

    raw_cfg = _make_request(
        "post",
        "/tracer/project-versions/update_project_version_config/",
        user=user,
        organization=organization,
        workspace=workspace,
        data={"project_version_id": str(version.id), "visibility": {}},
    )
    cfg_view, drf_cfg = _init_view(raw_cfg, action="update_project_version_config")
    resp = cfg_view.update_project_version_config(drf_cfg)
    assert resp.status_code == 400
    assert "Project version not found" in str(resp.data)

    raw_live_cfg = _make_request(
        "post",
        "/tracer/project-versions/update_project_version_config/",
        user=user,
        organization=organization,
        workspace=workspace,
        data={"project_version_id": str(live_version.id), "visibility": {}},
    )
    live_cfg_view, drf_live_cfg = _init_view(
        raw_live_cfg, action="update_project_version_config"
    )
    live_resp = live_cfg_view.update_project_version_config(drf_live_cfg)
    assert live_resp.status_code == 200


@pytest.mark.django_db
def test_missing_request_organization_fails_closed_even_with_legacy_user_org(
    organization, user, workspace
):
    project = Project.no_workspace_objects.create(
        name="live-proj",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    version = ProjectVersion.no_workspace_objects.create(
        project=project, name="v1-run", version="v1"
    )

    raw_request = _make_request(
        "get",
        "/tracer/project-versions/",
        user=user,
        organization=None,
        workspace=workspace,
    )
    view, drf_request = _init_view(raw_request, action="list")

    assert not view.get_queryset().filter(id=version.id).exists()

    serializer = ProjectVersionSerializer(context={"request": drf_request})
    assert serializer.fields["project"].queryset.count() == 0
    assert serializer.fields["annotations"].queryset.count() == 0

    view.action = "create"
    with pytest.raises(PermissionDenied):
        view.check_permissions(drf_request)


@pytest.mark.django_db
def test_mutating_actions_without_workspace_require_org_wide_authority(
    organization, user
):
    OrganizationMembership.no_workspace_objects.filter(
        organization=organization, user=user
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    user.refresh_from_db()

    raw_request = _make_request(
        "post",
        "/tracer/project-versions/",
        user=user,
        organization=organization,
        workspace=None,
    )
    for action in ("create", "update_project_version_config", "add_annotations"):
        view, drf_request = _init_view(raw_request, action=action)
        with pytest.raises(PermissionDenied):
            view.check_permissions(drf_request)

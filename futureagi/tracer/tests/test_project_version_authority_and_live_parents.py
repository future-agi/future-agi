"""Tests for ProjectVersion current request authority and live parent enforcement."""

from __future__ import annotations

import pytest
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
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


@pytest.mark.django_db
def test_soft_deleted_parent_project_hides_versions_from_queryset_and_actions(
    organization, user, workspace
):
    project = Project.no_workspace_objects.create(
        name="deleted-parent-proj",
        organization=organization,
        workspace=workspace,
        deleted=True,
    )
    version = ProjectVersion.no_workspace_objects.create(
        project=project, name="orphan-version", version="v1"
    )

    view = ProjectVersionView()
    request = _make_request(
        view,
        "get",
        "/tracer/project-versions/",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    view.request = request
    view.kwargs = {}
    view.format_kwarg = None

    assert not view.get_queryset().filter(id=version.id).exists()

    cfg_req = _make_request(
        view,
        "post",
        "/tracer/project-versions/update_project_version_config/",
        user=user,
        organization=organization,
        workspace=workspace,
        data={"project_version_id": str(version.id), "visibility": {}},
    )
    view.request = cfg_req
    resp = view.update_project_version_config(cfg_req)
    assert resp.status_code == 400


@pytest.mark.django_db
def test_missing_request_organization_fails_closed_even_with_legacy_user_org(
    organization, user, workspace
):
    project = Project.no_workspace_objects.create(
        name="live-proj", organization=organization, workspace=workspace
    )
    version = ProjectVersion.no_workspace_objects.create(
        project=project, name="v1-run", version="v1"
    )

    view = ProjectVersionView()
    request = _make_request(
        view,
        "get",
        "/tracer/project-versions/",
        user=user,
        organization=None,
        workspace=workspace,
    )
    view.request = request
    view.kwargs = {}
    view.format_kwarg = None

    assert not view.get_queryset().filter(id=version.id).exists()

    serializer = ProjectVersionSerializer(context={"request": request})
    assert serializer.fields["project"].queryset.count() == 0
    assert serializer.fields["annotations"].queryset.count() == 0

    view.action = "create"
    with pytest.raises(PermissionDenied):
        view.check_permissions(request)


@pytest.mark.django_db
def test_mutating_actions_without_workspace_require_org_wide_authority(
    organization, user
):
    OrganizationMembership.no_workspace_objects.filter(
        organization=organization, user=user
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    user.refresh_from_db()

    for action in ("create", "update_project_version_config", "add_annotations"):
        view = ProjectVersionView()
        view.action = action
        request = _make_request(
            view,
            "post",
            "/tracer/project-versions/",
            user=user,
            organization=organization,
            workspace=None,
        )
        view.request = request
        with pytest.raises(PermissionDenied):
            view.check_permissions(request)

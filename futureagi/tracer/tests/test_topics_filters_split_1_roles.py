"""Workspace roles on the filter panel's counts (E44, E45): both POSTs only
read, so a Workspace Viewer signed in for real reaches them, past the
authentication class's workspace write check. Without signing in, nothing is
counted. The routes are added by the WIRING step (``tracer/urls.py``).
"""

from __future__ import annotations

import uuid

import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.services import instant_eval_rows as rows_service
from tracer.views import observe_filters

pytestmark = pytest.mark.django_db

REFUSED = "Write access denied to this workspace"
COUNT = "/tracer/observe/filter-count/"
VALUE_COUNTS = "/tracer/observe/filter-value-counts/"


def _signed_in_viewer(organization, workspace):
    member = User.objects.create_user(
        email=f"viewer-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": member.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def count_view(project_id, unit, filters, **_):
        seen.append(unit)
        return rows_service.Population(5, False, None, None, filters)

    monkeypatch.setattr(observe_filters.users_service, "count_view", count_view)
    return seen


def _bodies(project):
    return [
        (COUNT, {"project_id": str(project.id), "unit": "sessions", "filters": []}),
        (
            VALUE_COUNTS,
            {
                "project_id": str(project.id),
                "unit": "sessions",
                "property": {"column_id": "model"},
                "values": ["gpt-4o"],
            },
        ),
    ]


def test_a_viewer_reads_both_counts(organization, workspace, observe_project, calls):
    viewer = _signed_in_viewer(organization, workspace)
    for path, body in _bodies(observe_project):
        response = viewer.post(path, body, format="json")
        assert response.status_code == status.HTTP_200_OK, (path, response.content)
        assert REFUSED not in str(response.data), path
    assert calls == ["sessions", "sessions"]


def test_nothing_is_counted_without_signing_in(observe_project, calls):
    client = APIClient()
    for path, body in _bodies(observe_project):
        response = client.post(path, body, format="json")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ), path
    assert calls == []

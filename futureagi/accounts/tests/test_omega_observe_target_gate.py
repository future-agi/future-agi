"""GET /accounts/omega/observe-target/: an exact Observe project for a pinned personal key."""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.omega_test_support import (
    browser_token,
    install_rollout,
    key_headers,
    make_key,
    make_member,
    remove_rollout,
)
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


@pytest.fixture
def rollout(monkeypatch):
    return install_rollout(monkeypatch)


@pytest.fixture
def no_rollout(monkeypatch):
    remove_rollout(monkeypatch)


URL = "/accounts/omega/observe-target/"


def make_project(workspace, name, trace_type="observe"):
    return Project.objects.create(
        name=name,
        organization=workspace.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
    )


def lookup(project_id, **headers):
    return APIClient().get(URL, {"project_id": str(project_id)}, **headers)


def test_route_is_mounted():
    assert reverse("omega_observe_target") == URL


def test_pinned_key_resolves_its_observe_project(user, workspace, rollout):
    project = make_project(workspace, "omega-agent-traces")
    key = make_key(user, user.organization, workspace)
    response = lookup(project.pk, **key_headers(key))
    assert response.status_code == 200, response.content
    assert response.json() == {
        "organizationId": str(user.organization.pk),
        "workspaceId": str(workspace.pk),
        "projectId": str(project.pk),
        "projectName": "omega-agent-traces",
    }
    assert response["Cache-Control"] == "no-store"
    assert rollout.calls == [
        (str(user.organization.pk), str(workspace.pk), "observe_target")
    ]


def test_without_the_rollout_app_nothing_is_resolved(user, workspace, no_rollout):
    project = make_project(workspace, "omega-agent-traces")
    key = make_key(user, user.organization, workspace)
    response = lookup(project.pk, **key_headers(key))
    assert response.status_code == 403
    assert response.json()["code"] == "omega_not_admitted"


def test_unpinned_key_is_refused(user, workspace, rollout):
    project = make_project(workspace, "omega-agent-traces")
    key = make_key(user, user.organization, None)
    response = lookup(project.pk, **key_headers(key))
    assert response.status_code == 403


def test_name_shared_with_an_experiment_is_ambiguous(user, workspace, rollout):
    project = make_project(workspace, "shared-name")
    make_project(workspace, "shared-name", trace_type="experiment")
    key = make_key(user, user.organization, workspace)
    response = lookup(project.pk, **key_headers(key))
    assert response.status_code == 404


def test_project_of_another_workspace_is_not_found(user, workspace, rollout):
    other = Workspace.objects.create(
        name="Other",
        organization=user.organization,
        is_active=True,
        created_by=user,
    )
    project = make_project(other, "elsewhere")
    key = make_key(user, user.organization, workspace)
    response = lookup(project.pk, **key_headers(key))
    assert response.status_code == 404


def test_scope_headers_must_match_the_key(user, workspace, rollout):
    project = make_project(workspace, "omega-agent-traces")
    key = make_key(user, user.organization, workspace)
    other = Workspace.objects.create(
        name="Other",
        organization=user.organization,
        is_active=True,
        created_by=user,
    )
    response = lookup(project.pk, HTTP_X_WORKSPACE_ID=str(other.pk), **key_headers(key))
    assert response.status_code == 403


@pytest.mark.parametrize("change", ["disabled", "wrong_secret", "system_key"])
def test_keys_that_are_not_a_current_personal_key_are_refused(
    user, workspace, rollout, change
):
    project = make_project(workspace, "omega-agent-traces")
    key = make_key(
        user,
        user.organization,
        workspace,
        type="system" if change == "system_key" else "user",
    )
    secret = None
    if change == "disabled":
        key.enabled = False
        key.save(update_fields=["enabled"])
    elif change == "wrong_secret":
        secret = "omega-sec-wrong"
    response = lookup(project.pk, **key_headers(key, secret))
    expected = (
        (403, "omega_key_not_admitted")
        if change == "system_key"
        else (
            401,
            "exchange_refused",
        )
    )
    assert (response.status_code, response.json()["code"]) == expected
    assert rollout.calls == []


def test_browser_session_is_refused(user, workspace, rollout):
    project = make_project(workspace, "omega-agent-traces")
    token, _ = browser_token(user)
    response = lookup(project.pk, HTTP_AUTHORIZATION=f"Bearer {token}")
    assert response.status_code == 401


@pytest.mark.parametrize(
    "removal", ["never_seated", "inactive", "deleted", "other_workspace"]
)
def test_unseated_or_removed_workspace_member_is_refused(
    user, workspace, rollout, removal
):
    project = make_project(workspace, "omega-agent-traces")
    if removal == "other_workspace":
        other = Workspace.objects.create(
            name="Other Seated",
            organization=user.organization,
            is_active=True,
            created_by=user,
        )
        member = make_member(
            user.organization,
            other,
            org_level=Level.MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
        )
    else:
        ws_level = None if removal == "never_seated" else Level.WORKSPACE_MEMBER
        member = make_member(
            user.organization,
            workspace,
            org_level=Level.MEMBER,
            ws_level=ws_level,
        )
    key = make_key(member, user.organization, workspace)
    if removal == "inactive":
        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=workspace
        ).update(is_active=False)
    elif removal == "deleted":
        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=workspace
        ).update(deleted=True)
    response = lookup(project.pk, **key_headers(key))
    assert response.status_code == 403
    assert rollout.calls == []


def test_seated_workspace_member_resolves_observe_project(user, workspace, rollout):
    project = make_project(workspace, "omega-agent-traces")
    member = make_member(
        user.organization,
        workspace,
        org_level=Level.MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    key = make_key(member, user.organization, workspace)
    response = lookup(project.pk, **key_headers(key))
    assert response.status_code == 200, response.content
    assert response.json()["projectId"] == str(project.pk)


def test_organization_admin_without_workspace_seat_resolves_observe_project(
    user, workspace, rollout
):
    project = make_project(workspace, "omega-agent-traces")
    admin = make_member(
        user.organization,
        workspace,
        org_level=Level.ADMIN,
        ws_level=None,
        role="Admin",
    )
    key = make_key(admin, user.organization, workspace)
    response = lookup(project.pk, **key_headers(key))
    assert response.status_code == 200, response.content
    assert response.json()["projectId"] == str(project.pk)

"""Regression tests for eval template workspace scoping and org-level delete policy."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import EvalTemplateType, OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views.separate_evals import _get_accessible_eval_template
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_org_and_workspaces() -> tuple[Organization, Workspace, Workspace]:
    uid = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"EvalScopeOrg-{uid}")
    creator = User.objects.create_user(
        email=f"creator-{uid}@example.com",
        password="test-password-123!",
        organization=org,
    )
    default_ws = Workspace.objects.create(
        name=f"Default-{uid}",
        organization=org,
        created_by=creator,
        is_default=True,
    )
    other_ws = Workspace.objects.create(
        name=f"Other-{uid}",
        organization=org,
        created_by=creator,
        is_default=False,
    )
    return org, default_ws, other_ws


def _make_user(
    org: Organization,
    org_role: str,
    workspace: Workspace,
    ws_role: str = OrganizationRoles.WORKSPACE_ADMIN,
) -> User:
    uid = uuid.uuid4().hex[:8]
    org_level = (
        Level.ADMIN
        if org_role in (OrganizationRoles.ADMIN, OrganizationRoles.OWNER)
        else Level.WORKSPACE_MEMBER
    )
    user = User.objects.create_user(
        email=f"user-{uid}@example.com",
        password="test-password-123!",
        organization=org,
        role=org_role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=ws_role,
        organization_membership=org_membership,
        is_active=True,
    )
    return user


def _make_template(
    org: Organization | None,
    workspace: Workspace | None,
    *,
    owner: str = OwnerChoices.USER.value,
    name: str | None = None,
) -> EvalTemplate:
    uid = uuid.uuid4().hex[:8]
    tpl_name = name or f"tpl-{uid}"
    return EvalTemplate.no_workspace_objects.create(
        name=tpl_name,
        description=f"{tpl_name} description",
        organization=org,
        workspace=workspace,
        owner=owner,
        template_type=EvalTemplateType.LLM.value,
        deleted=False,
    )


def _client_for(user: User, workspace: Workspace) -> WorkspaceAwareAPIClient:
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


@pytest.mark.django_db
def test_non_admin_member_cannot_single_delete_org_level_eval_template():
    org, default_ws, _ = _make_org_and_workspaces()
    member = _make_user(
        org, OrganizationRoles.MEMBER, default_ws, OrganizationRoles.WORKSPACE_ADMIN
    )
    org_tpl = _make_template(org, None, name="org-level-single")

    client = _client_for(member, default_ws)
    try:
        resp = client.post(
            "/model-hub/delete-eval-template/",
            {"eval_template_id": str(org_tpl.id)},
            format="json",
        )
    finally:
        client.stop_workspace_injection()

    assert resp.status_code == status.HTTP_403_FORBIDDEN
    org_tpl.refresh_from_db()
    assert org_tpl.deleted is False


@pytest.mark.django_db
def test_non_admin_member_cannot_bulk_delete_org_level_eval_template():
    org, default_ws, _ = _make_org_and_workspaces()
    member = _make_user(
        org, OrganizationRoles.MEMBER, default_ws, OrganizationRoles.WORKSPACE_ADMIN
    )
    org_tpl = _make_template(org, None, name="org-level-bulk")
    ws_tpl = _make_template(org, default_ws, name="ws-level-bulk")

    client = _client_for(member, default_ws)
    try:
        resp = client.post(
            "/model-hub/eval-templates/bulk-delete/",
            {"template_ids": [str(org_tpl.id), str(ws_tpl.id)]},
            format="json",
        )
    finally:
        client.stop_workspace_injection()

    assert resp.status_code == status.HTTP_403_FORBIDDEN
    org_tpl.refresh_from_db()
    ws_tpl.refresh_from_db()
    assert org_tpl.deleted is False
    assert ws_tpl.deleted is False


@pytest.mark.django_db
def test_org_admin_can_delete_org_level_eval_template_single_and_bulk():
    org, default_ws, _ = _make_org_and_workspaces()
    admin = _make_user(
        org, OrganizationRoles.ADMIN, default_ws, OrganizationRoles.WORKSPACE_ADMIN
    )
    org_tpl_single = _make_template(org, None, name="org-admin-single")
    org_tpl_bulk = _make_template(org, None, name="org-admin-bulk")

    client = _client_for(admin, default_ws)
    try:
        single_resp = client.post(
            "/model-hub/delete-eval-template/",
            {"eval_template_id": str(org_tpl_single.id)},
            format="json",
        )
        assert single_resp.status_code == status.HTTP_200_OK
        org_tpl_single.refresh_from_db()
        assert org_tpl_single.deleted is True

        bulk_resp = client.post(
            "/model-hub/eval-templates/bulk-delete/",
            {"template_ids": [str(org_tpl_bulk.id)]},
            format="json",
        )
        assert bulk_resp.status_code == status.HTTP_200_OK
        assert bulk_resp.json()["result"]["deleted_count"] == 1
        org_tpl_bulk.refresh_from_db()
        assert org_tpl_bulk.deleted is True
    finally:
        client.stop_workspace_injection()


@pytest.mark.django_db
def test_non_admin_member_can_delete_own_workspace_template_but_not_other_workspace():
    org, default_ws, other_ws = _make_org_and_workspaces()
    member = _make_user(
        org, OrganizationRoles.MEMBER, default_ws, OrganizationRoles.WORKSPACE_ADMIN
    )
    own_tpl = _make_template(org, default_ws, name="member-own-ws")
    other_tpl = _make_template(org, other_ws, name="member-other-ws")

    client = _client_for(member, default_ws)
    try:
        other_resp = client.post(
            "/model-hub/delete-eval-template/",
            {"eval_template_id": str(other_tpl.id)},
            format="json",
        )
        assert other_resp.status_code == status.HTTP_404_NOT_FOUND
        other_tpl.refresh_from_db()
        assert other_tpl.deleted is False

        own_resp = client.post(
            "/model-hub/delete-eval-template/",
            {"eval_template_id": str(own_tpl.id)},
            format="json",
        )
        assert own_resp.status_code == status.HTTP_200_OK
        own_tpl.refresh_from_db()
        assert own_tpl.deleted is True
    finally:
        client.stop_workspace_injection()


@pytest.mark.django_db
def test_accessible_eval_template_enforces_request_workspace():
    org, default_ws, other_ws = _make_org_and_workspaces()
    member = _make_user(
        org, OrganizationRoles.MEMBER, default_ws, OrganizationRoles.WORKSPACE_MEMBER
    )
    own_tpl = _make_template(org, default_ws, name="helper-own-ws")
    other_tpl = _make_template(org, other_ws, name="helper-other-ws")
    sys_tpl = _make_template(
        None, None, owner=OwnerChoices.SYSTEM.value, name="helper-sys"
    )

    req = SimpleNamespace(user=member, organization=org, workspace=default_ws)
    assert _get_accessible_eval_template(own_tpl.id, org, request=req).id == own_tpl.id
    assert _get_accessible_eval_template(sys_tpl.id, org, request=req).id == sys_tpl.id
    with pytest.raises(EvalTemplate.DoesNotExist):
        _get_accessible_eval_template(other_tpl.id, org, request=req)


@pytest.mark.django_db
def test_eval_sdk_code_route_hides_other_workspace_eval_template():
    org, default_ws, other_ws = _make_org_and_workspaces()
    member = _make_user(
        org, OrganizationRoles.MEMBER, default_ws, OrganizationRoles.WORKSPACE_MEMBER
    )
    own_tpl = _make_template(org, default_ws, name="sdk-code-own-ws")
    other_tpl = _make_template(org, other_ws, name="sdk-code-other-ws")

    client = _client_for(member, default_ws)
    try:
        other_resp = client.get(
            "/model-hub/eval-sdk-code/",
            {"template_id": str(other_tpl.id)},
        )
        assert other_resp.status_code == status.HTTP_400_BAD_REQUEST

        own_resp = client.get(
            "/model-hub/eval-sdk-code/",
            {"template_id": str(own_tpl.id)},
        )
        assert own_resp.status_code == status.HTTP_200_OK
    finally:
        client.stop_workspace_injection()

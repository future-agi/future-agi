"""Regression tests for workspace delete sole-member fallback, reactivate and
assistant invite locked actor rank re-checks, single-dataset eval preview
organization propagation, and Owner demotion lock ordering."""

import uuid
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import OrganizationRoles, Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tools.users.invite_users import InviteUsersInput, InviteUsersTool
from model_hub.models.develop_dataset import Dataset, DatasetSourceChoices, Row
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db(transaction=True)


def _authed_client(user, organization, workspace):
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _make_user(organization, role, level, *, is_active=True, prefix="u"):
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=prefix,
        organization=organization,
        organization_role=role,
        is_active=is_active,
    )
    org_m = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=role,
        level=level,
        is_active=is_active,
    )
    return user, org_m


def test_workspace_delete_moves_sole_member_to_default_workspace_capped_at_member(
    organization, workspace
):
    """Deleting a workspace moves sole-workspace members to Default Workspace capped at Member."""
    owner, owner_om = _make_user(
        organization, OrganizationRoles.OWNER, Level.OWNER, prefix="wsdel-owner"
    )
    WorkspaceMembership._base_manager.create(
        user=owner,
        workspace=workspace,
        organization_membership=owner_om,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    extra_ws = Workspace.objects.create(
        name=f"Extra WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    sole_member, sole_om = _make_user(
        organization, OrganizationRoles.MEMBER, Level.MEMBER, prefix="sole-admin"
    )
    WorkspaceMembership._base_manager.create(
        user=sole_member,
        workspace=extra_ws,
        organization_membership=sole_om,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    client = _authed_client(owner, organization, workspace)
    resp = client.delete(f"/accounts/workspaces/{extra_ws.id}/")
    assert resp.status_code == 200, resp.content

    extra_ws.refresh_from_db()
    assert extra_ws.is_active is False
    moved = WorkspaceMembership._base_manager.get(
        user=sole_member, workspace=workspace, is_active=True, deleted=False
    )
    assert moved.level == Level.WORKSPACE_MEMBER


def test_workspace_delete_blocks_when_no_default_workspace_for_sole_member(
    organization, workspace
):
    """Deleting a workspace with sole members blocks with 400 if no active default workspace exists."""
    owner, owner_om = _make_user(
        organization, OrganizationRoles.OWNER, Level.OWNER, prefix="wsblk-owner"
    )
    extra_ws = Workspace.objects.create(
        name=f"Only WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership._base_manager.create(
        user=owner,
        workspace=extra_ws,
        organization_membership=owner_om,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    sole_member, sole_om = _make_user(
        organization, OrganizationRoles.MEMBER, Level.MEMBER, prefix="sole-blocked"
    )
    WorkspaceMembership._base_manager.create(
        user=sole_member,
        workspace=extra_ws,
        organization_membership=sole_om,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    # Remove default workspace availability
    Workspace.no_workspace_objects.filter(
        organization=organization, is_default=True
    ).update(is_active=False)

    client = _authed_client(owner, organization, extra_ws)
    resp = client.delete(f"/accounts/workspaces/{extra_ws.id}/")
    assert resp.status_code == 400, resp.content
    assert sole_member.email in resp.content.decode()
    extra_ws.refresh_from_db()
    assert extra_ws.is_active is True


def test_reactivate_refuses_caller_demoted_before_lock(organization, workspace):
    """MemberReactivateAPIView re-checks caller rank under lock and refuses a demoted caller."""
    actor, actor_om = _make_user(
        organization, OrganizationRoles.ADMIN, Level.ADMIN, prefix="react-actor"
    )
    WorkspaceMembership._base_manager.create(
        user=actor,
        workspace=workspace,
        organization_membership=actor_om,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    target, _target_om = _make_user(
        organization,
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        is_active=False,
        prefix="react-target",
    )
    User.objects.filter(pk=target.pk).update(
        last_login=timezone.now(), deactivation_source=str(organization.id)
    )

    from accounts.views import rbac_views

    orig_get_org_membership = rbac_views.get_org_membership
    demoted = {"done": False}

    def demote_after_precheck(u, *args, **kwargs):
        m = orig_get_org_membership(u, *args, **kwargs)
        if not demoted["done"] and u.pk == actor.pk:
            demoted["done"] = True
            OrganizationMembership.all_objects.filter(pk=actor_om.pk).update(
                level=Level.MEMBER, role=OrganizationRoles.MEMBER
            )
        return m

    client = _authed_client(actor, organization, workspace)
    with patch.object(
        rbac_views, "get_org_membership", side_effect=demote_after_precheck
    ):
        resp = client.post(
            "/accounts/organization/members/reactivate/",
            {"user_id": str(target.id)},
            format="json",
        )

    assert resp.status_code == 403, resp.content
    assert (
        OrganizationMembership.all_objects.get(
            user=target, organization=organization
        ).is_active
        is False
    )


def test_invite_users_tool_refuses_inviter_demoted_before_lock(organization, workspace):
    """InviteUsersTool re-reads inviter level under lock and refuses if demoted concurrently."""
    inviter, inviter_om = _make_user(
        organization, OrganizationRoles.ADMIN, Level.ADMIN, prefix="tool-inviter"
    )
    WorkspaceMembership._base_manager.create(
        user=inviter,
        workspace=workspace,
        organization_membership=inviter_om,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    invite_email = f"demoted-inv-{uuid.uuid4().hex[:8]}@futureagi.com"

    from accounts.services import organization_access

    orig_level = organization_access.membership_level
    calls = {"n": 0}

    def demote_after_first_read(u, org):
        lvl = orig_level(u, org)
        if u.pk == inviter.pk and calls["n"] == 0:
            calls["n"] += 1
            OrganizationMembership.all_objects.filter(pk=inviter_om.pk).update(
                level=Level.MEMBER, role=OrganizationRoles.MEMBER
            )
        return lvl

    tool = InviteUsersTool()
    # The inviter's own sign-in: member tools refuse a support session or an
    # unknown one before any membership is read.
    ctx = ToolContext(inviter, organization, workspace, support_session=False)
    with patch(
        "accounts.services.organization_access.membership_level",
        side_effect=demote_after_first_read,
    ):
        result = tool.execute(
            InviteUsersInput(
                emails=[invite_email],
                role=OrganizationRoles.ADMIN,
                workspace_ids=[str(workspace.id)],
            ),
            ctx,
        )

    # The level re-read under the lock is the demoted one: the invite is
    # refused as above the inviter's own role, and nothing is written.
    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED"
    assert not OrganizationInvite.objects.filter(
        organization=organization, target_email__iexact=invite_email
    ).exists()


def test_single_dataset_eval_preview_passes_request_organization_to_every_worker(
    organization, workspace
):
    """Single-dataset eval preview passes organization=request_org to every row worker call."""
    owner, owner_om = _make_user(
        organization, OrganizationRoles.OWNER, Level.OWNER, prefix="evalprev-owner"
    )
    WorkspaceMembership._base_manager.create(
        user=owner,
        workspace=workspace,
        organization_membership=owner_om,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    dataset = Dataset.objects.create(
        name=f"preview-ds-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    Row.objects.create(dataset=dataset, order=0)
    Row.objects.create(dataset=dataset, order=1)
    template = EvalTemplate.objects.create(
        name=f"preview-tpl-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model="gpt-4o-mini",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "model": "gpt-4o-mini",
            "rule_prompt": "Judge {{input}}",
        },
    )

    recorded_orgs = []

    def fake_process_eval(*args, **kwargs):
        recorded_orgs.append(kwargs.get("organization"))
        return {"output": 1.0, "reason": "ok", "status": "completed"}

    key = OrgApiKey.no_workspace_objects.create(
        name=f"Preview Eval Key {uuid.uuid4().hex[:8]}",
        api_key=f"preview-api-{uuid.uuid4().hex}",
        secret_key=f"preview-secret-{uuid.uuid4().hex}",
        type="user",
        user=owner,
        organization=organization,
        workspace=workspace,
        enabled=True,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    with patch(
        "model_hub.views.develop_dataset.process_eval_for_single_row",
        side_effect=fake_process_eval,
    ):
        resp = client.post(
            f"/model-hub/develops/{dataset.id}/preview_run_eval/",
            {
                "template_id": str(template.id),
                "model": "gpt-4o-mini",
                "config": {"mapping": {"input": "x"}},
            },
            format="json",
        )

    assert resp.status_code == 200, resp.content
    assert len(recorded_orgs) == 2
    assert all(org == organization for org in recorded_orgs)


def test_owner_demotion_locks_accounts_in_pk_order_before_memberships(
    organization, workspace
):
    """Owner demotion locks accounts (FOR NO KEY UPDATE, pk order) before org memberships (FOR UPDATE)."""
    owner_a, om_a = _make_user(
        organization, OrganizationRoles.OWNER, Level.OWNER, prefix="lock-own-a"
    )
    owner_b, om_b = _make_user(
        organization, OrganizationRoles.OWNER, Level.OWNER, prefix="lock-own-b"
    )
    for u, om in ((owner_a, om_a), (owner_b, om_b)):
        WorkspaceMembership._base_manager.create(
            user=u,
            workspace=workspace,
            organization_membership=om,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
        )

    client = _authed_client(owner_a, organization, workspace)
    with CaptureQueriesContext(connection) as ctx:
        resp = client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(owner_b.id),
                "new_role": OrganizationRoles.ADMIN,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

    assert resp.status_code == 200, resp.content
    sqls = [q["sql"] for q in ctx.captured_queries]
    user_lock_idx = next(
        (
            i
            for i, s in enumerate(sqls)
            if "accounts_user" in s and "FOR NO KEY UPDATE" in s
        ),
        None,
    )
    membership_lock_idx = next(
        (
            i
            for i, s in enumerate(sqls)
            if "accounts_organization_membership" in s and "FOR UPDATE" in s
        ),
        None,
    )
    assert user_lock_idx is not None, "Expected FOR NO KEY UPDATE on accounts_user"
    assert membership_lock_idx is not None, (
        "Expected FOR UPDATE on accounts_organization_membership"
    )
    assert user_lock_idx < membership_lock_idx
    assert "ORDER BY" in sqls[user_lock_idx].upper()

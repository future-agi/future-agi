"""Uniform responses on legacy workspace invites and cancel-then-reinvite dual writes."""

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from accounts.models import Organization, User, Workspace
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from accounts.views.workspace import _name_from_email
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _normalized_invite_result(data):
    result = dict(data["result"])
    result["results"] = [
        {k: v for k, v in row.items() if k != "email"}
        for row in result.get("results", [])
    ]
    return result


def _mail_patches():
    mail = MagicMock()
    stack = ExitStack()
    for target in (
        "accounts.views.workspace_management.email_helper",
        "accounts.views.workspace.email_helper",
        "accounts.utils.email_helper",
    ):
        stack.enter_context(patch(target, mail))
    return stack, mail


def _account_elsewhere(prefix):
    """An active account whose organization and workspace are another org's."""
    other_org = Organization.objects.create(name=f"{prefix} Org")
    other_ws = Workspace.objects.create(
        name=f"{prefix} WS", organization=other_org, is_default=True
    )
    account = _make_workspace_user(
        other_org,
        other_ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix=prefix,
    )
    return account, other_org


def _home_rows(account, other_org):
    """The account and its rows in its own organization, as compared values."""
    account.refresh_from_db()
    return (
        account.organization_id,
        account.is_active,
        account.name,
        sorted(
            OrganizationMembership.all_objects.filter(
                user=account, organization=other_org
            ).values_list("is_active", "level", "deleted")
        ),
        sorted(
            WorkspaceMembership.no_workspace_objects.filter(
                user=account, workspace__organization=other_org
            ).values_list("is_active", "level")
        ),
    )


def _pending_invites(organization, email):
    return OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=email,
        status=InviteStatus.PENDING,
    ).count()


def _assert_waits_for_accept(account, organization, workspace):
    membership = OrganizationMembership.all_objects.get(
        user=account, organization=organization, deleted=False
    )
    assert membership.is_active is False
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=account, workspace=workspace
    )
    assert seat.is_active is False
    # Accepting the pending invite links the account to this organization.
    invite = OrganizationInvite.objects.get(
        organization=organization,
        target_email=account.email,
        status=InviteStatus.PENDING,
    )
    invite.accept(account)
    membership.refresh_from_db()
    assert membership.is_active is True
    assert WorkspaceMembership.no_workspace_objects.get(
        user=account, workspace=workspace
    ).is_active


def test_legacy_workspace_invite_gives_other_org_address_a_real_pending_invite(
    organization, workspace, django_capture_on_commit_callbacks
):
    other_user, other_org = _account_elsewhere("legacy-elsewhere")
    home_before = _home_rows(other_user, other_org)
    ws_admin = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="legacy-ws-admin",
    )
    client = _jwt_client(ws_admin, organization=organization, workspace=workspace)
    unknown = "unknown-recipient@example.com"

    def invite(address):
        stack, mail = _mail_patches()
        with stack, django_capture_on_commit_callbacks(execute=True):
            resp = client.post(
                "/accounts/workspace/invite/",
                {
                    "emails": [address],
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                    "workspace_ids": [str(workspace.id)],
                },
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        return resp, [call.args[3] for call in mail.call_args_list]

    other_resp, other_mail = invite(other_user.email)
    unknown_resp, unknown_mail = invite(unknown)

    assert _normalized_invite_result(other_resp.data) == _normalized_invite_result(
        unknown_resp.data
    )
    assert other_resp.data["result"]["results"][0]["status"] == "invited"
    # Same side effects: one pending invite and one mail each.
    assert other_mail == [[other_user.email]]
    assert unknown_mail == [[unknown]]
    assert _pending_invites(organization, other_user.email) == 1
    assert _pending_invites(organization, unknown) == 1

    # The account's own organization is not changed, and nothing here is
    # active before the invite is accepted.
    assert _home_rows(other_user, other_org) == home_before
    _assert_waits_for_accept(other_user, organization, workspace)
    assert _home_rows(other_user, other_org)[3:] == home_before[3:]


def test_workspace_members_add_gives_other_org_address_a_real_pending_invite(
    organization, workspace, django_capture_on_commit_callbacks
):
    other_user, other_org = _account_elsewhere("members-elsewhere")
    org_admin = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="members-org-admin",
    )
    client = _jwt_client(org_admin, organization=organization, workspace=workspace)
    # The other account's name differs from the one an address gives.
    other_user.name = "Real Name Elsewhere"
    other_user.save(update_fields=["name"])
    home_before = _home_rows(other_user, other_org)
    unknown = "members-elsewhere-x@example.com"
    other_address = other_user.email

    def add(address):
        stack, mail = _mail_patches()
        with stack, django_capture_on_commit_callbacks(execute=True):
            resp = client.post(
                f"/accounts/workspaces/{workspace.id}/members/",
                {
                    "users": [
                        {
                            "email": address,
                            "role": OrganizationRoles.WORKSPACE_MEMBER,
                        }
                    ]
                },
                format="json",
            )
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        return resp, [call.args[3] for call in mail.call_args_list]

    other_resp, other_mail = add(other_address)
    unknown_resp, unknown_mail = add(unknown)

    def normalized(resp):
        rows = resp.data["result"]["added_users"]
        return [
            {
                "name": row["name"],
                "role": row["role"],
                "action": row["action"],
            }
            for row in rows
        ]

    assert "errors" not in other_resp.data["result"]
    assert other_resp.data["result"]["added_users"][0]["email"] == other_address
    # The answer names the account as an unknown address would be named,
    # never by the name it holds in its own organization.
    assert other_resp.data["result"]["added_users"][0]["name"] == (
        _name_from_email(other_address)
    )
    assert unknown_resp.data["result"]["added_users"][0]["name"] == (
        _name_from_email(unknown)
    )
    assert [row["role"] for row in normalized(other_resp)] == [
        row["role"] for row in normalized(unknown_resp)
    ]
    assert [row["action"] for row in normalized(other_resp)] == ["added"]
    assert [row["action"] for row in normalized(unknown_resp)] == ["added"]
    assert other_mail == [[other_address]]
    assert unknown_mail == [[unknown]]
    assert _pending_invites(organization, other_address) == 1
    assert _pending_invites(organization, unknown) == 1

    assert _home_rows(other_user, other_org) == home_before
    _assert_waits_for_accept(other_user, organization, workspace)


def test_admin_reinvite_after_cancel_waits_for_accept_for_never_joined_and_other_org_accounts(
    organization, workspace, user
):
    other_org = Organization.objects.create(name="Active Elsewhere Org")
    other_ws = Workspace.objects.create(
        name="Active Elsewhere WS",
        organization=other_org,
        is_default=True,
        created_by=user,
    )
    active_elsewhere = _make_workspace_user(
        other_org,
        other_ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="active-elsewhere",
    )
    org_admin = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="reinvite-org-admin",
    )
    client = _jwt_client(org_admin, organization=organization, workspace=workspace)

    never_joined_email = "never-joined-reinvite@example.com"
    emails = [never_joined_email, active_elsewhere.email]

    for addr in emails:
        first = client.post(
            "/accounts/organization/invite/",
            {"emails": [addr], "org_level": Level.MEMBER},
            format="json",
        )
        assert first.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ), first.data

    # Cancel both pending invites (soft-deleting their membership rows).
    for addr in emails:
        invite = OrganizationInvite.objects.get(
            organization=organization,
            target_email=addr,
            status=InviteStatus.PENDING,
        )
        cancel = client.delete(
            "/accounts/organization/invite/cancel/",
            {"invite_id": str(invite.id)},
            format="json",
        )
        assert cancel.status_code == status.HTTP_200_OK, cancel.data

    # Re-invite both as an org Admin: both must wait for accept.
    for addr in emails:
        second = client.post(
            "/accounts/organization/invite/",
            {"emails": [addr], "org_level": Level.MEMBER},
            format="json",
        )
        assert second.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ), second.data

    for addr in emails:
        account = User.objects.get(email=addr)
        membership = OrganizationMembership.all_objects.get(
            user=account, organization=organization
        )
        assert membership.is_active is False, (
            f"re-invite after cancel activated membership immediately for {addr}"
        )
        assert OrganizationInvite.objects.filter(
            organization=organization,
            target_email=addr,
            status=InviteStatus.PENDING,
        ).exists()

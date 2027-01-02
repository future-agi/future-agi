"""Organization removal disables the departing member's org API keys for good."""

from __future__ import annotations

import hashlib
import uuid
from unittest.mock import patch

import pytest
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_api_key_user import _header_auth
from accounts.views.workspace_management import SessionCacheUnavailableError
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

MEMBER_REMOVE_URL = "/accounts/organization/members/remove/"
INVITE_URL = "/accounts/organization/invite/"
SECRET_KEYS_URL = "/accounts/key/get_secret_keys/"
USER_DEACTIVATE_URL = "/accounts/user/deactivate/"


@pytest.fixture(autouse=True)
def _clear_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _auth(key: OrgApiKey):
    try:
        return _header_auth(key)
    finally:
        clear_workspace_context()


def _make_org_and_ws(prefix: str) -> tuple[Organization, Workspace]:
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{prefix}-Org-{suffix}")
    ws = Workspace.objects.create(
        name=f"{prefix}-WS-{suffix}",
        organization=org,
        is_default=True,
        is_active=True,
    )
    return org, ws


def _add_member(
    org: Organization,
    ws: Workspace,
    *,
    role: str,
    level: int,
    ws_role: str,
    ws_level: int,
    primary_org: Organization | None = None,
    email_prefix: str = "user",
) -> User:
    account = User.objects.create_user(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name=f"{email_prefix.title()} Member",
        organization=primary_org or org,
        organization_role=role,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=org,
        role=role,
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws,
        user=account,
        role=ws_role,
        level=ws_level,
        is_active=True,
    )
    return account


def _published_revocations(factory) -> set[str]:
    conn = factory.return_value.__enter__.return_value
    pipe = conn.pipeline.return_value
    sent = [*conn.publish.call_args_list, *pipe.publish.call_args_list]
    return {call.args[1] for call in sent if call.args[0] == "fi:auth:revoke"}


def _expected_tokens(key: OrgApiKey) -> set[str]:
    api_hash = hashlib.sha256(key.api_key.encode()).hexdigest()
    pair_hash = hashlib.sha256(f"{key.api_key}:{key.secret_key}".encode()).hexdigest()
    return {f"apikey:{api_hash}", pair_hash}


def test_org_removal_disables_members_org_keys_and_rejects_after_reinvite(
    django_capture_on_commit_callbacks,
):
    """Removing a member disables their non-system API keys in that org, leaves
    other orgs' and system/owner keys active, shows them disabled on the Keys
    endpoint, and keeps pre-removal keys rejected if the user is re-invited."""
    org_a, ws_a = _make_org_and_ws("RevokeA")
    org_b, ws_b = _make_org_and_ws("RevokeB")
    owner = _add_member(
        org_a,
        ws_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        email_prefix="owner",
    )
    member = _add_member(
        org_a,
        ws_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        primary_org=org_b,
        email_prefix="member",
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_b,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_b,
        user=member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    ws_user_key = OrgApiKey.no_workspace_objects.create(
        name="member-ws-key",
        organization=org_a,
        workspace=ws_a,
        user=member,
        type="user",
    )
    org_wide_key = OrgApiKey.no_workspace_objects.create(
        name="member-org-wide-key",
        organization=org_a,
        workspace=None,
        user=member,
        type="user",
    )
    mcp_key = OrgApiKey.no_workspace_objects.create(
        name="member-mcp-key",
        organization=org_a,
        workspace=ws_a,
        user=member,
        type="mcp",
    )
    minted_key = OrgApiKey.no_workspace_objects.create(
        name="member-rl-key",
        organization=org_a,
        workspace=ws_a,
        minted_by=member,
        type="rl_trainer",
    )
    system_key = OrgApiKey.no_workspace_objects.create(
        name="org-a-system-key",
        organization=org_a,
        type="system",
    )
    owner_key = OrgApiKey.no_workspace_objects.create(
        name="owner-key",
        organization=org_a,
        workspace=ws_a,
        user=owner,
        type="user",
    )
    org_b_key = OrgApiKey.no_workspace_objects.create(
        name="member-org-b-key",
        organization=org_b,
        workspace=ws_b,
        user=member,
        type="user",
    )

    assert _auth(ws_user_key)[0].pk == member.pk
    assert _auth(org_wide_key)[0].pk == member.pk
    assert _auth(org_b_key)[0].pk == member.pk

    client = APIClient()
    client.force_authenticate(user=owner)

    with patch("redis.Redis.from_url") as factory:
        with django_capture_on_commit_callbacks(execute=True):
            remove_resp = client.delete(
                MEMBER_REMOVE_URL,
                {"user_id": str(member.id)},
                format="json",
                HTTP_X_ORGANIZATION_ID=str(org_a.id),
                HTTP_X_WORKSPACE_ID=str(ws_a.id),
            )
            assert remove_resp.status_code == 200, remove_resp.data
        published = _published_revocations(factory)

    revoked_keys = (ws_user_key, org_wide_key, mcp_key, minted_key)
    for key in revoked_keys:
        key.refresh_from_db()
        assert key.enabled is False
        assert _expected_tokens(key) <= published

    for untouched in (system_key, owner_key, org_b_key):
        untouched.refresh_from_db()
        assert untouched.enabled is True
        assert not (_expected_tokens(untouched) & published)

    assert _auth(org_b_key)[0].pk == member.pk
    assert _auth(owner_key)[0].pk == owner.pk

    keys_resp = client.get(
        SECRET_KEYS_URL,
        HTTP_X_ORGANIZATION_ID=str(org_a.id),
        HTTP_X_WORKSPACE_ID=str(ws_a.id),
    )
    assert keys_resp.status_code == 200, keys_resp.data
    enabled_by_id = {
        str(row["id"]): row["enabled"] for row in keys_resp.data["result"]["table"]
    }
    for key in revoked_keys:
        assert enabled_by_id[str(key.id)] is False
    assert enabled_by_id[str(owner_key.id)] is True

    audit = (
        AuditLog.objects.filter(
            organization=org_a, action="member.removed", target_id=member.id
        )
        .order_by("-created_at")
        .first()
    )
    assert audit is not None
    assert audit.changes["disabled_api_keys"] == len(revoked_keys)

    # Re-invite the member back into Org A: membership becomes active again,
    # while every pre-removal key stays disabled and rejected.
    reinvite_resp = client.post(
        INVITE_URL,
        {
            "emails": [member.email],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {"workspace_id": str(ws_a.id), "level": Level.WORKSPACE_MEMBER}
            ],
        },
        format="json",
        HTTP_X_ORGANIZATION_ID=str(org_a.id),
        HTTP_X_WORKSPACE_ID=str(ws_a.id),
    )
    assert reinvite_resp.status_code == 200, reinvite_resp.data
    assert OrganizationMembership.no_workspace_objects.filter(
        user=member, organization=org_a, is_active=True
    ).exists()

    for key in (ws_user_key, org_wide_key, mcp_key):
        key.refresh_from_db()
        assert key.enabled is False
        with pytest.raises(AuthenticationFailed, match="^API key is disabled$"):
            _auth(key)
    minted_key.refresh_from_db()
    assert minted_key.enabled is False

    fresh_key = OrgApiKey.no_workspace_objects.create(
        name="member-fresh-key",
        organization=org_a,
        workspace=ws_a,
        user=member,
        type="user",
    )
    assert _auth(fresh_key)[0].pk == member.pk


def test_org_removal_rollback_keeps_keys_enabled_and_publishes_nothing(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_ws("RollbackOrg")
    owner = _add_member(
        org,
        ws,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        email_prefix="owner",
    )
    member = _add_member(
        org,
        ws,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        email_prefix="member",
    )
    key = OrgApiKey.no_workspace_objects.create(
        name="rollback-org-key",
        organization=org,
        workspace=ws,
        user=member,
        type="user",
    )

    client = APIClient()
    client.force_authenticate(user=owner)

    with (
        patch("redis.Redis.from_url") as factory,
        patch(
            "accounts.services.gateway_key_refs.revoke_member_gateway_keys_in_atomic",
            side_effect=SessionCacheUnavailableError("cache down"),
        ),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            resp = client.delete(
                MEMBER_REMOVE_URL,
                {"user_id": str(member.id)},
                format="json",
            )
        assert resp.status_code == 503, resp.data
        assert _published_revocations(factory) == set()

    key.refresh_from_db()
    assert key.enabled is True
    assert _auth(key)[0].pk == member.pk


def test_legacy_member_removal_disables_personal_key_and_keeps_system_key(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_ws("LegacyOrg")
    owner = _add_member(
        org,
        ws,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        email_prefix="owner",
    )
    legacy_member = User.objects.create_user(
        email=f"legacy-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Legacy Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    personal_key = OrgApiKey.no_workspace_objects.create(
        name="legacy-personal",
        organization=org,
        workspace=ws,
        user=legacy_member,
        type="user",
    )
    system_key = OrgApiKey.no_workspace_objects.create(
        name="legacy-system",
        organization=org,
        user=legacy_member,
        type="system",
    )

    client = APIClient()
    client.force_authenticate(user=owner)

    with patch("redis.Redis.from_url") as factory:
        with django_capture_on_commit_callbacks(execute=True):
            resp = client.delete(
                MEMBER_REMOVE_URL,
                {"user_id": str(legacy_member.id)},
                format="json",
            )
            assert resp.status_code == 200, resp.data
        published = _published_revocations(factory)

    personal_key.refresh_from_db()
    system_key.refresh_from_db()
    assert personal_key.enabled is False
    assert system_key.enabled is True
    assert _expected_tokens(personal_key) <= published
    assert not (_expected_tokens(system_key) & published)


@pytest.mark.parametrize("endpoint_kind", ["user_deactivate", "team_delete"])
def test_multi_org_legacy_removal_endpoints_disable_only_target_org_keys(
    endpoint_kind, django_capture_on_commit_callbacks
):
    org_a, ws_a = _make_org_and_ws(f"MultiA-{endpoint_kind}")
    org_b, ws_b = _make_org_and_ws(f"MultiB-{endpoint_kind}")
    owner = _add_member(
        org_a,
        ws_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        email_prefix="owner",
    )
    primary = org_a if endpoint_kind == "user_deactivate" else org_b
    member = _add_member(
        org_a,
        ws_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        primary_org=primary,
        email_prefix="dual",
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_b,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_b,
        user=member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    if endpoint_kind == "team_delete":
        member.invited_organizations.add(org_a)

    key_a = OrgApiKey.no_workspace_objects.create(
        name="dual-a",
        organization=org_a,
        workspace=ws_a,
        user=member,
        type="user",
    )
    key_b = OrgApiKey.no_workspace_objects.create(
        name="dual-b",
        organization=org_b,
        workspace=ws_b,
        user=member,
        type="user",
    )

    client = APIClient()
    client.force_authenticate(user=owner)

    with patch("redis.Redis.from_url"):
        with django_capture_on_commit_callbacks(execute=True):
            if endpoint_kind == "user_deactivate":
                resp = client.post(
                    USER_DEACTIVATE_URL,
                    {"user_id": str(member.id)},
                    format="json",
                )
            else:
                resp = client.delete(f"/accounts/team/users/{member.id}/")
            assert resp.status_code == 200, resp.data

    key_a.refresh_from_db()
    key_b.refresh_from_db()
    assert key_a.enabled is False
    assert key_b.enabled is True
    with pytest.raises(AuthenticationFailed, match="^API key is disabled$"):
        _auth(key_a)
    assert _auth(key_b)[0].pk == member.pk


@pytest.mark.parametrize("tool_kind", ["remove_user", "deactivate_user"])
def test_multi_org_ai_user_tools_disable_only_target_org_keys(
    tool_kind, django_capture_on_commit_callbacks
):
    from ai_tools.base import ToolContext
    from ai_tools.tools.users.deactivate_user import (
        DeactivateUserInput,
        DeactivateUserTool,
    )
    from ai_tools.tools.users.remove_user import RemoveUserInput, RemoveUserTool

    org_a, ws_a = _make_org_and_ws(f"ToolA-{tool_kind}")
    org_b, ws_b = _make_org_and_ws(f"ToolB-{tool_kind}")
    owner = _add_member(
        org_a,
        ws_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        email_prefix="owner",
    )
    member = _add_member(
        org_a,
        ws_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        primary_org=org_b,
        email_prefix="tool-member",
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_b,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_b,
        user=member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    key_a = OrgApiKey.no_workspace_objects.create(
        name="tool-a",
        organization=org_a,
        workspace=ws_a,
        user=member,
        type="user",
    )
    key_b = OrgApiKey.no_workspace_objects.create(
        name="tool-b",
        organization=org_b,
        workspace=ws_b,
        user=member,
        type="user",
    )

    ctx = ToolContext(
        user=owner,
        organization=org_a,
        workspace=ws_a,
        support_session=False,
    )
    with patch("redis.Redis.from_url"):
        with django_capture_on_commit_callbacks(execute=True):
            if tool_kind == "remove_user":
                result = RemoveUserTool().execute(
                    RemoveUserInput(user_id=member.id), ctx
                )
            else:
                result = DeactivateUserTool().execute(
                    DeactivateUserInput(user_id=member.id), ctx
                )
            assert not result.is_error, result.content

    key_a.refresh_from_db()
    key_b.refresh_from_db()
    assert key_a.enabled is False
    assert key_b.enabled is True
    with pytest.raises(AuthenticationFailed, match="^API key is disabled$"):
        _auth(key_a)
    assert _auth(key_b)[0].pk == member.pk

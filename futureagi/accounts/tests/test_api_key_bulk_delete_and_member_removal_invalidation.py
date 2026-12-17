"""Tests for collector key revocation publishing on Django admin bulk delete
and organization member removal."""

import hashlib
import uuid
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.db import transaction
from django.test import RequestFactory
from rest_framework.test import APIClient

from accounts.admin import OrgApiKeyAdmin
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

MEMBER_REMOVE_URL = "/accounts/organization/members/remove/"


def _make_org_and_ws(prefix: str):
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{prefix}-Org-{suffix}")
    ws = Workspace.objects.create(name=f"{prefix}-WS-{suffix}", organization=org)
    return org, ws


def _digest(key: OrgApiKey) -> str:
    return hashlib.sha256(f"{key.api_key}:{key.secret_key}".encode()).hexdigest()


def test_admin_bulk_delete_publishes_revocation_only_for_deleted_keys_on_commit(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_ws("BulkDel")
    user = User.objects.create_user(
        email=f"bulkdel-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Bulk User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    deleted_key = OrgApiKey.no_workspace_objects.create(
        name="to-delete",
        organization=org,
        workspace=ws,
        user=user,
        type="user",
    )
    control_key = OrgApiKey.no_workspace_objects.create(
        name="control-keep",
        organization=org,
        workspace=ws,
        user=user,
        type="user",
    )
    expected_digest = _digest(deleted_key)

    admin_obj = OrgApiKeyAdmin(OrgApiKey, AdminSite())
    request = RequestFactory().post("/admin/accounts/orgapikey/")
    qs = OrgApiKey.no_workspace_objects.filter(pk=deleted_key.pk)

    expected_api_token = (
        f"apikey:{hashlib.sha256(deleted_key.api_key.encode()).hexdigest()}"
    )
    with patch("redis.Redis.from_url") as factory:
        conn = factory.return_value.__enter__.return_value
        with django_capture_on_commit_callbacks(execute=True):
            admin_obj.delete_queryset(request, qs)
            assert not conn.publish.call_args_list
            assert not conn.pipeline.return_value.publish.call_args_list
        published = [
            tuple(c.args)
            for c in (
                list(conn.publish.call_args_list)
                + list(conn.pipeline.return_value.publish.call_args_list)
            )
        ]
        assert set(published) == {
            ("fi:auth:revoke", expected_api_token),
            ("fi:auth:revoke", expected_digest),
        }

    assert not OrgApiKey.no_workspace_objects.filter(pk=deleted_key.pk).exists()
    assert OrgApiKey.no_workspace_objects.filter(pk=control_key.pk).exists()


def test_admin_bulk_delete_rollback_publishes_nothing(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_ws("BulkRollback")
    user = User.objects.create_user(
        email=f"bulkroll-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Rollback User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    key = OrgApiKey.no_workspace_objects.create(
        name="rollback-key",
        organization=org,
        workspace=ws,
        user=user,
        type="user",
    )
    admin_obj = OrgApiKeyAdmin(OrgApiKey, AdminSite())
    request = RequestFactory().post("/admin/accounts/orgapikey/")
    qs = OrgApiKey.no_workspace_objects.filter(pk=key.pk)

    with patch("redis.Redis.from_url") as factory:
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(RuntimeError, match="rollback"):
                with transaction.atomic():
                    admin_obj.delete_queryset(request, qs)
                    raise RuntimeError("rollback")
        factory.assert_not_called()

    assert OrgApiKey.no_workspace_objects.filter(pk=key.pk).exists()


def test_member_removal_publishes_revocation_for_removed_org_personal_keys_only(
    django_capture_on_commit_callbacks,
):
    org_a, ws_a = _make_org_and_ws("RemOrgA")
    org_b, ws_b = _make_org_and_ws("RemOrgB")
    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Owner A",
        organization=org_a,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a,
        user=owner,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Dual Org Member",
        organization=org_b,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    for org, ws in ((org_a, ws_a), (org_b, ws_b)):
        OrganizationMembership.no_workspace_objects.create(
            user=member,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=member,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )

    key_a = OrgApiKey.no_workspace_objects.create(
        name="personal-a",
        organization=org_a,
        workspace=ws_a,
        user=member,
        type="user",
    )
    key_b = OrgApiKey.no_workspace_objects.create(
        name="personal-b",
        organization=org_b,
        workspace=ws_b,
        user=member,
        type="user",
    )
    digest_a = _digest(key_a)

    client = APIClient()
    client.force_authenticate(user=owner)

    expected_api_token_a = (
        f"apikey:{hashlib.sha256(key_a.api_key.encode()).hexdigest()}"
    )
    with patch("redis.Redis.from_url") as factory:
        conn = factory.return_value.__enter__.return_value
        with django_capture_on_commit_callbacks(execute=True):
            resp = client.delete(
                MEMBER_REMOVE_URL,
                {"user_id": str(member.id)},
                format="json",
            )
            assert resp.status_code == 200, resp.data
        # The removal view and the membership socket hook both publish on
        # commit; every message names org A's key and none names org B's.
        published = {
            tuple(c.args)
            for c in (
                list(conn.publish.call_args_list)
                + list(conn.pipeline.return_value.publish.call_args_list)
            )
        }
        assert published == {
            ("fi:auth:revoke", expected_api_token_a),
            ("fi:auth:revoke", digest_a),
        }
    assert OrgApiKey.no_workspace_objects.filter(pk=key_b.pk, enabled=True).exists()

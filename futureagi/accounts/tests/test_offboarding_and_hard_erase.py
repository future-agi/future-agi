"""Tests for accounts.offboarding member offboarding and fail-closed hard erasure."""

from __future__ import annotations

import hashlib
import uuid

import pytest
from django.test import override_settings

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.service_grant import ServiceGrant
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.offboarding import (
    HardEraseRefused,
    hard_erase_member,
    hard_erase_organization,
    offboard_organization_member,
)
from accounts.services.service_grants import issue_person_grant
from agentcc.models import AgentccAPIKey
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

TEST_SECRET = hashlib.sha256(b"offboarding-test-fixture-key").hexdigest()


def _make_org_with_owner_and_member(suffix: str):
    org = Organization.objects.create(name=f"he-org-{suffix}")
    ws = Workspace.objects.create(
        name=f"he-ws-{suffix}", organization=org, is_default=True
    )
    owner = User.objects.create(
        email=f"he-owner-{suffix}@example.com",
        name=f"Owner {suffix}",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=owner,
        workspace=ws,
        role="admin",
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    member = User.objects.create(
        email=f"he-member-{suffix}@example.com",
        name=f"Member {suffix}",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=member,
        workspace=ws,
        role="member",
        level=Level.MEMBER,
        is_active=True,
    )
    return org, ws, owner, member


@pytest.mark.django_db
class TestOffboardingAndHardErase:
    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_offboard_member_revokes_tenant_access_without_affecting_other_org(self):
        suffix = uuid.uuid4().hex[:8]
        org1, ws1, owner1, member = _make_org_with_owner_and_member(suffix)
        org2 = Organization.objects.create(name=f"he-org2-{suffix}")
        OrganizationMembership.objects.create(
            user=member,
            organization=org2,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        key1 = OrgApiKey.objects.create(
            name="Org1 Key", organization=org1, workspace=ws1, user=member, type="user"
        )
        key2 = OrgApiKey.objects.create(
            name="Org2 Key", organization=org2, user=member, type="user"
        )
        _, _, grant1 = issue_person_grant(
            kind="console-run",
            org=org1.pk,
            user=member.pk,
            workspace=ws1.pk,
            sub=f"chat:{uuid.uuid4()}",
            ttl=600,
            models=["gpt-4o"],
        )
        invite1 = OrganizationInvite.objects.create(
            organization=org1,
            target_email=member.email,
            invited_by=owner1,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )

        offboard_organization_member(member, org1, actor=owner1, mark_removed=True)

        # Org1 access revoked
        m1 = OrganizationMembership._base_manager.get(user=member, organization=org1)
        assert m1.is_active is False
        assert m1.deleted is True
        assert (
            WorkspaceMembership._base_manager.get(user=member, workspace=ws1).is_active
            is False
        )
        key1.refresh_from_db()
        assert key1.enabled is False
        grant1.refresh_from_db()
        assert grant1.revoked_at is not None
        invite1.refresh_from_db()
        assert invite1.status == InviteStatus.CANCELLED

        # Shared identity & Org2 access stay untouched
        member.refresh_from_db()
        assert member.is_active is True
        m2 = OrganizationMembership._base_manager.get(user=member, organization=org2)
        assert m2.is_active is True
        assert m2.deleted is False
        key2.refresh_from_db()
        assert key2.enabled is True

    @pytest.mark.parametrize("erased", [False, True])
    def test_shared_gateway_keys_end_only_with_the_erased_account(self, erased):
        """An offboarded person's shared gateway keys stay with the organization;
        erasing the account ends them, as deleting it does."""
        org, ws, owner, member = _make_org_with_owner_and_member(uuid.uuid4().hex[:8])
        key = AgentccAPIKey.no_workspace_objects.create(
            organization=org,
            workspace=ws,
            user=member,
            name="Shared Key",
            gateway_key_id=f"gw-{uuid.uuid4().hex[:8]}",
            status=AgentccAPIKey.ACTIVE,
        )

        if erased:
            hard_erase_member(member)
        else:
            offboard_organization_member(member, org, actor=owner, mark_removed=True)

        key.refresh_from_db()
        assert key.status == (AgentccAPIKey.REVOKED if erased else AgentccAPIKey.ACTIVE)

    def test_offboard_refuses_last_owner(self):
        org, _, owner, _ = _make_org_with_owner_and_member(uuid.uuid4().hex[:8])
        with pytest.raises(ValueError, match="last owner"):
            offboard_organization_member(owner, org, actor=owner)

    def test_hard_erase_member_fails_closed_for_last_owner_and_bad_alias_and_unsaved(
        self,
    ):
        org, ws, owner, member = _make_org_with_owner_and_member(uuid.uuid4().hex[:8])

        # Last active owner cannot be hard-erased by default
        with pytest.raises(HardEraseRefused, match="last active owner"):
            hard_erase_member(owner)
        assert User.objects.filter(pk=owner.pk).exists()

        # Unqualified database alias is refused
        with pytest.raises(HardEraseRefused, match="database alias"):
            hard_erase_member(member, using="default_direct")
        assert User.objects.filter(pk=member.pk).exists()

        # Unsaved user is refused
        with pytest.raises(HardEraseRefused, match="persisted"):
            hard_erase_member(User(email="unsaved@example.com"))

        # Explicit scope missing the member's organization fails closed with rollback
        with pytest.raises(HardEraseRefused):
            hard_erase_member(member, organization_ids=frozenset())
        assert User.objects.filter(pk=member.pk).exists()
        assert OrganizationMembership._base_manager.filter(
            user=member, organization=org, is_active=True
        ).exists()

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_hard_erase_member_deletes_user_data_and_revokes_all_credentials(self):
        org, ws, owner, member = _make_org_with_owner_and_member(uuid.uuid4().hex[:8])
        member_id = member.pk
        member_key = OrgApiKey.objects.create(
            name="Member Key",
            organization=org,
            workspace=ws,
            user=member,
            type="user",
        )
        owner_key = OrgApiKey.objects.create(
            name="Owner Key",
            organization=org,
            workspace=ws,
            user=owner,
            type="user",
        )
        _, _, grant = issue_person_grant(
            kind="console-run",
            org=org.pk,
            user=member.pk,
            workspace=ws.pk,
            sub=f"chat:{uuid.uuid4()}",
            ttl=600,
            models=["gpt-4o"],
        )
        AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.ACCESS,
            is_active=True,
        )
        invite = OrganizationInvite.objects.create(
            organization=org,
            target_email=member.email,
            invited_by=owner,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )

        deleted_count, _ = hard_erase_member(member)
        assert deleted_count >= 1
        assert member.pk is None

        # User, memberships, personal API keys, and tokens are gone
        assert not User.objects.filter(pk=member_id).exists()
        assert not OrganizationMembership._base_manager.filter(
            user_id=member_id
        ).exists()
        assert not WorkspaceMembership._base_manager.filter(user_id=member_id).exists()
        assert not OrgApiKey._base_manager.filter(pk=member_key.pk).exists()
        assert not AuthToken._base_manager.filter(user_id=member_id).exists()

        # Service grant is revoked and pending invite cancelled
        grant.refresh_from_db()
        assert grant.revoked_at is not None
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED

        # Organization and other owner remain intact
        assert Organization.objects.filter(pk=org.pk).exists()
        assert User.objects.filter(pk=owner.pk).exists()
        owner_key.refresh_from_db()
        assert owner_key.enabled is True

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_hard_erase_organization_revokes_grants_and_deletes_org(self):
        org, ws, owner, _ = _make_org_with_owner_and_member(uuid.uuid4().hex[:8])
        _, _, grant = issue_person_grant(
            kind="console-run",
            org=org.pk,
            user=owner.pk,
            workspace=ws.pk,
            sub=f"chat:{uuid.uuid4()}",
            ttl=600,
            models=["gpt-4o"],
        )

        org_id = org.pk
        deleted_count, _ = hard_erase_organization(org)
        assert deleted_count >= 1
        assert not Organization.objects.filter(pk=org_id).exists()
        assert ServiceGrant.objects.get(pk=grant.pk).revoked_at is not None

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_hard_erase_member_evicts_captured_pk_and_token_cache_keys(
        self, django_capture_on_commit_callbacks
    ):
        from django.core.cache import cache

        org = Organization.objects.create(name="Erase Cache Org")
        owner = User.objects.create(
            email=f"owner-cache-{uuid.uuid4().hex[:8]}@example.com",
            organization=org,
            organization_role=OrganizationRoles.OWNER,
            is_active=True,
        )
        OrganizationMembership.objects.create(
            user=owner,
            organization=org,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            is_active=True,
        )
        member = User.objects.create(
            email=f"member-cache-{uuid.uuid4().hex[:8]}@example.com",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        OrganizationMembership.objects.create(
            user=member,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        access_tok = AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.ACCESS,
            is_active=True,
        )
        refresh_tok = AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.REFRESH,
            is_active=True,
        )
        member_id = member.pk
        user_cache_key = f"user_auth_cache:{member_id}"
        none_cache_key = "user_auth_cache:None"
        access_cache_key = f"access_token_{access_tok.pk}"
        refresh_cache_key = f"refresh_token_{refresh_tok.pk}"
        cache.set(user_cache_key, "cached-user", 60)
        cache.set(none_cache_key, "sentinel", 60)
        cache.set(access_cache_key, "cached-access", 60)
        cache.set(refresh_cache_key, "cached-refresh", 60)

        with django_capture_on_commit_callbacks(execute=True):
            hard_erase_member(member)

        assert member.pk is None
        assert cache.get(user_cache_key) is None
        assert cache.get(access_cache_key) is None
        assert cache.get(refresh_cache_key) is None
        assert cache.get(none_cache_key) == "sentinel"
        cache.delete(none_cache_key)

"""Tests for account reactivation and invite scope follow-ups."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.user import ACTIVATED_AT_INTRODUCED, User
from accounts.utils import build_invite_links
from tfc.constants.levels import Level


@pytest.mark.django_db
class TestDeactivateAccountActivationStamp:
    """deactivate_account stamps activated_at and deactivation_source marks once-active."""

    def test_deactivate_account_stamps_activated_at_when_null(self):
        org = Organization.objects.create(name="Stamp Org")
        inviter = User.objects.create_user(
            email="stamp_inviter@example.com",
            password="Password123!",
            organization=org,
            is_active=True,
        )
        member = User.objects.create_user(
            email="stamp_member@example.com",
            password="Password123!",
            organization=org,
            invited_by=inviter,
            is_active=True,
        )
        User.objects.filter(pk=member.pk).update(activated_at=None)
        member.refresh_from_db()
        assert member.activated_at is None

        changed = member.deactivate_account(str(org.id))

        assert changed is True
        assert member.is_active is False
        assert member.deactivation_source == str(org.id)
        assert member.activated_at is not None
        assert member.ever_activated is True
        assert member.is_deactivated is True
        assert User.objects.filter(User.ever_activated_q(), pk=member.pk).exists()

    def test_set_deactivation_source_counts_as_ever_activated_even_with_null_stamp(
        self,
    ):
        org = Organization.objects.create(name="Source Org")
        inviter = User.objects.create_user(
            email="source_inviter@example.com",
            password="Password123!",
            organization=org,
            is_active=True,
        )
        member = User.objects.create_user(
            email="source_member@example.com",
            password="Password123!",
            organization=org,
            invited_by=inviter,
            is_active=False,
        )
        User.objects.filter(pk=member.pk).update(
            activated_at=None,
            deactivation_source=str(org.id),
            created_at=ACTIVATED_AT_INTRODUCED + timedelta(days=1),
        )
        member.refresh_from_db()

        assert member.ever_activated is True
        assert member.is_deactivated is True
        assert User.objects.filter(User.ever_activated_q(), pk=member.pk).exists()


@pytest.mark.django_db
class TestAcceptedInviteTimeInference:
    """Address-only accepted-invite inference requires invite created_at >= user created_at."""

    def test_prior_accepted_invite_before_user_creation_does_not_mark_ever_activated(
        self,
    ):
        org = Organization.objects.create(name="Inference Org")
        inviter = User.objects.create_user(
            email="inf_inviter@example.com",
            password="Password123!",
            organization=org,
            is_active=True,
        )
        user_created = ACTIVATED_AT_INTRODUCED - timedelta(days=10)
        account = User.objects.create_user(
            email="reused_addr@example.com",
            password="Password123!",
            organization=org,
            invited_by=inviter,
            is_active=False,
        )
        User.objects.filter(pk=account.pk).update(
            activated_at=None,
            deactivation_source=None,
            created_at=user_created,
        )
        account.refresh_from_db()

        older_invite = OrganizationInvite.objects.create(
            organization=org,
            target_email=account.email,
            level=Level.MEMBER,
            status=InviteStatus.ACCEPTED,
            accepted_by=None,
            invited_by=inviter,
        )
        OrganizationInvite.objects.filter(pk=older_invite.pk).update(
            created_at=user_created - timedelta(days=5)
        )

        assert account.ever_activated is False
        assert not User.objects.filter(User.ever_activated_q(), pk=account.pk).exists()

        # Once an accepted invite exists at or after user creation, both agree it is True.
        OrganizationInvite.objects.filter(pk=older_invite.pk).update(
            created_at=user_created
        )
        assert account.ever_activated is True
        assert User.objects.filter(User.ever_activated_q(), pk=account.pk).exists()


@pytest.mark.django_db
class TestOssBuildInviteLinksOrganizationScope:
    """OSS build_invite_links scopes its user lookup to the invites' organizations."""

    def test_build_invite_links_scopes_user_query_to_invite_organizations(self):
        org_a = Organization.objects.create(name="Links Org A")
        org_b = Organization.objects.create(name="Links Org B")
        inviter_a = User.objects.create_user(
            email="inviter_a@example.com",
            password="Password123!",
            organization=org_a,
            is_active=True,
        )
        inviter_b = User.objects.create_user(
            email="inviter_b@example.com",
            password="Password123!",
            organization=org_b,
            is_active=True,
        )
        user_a = User.objects.create_user(
            email="pending_a@example.com",
            password="Password123!",
            organization=org_a,
            invited_by=inviter_a,
            is_active=False,
        )
        User.objects.filter(pk=user_a.pk).update(activated_at=None)
        other_org_user = User.objects.create_user(
            email="pending_b@example.com",
            password="Password123!",
            organization=org_b,
            invited_by=inviter_b,
            is_active=False,
        )
        User.objects.filter(pk=other_org_user.pk).update(activated_at=None)

        invite_a = OrganizationInvite.objects.create(
            organization=org_a,
            target_email=user_a.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
            invited_by=inviter_a,
        )
        cross_org_invite = OrganizationInvite.objects.create(
            organization=org_a,
            target_email=other_org_user.email,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
            invited_by=inviter_a,
        )

        with (
            patch("tfc.ee_gating.is_oss", return_value=True),
            CaptureQueriesContext(connection) as ctx,
        ):
            links = build_invite_links([invite_a, cross_org_invite])

        assert invite_a.pk in links
        assert cross_org_invite.pk not in links
        user_queries = [
            q["sql"]
            for q in ctx.captured_queries
            if "accounts_user" in q["sql"] and "organization_id" in q["sql"]
        ]
        assert user_queries, (
            "Expected User lookup in build_invite_links to filter by organization_id"
        )

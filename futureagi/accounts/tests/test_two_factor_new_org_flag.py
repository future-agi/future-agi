"""Tests for new_org flag returned by 2FA verification endpoints."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.views.two_factor_views import _compute_new_org_flag
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_user_with_org(*, is_new: bool, role: str, level: int):
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"2fa-org-{suffix}", is_new=is_new)
    user = User.objects.create(
        email=f"2fa-{suffix}@example.com",
        first_name="Two",
        last_name="Factor",
        organization=org,
        is_active=True,
    )
    OrganizationMembership.all_objects.create(
        user=user,
        organization=org,
        level=level,
        role=role,
        is_active=True,
    )
    return user, org


@pytest.mark.django_db
def test_compute_new_org_flag_matches_token_login_rules():
    owner_new, _ = _make_user_with_org(
        is_new=True, role=OrganizationRoles.OWNER.value, level=Level.OWNER
    )
    owner_existing, _ = _make_user_with_org(
        is_new=False, role=OrganizationRoles.OWNER.value, level=Level.OWNER
    )
    member_new, _ = _make_user_with_org(
        is_new=True, role=OrganizationRoles.MEMBER.value, level=Level.MEMBER
    )

    assert _compute_new_org_flag(owner_new) is True
    assert _compute_new_org_flag(owner_existing) is False
    assert _compute_new_org_flag(member_new) is False


@pytest.mark.django_db
def test_two_factor_totp_and_recovery_verify_include_new_org():
    owner_new, _ = _make_user_with_org(
        is_new=True, role=OrganizationRoles.OWNER.value, level=Level.OWNER
    )
    client = APIClient()
    fake_tokens = {"access": "tok-access", "refresh": "tok-refresh"}

    with (
        patch(
            "accounts.views.two_factor_views.validate_challenge",
            return_value={"user_id": str(owner_new.id)},
        ),
        patch(
            "accounts.views.two_factor_views.verify_totp_code",
            return_value=True,
        ),
        patch("accounts.views.two_factor_views.consume_challenge"),
        patch(
            "accounts.views.two_factor_views.issue_tokens",
            return_value=fake_tokens,
        ),
    ):
        resp = client.post(
            "/accounts/2fa/verify/",
            {"challenge_token": str(uuid.uuid4()), "code": "123456"},
            format="json",
        )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert resp.json()["new_org"] is True

    with (
        patch(
            "accounts.views.two_factor_views.validate_challenge",
            return_value={"user_id": str(owner_new.id)},
        ),
        patch(
            "accounts.views.two_factor_views.verify_recovery_code",
            return_value=True,
        ),
        patch("accounts.views.two_factor_views.consume_challenge"),
        patch(
            "accounts.views.two_factor_views.issue_tokens",
            return_value=fake_tokens,
        ),
        patch(
            "accounts.views.two_factor_views.get_remaining_count",
            return_value=5,
        ),
    ):
        resp_rec = client.post(
            "/accounts/2fa/verify/recovery/",
            {"challenge_token": str(uuid.uuid4()), "code": "ABCD-1234"},
            format="json",
        )
    assert resp_rec.status_code == status.HTTP_200_OK, resp_rec.content
    assert resp_rec.json()["new_org"] is True

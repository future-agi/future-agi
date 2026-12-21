import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.two_factor_login import complete_two_factor_login
from accounts.views.user import _select_login_membership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _membership(
    *,
    org_id=None,
    role=OrganizationRoles.MEMBER,
    level=Level.MEMBER,
    created_at=None,
):
    resolved_org_id = org_id or uuid.uuid4()
    org = SimpleNamespace(id=resolved_org_id, name=f"org-{resolved_org_id}")
    if level is None:
        effective = Level.ORG_STRING_TO_LEVEL.get(role, 0)
    elif level == Level.ADMIN and role == OrganizationRoles.WORKSPACE_ADMIN:
        effective = Level.ORG_STRING_TO_LEVEL[role]
    else:
        effective = level
    return SimpleNamespace(
        pk=uuid.uuid4(),
        organization_id=resolved_org_id,
        organization=org,
        role=role,
        level=level,
        level_or_legacy=effective,
        created_at=created_at or timezone.now(),
    )


def _mock_queryset(memberships):
    qs = MagicMock()
    qs.select_related.return_value = qs
    qs.order_by.return_value = memberships
    return qs


def test_selects_highest_privilege_org_when_no_last_selected_org():
    now = timezone.now()
    older_member = _membership(
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        created_at=now - timedelta(days=10),
    )
    newer_admin = _membership(
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        created_at=now - timedelta(days=1),
    )
    user = SimpleNamespace(config={})

    with patch(
        "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects.filter",
        return_value=_mock_queryset([older_member, newer_admin]),
    ):
        chosen = _select_login_membership(user)

    assert chosen is newer_admin


def test_preserves_last_selected_active_org_over_higher_role_org():
    now = timezone.now()
    member_org = _membership(
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        created_at=now - timedelta(days=5),
    )
    admin_org = _membership(
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        created_at=now - timedelta(days=1),
    )
    user = SimpleNamespace(
        config={"selected_organization_id": str(member_org.organization_id)}
    )

    with patch(
        "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects.filter",
        return_value=_mock_queryset([member_org, admin_org]),
    ):
        chosen = _select_login_membership(user)

    assert chosen is member_org


def test_falls_back_to_highest_privilege_when_saved_org_is_inactive():
    now = timezone.now()
    member_org = _membership(
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        created_at=now - timedelta(days=5),
    )
    owner_org = _membership(
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        created_at=now - timedelta(days=1),
    )
    user = SimpleNamespace(config={"selected_organization_id": str(uuid.uuid4())})

    with patch(
        "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects.filter",
        return_value=_mock_queryset([member_org, owner_org]),
    ):
        chosen = _select_login_membership(user)

    assert chosen is owner_org


def test_breaks_role_ties_by_oldest_membership_and_ignores_workspace_admin_pair():
    now = timezone.now()
    ws_admin_pair = _membership(
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.ADMIN,
        created_at=now - timedelta(days=20),
    )
    first_admin = _membership(
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        created_at=now - timedelta(days=5),
    )
    second_admin = _membership(
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        created_at=now - timedelta(days=1),
    )
    user = SimpleNamespace(config=None)

    with patch(
        "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects.filter",
        return_value=_mock_queryset([ws_admin_pair, first_admin, second_admin]),
    ):
        chosen = _select_login_membership(user)

    assert chosen is first_admin


def test_returns_none_when_user_has_no_active_memberships():
    user = SimpleNamespace(config={"selected_organization_id": str(uuid.uuid4())})

    with patch(
        "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects.filter",
        return_value=_mock_queryset([]),
    ):
        assert _select_login_membership(user) is None
def _create_db_org_membership(
    user, *, is_new: bool, role: str, level: int, created_at
):
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"login-org-{suffix}", is_new=is_new)
    membership = OrganizationMembership.all_objects.create(
        user=user,
        organization=org,
        role=role,
        level=level,
        is_active=True,
    )
    OrganizationMembership.all_objects.filter(pk=membership.pk).update(
        created_at=created_at
    )
    membership.refresh_from_db()
    return org, membership


@pytest.mark.django_db
def test_two_factor_login_preserves_last_selected_org_over_higher_role():
    now = timezone.now()
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create(
        email=f"2fa-keep-{suffix}@example.com",
        name="Keep Org",
        is_active=True,
    )
    member_org, _ = _create_db_org_membership(
        user,
        is_new=False,
        role=OrganizationRoles.MEMBER.value,
        level=Level.MEMBER,
        created_at=now - timedelta(days=5),
    )
    _create_db_org_membership(
        user,
        is_new=True,
        role=OrganizationRoles.OWNER.value,
        level=Level.OWNER,
        created_at=now - timedelta(days=1),
    )
    user.update_config(
        selected_organization_id=str(member_org.id),
        currentOrganizationId=str(member_org.id),
    )

    with patch(
        "accounts.services.two_factor_login.issue_tokens",
        return_value={"access": "a", "refresh": "r"},
    ):
        result = complete_two_factor_login(user, {"user_id": str(user.id)})

    user.refresh_from_db()
    assert user.config["selected_organization_id"] == str(member_org.id)
    assert user.config["currentOrganizationId"] == str(member_org.id)
    assert result["tokens"]["new_org"] is False


@pytest.mark.django_db
def test_two_factor_login_falls_back_to_highest_role_then_oldest():
    now = timezone.now()
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create(
        email=f"2fa-fallback-{suffix}@example.com",
        name="Fallback Org",
        is_active=True,
    )
    _create_db_org_membership(
        user,
        is_new=False,
        role=OrganizationRoles.MEMBER.value,
        level=Level.MEMBER,
        created_at=now - timedelta(days=10),
    )
    older_owner_org, _ = _create_db_org_membership(
        user,
        is_new=True,
        role=OrganizationRoles.OWNER.value,
        level=Level.OWNER,
        created_at=now - timedelta(days=5),
    )
    _create_db_org_membership(
        user,
        is_new=False,
        role=OrganizationRoles.OWNER.value,
        level=Level.OWNER,
        created_at=now - timedelta(days=1),
    )
    user.update_config(selected_organization_id=str(uuid.uuid4()))

    with patch(
        "accounts.services.two_factor_login.issue_tokens",
        return_value={"access": "a", "refresh": "r"},
    ):
        result = complete_two_factor_login(user, {"user_id": str(user.id)})

    user.refresh_from_db()
    assert user.config["selected_organization_id"] == str(older_owner_org.id)
    assert user.config["currentOrganizationId"] == str(older_owner_org.id)
    assert result["tokens"]["new_org"] is True


@pytest.mark.django_db
def test_two_factor_totp_verify_persists_selected_organization():
    now = timezone.now()
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create(
        email=f"2fa-totp-{suffix}@example.com",
        name="TOTP Org",
        is_active=True,
    )
    member_org, _ = _create_db_org_membership(
        user,
        is_new=False,
        role=OrganizationRoles.MEMBER.value,
        level=Level.MEMBER,
        created_at=now - timedelta(days=5),
    )
    _create_db_org_membership(
        user,
        is_new=True,
        role=OrganizationRoles.OWNER.value,
        level=Level.OWNER,
        created_at=now - timedelta(days=1),
    )
    user.update_config(selected_organization_id=str(member_org.id))
    client = APIClient()

    with (
        patch(
            "accounts.views.two_factor_views.validate_challenge",
            return_value={"user_id": str(user.id)},
        ),
        patch(
            "accounts.views.two_factor_views.verify_totp_code",
            return_value=True,
        ),
        patch("accounts.views.two_factor_views.consume_challenge"),
        patch(
            "accounts.services.two_factor_login.issue_tokens",
            return_value={"access": "a", "refresh": "r"},
        ),
    ):
        resp = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": str(uuid.uuid4()), "code": "123456"},
            format="json",
        )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    user.refresh_from_db()
    assert user.config["selected_organization_id"] == str(member_org.id)
    assert user.config["currentOrganizationId"] == str(member_org.id)
    assert resp.json()["new_org"] is False

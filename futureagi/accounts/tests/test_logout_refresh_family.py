"""Tests that logout retires every access row and open socket in the refresh family."""

from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import decrypt_message
from accounts.models.auth_token import AuthToken
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.sos_service import start_sos_session
from accounts.services.token_service import issue_tokens
from sockets.consumer import DataConsumer
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_user(email="family-user@other.example"):
    org = Organization.objects.create(name=f"Family Org {email}")
    user = User.objects.create_user(
        email=email,
        password="test-password-123!",
        name="Family User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default",
        organization=org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    org_mem = OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=ws,
        role=Level.to_ws_role(Level.WORKSPACE_ADMIN),
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_mem,
        is_active=True,
    )
    return user, org, ws


def _token_id(encrypted: str) -> str:
    return decrypt_message(encrypted)["id"]


@pytest.mark.django_db
class TestLogoutRetiresRefreshFamily:
    def test_signin_and_refreshes_share_family_and_logout_retires_all(self):
        user, _, _ = _make_user("family-refresh@other.example")
        pair = issue_tokens(user, accept_invites=False)
        initial_access_id = _token_id(pair["access"])
        refresh_id = _token_id(pair["refresh"])

        # Another independent session (SOS) has its own distinct family.
        operator = User.objects.create_user(
            email=f"op-{user.email}",
            password="test-password-123!",
            name="Support Op",
            is_staff=True,
            is_active=True,
        )
        other_pair = start_sos_session(user, operator=operator, source="test")
        other_access_id = _token_id(other_pair["access"])
        other_refresh_id = _token_id(other_pair["refresh"])

        client = APIClient()
        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            ref1 = client.post(
                "/accounts/token/refresh/",
                {"refresh": pair["refresh"]},
                format="json",
            )
            ref2 = client.post(
                "/accounts/token/refresh/",
                {"refresh": pair["refresh"]},
                format="json",
            )
        assert ref1.status_code == status.HTTP_200_OK, ref1.content
        assert ref2.status_code == status.HTTP_200_OK, ref2.content
        ref1_id = _token_id(ref1.json()["access"])
        ref2_id = _token_id(ref2.json()["access"])

        # All rows in the sign-in family share one non-null refresh_family UUID.
        family = AuthToken.objects.get(id=initial_access_id).refresh_family
        assert family is not None
        assert AuthToken.objects.get(id=refresh_id).refresh_family == family
        assert AuthToken.objects.get(id=ref1_id).refresh_family == family
        assert AuthToken.objects.get(id=ref2_id).refresh_family == family

        # The separate session has a different family.
        other_family = AuthToken.objects.get(id=other_access_id).refresh_family
        assert other_family is not None
        assert other_family != family

        # Seed cache entries to verify logout clears all retired family cache keys.
        cache.set(
            f"access_token_{initial_access_id}",
            {"token": pair["access"], "user": user},
            60,
        )
        cache.set(
            f"access_token_{ref1_id}",
            {"token": ref1.json()["access"], "user": user},
            60,
        )
        cache.set(
            f"access_token_{other_access_id}",
            {"token": other_pair["access"], "user": user},
            60,
        )

        # Logout presenting the newest refreshed access token.
        client.credentials(HTTP_AUTHORIZATION="Bearer " + ref2.json()["access"])
        resp = client.post(
            "/accounts/logout/", {"refresh": pair["refresh"]}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content

        # Every row in the logged-out family is retired and cleared from cache.
        for tid in (initial_access_id, ref1_id, ref2_id, refresh_id):
            assert AuthToken.objects.get(id=tid).is_active is False
        assert cache.get(f"access_token_{initial_access_id}") is None
        assert cache.get(f"access_token_{ref1_id}") is None
        assert cache.get(f"access_token_{ref2_id}") is None

        # The separate session family stays active and cached.
        assert AuthToken.objects.get(id=other_access_id).is_active is True
        assert AuthToken.objects.get(id=other_refresh_id).is_active is True
        assert cache.get(f"access_token_{other_access_id}") is not None

    def test_logout_closes_socket_on_earlier_family_access_row_only(self):
        user, org, _ = _make_user("family-socket@other.example")
        pair = issue_tokens(user, accept_invites=False)
        initial_access_id = _token_id(pair["access"])
        operator = User.objects.create_user(
            email=f"op-{user.email}",
            password="test-password-123!",
            name="Support Op",
            is_staff=True,
            is_active=True,
        )
        other_pair = start_sos_session(user, operator=operator, source="test")
        other_access_id = _token_id(other_pair["access"])

        client = APIClient()
        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            ref = client.post(
                "/accounts/token/refresh/",
                {"refresh": pair["refresh"]},
                format="json",
            )
        assert ref.status_code == status.HTTP_200_OK, ref.content

        sent_events = []

        class _CaptureLayer:
            async def group_send(self, group, event):
                sent_events.append((group, event))

        client.credentials(HTTP_AUTHORIZATION="Bearer " + ref.json()["access"])
        with (
            patch("sockets.membership.get_channel_layer", return_value=_CaptureLayer()),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resp = client.post("/accounts/logout/", {}, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert sent_events, "logout must notify open sockets for retired family tokens"
        _, event = sent_events[-1]

        # Socket opened on the earlier access row in the logged-out family closes with 4003.
        early_socket = DataConsumer()
        early_socket.scope = {"auth_token_id": initial_access_id}
        early_socket.organization_id = str(org.id)
        early_socket.close = AsyncMock()
        async_to_sync(early_socket.membership_changed)(event)
        early_socket.close.assert_awaited_once_with(code=4003)

        # Socket opened on another sign-in family stays open.
        other_socket = DataConsumer()
        other_socket.scope = {"auth_token_id": other_access_id}
        other_socket.organization_id = str(org.id)
        other_socket.close = AsyncMock()
        async_to_sync(other_socket.membership_changed)(event)
        other_socket.close.assert_not_called()

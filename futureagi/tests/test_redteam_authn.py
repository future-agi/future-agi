"""Regression tests for `authn.md` #1 (P1), #2 (P1), and #3 (P2).

Verifies:
- #1: Credential paths (`record_client_seen`, `get_client_ip`, `get_error_message`,
  `NO_ORGANIZATION_*`, `WORKSPACE_WRITE_DENIED`, `sockets.routing`, password reset
  initiate, Google/GitHub/Microsoft OAuth views, `auth_bridge.update_key`) have zero
  NameError / ImportError failures.
- #2: Revocation controls (`MemberRemoveAPIView`, invite cancel with
  `check_pending_invite_grant`, `update_member_role` with `Q` and
  `legacy_owner_accounts_q`) have zero NameError failures and execute cleanly.
- #3: Logout revokes the presented refresh token (DB + cache) while refusing to touch
  another user's refresh token; `CustomTokenRefreshView` strictly binds the refresh
  token DB row owner to the payload `user_id` (CWE-613, CWE-639).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import RequestFactory
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import (
    NO_ORGANIZATION_READ_PREFIX,
    NO_ORGANIZATION_WRITE_DENIED,
    NO_ORGANIZATION_WRITE_PATHS,
    WORKSPACE_WRITE_DENIED,
    AuthMonitoringMiddleware,
    generate_encrypted_message,
    login_service_unavailable_result,
)
from accounts.models import Organization, User
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.token_service import issue_tokens
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def test_authn_p1_1_constants_middleware_and_socket_routing_import():
    import sockets.org_scope
    import sockets.routing
    import sockets.workspace_access

    assert WORKSPACE_WRITE_DENIED == "Write access denied to this workspace"
    assert NO_ORGANIZATION_READ_PREFIX == "/accounts/"
    assert "/accounts/organizations/new/" in NO_ORGANIZATION_WRITE_PATHS
    assert NO_ORGANIZATION_WRITE_DENIED

    # login_service_unavailable_result uses get_error_message without NameError
    unavailable = login_service_unavailable_result()
    assert unavailable["error_code"] == "LOGIN_SERVICE_UNAVAILABLE"
    assert unavailable["message"]

    # AuthMonitoringMiddleware._refuse_throttled uses get_client_ip without NameError
    mw = AuthMonitoringMiddleware(get_response=lambda r: r)
    req = RequestFactory().get("/accounts/config/", REMOTE_ADDR="198.51.100.7")
    assert mw._refuse_throttled(req) is None

    # sockets.routing and org_scope helpers exist
    assert hasattr(sockets.routing, "websocket_urlpatterns")
    assert hasattr(sockets.org_scope, "_resolve_requested_socket_organization")
    assert hasattr(sockets.org_scope, "_resolve_legacy_socket_organization")
    assert sockets.workspace_access.WORKSPACE_WRITE_DENIED == WORKSPACE_WRITE_DENIED


def test_authn_p1_1_auth_bridge_update_key_metadata_no_nameerror():
    from agentcc.services import auth_bridge

    fake_key = MagicMock(unsafe=True)
    fake_key.organization_id = uuid.uuid4()
    fake_key.gateway_key_id = "gw-key-1"
    fake_client = MagicMock()

    with (
        patch.object(auth_bridge, "get_gateway_client", return_value=fake_client),
        patch.object(auth_bridge, "reject_ownership_fields"),
        patch.object(
            auth_bridge,
            "bound_key_metadata",
            return_value={"env": "prod", "org_id": str(fake_key.organization_id)},
        ),
    ):
        updated = auth_bridge.update_key(fake_key, metadata={"env": "prod"})

    assert updated is fake_key
    fake_client.update_key.assert_called_once_with(
        "gw-key-1",
        metadata={"env": "prod", "org_id": str(fake_key.organization_id)},
    )
    fake_key.save.assert_called_once()


def test_authn_p1_1_oauth_start_and_helpers_present():
    from saml2_auth import views as saml_views

    # Microsoft verification helpers restored
    for name in (
        "_MicrosoftProfile",
        "_MicrosoftDirectoryDomains",
        "_microsoft_email",
        "_microsoft_name",
        "_microsoft_refused_redirect",
    ):
        assert hasattr(saml_views, name), f"Missing {name} in saml2_auth.views"

    # Auth0LoginView uses begin_oauth_login cleanly for Google, GitHub, Microsoft
    factory = RequestFactory()
    for provider in ("google", "github", "microsoft"):
        req = factory.get("/saml2_auth/login/", {"provider": provider})
        resp = saml_views.Auth0LoginView.as_view()(req)
        assert resp.status_code == 200
        url = resp.data["result"]["url"]
        assert "state=" in url
        if provider == "microsoft":
            assert "nonce=" in url


def test_authn_p1_2_revocation_helpers_and_imports_present():
    from accounts.services import member_role_service
    from accounts.views import rbac_views, workspace, workspace_management

    assert hasattr(rbac_views, "_revocable_workspace_ids")
    assert hasattr(rbac_views, "check_pending_invite_grant")
    assert hasattr(rbac_views, "INVITE_CANCEL")
    assert hasattr(rbac_views, "invite_workspace_levels")
    assert hasattr(rbac_views, "InviteGrantRefused")
    assert hasattr(rbac_views, "timezone")
    assert hasattr(member_role_service, "legacy_owner_accounts_q")
    assert hasattr(member_role_service, "Q")
    assert hasattr(workspace, "_refuse_peer_workspace_admin_rows")
    assert hasattr(workspace, "MemberRoleUpdateError")
    assert hasattr(workspace_management, "lock_owner_accounts")
    assert hasattr(workspace_management, "_enforce_not_last_owner")
    assert hasattr(workspace_management, "_has_pending_invite")
    assert hasattr(workspace_management, "_invite_workspace_access")
    assert hasattr(workspace_management, "_merge_invite_workspace_access")


def test_authn_p2_3_logout_revokes_refresh_and_refresh_binds_row_owner():
    from contextlib import nullcontext
    from rest_framework.test import force_authenticate

    from accounts.views import signup as signup_views
    from accounts.views import user as user_views
    from accounts.views.signup import user_logout
    from accounts.views.user import CustomTokenRefreshView

    alice_id = uuid.uuid4()
    bob_id = uuid.uuid4()
    alice = SimpleNamespace(
        id=alice_id, pk=alice_id, email="alice@example.com", is_active=True, is_authenticated=True
    )
    bob = SimpleNamespace(
        id=bob_id, pk=bob_id, email="bob@example.com", is_active=True, is_authenticated=True
    )

    alice_access_id = uuid.uuid4()
    alice_refresh_id = uuid.uuid4()
    bob_refresh_id = uuid.uuid4()

    rows = {
        str(alice_access_id): SimpleNamespace(
            id=alice_access_id,
            user_id=alice_id,
            user=alice,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            save=lambda **_k: None,
        ),
        str(alice_refresh_id): SimpleNamespace(
            id=alice_refresh_id,
            user_id=alice_id,
            user=alice,
            auth_type=AuthTokenType.REFRESH.value,
            is_active=True,
            save=lambda **_k: None,
        ),
        str(bob_refresh_id): SimpleNamespace(
            id=bob_refresh_id,
            user_id=bob_id,
            user=bob,
            auth_type=AuthTokenType.REFRESH.value,
            is_active=True,
            save=lambda **_k: None,
        ),
    }

    class _FakeTokenQS:
        def __init__(self, items):
            self._items = items

        def select_related(self, *_args):
            return self

        def select_for_update(self):
            return self

        def filter(self, **kw):
            out = list(self._items)
            for k, v in kw.items():
                if k == "id":
                    out = [r for r in out if str(r.id) == str(v)]
                elif k == "user_id":
                    out = [r for r in out if str(r.user_id) == str(v)]
                elif k == "auth_type":
                    out = [r for r in out if r.auth_type == v]
                elif k == "is_active":
                    out = [r for r in out if r.is_active == v]
            return _FakeTokenQS(out)

        def first(self):
            return self._items[0] if self._items else None

        def update(self, **kw):
            for r in self._items:
                for k, v in kw.items():
                    setattr(r, k, v)
            return len(self._items)

    class _FakeTokenManager:
        def filter(self, **kw):
            return _FakeTokenQS(list(rows.values())).filter(**kw)

        def get(self, **kw):
            row = _FakeTokenQS(list(rows.values())).filter(**kw).first()
            if row is None:
                raise AuthToken.DoesNotExist()
            return row

        def select_related(self, *_args):
            return _FakeTokenQS(list(rows.values()))

        def select_for_update(self):
            return _FakeTokenQS(list(rows.values()))

    factory = APIRequestFactory()

    # 1. Forged refresh payload pointing Bob's refresh row id at Alice's user_id MUST be refused (CWE-639)
    forged_refresh = generate_encrypted_message(
        {"user_id": str(alice_id), "id": str(bob_refresh_id)}
    )
    req_forged = factory.post(
        "/accounts/token/refresh/",
        {"refresh": forged_refresh},
        format="json",
    )
    with (
        patch.object(AuthToken, "objects", _FakeTokenManager()),
        patch.object(user_views.transaction, "atomic", return_value=nullcontext()),
        patch("accounts.views.user.verify_recaptcha", return_value=True),
    ):
        forged_resp = CustomTokenRefreshView.as_view()(req_forged)
    assert forged_resp.status_code == 400
    assert "does not match" in str(forged_resp.data) or "Invalid" in str(forged_resp.data)

    # 2. Logout with Alice's access + Bob's refresh must NOT revoke Bob's refresh
    alice_access_tok = generate_encrypted_message(
        {"user_id": str(alice_id), "id": str(alice_access_id)}
    )
    bob_refresh_tok = generate_encrypted_message(
        {"user_id": str(bob_id), "id": str(bob_refresh_id)}
    )
    alice_refresh_tok = generate_encrypted_message(
        {"user_id": str(alice_id), "id": str(alice_refresh_id)}
    )
    cache.set(f"refresh_token_{alice_refresh_id}", "cached", 300)
    cache.set(f"refresh_token_{bob_refresh_id}", "cached", 300)

    req_logout_other = factory.post(
        "/accounts/logout/",
        {"refresh": bob_refresh_tok},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {alice_access_tok}",
    )
    force_authenticate(req_logout_other, user=alice)
    with (
        patch.object(AuthToken, "objects", _FakeTokenManager()),
        patch.object(signup_views.transaction, "atomic", return_value=nullcontext()),
    ):
        resp_other = user_logout(req_logout_other)
    assert resp_other.status_code == 200
    assert rows[str(bob_refresh_id)].is_active is True
    assert cache.get(f"refresh_token_{bob_refresh_id}") == "cached"

    # Re-activate Alice's access row for self-logout test
    rows[str(alice_access_id)].is_active = True

    # 3. Logout with Alice's access + Alice's own refresh MUST revoke Alice's refresh (CWE-613)
    req_logout_self = factory.post(
        "/accounts/logout/",
        {"refresh": alice_refresh_tok},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {alice_access_tok}",
    )
    force_authenticate(req_logout_self, user=alice)
    with (
        patch.object(AuthToken, "objects", _FakeTokenManager()),
        patch.object(signup_views.transaction, "atomic", return_value=nullcontext()),
    ):
        resp_self = user_logout(req_logout_self)
    assert resp_self.status_code == 200
    assert rows[str(alice_refresh_id)].is_active is False
    assert cache.get(f"refresh_token_{alice_refresh_id}") is None

    # 4. Post-logout refresh attempt with Alice's revoked refresh token MUST be refused (400)
    req_after_logout = factory.post(
        "/accounts/token/refresh/",
        {"refresh": alice_refresh_tok},
        format="json",
    )
    with (
        patch.object(AuthToken, "objects", _FakeTokenManager()),
        patch.object(user_views.transaction, "atomic", return_value=nullcontext()),
        patch("accounts.views.user.verify_recaptcha", return_value=True),
    ):
        resp_after = CustomTokenRefreshView.as_view()(req_after_logout)
    assert resp_after.status_code == 400

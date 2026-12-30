"""Tests for Connected Accounts Django proxies, forwarded identity headers, and org isolation."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core import signing
from django.test import override_settings
from django.urls import resolve
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.account_pool import AgentccAccountPoolRecord
from agentcc.services.account_pool_persistence import (
    _encrypt_payload,
    persist_pool_policy,
)
from agentcc.views.account_pools import (
    OAUTH_COOKIE_NAME,
    OAUTH_COOKIE_SALT,
    OAUTH_RETURN_PATH,
    AccountPoolOAuthExchangeView,
    AccountPoolsCollectionView,
    AccountPoolsDetailView,
    AccountPoolsHealthView,
    AccountPoolsModelsRefreshView,
    AccountPoolsModelsView,
    AccountPoolsOAuthCallbackView,
    AccountPoolsOAuthClientConfigView,
    AccountPoolsOAuthRefreshView,
    AccountPoolsOAuthStartView,
    AccountPoolsPolicyView,
    AccountPoolsTestView,
    _proxy_headers,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]


def _make_org_user(
    organization,
    workspace,
    *,
    org_level=Level.MEMBER,
    org_role=OrganizationRoles.MEMBER,
    ws_level=Level.WORKSPACE_MEMBER,
    ws_role=OrganizationRoles.WORKSPACE_MEMBER,
):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"pool-{suffix}@futureagi.com",
        password="testpassword123",
        name=f"Pool {suffix}",
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": ws_role,
                "level": ws_level,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


@pytest.mark.parametrize(
    "path, expected_view",
    [
        ("/agentcc/account-pools", AccountPoolsCollectionView),
        ("/agentcc/account-pools/", AccountPoolsCollectionView),
        ("/agentcc/account-pools/models", AccountPoolsModelsView),
        ("/agentcc/account-pools/models/", AccountPoolsModelsView),
        ("/agentcc/account-pools/models/refresh", AccountPoolsModelsRefreshView),
        ("/agentcc/account-pools/models/refresh/", AccountPoolsModelsRefreshView),
        ("/agentcc/account-pools/health", AccountPoolsHealthView),
        ("/agentcc/account-pools/health/", AccountPoolsHealthView),
        ("/agentcc/account-pools/policy", AccountPoolsPolicyView),
        ("/agentcc/account-pools/policy/", AccountPoolsPolicyView),
        ("/agentcc/account-pools/test", AccountPoolsTestView),
        ("/agentcc/account-pools/test/", AccountPoolsTestView),
        ("/agentcc/account-pools/oauth/start", AccountPoolsOAuthStartView),
        ("/agentcc/account-pools/oauth/start/", AccountPoolsOAuthStartView),
        ("/agentcc/account-pools/oauth/exchange", AccountPoolOAuthExchangeView),
        ("/agentcc/account-pools/oauth/exchange/", AccountPoolOAuthExchangeView),
        ("/agentcc/account-pools/oauth/callback", AccountPoolsOAuthCallbackView),
        ("/agentcc/account-pools/oauth/callback/", AccountPoolsOAuthCallbackView),
        (
            "/agentcc/account-pools/oauth/client-config",
            AccountPoolsOAuthClientConfigView,
        ),
        (
            "/agentcc/account-pools/oauth/client-config/",
            AccountPoolsOAuthClientConfigView,
        ),
        (
            "/agentcc/account-pools/pool_abc123/oauth/refresh",
            AccountPoolsOAuthRefreshView,
        ),
        (
            "/agentcc/account-pools/pool_abc123/oauth/refresh/",
            AccountPoolsOAuthRefreshView,
        ),
        ("/agentcc/account-pools/pool_abc123", AccountPoolsDetailView),
        ("/agentcc/account-pools/pool_abc123/", AccountPoolsDetailView),
    ],
)
def test_literal_account_pool_routes_precede_detail_pattern(path, expected_view):
    match = resolve(path)
    assert match.func.view_class is expected_view


def test_proxy_headers_include_account_pool_user_id_and_role_and_overwrite_spoofs(
    organization, workspace
):
    headers = _proxy_headers("org-1", "user-42", "admin")
    assert headers["X-Org-ID"] == "org-1"
    assert headers["X-User-ID"] == "user-42"
    assert headers["X-User-Role"] == "admin"
    assert headers["X-Account-Pool-User-Id"] == "user-42"
    assert headers["X-Account-Pool-Role"] == "admin"
    assert "X-Account-Pool-User-Role" not in headers

    other_org = Organization.objects.create(name="Other Org")
    member = _make_org_user(organization, workspace)
    client = sign_in(member, workspace=workspace)

    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {"authorization_url": "https://auth.example/a", "state": "st-1"},
    )
    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw,
    ):
        resp = client.post(
            "/agentcc/account-pools/oauth/start",
            {"provider": "openai-codex", "scope": "personal"},
            format="json",
            HTTP_X_ACCOUNT_POOL_USER_ID="victim-user",
            HTTP_X_ACCOUNT_POOL_USER_ROLE="owner",
            HTTP_X_ACCOUNT_POOL_ROLE="owner",
            HTTP_X_ORG_ID=str(other_org.id),
        )

    assert resp.status_code == 200
    sent_headers = gw.account_pools_request.call_args.kwargs["headers"]
    assert sent_headers["X-Org-ID"] == str(organization.id)
    assert sent_headers["X-Account-Pool-User-Id"] == str(member.id)
    assert sent_headers["X-Account-Pool-Role"] == "member"
    assert "X-Account-Pool-User-Role" not in sent_headers


def test_migrate_legacy_command_sends_account_pool_user_headers():
    from agentcc.management.commands.migrate_legacy_account_pool_api_keys import (
        migrate_legacy_account_pool_records,
    )

    rec = SimpleNamespace(
        gateway_account_id="acc_legacy",
        organization_id="org-1",
        owner_user_id="user-9",
        provider="openai",
        label="Legacy",
        auth_type="api_key",
        encrypted_credentials=_encrypt_payload({"api_key": "sk-old"}),
        deleted=False,
        save=MagicMock(),
    )
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, {"status": "deleted"})
    with (
        patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.AgentccAccountPoolRecord.objects.filter",
            return_value=[rec],
        ),
        patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.gateway_client.get_gateway_client",
            return_value=gw,
        ),
    ):
        migrate_legacy_account_pool_records(dry_run=False)

    sent_headers = gw.account_pools_request.call_args.kwargs["headers"]
    assert sent_headers["X-Account-Pool-User-Id"] == "user-9"
    assert sent_headers["X-Account-Pool-Role"] == "owner"
    assert "X-Account-Pool-User-Role" not in sent_headers
    # The row stays as disconnected, without what was stored for the account.
    assert (rec.deleted, rec.encrypted_credentials) == (True, b"")
    rec.save.assert_called_once_with(update_fields=["deleted", "encrypted_credentials"])


PROXIED_ROUTE_CASES = [
    pytest.param(
        "get",
        "/agentcc/account-pools",
        None,
        "GET",
        "/-/account-pools",
        False,
        id="list",
    ),
    pytest.param(
        "post",
        "/agentcc/account-pools",
        {
            "provider": "openai-codex",
            "auth_type": "oauth",
            "scope": "personal",
            "credentials": {"access_token": "oa-tok"},
        },
        "POST",
        "/-/account-pools",
        False,
        id="create",
    ),
    pytest.param(
        "get",
        "/agentcc/account-pools/models",
        None,
        "GET",
        "/-/account-pools/models",
        False,
        id="models",
    ),
    pytest.param(
        "post",
        "/agentcc/account-pools/models/refresh",
        {},
        "POST",
        "/-/account-pools/models/refresh",
        False,
        id="models-refresh",
    ),
    pytest.param(
        "get",
        "/agentcc/account-pools/health",
        None,
        "GET",
        "/-/account-pools/health",
        False,
        id="health",
    ),
    pytest.param(
        "get",
        "/agentcc/account-pools/policy",
        None,
        "GET",
        "/-/account-pools/policy",
        False,
        id="policy-get",
    ),
    pytest.param(
        "put",
        "/agentcc/account-pools/policy",
        {"strategy": "round_robin"},
        "POST",
        "/-/account-pools/policy",
        False,
        id="policy-put",
    ),
    pytest.param(
        "post",
        "/agentcc/account-pools/policy",
        {"strategy": "round_robin"},
        "POST",
        "/-/account-pools/policy",
        False,
        id="policy-post",
    ),
    pytest.param(
        "post",
        "/agentcc/account-pools/test",
        {"model": "gpt-4o", "prompt": "hi"},
        "POST",
        "/-/account-pools/test",
        False,
        id="test",
    ),
    pytest.param(
        "post",
        "/agentcc/account-pools/oauth/start",
        {"provider": "openai-codex", "scope": "personal"},
        "POST",
        "/-/account-pools/oauth/start",
        False,
        id="oauth-start",
    ),
    pytest.param(
        "post",
        "/agentcc/account-pools/oauth/exchange",
        {"provider": "openai-codex", "code": "c1", "state": "s1"},
        "POST",
        "/-/account-pools/oauth/exchange",
        False,
        id="oauth-exchange",
    ),
    pytest.param(
        "get",
        "/agentcc/account-pools/oauth/callback?state=st1&code=cd1",
        None,
        "GET",
        "/-/account-pools/oauth/callback",
        False,
        id="oauth-callback",
    ),
    pytest.param(
        "get",
        "/agentcc/account-pools/oauth/client-config",
        None,
        "GET",
        "/-/account-pools/oauth/client-config",
        False,
        id="client-config-get",
    ),
    pytest.param(
        "put",
        "/agentcc/account-pools/oauth/client-config",
        {"provider": "google-oauth", "client_id": "cid-1"},
        "POST",
        "/-/account-pools/oauth/client-config",
        True,
        id="client-config-put",
    ),
    pytest.param(
        "post",
        "/agentcc/account-pools/oauth/client-config",
        {"provider": "google-oauth", "client_id": "cid-1"},
        "POST",
        "/-/account-pools/oauth/client-config",
        True,
        id="client-config-post",
    ),
    pytest.param(
        "post",
        "/agentcc/account-pools/pool_abc123/oauth/refresh",
        {},
        "POST",
        "/-/account-pools/pool_abc123/oauth/refresh",
        False,
        id="oauth-refresh",
    ),
    pytest.param(
        "patch",
        "/agentcc/account-pools/pool_abc123",
        {"paused": True},
        "PATCH",
        "/-/account-pools/pool_abc123",
        False,
        id="detail-patch",
    ),
    pytest.param(
        "delete",
        "/agentcc/account-pools/pool_abc123",
        None,
        "DELETE",
        "/-/account-pools/pool_abc123",
        False,
        id="detail-delete",
    ),
]


@pytest.mark.parametrize(
    "method, path, body, expected_gw_method, expected_gw_path, admin_only",
    PROXIED_ROUTE_CASES,
)
def test_proxied_route_org_scoped_access_and_cross_org_refusal(
    organization,
    workspace,
    method,
    path,
    body,
    expected_gw_method,
    expected_gw_path,
    admin_only,
):
    other_org = Organization.objects.create(name="Foreign Org")
    Workspace.objects.create(name="Foreign WS", organization=other_org)

    if admin_only:
        actor = _make_org_user(
            organization,
            workspace,
            org_level=Level.ADMIN,
            org_role=OrganizationRoles.ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        )
        expected_role = "admin"
    else:
        actor = _make_org_user(organization, workspace)
        expected_role = "member"

    def _dispatch(client):
        fn = getattr(client, method)
        if body is None:
            return fn(path)
        return fn(path, body, format="json")

    gw = MagicMock()
    gw.account_pools_request.return_value = (200, {"status": "ok", "accounts": []})

    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw,
    ):
        # 1. Unauthenticated requests fail closed and never hit gateway.
        unauth = _dispatch(APIClient())
        assert unauth.status_code == 401
        gw.account_pools_request.assert_not_called()

        # 2. Cross-org request fails closed and never hits gateway.
        cross_org = _dispatch(sign_in(actor, organization=other_org))
        assert cross_org.status_code == 403
        gw.account_pools_request.assert_not_called()

        # 3. Same-org request forwards to Go with expected method, path, and verified headers.
        ok_resp = _dispatch(sign_in(actor, workspace=workspace))

    assert ok_resp.status_code == 200, ok_resp.content
    gw.account_pools_request.assert_called()
    first_call = gw.account_pools_request.call_args_list[0]
    assert first_call.args[0] == expected_gw_method
    assert first_call.args[1] == expected_gw_path
    sent_headers = first_call.kwargs["headers"]
    assert sent_headers["X-Org-ID"] == str(organization.id)
    assert sent_headers["X-Account-Pool-User-Id"] == str(actor.id)
    assert sent_headers["X-Account-Pool-Role"] == expected_role
    assert "X-Account-Pool-User-Role" not in sent_headers


def _read_policy(organization, workspace, *, saved, gateway_policy, **levels):
    """Read the policy as a new user with ``levels``: the response and the
    gateway calls it made."""
    if saved:
        persist_pool_policy(organization.id, saved)
    actor = _make_org_user(organization, workspace, **levels)
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, gateway_policy)
    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw,
    ):
        resp = sign_in(actor, workspace=workspace).get("/agentcc/account-pools/policy")
    return resp, gw.account_pools_request.call_args_list


@pytest.mark.parametrize(
    "levels",
    [
        pytest.param({}, id="member"),
        pytest.param(
            {
                "org_level": Level.VIEWER,
                "org_role": OrganizationRoles.MEMBER_VIEW_ONLY,
                "ws_level": Level.WORKSPACE_VIEWER,
                "ws_role": OrganizationRoles.WORKSPACE_VIEWER,
            },
            id="viewer",
        ),
        pytest.param(
            {
                "ws_level": Level.WORKSPACE_ADMIN,
                "ws_role": OrganizationRoles.WORKSPACE_ADMIN,
            },
            id="workspace-admin",
        ),
    ],
)
def test_policy_get_by_other_roles_shows_saved_values_without_replay(
    organization, workspace, levels
):
    resp, calls = _read_policy(
        organization,
        workspace,
        saved={"fallback_to_byok": False, "allow_shared_codex_subscriptions": True},
        gateway_policy={"strategy": "round_robin", "fallback_to_byok": True},
        **levels,
    )

    assert resp.status_code == 200, resp.content
    assert resp.json() == {
        "strategy": "round_robin",
        "fallback_to_byok": False,
        "allow_shared_codex_subscriptions": True,
    }
    assert [call.args for call in calls] == [("GET", "/-/account-pools/policy")]
    assert calls[0].kwargs["headers"]["X-Account-Pool-Role"] == "member"


@pytest.mark.parametrize(
    "org_level, org_role, sent_role",
    [
        pytest.param(Level.ADMIN, OrganizationRoles.ADMIN, "admin", id="admin"),
        pytest.param(Level.OWNER, OrganizationRoles.OWNER, "owner", id="owner"),
    ],
)
def test_policy_get_by_admin_or_owner_replays_saved_values(
    organization, workspace, org_level, org_role, sent_role
):
    resp, calls = _read_policy(
        organization,
        workspace,
        saved={"fallback_to_byok": False, "allow_shared_codex_subscriptions": True},
        gateway_policy={"strategy": "round_robin", "fallback_to_byok": True},
        org_level=org_level,
        org_role=org_role,
    )

    assert resp.status_code == 200, resp.content
    assert resp.json() == {
        "strategy": "round_robin",
        "fallback_to_byok": False,
        "allow_shared_codex_subscriptions": True,
    }
    read, replay = calls
    assert read.args == ("GET", "/-/account-pools/policy")
    assert replay.args[1] == "/-/account-pools/policy"
    assert replay.kwargs["json_body"] == {"fallback_to_byok": False}
    assert replay.kwargs["headers"]["X-Account-Pool-Role"] == sent_role


def test_policy_get_by_member_without_a_saved_policy_shows_the_gateway_policy(
    organization, workspace
):
    resp, calls = _read_policy(
        organization,
        workspace,
        saved=None,
        gateway_policy={"strategy": "priority", "fallback_to_byok": True},
    )

    assert resp.status_code == 200, resp.content
    assert resp.json() == {
        "strategy": "priority",
        "fallback_to_byok": True,
        "allow_shared_codex_subscriptions": False,
    }
    assert len(calls) == 1


def test_models_and_test_endpoints_handle_null_and_semantic_errors(
    organization, workspace
):
    actor = _make_org_user(organization, workspace)
    client = sign_in(actor, workspace=workspace)
    gw = MagicMock()

    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw,
    ):
        gw.account_pools_request.return_value = (
            200,
            {"object": "list", "models": None, "data": None},
        )
        models_resp = client.get("/agentcc/account-pools/models")
        assert models_resp.status_code == 200
        assert models_resp.json()["models"] == []
        assert models_resp.json()["data"] == []

        gw.account_pools_request.return_value = (
            409,
            {
                "status": "error",
                "error": {
                    "code": "no_eligible_account",
                    "message": "No connected account can serve this model right now.",
                    "type": "account_pool_error",
                },
            },
        )
        test_resp = client.post(
            "/agentcc/account-pools/test",
            {"model": "openai/gpt-4o", "prompt": "hi"},
            format="json",
        )
        assert test_resp.status_code == 409
        assert test_resp.json()["error"]["code"] == "no_eligible_account"
        assert gw.account_pools_request.call_args.kwargs["timeout"] == 20.0


def test_oauth_client_config_write_rejects_non_admin_and_cross_org(
    organization, workspace
):
    member = _make_org_user(organization, workspace)
    client = sign_in(member, workspace=workspace)
    gw = MagicMock()

    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw,
    ):
        for method in ("put", "post"):
            resp = getattr(client, method)(
                "/agentcc/account-pools/oauth/client-config",
                {"provider": "google-oauth", "client_id": "cid-1"},
                format="json",
            )
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "admin_required"
    gw.account_pools_request.assert_not_called()


def test_oauth_start_sets_cookie_and_browser_callback_verifies_membership_and_persists(
    organization, workspace
):
    actor = _make_org_user(organization, workspace)
    jwt_client = sign_in(actor, workspace=workspace)
    gw = MagicMock()
    gw.account_pools_request.side_effect = [
        (400, {"error": {"message": "no oauth client configured"}}),
        (
            200,
            {
                "provider": "google-oauth",
                "state": "csrf-state-123",
                "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?state=csrf-state-123",
            },
        ),
    ]

    with (
        override_settings(DEBUG=True),
        patch(
            "agentcc.views.account_pools.gateway_client.get_gateway_client",
            return_value=gw,
        ),
        patch(
            "agentcc.views.account_pools.rehydrate_oauth_configs_to_gateway",
            return_value=1,
        ),
    ):
        start_resp = jwt_client.post(
            "/agentcc/account-pools/oauth/start",
            {"provider": "google-oauth", "scope": "personal"},
            format="json",
        )

    assert start_resp.status_code == 200
    assert OAUTH_COOKIE_NAME in start_resp.cookies
    cookie = start_resp.cookies[OAUTH_COOKIE_NAME]
    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Lax"
    assert cookie["path"] == "/agentcc/account-pools/oauth/callback"

    # Tampered state or stripped membership must fail closed with 401.
    browser = APIClient()
    browser.cookies[OAUTH_COOKIE_NAME] = cookie.value
    gw2 = MagicMock()
    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw2,
    ):
        bad_state = browser.get(
            "/agentcc/account-pools/oauth/callback?state=wrong&code=cd1",
            HTTP_ACCEPT="text/html",
        )
        assert bad_state.status_code == 401
        gw2.account_pools_request.assert_not_called()

        # Valid signed cookie exchanges code via gateway, persists mirror row, and redirects.
        gw2.account_pools_request.return_value = (
            200,
            {
                "provider": "google-oauth",
                "state": "csrf-state-123",
                "account": {
                    "id": "pool_cb_1",
                    "provider": "google-oauth",
                    "label": "Google OAuth",
                    "auth_type": "oauth",
                    "scope": "personal",
                    "models": ["gemini-2.5-pro"],
                    "credentials": {"access_token": "oa-cb-tok"},
                },
            },
        )
        cb_resp = browser.get(
            "/agentcc/account-pools/oauth/callback?state=csrf-state-123&code=cd1",
            HTTP_ACCEPT="text/html",
        )

    assert cb_resp.status_code == 302
    assert cb_resp["Location"] == f"{OAUTH_RETURN_PATH}?oauth=connected"
    assert cb_resp["Cache-Control"] == "no-store"
    assert cb_resp["Referrer-Policy"] == "no-referrer"
    assert AgentccAccountPoolRecord.objects.filter(
        organization_id=organization.id,
        gateway_account_id="pool_cb_1",
        deleted=False,
    ).exists()

    # After membership deactivation, cookie from earlier must fail closed.
    OrganizationMembership._base_manager.filter(
        user=actor, organization=organization
    ).update(is_active=False)
    signer = signing.TimestampSigner(salt=OAUTH_COOKIE_SALT)
    browser.cookies[OAUTH_COOKIE_NAME] = signer.sign_object(
        {
            "state": "csrf-state-123",
            "org_id": str(organization.id),
            "user_id": str(actor.id),
        }
    )
    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw2,
    ):
        removed_resp = browser.get(
            "/agentcc/account-pools/oauth/callback?state=csrf-state-123&code=cd2",
            HTTP_ACCEPT="text/html",
        )
    assert removed_resp.status_code == 401


def test_browser_oauth_callback_uses_frontend_base_url_without_open_redirect(
    organization, workspace
):
    actor = _make_org_user(organization, workspace)
    signer = signing.TimestampSigner(salt=OAUTH_COOKIE_SALT)
    browser = APIClient()
    cookie_val = signer.sign_object(
        {
            "state": "csrf-front-1",
            "org_id": str(organization.id),
            "user_id": str(actor.id),
        }
    )

    gw = MagicMock()
    gw.account_pools_request.side_effect = [
        (200, {"provider": "google-oauth", "state": "csrf-front-1"}),
        (
            400,
            {
                "error": {
                    "code": "invalid_state",
                    "message": "invalid or expired oauth state",
                }
            },
        ),
    ]

    with (
        override_settings(
            FRONTEND_BASE_URL="https://app.example.com/ignored?next=https://evil.test#frag"
        ),
        patch(
            "agentcc.views.account_pools.gateway_client.get_gateway_client",
            return_value=gw,
        ),
    ):
        browser.cookies[OAUTH_COOKIE_NAME] = cookie_val
        ok_resp = browser.get(
            "/agentcc/account-pools/oauth/callback?state=csrf-front-1&code=cd1",
            HTTP_ACCEPT="text/html",
        )
        assert ok_resp.status_code == 302
        assert (
            ok_resp["Location"]
            == "https://app.example.com/dashboard/gateway/accounts?oauth=connected"
        )

        # Replayed / error gateway response redirects to FRONTEND_BASE_URL ?oauth=error
        browser.cookies[OAUTH_COOKIE_NAME] = cookie_val
        err_resp = browser.get(
            "/agentcc/account-pools/oauth/callback?state=csrf-front-1&code=cd1",
            HTTP_ACCEPT="text/html",
        )
        assert err_resp.status_code == 302
        assert (
            err_resp["Location"]
            == "https://app.example.com/dashboard/gateway/accounts?error_code=invalid_state&oauth=error"
        )

        # Missing/bad cookie stays 401 with X-Content-Type-Options: nosniff
        browser.cookies.pop(OAUTH_COOKIE_NAME, None)
        no_cookie = browser.get(
            "/agentcc/account-pools/oauth/callback?state=csrf-front-1&code=cd1",
            HTTP_ACCEPT="text/html",
        )
        assert no_cookie.status_code == 401
        assert no_cookie["X-Content-Type-Options"] == "nosniff"


def test_oauth_start_split_origin_cors_and_samesite_none_cookie(
    organization, workspace
):
    actor = _make_org_user(organization, workspace)
    client = sign_in(actor, workspace=workspace)
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "provider": "google-oauth",
            "state": "csrf-cors-1",
            "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?state=csrf-cors-1",
        },
    )

    with (
        override_settings(
            DEBUG=True,
            FI_REFRESH_COOKIE_SAMESITE="None",
            CORS_ALLOWED_ORIGINS=["https://app.example.com"],
        ),
        patch(
            "agentcc.views.account_pools.gateway_client.get_gateway_client",
            return_value=gw,
        ),
    ):
        preflight = client.options(
            "/agentcc/account-pools/oauth/start",
            HTTP_ORIGIN="https://app.example.com",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization,content-type",
        )
        assert preflight.status_code in (200, 204)
        assert preflight["Access-Control-Allow-Origin"] == "https://app.example.com"
        assert preflight["Access-Control-Allow-Credentials"] == "true"

        start_resp = client.post(
            "/agentcc/account-pools/oauth/start",
            {"provider": "google-oauth", "scope": "personal"},
            format="json",
            HTTP_ORIGIN="https://app.example.com",
        )
        assert start_resp.status_code == 200
        assert start_resp["Access-Control-Allow-Origin"] == "https://app.example.com"
        assert start_resp["Access-Control-Allow-Credentials"] == "true"
        cookie = start_resp.cookies[OAUTH_COOKIE_NAME]
        assert cookie["samesite"] == "None"
        assert cookie["secure"] is True


@pytest.mark.parametrize(
    "method, suffix",
    [("get", "usage"), ("post", "usage/refresh")],
)
def test_account_usage_is_asked_as_the_caller(organization, workspace, method, suffix):
    actor = _make_org_user(organization, workspace)
    client = sign_in(actor, workspace=workspace)
    snapshot = {"id": "acc_1", "quota": {"windows": [{"used_percent": 12.5}]}}
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, snapshot)
    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw,
    ):
        response = getattr(client, method)(f"/agentcc/account-pools/acc_1/{suffix}")
        assert (response.status_code, response.json()) == (200, snapshot)
        call = gw.account_pools_request.call_args
        assert call.args[:2] == (method.upper(), f"/-/account-pools/acc_1/{suffix}")
        assert call.kwargs["headers"]["X-Account-Pool-User-Id"] == str(actor.id)
        assert call.kwargs["headers"]["X-Org-ID"] == str(organization.id)

        # Another member's account: the gateway's refusal is passed on.
        refusal = {"error": {"code": "forbidden", "message": "no"}}
        gw.account_pools_request.return_value = (403, refusal)
        response = getattr(client, method)(f"/agentcc/account-pools/acc_1/{suffix}")
        assert response.status_code == 403
    assert getattr(APIClient(), method)(
        f"/agentcc/account-pools/acc_1/{suffix}"
    ).status_code in (401, 403)


@pytest.mark.parametrize(
    "names",
    [
        {"provider": "openai-codex"},
        {"provider": "openai", "oauth_provider": "openai-codex"},
    ],
    ids=["provider", "oauth provider"],
)
def test_a_codex_login_is_shared_only_after_an_admin_allows_it(
    organization, workspace, names
):
    actor = _make_org_user(
        organization,
        workspace,
        org_level=Level.OWNER,
        org_role=OrganizationRoles.OWNER,
    )
    client = sign_in(actor, workspace=workspace)
    body = {
        **names,
        "auth_type": "oauth",
        "scope": "workspace",
        "oauth_access_token": "synthetic-access",
        "oauth_refresh_token": "synthetic-refresh",
    }
    gw = MagicMock()
    gw.account_pools_request.return_value = (201, {"id": "acc_1"})
    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=gw,
    ):
        refused = client.post("/agentcc/account-pools", body, format="json")
        assert refused.status_code == 403, refused.content
        assert refused.json()["error"]["code"] == "codex_workspace_sharing_disabled"
        gw.account_pools_request.assert_not_called()

        persist_pool_policy(
            str(organization.id), {"allow_shared_codex_subscriptions": True}
        )
        allowed = client.post("/agentcc/account-pools", body, format="json")
        assert allowed.status_code == 201, allowed.content
    sent = gw.account_pools_request.call_args.kwargs["json_body"]
    assert (sent["provider"], sent["oauth_provider"]) == ("openai", "openai-codex")
    assert sent["credentials"]["access_token"] == "synthetic-access"

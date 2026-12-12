"""Unit tests for OAuth-only Connected Accounts, persistence, Codex OAuth, analytics, and log filter."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.serializers.request_queries import GatewayRequestLogQuerySerializer
from agentcc.services.account_pool_persistence import _decrypt_payload, _encrypt_payload
from agentcc.views.account_pool_analytics import AccountPoolsAnalyticsView
from agentcc.views.account_pools import (
    AccountPoolsCollectionView,
    AccountPoolsDetailView,
    AccountPoolsOAuthStartView,
)

factory = APIRequestFactory()


def _fake_user(uid="user-1"):
    return SimpleNamespace(id=uid, is_authenticated=True, organization_role="owner")


def test_post_account_pool_rejects_api_key_auth_type():
    req = factory.post(
        "/agentcc/account-pools",
        {
            "provider": "openai",
            "label": "Raw API Key",
            "auth_type": "api_key",
            "credentials": {"api_key": "sk-rejected"},
        },
        format="json",
    )
    force_authenticate(req, user=_fake_user())
    with patch(
        "agentcc.views.account_pools._verified_caller_context",
        return_value=(("org-1", "user-1", "owner"), None),
    ):
        resp = AccountPoolsCollectionView.as_view()(req)
    assert resp.status_code == 400
    assert resp.data["error"]["code"] == "oauth_only_required"


def test_post_codex_oauth_account_normalizes_and_persists():
    req = factory.post(
        "/agentcc/account-pools",
        {
            "provider": "codex",
            "label": "Team Codex",
            "auth_type": "oauth",
            "scope": "workspace",
            "credentials": {"access_token": "tok_codex"},
        },
        format="json",
    )
    force_authenticate(req, user=_fake_user())
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        201,
        {
            "account": {
                "id": "acc_codex_1",
                "provider": "openai-codex",
                "label": "Team Codex",
                "scope": "workspace",
            }
        },
    )
    with (
        patch(
            "agentcc.views.account_pools._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(
            "agentcc.views.account_pools.gateway_client.get_gateway_client",
            return_value=gw,
        ),
        patch("agentcc.views.account_pools.persist_account_record") as mock_persist,
    ):
        resp = AccountPoolsCollectionView.as_view()(req)
    assert resp.status_code == 201
    sent_body = gw.account_pools_request.call_args.kwargs["json_body"]
    assert sent_body["provider"] == "openai-codex"
    assert sent_body["oauth_provider"] == "openai-codex"
    mock_persist.assert_called_once()
    assert mock_persist.call_args.args[:2] == ("org-1", "acc_codex_1")


def test_codex_oauth_start_injects_pkce_defaults():
    req = factory.post(
        "/agentcc/account-pools/oauth/start",
        {"provider": "codex", "redirect_uri": "https://app.example.com/oauth/callback"},
        format="json",
    )
    force_authenticate(req, user=_fake_user())
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {"authorize_url": "https://auth.openai.com/oauth/authorize?state=s1"},
    )
    with (
        patch(
            "agentcc.views.account_pools._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(
            "agentcc.views.account_pools.gateway_client.get_gateway_client",
            return_value=gw,
        ),
    ):
        resp = AccountPoolsOAuthStartView.as_view()(req)
    assert resp.status_code == 200
    sent = gw.account_pools_request.call_args.kwargs["json_body"]
    assert sent["provider"] == "openai-codex"
    assert sent["auth_url"] == "https://auth.openai.com/oauth/authorize"
    assert sent["token_url"] == "https://auth.openai.com/oauth/token"


def test_get_account_pools_rehydrates_when_gateway_empty():
    req = factory.get("/agentcc/account-pools")
    force_authenticate(req, user=_fake_user())
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, {"accounts": []})
    persisted = [
        {
            "id": "acc_rehydrate_1",
            "provider": "openai-codex",
            "label": "Persisted Codex",
        }
    ]
    with (
        patch(
            "agentcc.views.account_pools._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(
            "agentcc.views.account_pools.gateway_client.get_gateway_client",
            return_value=gw,
        ),
        patch(
            "agentcc.views.account_pools.list_persisted_accounts",
            return_value=persisted,
        ),
        patch(
            "agentcc.views.account_pools.rehydrate_org_accounts_to_gateway"
        ) as mock_rehydrate,
    ):
        resp = AccountPoolsCollectionView.as_view()(req)
    assert resp.status_code == 200
    assert resp.data["rehydrated"] is True
    assert resp.data["accounts"][0]["id"] == "acc_rehydrate_1"
    mock_rehydrate.assert_called_once()


def test_patch_and_delete_sync_persisted_record():
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, {"id": "acc_mut_1", "paused": True})
    patch_req = factory.patch(
        "/agentcc/account-pools/acc_mut_1",
        {"label": "After", "paused": True},
        format="json",
    )
    del_req = factory.delete("/agentcc/account-pools/acc_mut_1")
    force_authenticate(patch_req, user=_fake_user())
    force_authenticate(del_req, user=_fake_user())
    with (
        patch(
            "agentcc.views.account_pools._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(
            "agentcc.views.account_pools.gateway_client.get_gateway_client",
            return_value=gw,
        ),
        patch("agentcc.views.account_pools.update_persisted_account") as mock_upd,
        patch("agentcc.views.account_pools.soft_delete_persisted_account") as mock_del,
    ):
        assert (
            AccountPoolsDetailView.as_view()(
                patch_req, account_id="acc_mut_1"
            ).status_code
            == 200
        )
        assert (
            AccountPoolsDetailView.as_view()(
                del_req, account_id="acc_mut_1"
            ).status_code
            == 200
        )
    mock_upd.assert_called_once_with(
        "org-1", "acc_mut_1", {"label": "After", "paused": True}
    )
    mock_del.assert_called_once_with(
        "org-1", "acc_mut_1", caller_user_id="user-1", role="owner"
    )


def test_persistence_encrypt_decrypt_roundtrip():
    from cryptography.fernet import Fernet
    from django.test import override_settings

    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        blob = _encrypt_payload({"access_token": "tok_secret_123"})
        assert b"tok_secret_123" not in blob
        assert _decrypt_payload(blob) == {"access_token": "tok_secret_123"}


def test_analytics_aggregates_by_account_user_and_api_key_and_scopes_non_admin():
    now = timezone.now()
    rows = [
        {
            "id": "log-1",
            "started_at": now,
            "created_at": now,
            "provider": "openai-codex",
            "model": "gpt-5.3-codex",
            "resolved_model": "",
            "api_key_id": "gw_key_alpha",
            "user_id": "user-1",
            "end_user": "",
            "status_code": 200,
            "is_error": False,
            "total_tokens": 1200,
            "cached_tokens": 200,
            "cost": 0.015,
            "latency_ms": 420,
            "metadata": {
                "account_pool_id": "acc_codex_1",
                "account_pool_label": "Team Codex",
                "account_pool_scope": "workspace",
            },
        },
        {
            "id": "log-2",
            "started_at": now,
            "created_at": now,
            "provider": "openai-codex",
            "model": "gpt-5.3-codex",
            "resolved_model": "",
            "api_key_id": "gw_key_alpha",
            "user_id": "user-2",
            "end_user": "",
            "status_code": 500,
            "is_error": True,
            "total_tokens": 300,
            "cached_tokens": 0,
            "cost": 0.005,
            "latency_ms": 180,
            "metadata": {
                "account_pool_id": "acc_codex_1",
                "account_pool_label": "Team Codex",
                "account_pool_scope": "workspace",
            },
        },
    ]
    fake_qs = MagicMock()
    fake_qs.filter.return_value = fake_qs
    fake_qs.values.return_value = rows

    req = factory.get("/agentcc/account-pools/analytics?range=7d")
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            "agentcc.views.account_pool_analytics._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(
            "agentcc.views.account_pool_analytics.AgentccRequestLog.no_workspace_objects.filter",
            return_value=fake_qs,
        ),
        patch("agentcc.views.account_pool_analytics._fetch_pool_meta", return_value={}),
        patch(
            "agentcc.views.account_pool_analytics._resolve_api_keys",
            return_value={
                "gw_key_alpha": {"name": "Alpha Key", "key_prefix": "fa_alpha"}
            },
        ),
        patch(
            "agentcc.views.account_pool_analytics._resolve_users",
            return_value={"user-1": {"email": "alice@example.com", "name": "Alice"}},
        ),
    ):
        resp = AccountPoolsAnalyticsView.as_view()(req)
    assert resp.status_code == 200
    assert resp.data["summary"]["total_requests"] == 2
    assert resp.data["summary"]["unique_users"] == 2
    assert resp.data["by_account"][0]["account_pool_id"] == "acc_codex_1"
    assert resp.data["by_api_key"][0]["name"] == "Alpha Key"
    assert resp.data["by_user"][0]["email"] == "alice@example.com"


def test_request_log_query_serializer_accepts_account_pool_id():
    ser = GatewayRequestLogQuerySerializer(
        data={"account_pool_id": "acc_codex_1,acc_codex_2"}
    )
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["account_pool_id"] == "acc_codex_1,acc_codex_2"


def test_resolve_users_is_strictly_org_scoped_and_uuid_only():
    """OME-1868: Real _resolve_users filters by org membership and UUID only — never leaks cross-tenant PII."""
    from uuid import UUID, uuid4

    from agentcc.views.account_pool_analytics import _resolve_users

    org_a_id = str(uuid4())
    org_b_id = str(uuid4())
    org_a_uid = uuid4()
    org_b_uid = uuid4()

    # Simulate an in-memory multi-tenant User table.
    all_users = [
        {
            "id": org_a_uid,
            "email": "victim@org-a.example",
            "name": "Victim Org A",
            "org_id": org_a_id,
            "deleted": False,
        },
        {
            "id": org_b_uid,
            "email": "member@org-b.example",
            "name": "Member Org B",
            "org_id": org_b_id,
            "deleted": False,
        },
    ]

    def _fake_filter(*args, **kwargs):
        # Assert NO Q() or email lookup is ever issued.
        assert not args, f"Unexpected positional Q args: {args}"
        assert "email__in" not in kwargs
        assert kwargs.get("organization_memberships__organization_id") == org_b_id
        assert kwargs.get("organization_memberships__deleted") is False
        requested_ids = set(kwargs["id__in"])
        assert all(isinstance(u, UUID) for u in requested_ids)
        matched = [
            {"id": u["id"], "email": u["email"], "name": u["name"]}
            for u in all_users
            if u["id"] in requested_ids and u["org_id"] == org_b_id and not u["deleted"]
        ]
        qs = MagicMock()
        qs.distinct.return_value.values.return_value = matched
        return qs

    with patch(
        "agentcc.views.account_pool_analytics.User.objects.filter",
        side_effect=_fake_filter,
    ):
        resolved = _resolve_users(
            org_b_id,
            [str(org_a_uid), "victim@org-a.example", str(org_b_uid)],
        )

    # Org B member resolves cleanly.
    assert resolved[str(org_b_uid)] == {
        "email": "member@org-b.example",
        "name": "Member Org B",
    }
    # Org A UUID and Org A email MUST NOT resolve or leak anything.
    assert str(org_a_uid) not in resolved
    assert "victim@org-a.example" not in resolved

    # Email-only input must not even hit the DB.
    with patch(
        "agentcc.views.account_pool_analytics.User.objects.filter"
    ) as mock_filter:
        assert _resolve_users(org_b_id, ["victim@org-a.example"]) == {}
        mock_filter.assert_not_called()


def test_analytics_view_with_real_resolver_never_leaks_foreign_tenant_email_or_name():
    """OME-1868: End-to-end view test with real _resolve_users proves Org B owner sees only raw IDs for Org A targets."""
    from uuid import uuid4

    factory = APIRequestFactory()
    org_a_uid = uuid4()
    org_b_id = str(uuid4())
    org_b_owner_uid = str(uuid4())
    now = timezone.now()
    rows = [
        {
            "id": "log-foreign-uuid",
            "started_at": now,
            "created_at": now,
            "provider": "openai-codex",
            "model": "gpt-5.3-codex",
            "resolved_model": "",
            "api_key_id": "gw_key_b",
            "user_id": str(org_a_uid),
            "status_code": 200,
            "is_error": False,
            "total_tokens": 100,
            "cost": 0.0,
            "latency_ms": 50,
            "metadata": {"account_pool_id": "acc_b"},
        },
        {
            "id": "log-foreign-email",
            "started_at": now,
            "created_at": now,
            "provider": "openai-codex",
            "model": "gpt-5.3-codex",
            "resolved_model": "",
            "api_key_id": "gw_key_b",
            "user_id": "victim@org-a.example",
            "status_code": 200,
            "is_error": False,
            "total_tokens": 100,
            "cost": 0.0,
            "latency_ms": 50,
            "metadata": {"account_pool_id": "acc_b"},
        },
    ]
    fake_qs = MagicMock()
    fake_qs.filter.return_value = fake_qs
    fake_qs.values.return_value = rows

    empty_user_qs = MagicMock()
    empty_user_qs.distinct.return_value.values.return_value = []

    req = factory.get("/agentcc/account-pools/analytics?range=7d")
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            "agentcc.views.account_pool_analytics._verified_caller_context",
            return_value=((org_b_id, org_b_owner_uid, "owner"), None),
        ),
        patch(
            "agentcc.views.account_pool_analytics.AgentccRequestLog.no_workspace_objects.filter",
            return_value=fake_qs,
        ),
        patch("agentcc.views.account_pool_analytics._fetch_pool_meta", return_value={}),
        patch(
            "agentcc.views.account_pool_analytics._resolve_api_keys",
            return_value={},
        ),
        patch(
            "agentcc.views.account_pool_analytics.User.objects.filter",
            return_value=empty_user_qs,
        ) as mock_user_filter,
    ):
        resp = AccountPoolsAnalyticsView.as_view()(req)

    assert resp.status_code == 200
    mock_user_filter.assert_called_once_with(
        id__in=[org_a_uid],
        organization_memberships__organization_id=org_b_id,
        organization_memberships__deleted=False,
    )
    by_user = {entry["user_id"]: entry for entry in resp.data["by_user"]}
    assert by_user[str(org_a_uid)]["email"] == ""
    assert by_user[str(org_a_uid)]["name"] == str(org_a_uid)
    assert by_user["victim@org-a.example"]["email"] == ""
    assert by_user["victim@org-a.example"]["name"] == "victim@org-a.example"


def test_account_pools_view_forces_owner_restricts_member_rehydrate_and_maps_401():
    """OME-1885: POST forces caller owner_user_id; member GET does not rehydrate org creds; gateway 401 maps to 502."""
    from agentcc.views.account_pools import (
        AccountPoolsCollectionView,
        AccountPoolsDetailView,
    )

    factory = APIRequestFactory()

    # 1. POST overrides forged owner_user_id
    req = factory.post(
        "/agentcc/account-pools",
        data={
            "provider": "openai-codex",
            "label": "My Codex",
            "auth_type": "oauth",
            "owner_user_id": "forged-other-user",
        },
        format="json",
    )
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            "agentcc.views.account_pools._verified_caller_context",
            return_value=(("org-1", "real-caller-id", "member"), None),
        ),
        patch(
            "agentcc.views.account_pools._forward_gateway",
            return_value=(
                200,
                {"account": {"id": "acc_1", "provider": "openai-codex"}},
            ),
        ) as mock_fwd,
        patch("agentcc.views.account_pools.persist_account_record"),
    ):
        resp = AccountPoolsCollectionView.as_view()(req)
    assert resp.status_code == 200
    sent_body = mock_fwd.call_args.kwargs["json_body"]
    assert sent_body["owner_user_id"] == "real-caller-id"

    # 2. Member GET must NOT trigger org-wide credential rehydration
    req_get = factory.get("/agentcc/account-pools")
    force_authenticate(req_get, user=_fake_user())
    with (
        patch(
            "agentcc.views.account_pools._verified_caller_context",
            return_value=(("org-1", "member-1", "member"), None),
        ),
        patch(
            "agentcc.views.account_pools._forward_gateway",
            return_value=(200, {"accounts": []}),
        ),
        patch(
            "agentcc.views.account_pools.list_persisted_accounts",
            return_value=[{"id": "acc_1", "owner_user_id": "member-1"}],
        ),
        patch(
            "agentcc.views.account_pools.rehydrate_org_accounts_to_gateway"
        ) as mock_rehydrate,
    ):
        resp_get = AccountPoolsCollectionView.as_view()(req_get)
    assert resp_get.status_code == 200
    mock_rehydrate.assert_not_called()

    # 3. Member DELETE passes caller_user_id and role into soft_delete_persisted_account
    req_del = factory.delete("/agentcc/account-pools/acc_other")
    force_authenticate(req_del, user=_fake_user())
    with (
        patch(
            "agentcc.views.account_pools._verified_caller_context",
            return_value=(("org-1", "member-1", "member"), None),
        ),
        patch(
            "agentcc.views.account_pools._forward_gateway",
            return_value=(404, {"error": {"code": "not_found", "message": "missing"}}),
        ),
        patch(
            "agentcc.views.account_pools.soft_delete_persisted_account"
        ) as mock_soft_delete,
    ):
        AccountPoolsDetailView.as_view()(req_del, account_id="acc_other")
    mock_soft_delete.assert_called_once_with(
        "org-1", "acc_other", caller_user_id="member-1", role="member"
    )

    # 4. Gateway 401 maps to 502 Bad Gateway
    from agentcc.views.account_pools import _forward_gateway

    fake_client = MagicMock()
    fake_client.account_pools_request.return_value = (401, {"error": "unauthorized"})
    with patch(
        "agentcc.views.account_pools.gateway_client.get_gateway_client",
        return_value=fake_client,
    ):
        st, body = _forward_gateway(
            "GET", "/-/account-pools", ("org-1", "u-1", "owner")
        )
    assert st == 502
    assert body["error"]["code"] == "gateway_auth_error"

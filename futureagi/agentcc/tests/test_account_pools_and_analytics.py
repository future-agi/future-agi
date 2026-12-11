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
    mock_del.assert_called_once_with("org-1", "acc_mut_1")


def test_persistence_encrypt_decrypt_roundtrip():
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

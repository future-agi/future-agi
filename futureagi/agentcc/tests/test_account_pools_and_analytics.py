"""Unit tests for OAuth-only Connected Accounts, persistence, Codex OAuth, analytics, and log filter."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.serializers.request_queries import GatewayRequestLogQuerySerializer
from agentcc.services import account_pool_persistence as persistence
from agentcc.services.account_pool_persistence import _decrypt_payload, _encrypt_payload
from agentcc.views.account_pool_analytics import AccountPoolsAnalyticsView
from agentcc.views.account_pools import (
    OAUTH_COOKIE_NAME,
    AccountPoolOAuthExchangeView,
    AccountPoolsCollectionView,
    AccountPoolsDetailView,
    AccountPoolsHealthView,
    AccountPoolsOAuthCallbackView,
    AccountPoolsOAuthRefreshView,
    AccountPoolsOAuthStartView,
    AccountPoolsPolicyView,
)

factory = APIRequestFactory()


@pytest.fixture(autouse=True)
def _explicit_integration_encryption_key(settings):
    from cryptography.fernet import Fernet

    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False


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
        patch(
            "agentcc.views.account_pools.get_persisted_pool_policy",
            return_value={"allow_shared_codex_subscriptions": True},
        ),
        patch("agentcc.views.account_pools.persist_account_record") as mock_persist,
    ):
        resp = AccountPoolsCollectionView.as_view()(req)
    assert resp.status_code == 201
    sent_body = gw.account_pools_request.call_args.kwargs["json_body"]
    # A key that may use "openai" may use the account; the login keeps its kind.
    assert sent_body["provider"] == "openai"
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
        patch("agentcc.views.account_pools.rehydrate_oauth_configs_to_gateway"),
        patch("agentcc.views.account_pools.rehydrate_org_policy_to_gateway"),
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


@pytest.mark.parametrize(
    ("disconnected_here", "answer"),
    [(1, (200, {"id": "acc_lost", "status": "deleted"})), (0, (404, {"error": "x"}))],
)
def test_disconnect_of_an_account_the_gateway_lost_answers_what_was_done(
    disconnected_here, answer
):
    gw = MagicMock()
    gw.account_pools_request.return_value = (404, {"error": "x"})
    req = factory.delete("/agentcc/account-pools/acc_lost")
    force_authenticate(req, user=_fake_user())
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
            "agentcc.views.account_pools.soft_delete_persisted_account",
            return_value=disconnected_here,
        ),
    ):
        resp = AccountPoolsDetailView.as_view()(req, account_id="acc_lost")
    assert (resp.status_code, resp.data) == answer


def test_persistence_encrypt_decrypt_roundtrip():
    blob = _encrypt_payload({"access_token": "tok_secret_123"})
    assert b"tok_secret_123" not in blob
    assert _decrypt_payload(blob) == {"access_token": "tok_secret_123"}


def test_analytics_aggregates_by_account_user_and_api_key_and_scopes_non_admin():
    now = timezone.now()

    class _FakeAggQuerySet:
        def __init__(self, rows=None):
            self._rows = list(rows or [])
            self.aggregate_calls = []
            self.values_calls = []
            self.slices = []

        def filter(self, *args, **kwargs):
            return self

        def exclude(self, *args, **kwargs):
            return self

        def annotate(self, *args, **kwargs):
            return self

        def order_by(self, *args, **kwargs):
            return self

        def aggregate(self, **kwargs):
            self.aggregate_calls.append(kwargs)
            return {
                "total_requests": 2,
                "total_tokens": 1500,
                "cached_tokens": 200,
                "total_cost_usd": 0.02,
                "error_count": 1,
                "avg_latency_ms": 300.0,
                "unique_users": 2,
                "unique_api_keys": 1,
                "active_accounts": 1,
            }

        def values(self, *fields):
            self.values_calls.append(fields)
            if fields == ("_acc_id",):
                rows = [
                    {
                        "_acc_id": "acc_codex_1",
                        "requests": 2,
                        "tokens": 1500,
                        "cost_usd": 0.02,
                        "errors": 1,
                        "cached_tokens": 200,
                        "last_used": now,
                        "sample_provider": "openai-codex",
                        "sample_label": "Team Codex",
                        "sample_scope": "workspace_pool",
                    }
                ]
            elif fields == ("_acc_id", "_eff_model"):
                rows = [
                    {
                        "_acc_id": "acc_codex_1",
                        "_eff_model": "gpt-5.3-codex",
                        "model_requests": 2,
                    }
                ]
            elif fields == ("_user_bucket",):
                rows = [
                    {
                        "_user_bucket": "user-1",
                        "requests": 1,
                        "tokens": 1200,
                        "cost_usd": 0.015,
                        "errors": 0,
                        "cached_tokens": 200,
                        "last_used": now,
                        "account_count": 1,
                    },
                    {
                        "_user_bucket": "user-2",
                        "requests": 1,
                        "tokens": 300,
                        "cost_usd": 0.005,
                        "errors": 1,
                        "cached_tokens": 0,
                        "last_used": now,
                        "account_count": 1,
                    },
                ]
            elif fields == ("_key_bucket",):
                rows = [
                    {
                        "_key_bucket": "gw_key_alpha",
                        "requests": 2,
                        "tokens": 1500,
                        "cost_usd": 0.02,
                        "errors": 1,
                        "cached_tokens": 0,
                        "last_used": now,
                        "account_count": 1,
                    }
                ]
            else:
                rows = [
                    {
                        "id": "log-1",
                        "_eff_ts": now,
                        "_acc_id": "acc_codex_1",
                        "_meta_label": "Team Codex",
                        "provider": "openai-codex",
                        "_eff_model": "gpt-5.3-codex",
                        "_eff_user": "user-1",
                        "_eff_api_key": "gw_key_alpha",
                        "status_code": 200,
                        "total_tokens": 1200,
                        "cost": 0.015,
                        "latency_ms": 420,
                    },
                    {
                        "id": "log-2",
                        "_eff_ts": now,
                        "_acc_id": "acc_codex_1",
                        "_meta_label": "Team Codex",
                        "provider": "openai-codex",
                        "_eff_model": "gpt-5.3-codex",
                        "_eff_user": "user-2",
                        "_eff_api_key": "gw_key_alpha",
                        "status_code": 500,
                        "total_tokens": 300,
                        "cost": 0.005,
                        "latency_ms": 180,
                    },
                ]
            sub = _FakeAggQuerySet(rows)
            sub.slices = self.slices
            return sub

        def __getitem__(self, item):
            assert isinstance(item, slice) and item.stop is not None
            self.slices.append(item.stop)
            return self._rows[item]

        def __iter__(self):
            raise AssertionError("Unbounded queryset iteration is forbidden")

    fake_qs = _FakeAggQuerySet()

    req = factory.get("/agentcc/account-pools/analytics?range=7d")
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            "agentcc.views.account_pool_analytics._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(
            "agentcc.views.account_pool_analytics._build_filtered_queryset",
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
    assert len(fake_qs.aggregate_calls) == 1
    assert "unique_users" in fake_qs.aggregate_calls[0]
    assert "unique_api_keys" in fake_qs.aggregate_calls[0]
    assert fake_qs.slices == [200, 5000, 200, 200, 50]
    assert resp.data["summary"] == {
        "total_requests": 2,
        "total_tokens": 1500,
        "cached_tokens": 200,
        "total_cost_usd": 0.02,
        "error_count": 1,
        "error_rate_pct": 50.0,
        "avg_latency_ms": 300.0,
        "unique_users": 2,
        "unique_api_keys": 1,
        "active_accounts": 1,
    }
    assert resp.data["by_account"][0]["account_pool_id"] == "acc_codex_1"
    assert resp.data["by_account"][0]["top_model"] == "gpt-5.3-codex"
    assert resp.data["by_account"][0]["error_rate_pct"] == 50.0
    assert resp.data["by_account"][0]["error_count"] == 1
    assert [row["error_count"] for row in resp.data["by_user"]] == [0, 1]
    assert resp.data["by_api_key"][0]["name"] == "Alpha Key"
    assert resp.data["by_api_key"][0]["account_count"] == 1
    assert resp.data["by_user"][0]["email"] == "alice@example.com"
    assert len(resp.data["recent_logs"]) == 2


def test_analytics_sql_queries_compile_with_group_by_distinct_and_limits():
    from django.db.models import Avg, Count, F, FloatField, Max, Sum, TextField, Value
    from django.db.models.functions import Coalesce, NullIf

    from agentcc.views import account_pool_analytics as analytics

    cutoff = timezone.now()
    for scope_key in ("all", "personal", "workspace"):
        qs = analytics._build_filtered_queryset(
            org_id="00000000-0000-0000-0000-000000000001",
            caller_user_id="user-1",
            role="member",
            cutoff=cutoff,
            scope_key=scope_key,
            filter_account_id="acc_1",
            filter_api_key_id="gw_key_1",
            filter_user_id="user-1",
            pool_meta={"acc_1": {"scope": "personal", "label": "Personal Codex"}},
        )
        base_sql = str(qs.query)
        assert "user_id" in base_sql
        assert "account_pool_id" in base_sql
        # Shared accounts are everything not marked "personal" (including the
        # gateway's "workspace_pool" scope and blank legacy scopes).
        assert ("personal" in base_sql) == (scope_key in ("personal", "workspace"))
        if scope_key in ("personal", "workspace"):
            scope_clause = base_sql.split("personal")[0].rsplit("AND ", 1)[-1]
            assert ("NOT (" in scope_clause) == (scope_key == "workspace")

        empty_text = Value("", output_field=TextField())
        acc_sql = str(
            qs.values("_acc_id")
            .annotate(
                requests=Count("id"),
                tokens=Coalesce(Sum("total_tokens"), Value(0)),
                cost_usd=Coalesce(Sum("cost"), Value(0.0), output_field=FloatField()),
                errors=Count("id", filter=analytics._ERROR_Q),
                sample_provider=Max(NullIf("provider", Value(""))),
                sample_label=Max(
                    NullIf("_meta_label", empty_text, output_field=TextField())
                ),
                sample_scope=Max(
                    NullIf("_meta_scope", empty_text, output_field=TextField())
                ),
            )
            .order_by("-requests", "_acc_id")[: analytics.MAX_GROUP_BUCKETS]
            .query
        )
        assert "GROUP BY" in acc_sql
        assert f"LIMIT {analytics.MAX_GROUP_BUCKETS}" in acc_sql

        user_sql = str(
            qs.values("_user_bucket")
            .annotate(
                requests=Count("id"),
                account_count=Count("_acc_id", distinct=True),
            )
            .order_by("-requests", "_user_bucket")[: analytics.MAX_GROUP_BUCKETS]
            .query
        )
        assert "DISTINCT" in user_sql

        recent_sql = str(
            qs.order_by(F("_eff_ts").desc(nulls_last=True), "-id")
            .values("id", "_eff_ts", "_acc_id", "latency_ms")[
                : analytics.MAX_RECENT_LOGS
            ]
            .query
        )
        assert f"LIMIT {analytics.MAX_RECENT_LOGS}" in recent_sql

        summary_sql = str(
            qs.values("_acc_id")
            .annotate(
                avg_latency_ms=Avg("latency_ms"),
                cached_tokens=Coalesce(Sum("_cached_tokens"), Value(0)),
                unique_users=Count(
                    NullIf("_eff_user", empty_text, output_field=TextField()),
                    distinct=True,
                ),
                unique_api_keys=Count(
                    NullIf("_eff_api_key", empty_text, output_field=TextField()),
                    distinct=True,
                ),
            )
            .query
        )
        assert "AVG(" in summary_sql
        assert "DISTINCT" in summary_sql


def test_request_log_query_serializer_accepts_account_pool_id():
    ser = GatewayRequestLogQuerySerializer(
        data={"account_pool_id": "acc_codex_1,acc_codex_2"}
    )
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["account_pool_id"] == "acc_codex_1,acc_codex_2"


# --- Connected Accounts validation, durability and honesty -------------------

_VIEWS = "agentcc.views.account_pools"


def _call(view, req, gw, *, role="owner", policy=None, **kwargs):
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            f"{_VIEWS}._verified_caller_context",
            return_value=(("org-1", "user-1", role), None),
        ),
        patch(f"{_VIEWS}.gateway_client.get_gateway_client", return_value=gw),
        patch(f"{_VIEWS}.get_persisted_pool_policy", return_value=policy or {}),
        patch(f"{_VIEWS}.persist_pool_policy") as persist_policy,
        patch(f"{_VIEWS}.persist_account_record") as persist_record,
        patch(f"{_VIEWS}.list_persisted_accounts", return_value=[]),
    ):
        resp = view.as_view()(req, **kwargs)
    return resp, persist_policy, persist_record


def _create(body, **call_kwargs):
    gw = MagicMock()
    gw.account_pools_request.return_value = (201, {"account": {"id": "acc_new"}})
    req = factory.post("/agentcc/account-pools", body, format="json")
    resp, _, persist_record = _call(AccountPoolsCollectionView, req, gw, **call_kwargs)
    return resp, gw, persist_record


def test_post_rejects_missing_auth_type_and_never_reaches_gateway():
    resp, gw, _ = _create(
        {
            "provider": "openai",
            "label": "No auth type",
            "credentials": {"api_key": "sk-x"},
        }
    )
    assert resp.status_code == 400
    assert resp.data["error"]["code"] == "oauth_only_required"
    gw.account_pools_request.assert_not_called()


def test_post_rejects_api_key_hidden_inside_oauth_credentials():
    resp, gw, _ = _create(
        {
            "provider": "openai",
            "auth_type": "oauth",
            "credentials": {"access_token": "tok", "api_key": "sk-sneaky"},
        }
    )
    assert resp.status_code == 400
    assert resp.data["error"]["code"] == "oauth_only_required"
    gw.account_pools_request.assert_not_called()


def test_post_requires_oauth_token_not_empty_credentials():
    for creds in (None, {}, {"access_token": "  "}):
        resp, gw, _ = _create(
            {"provider": "anthropic", "auth_type": "oauth", "credentials": creds}
        )
        assert resp.status_code == 400
        assert resp.data["error"]["code"] == "oauth_credentials_required"
        gw.account_pools_request.assert_not_called()


def test_post_forces_owner_to_verified_caller():
    resp, gw, persist_record = _create(
        {
            "provider": "anthropic",
            "auth_type": "oauth",
            "owner_user_id": "someone-else",
            "credentials": {"refresh_token": "rt"},
        }
    )
    assert resp.status_code == 201
    assert (
        gw.account_pools_request.call_args.kwargs["json_body"]["owner_user_id"]
        == "user-1"
    )
    assert persist_record.call_args.kwargs["owner_user_id"] == "user-1"


def test_post_does_not_seed_static_model_list_for_codex():
    resp, gw, _ = _create(
        {
            "provider": "codex",
            "auth_type": "oauth",
            "credentials": {"access_token": "tok"},
        }
    )
    assert resp.status_code == 201
    assert "models" not in gw.account_pools_request.call_args.kwargs["json_body"]


def test_patch_rejects_api_key_credentials():
    gw = MagicMock()
    req = factory.patch(
        "/agentcc/account-pools/acc_1",
        {"credentials": {"api_key": "sk-x"}},
        format="json",
    )
    resp, _, _ = _call(AccountPoolsDetailView, req, gw, account_id="acc_1")
    assert resp.status_code == 400
    assert resp.data["error"]["code"] == "oauth_only_required"
    gw.account_pools_request.assert_not_called()


def test_list_hides_api_key_accounts_and_shows_owner_names():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "accounts": [
                {"id": "a1", "auth_type": "oauth", "owner_user_id": "u-1"},
                {"id": "a2", "auth_type": "api_key", "owner_user_id": "u-1"},
            ]
        },
    )
    req = factory.get("/agentcc/account-pools")
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            f"{_VIEWS}._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(f"{_VIEWS}.gateway_client.get_gateway_client", return_value=gw),
        patch(f"{_VIEWS}.list_persisted_accounts", return_value=[]),
        patch(f"{_VIEWS}.list_persisted_oauth_client_configs", return_value=[]),
        patch(f"{_VIEWS}.rehydrate_org_accounts_to_gateway"),
        patch(f"{_VIEWS}.rehydrate_oauth_configs_to_gateway"),
        patch(f"{_VIEWS}.rehydrate_org_policy_to_gateway"),
        patch(
            "agentcc.views.account_pool_analytics._resolve_users",
            return_value={"u-1": {"email": "ann@example.com", "name": "Ann"}},
        ),
    ):
        resp = AccountPoolsCollectionView.as_view()(req)
    assert [a["id"] for a in resp.data["accounts"]] == ["a1"]
    assert resp.data["accounts"][0]["owner_name"] == "Ann"
    assert resp.data["accounts"][0]["owner_email"] == "ann@example.com"


def test_list_rehydrates_only_accounts_missing_from_gateway():
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, {"accounts": [{"id": "live"}]})
    persisted = [
        {"id": "live", "auth_type": "oauth"},
        {"id": "lost", "auth_type": "oauth", "needs_reconnect": False},
    ]
    req = factory.get("/agentcc/account-pools")
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            f"{_VIEWS}._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(f"{_VIEWS}.gateway_client.get_gateway_client", return_value=gw),
        patch(f"{_VIEWS}.list_persisted_accounts", return_value=persisted),
        patch(f"{_VIEWS}.list_persisted_oauth_client_configs", return_value=[]),
        patch(f"{_VIEWS}.rehydrate_org_accounts_to_gateway") as rehydrate,
        patch(f"{_VIEWS}.rehydrate_oauth_configs_to_gateway") as rehydrate_cfg,
        patch(f"{_VIEWS}.rehydrate_org_policy_to_gateway") as rehydrate_pol,
    ):
        resp = AccountPoolsCollectionView.as_view()(req)
    assert resp.data["rehydrated"] is True
    assert {a["id"] for a in resp.data["accounts"]} == {"live", "lost"}
    assert rehydrate.call_args.kwargs["existing_ids"] == {"live"}
    rehydrate_cfg.assert_called_once()
    rehydrate_pol.assert_called_once()


def test_health_hides_api_key_accounts():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "status": "ok",
            "accounts": [{"id": "k", "auth_type": "api_key"}, {"id": "o"}],
        },
    )
    req = factory.get("/agentcc/account-pools/health")
    resp, _, _ = _call(AccountPoolsHealthView, req, gw)
    assert [a["id"] for a in resp.data["accounts"]] == ["o"]


def test_policy_get_replays_persisted_choice_to_restarted_gateway():
    gw = MagicMock()
    gw.account_pools_request.side_effect = [
        (200, {"strategy": "round_robin", "fallback_to_byok": True}),  # GET
        (200, {}),  # replayed POST
    ]
    stored = {"fallback_to_byok": False, "allow_shared_codex_subscriptions": True}
    req = factory.get("/agentcc/account-pools/policy")
    with patch.object(persistence, "get_persisted_pool_policy", return_value=stored):
        resp, _, _ = _call(AccountPoolsPolicyView, req, gw, policy=stored)
    assert resp.status_code == 200
    assert resp.data["fallback_to_byok"] is False
    assert resp.data["allow_shared_codex_subscriptions"] is True
    replay = gw.account_pools_request.call_args_list[1]
    # The gateway routes GET and POST here, no PUT (routes_account_pools.go).
    assert replay.args == ("POST", "/-/account-pools/policy")
    # The Django-owned flag is never sent to the gateway.
    assert replay.kwargs["json_body"] == {"fallback_to_byok": False}


def test_policy_get_replays_nothing_for_a_row_with_only_the_codex_flag():
    # What a row saved up to v1.68.0 holds: the gateway refused the forwarded
    # PUT, so only the flag Django keeps itself was ever stored.
    gw = MagicMock()
    gateway_policy = {
        "strategy": "cache_sticky_balanced",
        "managed_prompt_caching": True,
        "soft_balance_cap_pct": 80,
        "sticky_affinity_ttl_sec": 600,
        "fallback_to_byok": True,
    }
    gw.account_pools_request.return_value = (200, gateway_policy)
    stored = {"allow_shared_codex_subscriptions": True}
    req = factory.get("/agentcc/account-pools/policy")
    with patch.object(persistence, "get_persisted_pool_policy", return_value=stored):
        resp, _, _ = _call(AccountPoolsPolicyView, req, gw, policy=stored)
    assert resp.data == {**gateway_policy, **stored}
    assert gw.account_pools_request.call_count == 1


@pytest.mark.parametrize(
    "choice", [{"strategy": "least_utilized"}, {"fallback_to_byok": False}]
)
def test_policy_put_from_the_console_reaches_the_gateway_and_is_saved(choice):
    gw = MagicMock()
    answer = {"strategy": "cache_sticky_balanced", "fallback_to_byok": True, **choice}
    gw.account_pools_request.return_value = (200, answer)
    req = factory.put("/p", choice, format="json")
    resp, persist_policy, _ = _call(AccountPoolsPolicyView, req, gw, role="admin")
    assert resp.status_code == 200
    assert resp.data == answer
    call = gw.account_pools_request.call_args
    assert call.args == ("POST", "/-/account-pools/policy")
    assert call.kwargs["json_body"] == choice
    persist_policy.assert_called_once_with("org-1", choice)


def test_policy_get_skips_replay_when_gateway_already_matches():
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, {"fallback_to_byok": False})
    stored = {"fallback_to_byok": False}
    req = factory.get("/agentcc/account-pools/policy")
    with patch.object(persistence, "get_persisted_pool_policy", return_value=stored):
        resp, _, _ = _call(AccountPoolsPolicyView, req, gw, policy=stored)
    assert resp.data["fallback_to_byok"] is False
    assert gw.account_pools_request.call_count == 1


def test_policy_get_serves_persisted_choice_when_gateway_down():
    gw = MagicMock()
    gw.account_pools_request.return_value = (503, {"error": {"code": "unavailable"}})
    stored = {"fallback_to_byok": False}
    req = factory.get("/agentcc/account-pools/policy")
    resp, _, _ = _call(AccountPoolsPolicyView, req, gw, policy=stored)
    assert resp.status_code == 200
    assert resp.data["fallback_to_byok"] is False
    assert resp.data["source"] == "persisted"


def test_policy_put_codex_sharing_flag_is_admin_only_and_not_forwarded():
    gw = MagicMock()
    body = {"allow_shared_codex_subscriptions": True}
    member, _, _ = _call(
        AccountPoolsPolicyView,
        factory.put("/p", body, format="json"),
        gw,
        role="member",
    )
    assert member.status_code == 403
    admin, persist_policy, _ = _call(
        AccountPoolsPolicyView, factory.put("/p", body, format="json"), gw, role="admin"
    )
    assert admin.status_code == 200
    assert admin.data["allow_shared_codex_subscriptions"] is True
    gw.account_pools_request.assert_not_called()
    persist_policy.assert_called_once_with("org-1", body)


def test_policy_put_failure_is_not_persisted():
    gw = MagicMock()
    gw.account_pools_request.return_value = (403, {"error": {"code": "forbidden"}})
    req = factory.put("/p", {"fallback_to_byok": False}, format="json")
    resp, persist_policy, _ = _call(AccountPoolsPolicyView, req, gw, role="member")
    assert resp.status_code == 403
    persist_policy.assert_not_called()


def test_codex_workspace_scope_blocked_until_admin_opts_in():
    body = {
        "provider": "openai-codex",
        "auth_type": "oauth",
        "scope": "workspace",
        "credentials": {"access_token": "tok"},
    }
    resp, gw, _ = _create(body)
    assert resp.status_code == 403
    assert resp.data["error"]["code"] == "codex_workspace_sharing_disabled"
    gw.account_pools_request.assert_not_called()

    personal, _, _ = _create({**body, "scope": "personal"})
    assert personal.status_code == 201


def test_codex_workspace_oauth_start_and_exchange_are_gated():
    gw = MagicMock()
    start = factory.post(
        "/s", {"provider": "codex", "scope": "workspace"}, format="json"
    )
    resp, _, _ = _call(AccountPoolsOAuthStartView, start, gw)
    assert resp.status_code == 403
    exchange = factory.post(
        "/e",
        {"provider": "openai-codex", "scope": "workspace", "code": "c"},
        format="json",
    )
    resp, _, _ = _call(AccountPoolOAuthExchangeView, exchange, gw)
    assert resp.status_code == 403
    gw.account_pools_request.assert_not_called()


def test_oauth_start_explains_https_requirement():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        400,
        {
            "error": {
                "message": "invalid input: redirect_uri must use https and a public host"
            }
        },
    )
    req = factory.post("/s", {"provider": "anthropic"}, format="json")
    resp, _, _ = _call(AccountPoolsOAuthStartView, req, gw)
    assert resp.status_code == 400
    assert resp.data["error"]["code"] == "oauth_redirect_requires_https"
    assert "invalid input" not in resp.data["error"]["message"]


def test_oauth_start_reports_missing_client_so_ui_can_open_client_form():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        400,
        {"error": {"message": "OAuth client is not configured for provider google"}},
    )
    req = factory.post("/s", {"provider": "google"}, format="json")
    with patch(f"{_VIEWS}.rehydrate_oauth_configs_to_gateway", return_value=0):
        resp, _, _ = _call(AccountPoolsOAuthStartView, req, gw)
    assert resp.data["error"]["code"] == "oauth_client_not_configured"


def test_oauth_start_passes_on_what_the_gateway_store_needs():
    """The 503 of a gateway that cannot write its account store, word for word
    (accountpool/handlers.go): no rule for sign-in errors may reword it."""
    error = {
        "code": "pool_store_unavailable",
        "message": "This gateway has no writable place to keep connected accounts. "
        "Set GATEWAY_POOL_STORE_PATH to a file it can write, or connect Redis, "
        "then restart it.",
        "type": "account_pool_error",
    }
    gw = MagicMock()
    gw.account_pools_request.return_value = (503, {"error": error})
    req = factory.post(
        "/s", {"provider": "anthropic-oauth", "scope": "personal"}, format="json"
    )
    resp, _, _ = _call(AccountPoolsOAuthStartView, req, gw)

    assert resp.status_code == 503
    assert resp.data == {"error": error}


def test_oauth_start_replays_persisted_client_config_and_retries_once():
    gw = MagicMock()
    gw.account_pools_request.side_effect = [
        (
            400,
            {
                "error": {
                    "message": "OAuth client is not configured for provider google"
                }
            },
        ),
        (
            200,
            {
                "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?state=s1"
            },
        ),
    ]
    req = factory.post("/s", {"provider": "google"}, format="json")
    with patch(
        f"{_VIEWS}.rehydrate_oauth_configs_to_gateway", return_value=1
    ) as replay:
        resp, _, _ = _call(AccountPoolsOAuthStartView, req, gw)
    assert resp.status_code == 200
    assert resp.data["authorization_url"].startswith("https://accounts.google.com/")
    replay.assert_called_once()
    assert gw.account_pools_request.call_count == 2


def test_oauth_exchange_mirrors_returned_credentials_without_static_models():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "account": {
                "id": "acc_oauth_1",
                "provider": "openai-codex",
                "label": "My Codex",
                "scope": "personal",
                "credentials": {"access_token": "tok_live", "refresh_token": "rt_live"},
            }
        },
    )
    req = factory.post(
        "/e",
        {"provider": "openai-codex", "scope": "personal", "code": "c1"},
        format="json",
    )
    resp, _, persist_record = _call(AccountPoolOAuthExchangeView, req, gw)
    assert resp.status_code == 200
    persist_record.assert_called_once()
    assert persist_record.call_args.kwargs["credentials"] == {
        "access_token": "tok_live",
        "refresh_token": "rt_live",
    }
    assert persist_record.call_args.kwargs["models_list"] is None


def test_refresh_rejection_asks_to_reconnect_oauth_not_fix_api_key():
    gw = MagicMock()
    gw.account_pools_request.return_value = (401, {"error": {"message": "401"}})
    req = factory.post("/r", {}, format="json")
    resp, _, _ = _call(AccountPoolsOAuthRefreshView, req, gw, account_id="acc_1")
    assert resp.status_code == 401
    assert resp.data["error"]["code"] == "oauth_reconnect_required"
    assert "API key" in resp.data["error"]["message"]
    assert "reconnect" in resp.data["error"]["message"].lower()


def test_refresh_persists_only_models_the_gateway_discovered():
    gw = MagicMock()
    found = {"discovered_models": ["live-1"], "models_verified": True}
    gw.account_pools_request.return_value = (
        200,
        {"account": {"models": ["live-1", "fallback-1"], **found}},
    )
    req = factory.post("/r", {}, format="json")
    with patch(f"{_VIEWS}.update_persisted_account") as upd:
        resp, _, _ = _call(AccountPoolsOAuthRefreshView, req, gw, account_id="acc_1")
    assert resp.status_code == 200
    upd.assert_called_once_with("org-1", "acc_1", found)


def test_rehydrate_replays_only_oauth_accounts_with_credentials_missing_in_gateway():
    def rec(account_id, creds, auth_type="oauth", scope="workspace"):
        return SimpleNamespace(
            gateway_account_id=account_id,
            provider="openai-codex",
            label=account_id,
            auth_type=auth_type,
            scope=scope,
            owner_user_id="u1",
            models_list=[],
            paused=False,
            oauth_provider="openai-codex",
            priority=2,
            weight=3,
            daily_token_cap=10,
            monthly_usd_cap=1.5,
            encrypted_credentials=creds,
        )

    token = _encrypt_payload({"access_token": "tok"})
    records = [
        rec("present", token),
        rec("no-creds", b""),
        rec("api", token, auth_type="api_key"),
        # A member's own login is never replayed by an admin's visit.
        rec("of-a-member", token, scope="personal"),
        rec("lost", token),
    ]
    client = MagicMock()
    client.account_pools_request.return_value = (201, {})
    with patch.object(
        persistence.AgentccAccountPoolRecord.objects, "filter", return_value=records
    ):
        count = persistence.rehydrate_org_accounts_to_gateway(
            client, "org-1", {}, existing_ids={"present"}
        )
    assert count == 1
    sent = client.account_pools_request.call_args.kwargs["json_body"]
    assert sent["id"] == "lost"
    assert sent["credentials"] == {"access_token": "tok"}
    assert (sent["priority"], sent["weight"], sent["daily_token_cap"]) == (2, 3, 10)


def test_rehydrate_replays_oauth_client_configs_with_secret():
    cfg = SimpleNamespace(
        provider="anthropic",
        client_id="cid",
        encrypted_client_secret=_encrypt_payload({"client_secret": "shh"}),
        redirect_uri="https://app.example.com/cb",
        auth_url="",
        token_url="",
        scopes=["a"],
    )
    client = MagicMock()
    client.account_pools_request.return_value = (200, {})
    with patch.object(
        persistence.AgentccAccountPoolOAuthConfig.objects, "filter", return_value=[cfg]
    ):
        assert persistence.rehydrate_oauth_configs_to_gateway(client, "org-1", {}) == 1
    sent = client.account_pools_request.call_args.kwargs["json_body"]
    assert sent["client_secret"] == "shh"
    assert sent["provider"] == "anthropic"


@pytest.mark.parametrize("gateway_status", [200, 403])
def test_rehydrate_policy_posts_saved_values_to_gateway(gateway_status):
    stored = {
        "strategy": "priority",
        "fallback_to_byok": False,
        "allow_shared_codex_subscriptions": True,
    }
    headers = {"X-Org-Id": "org-1"}
    client = MagicMock()
    client.account_pools_request.return_value = (gateway_status, {})
    with patch.object(persistence, "get_persisted_pool_policy", return_value=stored):
        effective = persistence.rehydrate_org_policy_to_gateway(
            client, "org-1", headers, {"strategy": "round_robin"}
        )
    client.account_pools_request.assert_called_once_with(
        "POST",
        "/-/account-pools/policy",
        headers=headers,
        json_body={"strategy": "priority", "fallback_to_byok": False},
        timeout=5.0,
    )
    # The saved values are returned whether or not the gateway accepts them.
    assert effective == {"strategy": "priority", "fallback_to_byok": False}


def test_persist_pool_policy_merges_partial_updates():
    with (
        patch.object(
            persistence,
            "get_persisted_pool_policy",
            return_value={"fallback_to_byok": False},
        ),
        patch.object(
            persistence.AgentccAccountPoolPolicy.objects,
            "update_or_create",
            return_value=(MagicMock(), True),
        ) as upsert,
    ):
        persistence.persist_pool_policy("org-1", {"strategy": "priority"})
    assert upsert.call_args.kwargs["defaults"]["policy_config"] == {
        "fallback_to_byok": False,
        "strategy": "priority",
    }


def test_analytics_pool_meta_falls_back_to_durable_labels_when_gateway_down():
    from agentcc.services.gateway_client import GatewayClientError
    from agentcc.views import account_pool_analytics as analytics

    gw = MagicMock()
    gw.account_pools_request.side_effect = GatewayClientError("down", status_code=502)
    durable = {
        "pool_9f46": {
            "label": "Team Codex",
            "provider": "openai-codex",
            "scope": "workspace",
        }
    }
    with (
        patch.object(analytics.gateway_client, "get_gateway_client", return_value=gw),
        patch.object(analytics, "persisted_pool_meta", return_value=durable),
    ):
        assert analytics._fetch_pool_meta("org-1", "u", "admin") == durable


def test_resolve_users_org_scoped_uuid_only_in_8991():
    """OME-1868: Real _resolve_users filters strictly by org membership and UUID only."""
    from uuid import UUID, uuid4

    from agentcc.views.account_pool_analytics import _resolve_users

    org_b_id = str(uuid4())
    org_a_uid = uuid4()
    org_b_uid = uuid4()

    def _fake_filter(*args, **kwargs):
        assert not args
        assert "email__in" not in kwargs
        assert kwargs.get("organization_memberships__organization_id") == org_b_id
        assert kwargs.get("organization_memberships__deleted") is False
        assert all(isinstance(u, UUID) for u in kwargs["id__in"])
        qs = MagicMock()
        qs.distinct.return_value.values.return_value = [
            {"id": org_b_uid, "email": "b@org-b.example", "name": "Org B User"}
        ]
        return qs

    with patch(
        "agentcc.views.account_pool_analytics.User.objects.filter",
        side_effect=_fake_filter,
    ):
        resolved = _resolve_users(
            org_b_id, [str(org_a_uid), "victim@org-a.example", str(org_b_uid)]
        )
    assert str(org_a_uid) not in resolved
    assert "victim@org-a.example" not in resolved
    assert resolved[str(org_b_uid)]["email"] == "b@org-b.example"


def test_admin_analytics_hides_other_users_personal_account_usage():
    """OME-1896: Admins/owners see workspace usage + own personal usage, never other users' personal accounts."""
    from agentcc.views import account_pool_analytics as analytics

    cutoff = timezone.now()
    pool_meta = {
        "pool_admin_personal": {
            "scope": "personal",
            "label": "Admin Personal",
            "owner_user_id": "admin-1",
        },
        "pool_other_personal": {
            "scope": "personal",
            "label": "Bob Personal",
            "owner_user_id": "bob-2",
        },
        "pool_team_ws": {
            "scope": "workspace",
            "label": "Team Workspace",
            "owner_user_id": "admin-1",
        },
    }

    for role in ("admin", "owner"):
        for scope_key in ("all", "personal"):
            qs = analytics._build_filtered_queryset(
                org_id="00000000-0000-0000-0000-000000000001",
                caller_user_id="admin-1",
                role=role,
                cutoff=cutoff,
                scope_key=scope_key,
                filter_account_id="",
                filter_api_key_id="",
                filter_user_id="",
                pool_meta=pool_meta,
            )
            sql = str(qs.query)
            # Admin/owner queryset must bind caller's own user_id on personal rows
            # and exclude other users' personal pool IDs.
            assert "admin-1" in sql
            assert "pool_other_personal" in sql
            assert "NOT" in sql

        # Empty caller_user_id fails closed on personal rows even for admin/owner.
        qs_no_caller = analytics._build_filtered_queryset(
            org_id="00000000-0000-0000-0000-000000000001",
            caller_user_id="",
            role=role,
            cutoff=cutoff,
            scope_key="all",
            filter_account_id="",
            filter_api_key_id="",
            filter_user_id="",
            pool_meta=pool_meta,
        )
        sql_no_caller = str(qs_no_caller.query)
        assert "personal" in sql_no_caller
        assert "NOT" in sql_no_caller


def test_explicit_user_models_preserved_separately_from_discovery_and_rehydrate():
    from types import SimpleNamespace

    from agentcc.services import account_pool_persistence as persistence

    stored = SimpleNamespace(
        gateway_account_id="acc_explicit_1",
        provider="openai-codex",
        label="Explicit Models Account",
        auth_type="oauth",
        scope="workspace",
        owner_user_id="user-1",
        models_list=["custom-user-model"],
        user_models=["custom-user-model"],
        discovered_models=[],
        models_verified=False,
        paused=False,
        oauth_provider="openai-codex",
        priority=0,
        weight=1,
        daily_token_cap=0,
        monthly_usd_cap=0.0,
        encrypted_credentials=_encrypt_payload({"access_token": "tok-1"}),
        created_at=None,
        save=MagicMock(),
    )

    qs = MagicMock()
    qs.first.return_value = stored
    qs.__iter__ = lambda self: iter([stored])

    with patch(
        "agentcc.services.account_pool_persistence.AgentccAccountPoolRecord.objects.filter",
        return_value=qs,
    ):
        # Discovery refresh updates discovered_models without wiping user_models.
        persistence.update_persisted_account(
            "org-1",
            "acc_explicit_1",
            {"discovered_models": ["gpt-5-codex"], "models_verified": True},
        )
        assert stored.user_models == ["custom-user-model"]
        assert stored.discovered_models == ["gpt-5-codex"]
        assert stored.models_list == ["custom-user-model", "gpt-5-codex"]
        assert stored.models_verified is True

        # Empty/failed discovery refresh marks unverified but keeps user_models.
        persistence.update_persisted_account(
            "org-1",
            "acc_explicit_1",
            {"discovered_models": [], "models_verified": False},
        )
        assert stored.user_models == ["custom-user-model"]
        assert stored.discovered_models == []
        assert stored.models_list == ["custom-user-model"]
        assert stored.models_verified is False

        listed = persistence.list_persisted_accounts("org-1", role="admin")
        assert listed[0]["user_models"] == ["custom-user-model"]
        assert listed[0]["discovered_models"] == []
        assert listed[0]["models_verified"] is False
        assert listed[0]["models_status"] == "unverified"

        # Rehydrate preserves user_models in the replayed payload.
        gw_client = MagicMock()
        gw_client.account_pools_request.return_value = (200, {"id": "acc_explicit_1"})
        rehydrated = persistence.rehydrate_org_accounts_to_gateway(
            gw_client, "org-1", {"X-Org-ID": "org-1"}, existing_ids=[]
        )
        assert rehydrated == 1
        replay_body = gw_client.account_pools_request.call_args.kwargs["json_body"]
        assert replay_body["models"] == ["custom-user-model"]
        assert replay_body["user_models"] == ["custom-user-model"]
        assert replay_body["models_verified"] is False


def test_top_level_api_key_rejected_on_post_and_patch():
    from agentcc.views.account_pools import _oauth_create_error, _oauth_patch_error

    create_resp = _oauth_create_error(
        {
            "provider": "openai",
            "auth_type": "oauth",
            "api_key": "sk-legacy-top-level",
            "credentials": {"access_token": "tok-1"},
        }
    )
    assert create_resp is not None
    assert create_resp.status_code == 400
    assert create_resp.data["error"]["code"] == "oauth_only_required"

    patch_resp = _oauth_patch_error({"api_key": "sk-legacy-patch"})
    assert patch_resp is not None
    assert patch_resp.status_code == 400
    assert patch_resp.data["error"]["code"] == "oauth_only_required"


def test_migrate_legacy_account_pool_api_keys_command_dry_run_and_apply():
    from types import SimpleNamespace

    from agentcc.management.commands.migrate_legacy_account_pool_api_keys import (
        migrate_legacy_account_pool_records,
    )

    legacy_api_key = SimpleNamespace(
        gateway_account_id="acc_legacy_key",
        organization_id="org-1",
        owner_user_id="user-1",
        provider="openai",
        label="Legacy Key",
        auth_type="api_key",
        encrypted_credentials=_encrypt_payload({"api_key": "sk-old"}),
        deleted=False,
        save=MagicMock(),
    )
    legacy_empty_auth = SimpleNamespace(
        gateway_account_id="acc_legacy_empty",
        organization_id="org-1",
        owner_user_id="user-1",
        provider="anthropic",
        label="Empty Auth",
        auth_type="",
        encrypted_credentials=b"",
        deleted=False,
        save=MagicMock(),
    )
    valid_oauth = SimpleNamespace(
        gateway_account_id="acc_valid_oauth",
        organization_id="org-1",
        owner_user_id="user-1",
        provider="openai-codex",
        label="Valid OAuth",
        auth_type="oauth",
        encrypted_credentials=_encrypt_payload({"access_token": "tok-valid"}),
        deleted=False,
        save=MagicMock(),
    )

    records = [legacy_api_key, legacy_empty_auth, valid_oauth]
    with patch(
        "agentcc.management.commands.migrate_legacy_account_pool_api_keys.AgentccAccountPoolRecord.objects.filter",
        return_value=records,
    ):
        dry = migrate_legacy_account_pool_records(dry_run=True)
        assert dry["flagged_count"] == 2
        assert dry["removed_from_mirror"] == 0
        assert dry["removed_from_gateway"] == 0
        assert legacy_api_key.deleted is False
        assert legacy_empty_auth.deleted is False

        gw_client = MagicMock()
        gw_client.account_pools_request.return_value = (200, {"status": "deleted"})
        with patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.gateway_client.get_gateway_client",
            return_value=gw_client,
        ):
            applied = migrate_legacy_account_pool_records(dry_run=False)

    assert applied["flagged_count"] == 2
    assert applied["removed_from_mirror"] == 2
    assert applied["removed_from_gateway"] == 2
    assert legacy_api_key.deleted is True
    assert legacy_empty_auth.deleted is True
    assert valid_oauth.deleted is False
    assert gw_client.account_pools_request.call_count == 2


def test_migrate_legacy_account_pool_api_keys_cli_defaults_dry_run_and_keeps_failed_rows():
    import json
    from io import StringIO
    from types import SimpleNamespace

    from django.core.management import call_command
    from django.core.management.base import CommandError

    def _make_legacy_row(gw_id: str = "acc_legacy_key"):
        return SimpleNamespace(
            gateway_account_id=gw_id,
            organization_id="org-1",
            owner_user_id="user-1",
            provider="openai",
            label="Legacy Key",
            auth_type="api_key",
            encrypted_credentials=_encrypt_payload({"api_key": "sk-old"}),
            deleted=False,
            save=MagicMock(),
        )

    # 1. Default CLI (no --apply) must be report-only dry-run.
    row_default = _make_legacy_row()
    buf_default = StringIO()
    with patch(
        "agentcc.management.commands.migrate_legacy_account_pool_api_keys.AgentccAccountPoolRecord.objects.filter",
        return_value=[row_default],
    ):
        call_command("migrate_legacy_account_pool_api_keys", stdout=buf_default)
    summary_default = json.loads(buf_default.getvalue())
    assert summary_default["dry_run"] is True
    assert summary_default["flagged_count"] == 1
    assert summary_default["removed_from_mirror"] == 0
    assert row_default.deleted is False
    row_default.save.assert_not_called()

    # 2. --dry-run overrides --apply.
    row_override = _make_legacy_row()
    buf_override = StringIO()
    with patch(
        "agentcc.management.commands.migrate_legacy_account_pool_api_keys.AgentccAccountPoolRecord.objects.filter",
        return_value=[row_override],
    ):
        call_command(
            "migrate_legacy_account_pool_api_keys",
            "--apply",
            "--dry-run",
            stdout=buf_override,
        )
    assert json.loads(buf_override.getvalue())["dry_run"] is True
    assert row_override.deleted is False

    # 3. Gateway failure (500) must leave mirror row active and raise CommandError.
    row_fail = _make_legacy_row("acc_fail")
    failing_client = MagicMock()
    failing_client.account_pools_request.return_value = (500, {"error": "boom"})
    buf_fail = StringIO()
    with (
        patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.AgentccAccountPoolRecord.objects.filter",
            return_value=[row_fail],
        ),
        patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.gateway_client.get_gateway_client",
            return_value=failing_client,
        ),
        pytest.raises(CommandError, match="mirror rows were left active"),
    ):
        call_command("migrate_legacy_account_pool_api_keys", "--apply", stdout=buf_fail)
    fail_summary = json.loads(buf_fail.getvalue())
    assert fail_summary["removed_from_gateway"] == 0
    assert fail_summary["removed_from_mirror"] == 0
    assert len(fail_summary["gateway_errors"]) == 1
    assert row_fail.deleted is False
    row_fail.save.assert_not_called()

    # 4. Missing gateway client must leave mirror row active and raise CommandError.
    row_missing_client = _make_legacy_row("acc_no_client")
    with (
        patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.AgentccAccountPoolRecord.objects.filter",
            return_value=[row_missing_client],
        ),
        patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.gateway_client.get_gateway_client",
            return_value=None,
        ),
        pytest.raises(CommandError, match="gateway account pool"),
    ):
        call_command(
            "migrate_legacy_account_pool_api_keys", "--apply", stdout=StringIO()
        )
    assert row_missing_client.deleted is False

    # 5. --apply with gateway 200 soft-deletes mirror row cleanly.
    row_ok = _make_legacy_row("acc_ok")
    ok_client = MagicMock()
    ok_client.account_pools_request.return_value = (200, {"status": "deleted"})
    buf_ok = StringIO()
    with (
        patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.AgentccAccountPoolRecord.objects.filter",
            return_value=[row_ok],
        ),
        patch(
            "agentcc.management.commands.migrate_legacy_account_pool_api_keys.gateway_client.get_gateway_client",
            return_value=ok_client,
        ),
    ):
        call_command("migrate_legacy_account_pool_api_keys", "--apply", stdout=buf_ok)
    ok_summary = json.loads(buf_ok.getvalue())
    assert ok_summary["dry_run"] is False
    assert ok_summary["removed_from_gateway"] == 1
    assert ok_summary["removed_from_mirror"] == 1
    assert row_ok.deleted is True


@pytest.mark.parametrize(
    "role, level, pool_role",
    [
        ("Owner", 15, "owner"),
        ("Admin", 8, "admin"),
        ("Member", 3, "member"),
        ("Viewer", 1, "member"),
        # Stored by an older migration: a workspace admin is an org Member.
        ("workspace_admin", 8, "member"),
        ("workspace_admin", None, "member"),
        ("Admin", None, "admin"),
        ("Owner", None, "owner"),
    ],
)
def test_pool_role_follows_the_organization_level(role, level, pool_role):
    from accounts.models.organization_membership import OrganizationMembership
    from agentcc.views.account_pools import _pool_role

    membership = OrganizationMembership(role=role, level=level)

    assert _pool_role(membership.level_or_legacy) == pool_role


def test_pool_role_without_a_level_is_member():
    from agentcc.views.account_pools import _pool_role

    assert _pool_role(0) == "member"


def _caller_role(membership, *, organization_role="", legacy_org=False, rows=False):
    """The role _verified_caller_context sends for a real User whose active
    membership in the organization is ``membership`` (or none)."""
    import uuid

    from accounts.models.user import User
    from agentcc.views.account_pools import _proxy_headers, _verified_caller_context

    org = SimpleNamespace(id=uuid.uuid4())
    user = User(organization_role=organization_role)
    if legacy_org:
        user.organization_id = org.id
    request = SimpleNamespace(user=user)
    with (
        patch(f"{_VIEWS}.get_request_organization", return_value=org),
        patch.object(User, "get_membership", return_value=membership),
        patch(
            "accounts.models.user.OrganizationMembership._base_manager.filter"
        ) as any_rows,
    ):
        any_rows.return_value.exists.return_value = rows
        caller, err = _verified_caller_context(request)

    assert err is None
    headers = _proxy_headers(*caller)
    assert headers["X-User-Role"] == caller[2]
    assert headers["X-Account-Pool-Role"] == caller[2]
    return caller[2]


def test_caller_context_sends_member_for_an_org_level_workspace_admin():
    from accounts.models.organization_membership import OrganizationMembership

    membership = OrganizationMembership(role="workspace_admin", level=8)

    assert _caller_role(membership) == "member"


def test_caller_context_sends_admin_for_an_organization_admin():
    from accounts.models.organization_membership import OrganizationMembership

    membership = OrganizationMembership(role="Admin", level=8)

    assert _caller_role(membership) == "admin"


@pytest.mark.parametrize(
    "organization_role, pool_role",
    [("Owner", "owner"), ("Admin", "admin"), ("workspace_admin", "member")],
)
def test_caller_context_reads_a_legacy_account_role(organization_role, pool_role):
    """An account from before organization memberships (no membership row,
    its organization set on the user) keeps its organization role."""
    role = _caller_role(None, organization_role=organization_role, legacy_org=True)

    assert role == pool_role


def test_caller_context_gives_no_legacy_role_with_an_inactive_membership():
    role = _caller_role(None, organization_role="Owner", legacy_org=True, rows=True)

    assert role == "member"


@pytest.mark.parametrize("scope", [None, "", "  "])
def test_a_blank_scope_reaches_the_gateway_as_personal(scope):
    body = {
        "provider": "openai-codex",
        "auth_type": "oauth",
        "credentials": {"access_token": "tok"},
    }
    if scope is not None:
        body["scope"] = scope

    resp, gw, _ = _create(body, role="admin")

    assert resp.status_code == 201
    sent = gw.account_pools_request.call_args.kwargs["json_body"]
    assert sent["scope"] == "personal"


def test_oauth_start_with_a_blank_scope_reaches_the_gateway_as_personal():
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, {"authorize_url": "https://a"})
    start = factory.post("/s", {"provider": "codex", "scope": ""}, format="json")

    resp, _, _ = _call(AccountPoolsOAuthStartView, start, gw, role="admin")

    assert resp.status_code == 200
    sent = gw.account_pools_request.call_args.kwargs["json_body"]
    assert sent["scope"] == "personal"


def test_patch_with_a_blank_scope_keeps_the_stored_scope():
    """A blank scope on update is not a scope change: it reaches the gateway
    and the persisted record as sent, and both keep the stored scope."""
    gw = MagicMock()
    gw.account_pools_request.return_value = (200, {"account": {"id": "acc_1"}})
    req = factory.patch("/agentcc/account-pools/acc_1", {"scope": ""}, format="json")

    with patch(f"{_VIEWS}.update_persisted_account") as update_record:
        resp, _, _ = _call(
            AccountPoolsDetailView, req, gw, role="admin", account_id="acc_1"
        )

    assert resp.status_code == 200
    sent = gw.account_pools_request.call_args.kwargs["json_body"]
    assert sent["scope"] == ""
    update_record.assert_called_once_with("org-1", "acc_1", {"scope": ""})


def test_list_merges_persisted_and_gateway_oauth_client_configs_without_secrets():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "accounts": [],
            "oauth_client_configs": [
                {
                    "provider": "github-models",
                    "client_id": "gh-cid-1",
                    "has_secret": True,
                }
            ],
        },
    )
    req = factory.get("/agentcc/account-pools")
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            f"{_VIEWS}._verified_caller_context",
            return_value=(("org-1", "user-1", "owner"), None),
        ),
        patch(f"{_VIEWS}.gateway_client.get_gateway_client", return_value=gw),
        patch(f"{_VIEWS}.list_persisted_accounts", return_value=[]),
        patch(
            f"{_VIEWS}.list_persisted_oauth_client_configs",
            return_value=[
                {
                    "provider": "google-oauth",
                    "client_id": "g-cid-1",
                    "redirect_uri": "",
                    "configured": True,
                    "has_secret": True,
                }
            ],
        ),
        patch(f"{_VIEWS}.rehydrate_org_accounts_to_gateway"),
        patch(f"{_VIEWS}.rehydrate_oauth_configs_to_gateway"),
        patch(f"{_VIEWS}.rehydrate_org_policy_to_gateway"),
    ):
        resp = AccountPoolsCollectionView.as_view()(req)
    assert resp.status_code == 200
    configs = {c["provider"]: c for c in resp.data["oauth_client_configs"]}
    assert configs["google-oauth"]["client_id"] == "g-cid-1"
    assert configs["github-models"]["client_id"] == "gh-cid-1"
    assert "client_secret" not in configs["google-oauth"]


def test_oauth_start_strips_raw_invalid_input_prefix():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        400,
        {"error": {"message": "invalid input: unsupported scope requested"}},
    )
    req = factory.post("/s", {"provider": "google-oauth"}, format="json")
    resp, _, _ = _call(AccountPoolsOAuthStartView, req, gw)
    assert resp.status_code == 400
    assert "invalid input:" not in resp.data["error"]["message"].lower()
    assert resp.data["error"]["message"] == "Unsupported scope requested"


def test_oauth_exchange_maps_expired_state_and_strips_raw_invalid_input():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        400,
        {
            "error": {
                "code": "invalid_oauth_state",
                "message": "invalid input: state expired",
            }
        },
    )
    req = factory.post(
        "/e",
        {"provider": "google-oauth", "code": "c1", "state": "s1"},
        format="json",
    )
    resp, _, _ = _call(AccountPoolOAuthExchangeView, req, gw)
    assert resp.status_code == 400
    assert resp.data["error"]["code"] == "invalid_oauth_state"
    assert "invalid input:" not in resp.data["error"]["message"].lower()
    assert "Connect OAuth Account" in resp.data["error"]["message"]


@pytest.mark.django_db
def test_list_persisted_oauth_client_configs_reads_db_secret_free(organization):
    persistence.AgentccAccountPoolOAuthConfig.objects.create(
        organization=organization,
        provider="GitHub",
        client_id=" gh-client ",
        encrypted_client_secret=b"ciphertext",
        redirect_uri="http://localhost:3031/dashboard/gateway/accounts",
    )
    persistence.AgentccAccountPoolOAuthConfig.objects.create(
        organization=organization,
        provider="xai",
        client_id="xai-client",
        deleted=True,
    )

    configs = persistence.list_persisted_oauth_client_configs(organization.id)

    assert configs == [
        {
            "provider": "github",
            "client_id": "gh-client",
            "redirect_uri": "http://localhost:3031/dashboard/gateway/accounts",
            "configured": True,
            "has_secret": True,
        }
    ]


def test_claude_oauth_start_allows_workspace_pool_without_codex_policy_and_omits_redirect_uri():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "authorization_url": "https://claude.ai/oauth/authorize?state=st-claude-1",
            "state": "st-claude-1",
            "needs_manual_callback": True,
            "redirect_uri": "https://platform.claude.com/oauth/code/callback",
        },
    )
    req = factory.post(
        "/agentcc/account-pools/oauth/start",
        {"provider": "anthropic-oauth", "scope": "workspace_pool"},
        format="json",
    )
    resp, _, _ = _call(
        AccountPoolsOAuthStartView,
        req,
        gw,
        policy={"allow_shared_codex_subscriptions": False},
    )
    assert resp.status_code == 200
    sent_body = gw.account_pools_request.call_args.kwargs["json_body"]
    assert sent_body["provider"] == "anthropic-oauth"
    assert sent_body["scope"] == "workspace_pool"
    assert "redirect_uri" not in sent_body
    assert (
        resp.data["authorization_url"]
        == "https://claude.ai/oauth/authorize?state=st-claude-1"
    )
    assert resp.data["state"] == "st-claude-1"
    assert resp.data["needs_manual_callback"] is True
    assert (
        resp.data["redirect_uri"] == "https://platform.claude.com/oauth/code/callback"
    )
    assert OAUTH_COOKIE_NAME in resp.cookies


@pytest.mark.django_db
def test_claude_oauth_exchange_persists_provider_scope_encrypted_creds_and_strips_response(
    organization,
):
    from agentcc.models.account_pool import AgentccAccountPoolRecord

    claude_creds = {
        "access_token": "sk-ant-oat01-secret",
        "refresh_token": "sk-ant-ort01-secret",
        "token_url": "https://platform.claude.com/v1/oauth/token",
        "client_id": "claude-public-client-id",
        "expires_at": "2026-12-22T00:00:00Z",
    }
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "provider": "anthropic-oauth",
            "state": "st-claude-2",
            "account": {
                "id": "acc_claude_ws_1",
                "provider": "anthropic",
                "oauth_provider": "anthropic-oauth",
                "label": "Team Claude",
                "auth_type": "oauth",
                "scope": "workspace_pool",
            },
            "credentials": dict(claude_creds),
        },
    )
    req = factory.post(
        "/agentcc/account-pools/oauth/exchange",
        {"code": "auth-code-1", "state": "st-claude-2"},
        format="json",
    )
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            f"{_VIEWS}._verified_caller_context",
            return_value=((str(organization.id), "user-1", "owner"), None),
        ),
        patch(f"{_VIEWS}.gateway_client.get_gateway_client", return_value=gw),
        patch(f"{_VIEWS}.get_persisted_pool_policy", return_value={}),
    ):
        resp = AccountPoolOAuthExchangeView.as_view()(req)

    assert resp.status_code == 200
    assert "credentials" not in resp.data
    assert "credentials" not in (resp.data.get("account") or {})
    assert gw.account_pools_request.call_args.kwargs["json_body"] == {
        "code": "auth-code-1",
        "state": "st-claude-2",
    }

    rec = AgentccAccountPoolRecord.objects.get(
        organization_id=organization.id, gateway_account_id="acc_claude_ws_1"
    )
    assert rec.provider == "anthropic"
    assert rec.oauth_provider == "anthropic-oauth"
    assert rec.scope == "workspace_pool"
    assert _decrypt_payload(rec.encrypted_credentials) == claude_creds


def test_claude_oauth_exchange_fallback_uses_body_provider_not_codex():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "provider": "anthropic-oauth",
            "account": {
                "id": "acc_claude_fallback_1",
                "provider": "anthropic",
                "scope": "workspace_pool",
            },
            "credentials": {"access_token": "sk-ant-oat01-fb"},
        },
    )
    req = factory.post(
        "/agentcc/account-pools/oauth/exchange",
        {
            "callback_url": "https://platform.claude.com/oauth/code/callback?code=c1&state=s1",
            "state": "s1",
        },
        format="json",
    )
    resp, _, persist_record = _call(AccountPoolOAuthExchangeView, req, gw)

    assert resp.status_code == 200
    assert gw.account_pools_request.call_args.kwargs["json_body"] == {
        "callback_url": "https://platform.claude.com/oauth/code/callback?code=c1&state=s1",
        "state": "s1",
    }
    persist_record.assert_called_once()
    assert persist_record.call_args.kwargs["provider"] == "anthropic"
    assert persist_record.call_args.kwargs["oauth_provider"] == "anthropic-oauth"
    assert persist_record.call_args.kwargs["oauth_provider"] != "openai-codex"


def test_claude_oauth_refresh_persists_refreshed_credentials_and_strips_response():
    refreshed_creds = {
        "access_token": "sk-ant-oat01-refreshed",
        "refresh_token": "sk-ant-ort01-refreshed",
        "token_url": "https://platform.claude.com/v1/oauth/token",
        "client_id": "claude-public-client-id",
        "expires_at": "2026-12-23T00:00:00Z",
    }
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "account": {
                "id": "acc_claude_1",
                "provider": "anthropic",
                "oauth_provider": "anthropic-oauth",
                "credentials": dict(refreshed_creds),
            },
        },
    )
    req = factory.post(
        "/agentcc/account-pools/acc_claude_1/oauth/refresh", {}, format="json"
    )
    with patch(f"{_VIEWS}.update_persisted_account") as upd:
        resp, _, _ = _call(
            AccountPoolsOAuthRefreshView, req, gw, account_id="acc_claude_1"
        )

    assert resp.status_code == 200
    assert "credentials" not in resp.data
    assert "credentials" not in (resp.data.get("account") or {})
    upd.assert_called_once_with(
        "org-1",
        "acc_claude_1",
        {"credentials": refreshed_creds},
    )


def test_device_flow_oauth_start_passes_flow_and_base_url_and_returns_device_payload():
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "flow": "device_code",
            "provider": "github-models",
            "state": "st-dev-1",
            "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "verification_uri_complete": "https://github.com/login/device?user_code=ABCD-1234",
            "interval": 5,
        },
    )
    req = factory.post(
        "/agentcc/account-pools/oauth/start",
        {
            "provider": "github-models",
            "flow": "device_code",
            "scope": "workspace_pool",
            "base_url": "https://models.inference.ai.azure.com",
        },
        format="json",
    )
    resp, _, _ = _call(AccountPoolsOAuthStartView, req, gw)

    assert resp.status_code == 200
    sent_body = gw.account_pools_request.call_args.kwargs["json_body"]
    assert sent_body["flow"] == "device_code"
    assert sent_body["base_url"] == "https://models.inference.ai.azure.com"
    assert sent_body["scope"] == "workspace_pool"
    assert resp.data["flow"] == "device_code"
    assert resp.data["user_code"] == "ABCD-1234"
    assert resp.data["verification_uri"] == "https://github.com/login/device"
    assert (
        resp.data["verification_uri_complete"]
        == "https://github.com/login/device?user_code=ABCD-1234"
    )
    assert resp.data["interval"] == 5
    assert resp.data["state"] == "st-dev-1"
    assert OAUTH_COOKIE_NAME in resp.cookies


@pytest.mark.parametrize("pending_status", ["authorization_pending", "slow_down"])
def test_device_flow_oauth_exchange_202_does_not_persist_account(pending_status):
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        202,
        {
            "status": pending_status,
            "pending": True,
            "state": "st-dev-2",
            "interval": 10 if pending_status == "slow_down" else 5,
        },
    )
    req = factory.post(
        "/agentcc/account-pools/oauth/exchange",
        {"state": "st-dev-2", "provider": "github-models"},
        format="json",
    )
    resp, _, persist_record = _call(AccountPoolOAuthExchangeView, req, gw)

    assert resp.status_code == 202
    assert resp.data["status"] == pending_status
    assert resp.data["pending"] is True
    assert resp.data["state"] == "st-dev-2"
    persist_record.assert_not_called()


@pytest.mark.django_db
def test_device_flow_oauth_exchange_200_persists_base_url_and_strips_credentials(
    organization,
):
    from agentcc.models.account_pool import AgentccAccountPoolRecord

    creds = {
        "access_token": "ghu_device_secret",
        "refresh_token": "ghr_device_secret",
        "resource_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    }
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "provider": "github-models",
            "state": "st-dev-3",
            "account": {
                "id": "acc_dev_gh_1",
                "provider": "github",
                "oauth_provider": "github-models",
                "label": "Team GitHub Models",
                "auth_type": "oauth",
                "scope": "workspace_pool",
                "base_url": "https://models.inference.ai.azure.com",
            },
            "credentials": dict(creds),
        },
    )
    req = factory.post(
        "/agentcc/account-pools/oauth/exchange",
        {"state": "st-dev-3", "provider": "github-models"},
        format="json",
    )
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            f"{_VIEWS}._verified_caller_context",
            return_value=((str(organization.id), "user-1", "owner"), None),
        ),
        patch(f"{_VIEWS}.gateway_client.get_gateway_client", return_value=gw),
        patch(f"{_VIEWS}.get_persisted_pool_policy", return_value={}),
    ):
        resp = AccountPoolOAuthExchangeView.as_view()(req)

    assert resp.status_code == 200
    assert "credentials" not in resp.data
    assert "credentials" not in (resp.data.get("account") or {})
    rec = AgentccAccountPoolRecord.objects.get(
        organization_id=organization.id, gateway_account_id="acc_dev_gh_1"
    )
    assert rec.provider == "github"
    assert rec.oauth_provider == "github-models"
    assert rec.base_url == "https://models.inference.ai.azure.com"
    assert _decrypt_payload(rec.encrypted_credentials) == creds


@pytest.mark.parametrize(
    "error_code, expected_fragment",
    [
        ("oauth_expired_token", "device sign-in code expired"),
        ("oauth_access_denied", "Authorization was cancelled"),
    ],
)
def test_oauth_exchange_translates_device_flow_errors(error_code, expected_fragment):
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        400,
        {"error": {"code": error_code, "message": "raw provider error"}},
    )
    req = factory.post(
        "/agentcc/account-pools/oauth/exchange",
        {"provider": "github-models", "state": "st-err-1"},
        format="json",
    )
    resp, _, _ = _call(AccountPoolOAuthExchangeView, req, gw)

    assert resp.status_code == 400
    assert resp.data["error"]["code"] == error_code
    assert expected_fragment in resp.data["error"]["message"]


def test_rehydrate_preserves_base_url_and_credentials_resource_url():
    creds = {
        "access_token": "tok-qwen",
        "refresh_token": "rt-qwen",
        "resource_url": "https://portal.qwen.ai/v1",
    }
    rec = SimpleNamespace(
        gateway_account_id="acc_qwen_1",
        provider="qwen",
        label="Team Qwen",
        auth_type="oauth",
        scope="workspace_pool",
        owner_user_id="user-1",
        base_url="https://custom.azure.example/openai/v1",
        models_list=[],
        user_models=[],
        discovered_models=[],
        models_verified=False,
        paused=False,
        oauth_provider="qwen-oauth",
        priority=1,
        weight=1,
        daily_token_cap=0,
        monthly_usd_cap=0.0,
        encrypted_credentials=_encrypt_payload(creds),
    )
    client = MagicMock()
    client.account_pools_request.return_value = (201, {})
    with patch.object(
        persistence.AgentccAccountPoolRecord.objects, "filter", return_value=[rec]
    ):
        count = persistence.rehydrate_org_accounts_to_gateway(
            client, "org-1", {"X-Org-ID": "org-1"}, existing_ids=[]
        )

    assert count == 1
    sent = client.account_pools_request.call_args.kwargs["json_body"]
    assert sent["base_url"] == "https://custom.azure.example/openai/v1"
    assert sent["credentials"]["resource_url"] == "https://portal.qwen.ai/v1"


@pytest.mark.django_db
def test_oauth_exchange_persists_oauth_scopes_and_rehydrates_and_exports_them(
    organization,
):
    from agentcc.models.account_pool import AgentccAccountPoolRecord

    scopes = ["read:user", "models:read"]
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "provider": "github-models",
            "state": "st-scopes-ex",
            "account": {
                "id": "acc_scopes_exchange_1",
                "provider": "github",
                "oauth_provider": "github-models",
                "label": "GitHub Scopes",
                "auth_type": "oauth",
                "scope": "workspace_pool",
                "oauth_scopes": scopes,
            },
            "credentials": {
                "access_token": "ghu_scope_tok",
                "refresh_token": "ghr_scope_tok",
            },
        },
    )
    req = factory.post(
        "/agentcc/account-pools/oauth/exchange",
        {"state": "st-scopes-ex", "code": "code-scopes", "provider": "github-models"},
        format="json",
    )
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            f"{_VIEWS}._verified_caller_context",
            return_value=((str(organization.id), "user-1", "owner"), None),
        ),
        patch(f"{_VIEWS}.gateway_client.get_gateway_client", return_value=gw),
        patch(f"{_VIEWS}.get_persisted_pool_policy", return_value={}),
    ):
        resp = AccountPoolOAuthExchangeView.as_view()(req)

    assert resp.status_code == 200
    rec = AgentccAccountPoolRecord.objects.get(
        organization_id=organization.id,
        gateway_account_id="acc_scopes_exchange_1",
    )
    assert rec.oauth_scopes == scopes

    rehydrate_client = MagicMock()
    rehydrate_client.account_pools_request.return_value = (201, {})
    count = persistence.rehydrate_org_accounts_to_gateway(
        rehydrate_client, organization.id, {"X-Org-ID": str(organization.id)}
    )
    assert count == 1
    rehydrate_body = rehydrate_client.account_pools_request.call_args.kwargs[
        "json_body"
    ]
    assert rehydrate_body["oauth_scopes"] == scopes

    exported = persistence.export_internal_rehydration_state()
    exported_rows = [
        row
        for row in exported["accounts"]
        if row["workspace_id"] == str(organization.id)
        and row["account"]["id"] == "acc_scopes_exchange_1"
    ]
    assert len(exported_rows) == 1
    assert exported_rows[0]["account"]["oauth_scopes"] == scopes


@pytest.mark.django_db
def test_oauth_callback_persists_oauth_scopes(organization):
    from agentcc.models.account_pool import AgentccAccountPoolRecord

    scopes = ["read:user", "models:read"]
    gw = MagicMock()
    gw.account_pools_request.return_value = (
        200,
        {
            "provider": "github-models",
            "account": {
                "id": "acc_scopes_callback_1",
                "provider": "github",
                "oauth_provider": "github-models",
                "label": "GitHub Callback Scopes",
                "auth_type": "oauth",
                "scope": "personal",
                "oauth_scopes": scopes,
            },
            "credentials": {
                "access_token": "ghu_cb_tok",
                "refresh_token": "ghr_cb_tok",
            },
        },
    )
    req = factory.get(
        "/agentcc/account-pools/oauth/callback?code=cb-code&state=cb-state"
    )
    force_authenticate(req, user=_fake_user())
    with (
        patch(
            f"{_VIEWS}._verified_caller_context",
            return_value=((str(organization.id), "user-1", "owner"), None),
        ),
        patch(f"{_VIEWS}.gateway_client.get_gateway_client", return_value=gw),
    ):
        resp = AccountPoolsOAuthCallbackView.as_view()(req)

    assert resp.status_code == 200
    rec = AgentccAccountPoolRecord.objects.get(
        organization_id=organization.id,
        gateway_account_id="acc_scopes_callback_1",
    )
    assert rec.oauth_scopes == scopes

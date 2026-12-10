"""Unit tests for Usage & Logs Attribution Analytics:

1. Connected Accounts Analytics (`GET /agentcc/account-pools/analytics[/]`)
2. Gateway Request Logs `account_pool_id` filter (`GET /agentcc/request-logs/?account_pool_id=...`)
3. Live MCP Connectors Analytics (`GET /agentcc/mcp/analytics[/]` &
   `GET /agentcc/gateways/<gateway_id>/mcp-analytics[/]`)
4. MCP Tool Calls filtering (`GET /agentcc/mcp/tool-calls/?connector_id=&server_id=&api_key_id=&user_id=`)
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db.models import Q
from django.urls import resolve
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.serializers.request_log import AgentccRequestLogQuerySerializer
from agentcc.services.gateway_client import GatewayClientError
from agentcc.views.account_pool_analytics import AccountPoolsAnalyticsView
from agentcc.views.mcp_analytics import MCPAnalyticsView
from agentcc.views.mcp_tool_calls import MCPToolCallListView
from agentcc.views.request_log import AgentccRequestLogViewSet
from tfc.constants.levels import Level

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Lightweight in-memory QuerySet stand-in for zero-DB unit tests
# ---------------------------------------------------------------------------


def _matches_q(row, q_obj):
    if isinstance(q_obj, tuple):
        key, val = q_obj
        return _matches_lookup(row, key, val)
    results = [_matches_q(row, child) for child in q_obj.children]
    matched = any(results) if q_obj.connector == Q.OR else all(results)
    return (not matched) if q_obj.negated else matched


def _matches_lookup(row, key, val):
    if key == "organization":
        org = row.get("organization")
        if org is not None:
            return str(getattr(org, "id", org)) == str(getattr(val, "id", val))
        return str(row.get("organization_id")) == str(getattr(val, "id", val))
    if key == "organization_id":
        return str(row.get("organization_id")) == str(val)
    if key.endswith("__gte"):
        field = key[:-5]
        v = row.get(field)
        return v is not None and v >= val
    if key.endswith("__lte"):
        field = key[:-5]
        v = row.get(field)
        return v is not None and v <= val
    if key.endswith("__isnull"):
        field = key[:-8]
        return (row.get(field) is None) is bool(val)
    if key.endswith("__in"):
        field = key[:-4]
        if "__" in field:
            top, sub = field.split("__", 1)
            container = row.get(top)
            return isinstance(container, dict) and container.get(sub) in val
        return row.get(field) in val
    if key.endswith("__contains"):
        field = key[:-10]
        container = row.get(field)
        if isinstance(container, dict) and isinstance(val, dict):
            return all(container.get(k) == v for k, v in val.items())
        return False
    return row.get(key) == val


class _FakeQuerySet:
    """In-memory QuerySet supporting .filter(), .values(), .order_by(), iteration."""

    def __init__(self, rows):
        self._rows = list(rows)

    def filter(self, *args, **kwargs):
        out = []
        for row in self._rows:
            ok = True
            for q in args:
                if not _matches_q(row, q):
                    ok = False
                    break
            if ok:
                for k, v in kwargs.items():
                    if not _matches_lookup(row, k, v):
                        ok = False
                        break
            if ok:
                out.append(row)
        return _FakeQuerySet(out)

    def values(self, *fields):
        if not fields:
            return list(self._rows)
        return [{f: r.get(f) for f in fields} for r in self._rows]

    def order_by(self, *fields):
        return _FakeQuerySet(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def __len__(self):
        return len(self._rows)


# ---------------------------------------------------------------------------
# Request / Auth Helpers
# ---------------------------------------------------------------------------


def _make_user(*, pk="user-1", level=Level.ADMIN, authenticated=True):
    return SimpleNamespace(
        pk=pk,
        id=pk,
        is_authenticated=authenticated,
        is_active=True,
        get_membership_level=lambda org: level,
    )


def _make_request(
    path,
    *,
    org_id="org-1",
    ws_org_id="org-1",
    user_level=Level.ADMIN,
    authenticated=True,
):
    factory = APIRequestFactory()
    req = factory.get(path)
    req.organization = SimpleNamespace(id=org_id) if org_id is not None else None
    req.workspace = (
        SimpleNamespace(id="ws-1", organization_id=ws_org_id)
        if ws_org_id is not None
        else None
    )
    if authenticated:
        force_authenticate(request=req, user=_make_user(level=user_level))
    return req


def _dispatch_account_pools(request):
    match = resolve(request.path_info, urlconf="agentcc.urls_account_pools")
    return match.func(request, *match.args, **match.kwargs)


def _dispatch_mcp(request):
    match = resolve(request.path_info, urlconf="agentcc.urls_mcp_toolcalls")
    return match.func(request, *match.args, **match.kwargs)


# ===========================================================================
# 1. URL Routing Resolution Tests
# ===========================================================================


@pytest.mark.parametrize(
    "path, urlconf, expected_view",
    [
        ("/account-pools/analytics", "agentcc.urls_account_pools", AccountPoolsAnalyticsView),
        ("/account-pools/analytics/", "agentcc.urls_account_pools", AccountPoolsAnalyticsView),
        ("/mcp/analytics", "agentcc.urls_mcp_toolcalls", MCPAnalyticsView),
        ("/mcp/analytics/", "agentcc.urls_mcp_toolcalls", MCPAnalyticsView),
        ("/gateways/gw-1/mcp-analytics", "agentcc.urls_mcp_toolcalls", MCPAnalyticsView),
        ("/gateways/gw-1/mcp-analytics/", "agentcc.urls_mcp_toolcalls", MCPAnalyticsView),
    ],
)
def test_attribution_routes_resolve_cleanly(path, urlconf, expected_view):
    match = resolve(path, urlconf=urlconf)
    assert match.func.view_class is expected_view


# ===========================================================================
# 2. Connected Accounts Usage & Attribution Analytics
# ===========================================================================


def _sample_request_logs(now):
    return [
        # Org 1 — Workspace OpenAI account, Alice, Prod CI Key, 200 OK with cache hit
        {
            "id": "log-1",
            "organization_id": "org-1",
            "deleted": False,
            "started_at": now - timedelta(hours=2),
            "created_at": now - timedelta(hours=2),
            "provider": "openai",
            "model": "gpt-6.2-astra",
            "resolved_model": "gpt-6.2-astra",
            "api_key_id": "k1",
            "user_id": "u1",
            "end_user": None,
            "status_code": 200,
            "is_error": False,
            "total_tokens": 10000,
            "cached_tokens": 2500,
            "cost": Decimal("0.10"),
            "latency_ms": 400,
            "metadata": {
                "account_pool_id": "acc_1",
                "account_pool_scope": "workspace",
            },
        },
        # Org 1 — Same account, Bob (via end_user), Key k2, 500 error
        {
            "id": "log-2",
            "organization_id": "org-1",
            "deleted": False,
            "started_at": now - timedelta(hours=1),
            "created_at": now - timedelta(hours=1),
            "provider": "openai",
            "model": "gpt-6.2-astra",
            "resolved_model": "gpt-6.2-astra",
            "api_key_id": "k2",
            "user_id": "",
            "end_user": "u2",
            "status_code": 500,
            "is_error": True,
            "total_tokens": 2000,
            "cached_tokens": 500,
            "cost": Decimal("0.02"),
            "latency_ms": 600,
            "metadata": {
                "account_pool_id": "acc_1",
                "account_pool_scope": "workspace",
            },
        },
        # Org 1 — Personal Anthropic account, Alice, Key k1, 3 days ago (outside 24h, inside 7d)
        {
            "id": "log-3",
            "organization_id": "org-1",
            "deleted": False,
            "started_at": now - timedelta(days=3),
            "created_at": now - timedelta(days=3),
            "provider": "anthropic",
            "model": "claude-opus-5-5",
            "resolved_model": "claude-opus-5-5",
            "api_key_id": "k1",
            "user_id": "u1",
            "end_user": None,
            "status_code": 200,
            "is_error": False,
            "total_tokens": 4000,
            "cached_tokens": 1000,
            "cost": Decimal("0.05"),
            "latency_ms": 200,
            "metadata": {
                "account_pool_id": "acc_2",
                "account_pool_scope": "personal",
            },
        },
        # Org 1 — Non-pool regular request (no account_pool_id) -> must be excluded
        {
            "id": "log-non-pool",
            "organization_id": "org-1",
            "deleted": False,
            "started_at": now - timedelta(hours=1),
            "created_at": now - timedelta(hours=1),
            "provider": "openai",
            "model": "gpt-6.2-astra",
            "resolved_model": "gpt-6.2-astra",
            "api_key_id": "k1",
            "user_id": "u1",
            "end_user": None,
            "status_code": 200,
            "is_error": False,
            "total_tokens": 99999,
            "cached_tokens": 0,
            "cost": Decimal("9.99"),
            "latency_ms": 100,
            "metadata": {},
        },
        # Org 2 — Cross-org row -> must NEVER leak to org-1
        {
            "id": "log-other-org",
            "organization_id": "org-2",
            "deleted": False,
            "started_at": now - timedelta(hours=1),
            "created_at": now - timedelta(hours=1),
            "provider": "openai",
            "model": "gpt-6.2-astra",
            "resolved_model": "gpt-6.2-astra",
            "api_key_id": "k-secret",
            "user_id": "u-secret",
            "end_user": None,
            "status_code": 200,
            "is_error": False,
            "total_tokens": 50000,
            "cached_tokens": 0,
            "cost": Decimal("5.00"),
            "latency_ms": 100,
            "metadata": {
                "account_pool_id": "acc_secret",
                "account_pool_scope": "workspace",
            },
        },
    ]


def test_account_pools_analytics_empty_state():
    req = _make_request("/account-pools/analytics")
    with (
        patch(
            "agentcc.views.account_pool_analytics.AgentccRequestLog.no_workspace_objects",
            _FakeQuerySet([]),
        ),
        patch(
            "agentcc.views.account_pool_analytics._fetch_account_pool_metadata",
            return_value={},
        ),
        patch("agentcc.views.account_pool_analytics.resolve_api_keys", return_value={}),
        patch("agentcc.views.account_pool_analytics.resolve_users", return_value={}),
    ):
        resp = _dispatch_account_pools(req)

    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    data = resp.data
    assert data["source"] == "live"
    assert data["range"] == "7d"
    assert data["scope"] == "all"
    assert data["summary"] == {
        "total_requests": 0,
        "total_tokens": 0,
        "cached_tokens": 0,
        "cache_hit_rate": 0.0,
        "total_cost_usd": 0.0,
        "error_count": 0,
        "error_rate": 0.0,
        "avg_latency_ms": 0.0,
        "unique_users": 0,
        "unique_api_keys": 0,
        "active_accounts": 0,
    }
    assert data["by_account"] == []
    assert data["by_user"] == []
    assert data["by_api_key"] == []
    assert data["recent_logs"] == []


def test_account_pools_analytics_aggregation_enrichment_and_org_isolation():
    now = timezone.now()
    logs = _sample_request_logs(now)
    pool_meta = {
        "acc_1": {"label": "OpenAI Primary", "provider": "openai", "scope": "workspace"},
        "acc_2": {"label": "Alice Claude", "provider": "anthropic", "scope": "personal"},
    }
    keys_map = {
        "k1": {"key_name": "Prod CI Key", "key_prefix": "fi_gw_prod"},
        "k2": {"key_name": "Staging Key", "key_prefix": "fi_gw_stg"},
    }
    users_map = {
        "u1": {"email": "alice@example.com", "display_name": "Alice"},
    }

    req = _make_request("/account-pools/analytics/?range=7d&scope=all")
    with (
        patch(
            "agentcc.views.account_pool_analytics.AgentccRequestLog.no_workspace_objects",
            _FakeQuerySet(logs),
        ),
        patch(
            "agentcc.views.account_pool_analytics._fetch_account_pool_metadata",
            return_value=pool_meta,
        ),
        patch(
            "agentcc.views.account_pool_analytics.resolve_api_keys",
            return_value=keys_map,
        ),
        patch(
            "agentcc.views.account_pool_analytics.resolve_users",
            return_value=users_map,
        ),
    ):
        resp = _dispatch_account_pools(req)

    assert resp.status_code == 200
    data = resp.data
    assert data["source"] == "live"
    assert data["summary"] == {
        "total_requests": 3,
        "total_tokens": 16000,
        "cached_tokens": 4000,
        "cache_hit_rate": 25.0,
        "total_cost_usd": 0.17,
        "error_count": 1,
        "error_rate": 33.33,
        "avg_latency_ms": 400.0,
        "unique_users": 2,
        "unique_api_keys": 2,
        "active_accounts": 2,
    }

    # by_account: acc_1 (2 reqs) first, acc_2 (1 req) second; acc_secret excluded
    assert [a["account_pool_id"] for a in data["by_account"]] == ["acc_1", "acc_2"]
    acc1 = data["by_account"][0]
    assert acc1["label"] == "OpenAI Primary"
    assert acc1["provider"] == "openai"
    assert acc1["scope"] == "workspace"
    assert acc1["requests"] == 2
    assert acc1["tokens"] == 12000
    assert acc1["cached_tokens"] == 3000
    assert acc1["cache_hit_rate"] == 25.0
    assert acc1["cost_usd"] == 0.12
    assert acc1["errors"] == 1
    assert acc1["error_rate"] == 50.0
    assert acc1["avg_latency_ms"] == 500.0
    assert acc1["unique_users"] == 2
    assert acc1["unique_api_keys"] == 2

    # by_user: u1 enriched from User, u2 falls back to raw end_user string
    assert [u["user_id"] for u in data["by_user"]] == ["u1", "u2"]
    assert data["by_user"][0]["email"] == "alice@example.com"
    assert data["by_user"][0]["display_name"] == "Alice"
    assert data["by_user"][1]["display_name"] == "u2"
    assert data["by_user"][1]["email"] == ""

    # by_api_key
    assert [k["api_key_id"] for k in data["by_api_key"]] == ["k1", "k2"]
    assert data["by_api_key"][0]["key_name"] == "Prod CI Key"
    assert data["by_api_key"][0]["key_prefix"] == "fi_gw_prod"

    # recent_logs sorted newest first (log-2 -> log-1 -> log-3)
    assert [r["id"] for r in data["recent_logs"]] == ["log-2", "log-1", "log-3"]
    assert data["recent_logs"][1]["api_key_name"] == "Prod CI Key"
    assert data["recent_logs"][1]["user_email"] == "alice@example.com"


def test_account_pools_analytics_filters_and_validation():
    now = timezone.now()
    logs = _sample_request_logs(now)

    def _call(qs):
        req = _make_request(f"/account-pools/analytics?{qs}")
        with (
            patch(
                "agentcc.views.account_pool_analytics.AgentccRequestLog.no_workspace_objects",
                _FakeQuerySet(logs),
            ),
            patch(
                "agentcc.views.account_pool_analytics.gateway_client.get_gateway_client",
                side_effect=GatewayClientError("gateway unreachable", status_code=503),
            ),
            patch("agentcc.views.account_pool_analytics.resolve_api_keys", return_value={}),
            patch("agentcc.views.account_pool_analytics.resolve_users", return_value={}),
        ):
            return _dispatch_account_pools(req)

    # 24h excludes log-3 (3 days ago), gracefully handles unreachable gateway
    r24 = _call("range=24h")
    assert r24.status_code == 200
    assert r24.data["summary"]["total_requests"] == 2
    assert r24.data["by_account"][0]["label"] == "acc_1"

    # scope=personal keeps only log-3
    r_personal = _call("range=7d&scope=personal")
    assert r_personal.status_code == 200
    assert r_personal.data["summary"]["total_requests"] == 1
    assert r_personal.data["by_account"][0]["account_pool_id"] == "acc_2"

    # account_pool_id + api_key_id + user_id filters
    r_acc = _call("account_pool_id=acc_1&api_key_id=k2&user_id=u2")
    assert r_acc.status_code == 200
    assert r_acc.data["summary"]["total_requests"] == 1
    assert r_acc.data["recent_logs"][0]["id"] == "log-2"

    # Invalid range & scope return 400
    assert _call("range=999d").status_code == 400
    assert _call("scope=global").status_code == 400


def test_account_pools_analytics_auth_and_membership_refusals():
    # Unauthenticated -> 401
    req_anon = _make_request("/account-pools/analytics", authenticated=False)
    assert _dispatch_account_pools(req_anon).status_code == 401

    # Non-member -> 403
    req_non_member = _make_request("/account-pools/analytics", user_level=None)
    assert _dispatch_account_pools(req_non_member).status_code == 403

    # Missing org -> 400
    req_no_org = _make_request("/account-pools/analytics", org_id=None, ws_org_id=None)
    assert _dispatch_account_pools(req_no_org).status_code == 400

    # Workspace/org mismatch -> 400
    req_mismatch = _make_request("/account-pools/analytics", org_id="org-1", ws_org_id="org-2")
    assert _dispatch_account_pools(req_mismatch).status_code == 400


# ===========================================================================
# 3. Gateway Request Logs `account_pool_id` Filter
# ===========================================================================


def test_request_log_query_serializer_accepts_account_pool_id():
    ser = AgentccRequestLogQuerySerializer(data={"account_pool_id": "acc_1,acc_2"})
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["account_pool_id"] == "acc_1,acc_2"


@pytest.mark.parametrize("vendor", ["postgresql", "sqlite"])
def test_request_log_viewset_filters_by_account_pool_id(vendor):
    rows = [
        {"id": "1", "metadata": {"account_pool_id": "acc_1"}},
        {"id": "2", "metadata": {"account_pool_id": "acc_2"}},
        {"id": "3", "metadata": {}},
    ]
    req = _make_request("/request-logs/?account_pool_id=acc_1")
    view = AgentccRequestLogViewSet()
    view.request = Request(req)

    with patch("agentcc.views.request_log.connection") as mock_conn:
        mock_conn.vendor = vendor
        filtered = list(view._apply_filters(_FakeQuerySet(rows)))

    assert [r["id"] for r in filtered] == ["1"]


# ===========================================================================
# 4. MCP Connectors Real Live Analytics
# ===========================================================================


def _sample_tool_calls(now):
    return [
        # Org 1 — Slack (workspace), success, 80ms, Alice, k1, gw-1, BYO
        {
            "id": 101,
            "organization_id": "org-1",
            "started_at": now - timedelta(hours=3),
            "ts_ms": int((now - timedelta(hours=3)).timestamp() * 1000),
            "server_id": "slack",
            "virtual_server_id": "gw-1",
            "tool": "slack_post_message",
            "api_key_id": "k1",
            "user_id": "u1",
            "client_id": "cursor",
            "billing_mode": "byo",
            "credential_type": "api_key",
            "billed_cost_micros": 150000,
            "outcome": "success",
            "denied_by": "",
            "is_error": False,
            "error_code": "",
            "guardrail": None,
            "latency_ms": 80,
            "credential_source": "shared",
            "evidence": {"gateway_id": "gw-1"},
        },
        # Org 1 — Slack (workspace), success, 120ms, Alice, k1, gw-1, managed_oauth
        {
            "id": 102,
            "organization_id": "org-1",
            "started_at": now - timedelta(hours=2),
            "ts_ms": int((now - timedelta(hours=2)).timestamp() * 1000),
            "server_id": "slack",
            "virtual_server_id": "gw-1",
            "tool": "slack_post_message",
            "api_key_id": "k1",
            "user_id": "u1",
            "client_id": "claude-desktop",
            "billing_mode": "managed",
            "credential_type": "oauth",
            "billed_cost_micros": 250000,
            "outcome": "success",
            "denied_by": "",
            "is_error": False,
            "error_code": "",
            "guardrail": None,
            "latency_ms": 120,
            "credential_source": "shared",
            "evidence": {"gateway_id": "gw-1"},
        },
        # Org 1 — Slack (workspace), guardrail block, 15ms, Bob, k2, gw-1
        {
            "id": 103,
            "organization_id": "org-1",
            "started_at": now - timedelta(hours=1),
            "ts_ms": int((now - timedelta(hours=1)).timestamp() * 1000),
            "server_id": "slack",
            "virtual_server_id": "gw-1",
            "tool": "slack_delete_channel",
            "api_key_id": "k2",
            "user_id": "u2",
            "client_id": "cursor",
            "billing_mode": "byo",
            "credential_type": "api_key",
            "billed_cost_micros": 0,
            "outcome": "denied",
            "denied_by": "guardrail",
            "is_error": False,
            "error_code": "guardrail_blocked",
            "guardrail": {"action": "block", "rule": "no_destructive_channel_ops"},
            "latency_ms": 15,
            "credential_source": "shared",
            "evidence": {"gateway_id": "gw-1"},
        },
        # Org 1 — GitHub (personal), error, 250ms, Alice, k1, 3 days ago, gw-1
        {
            "id": 104,
            "organization_id": "org-1",
            "started_at": now - timedelta(days=3),
            "ts_ms": int((now - timedelta(days=3)).timestamp() * 1000),
            "server_id": "github",
            "virtual_server_id": "gw-1",
            "tool": "github_create_issue",
            "api_key_id": "k1",
            "user_id": "u1",
            "client_id": "cursor",
            "billing_mode": "byo",
            "credential_type": "oauth",
            "billed_cost_micros": 100000,
            "outcome": "error",
            "denied_by": "",
            "is_error": True,
            "error_code": "upstream_502",
            "guardrail": None,
            "latency_ms": 250,
            "credential_source": "user",
            "evidence": {"gateway_id": "gw-1"},
        },
        # Org 2 — Cross-org tool call -> must NEVER leak to org-1
        {
            "id": 999,
            "organization_id": "org-2",
            "started_at": now - timedelta(hours=1),
            "ts_ms": int((now - timedelta(hours=1)).timestamp() * 1000),
            "server_id": "stripe",
            "tool": "stripe_refund",
            "api_key_id": "k-org2",
            "user_id": "u-org2",
            "outcome": "success",
            "denied_by": "",
            "is_error": False,
            "error_code": "",
            "guardrail": None,
            "latency_ms": 50,
            "credential_source": "shared",
            "evidence": {},
        },
    ]


@pytest.mark.parametrize(
    "path",
    [
        "/mcp/analytics/",
        "/gateways/gw-1/mcp-analytics/",
    ],
)
def test_mcp_analytics_empty_state_both_routes(path):
    req = _make_request(path)
    with (
        patch("agentcc.views.mcp_analytics.AgentccToolCall.objects", _FakeQuerySet([])),
        patch("agentcc.views.mcp_analytics._credential_scopes_for_org", return_value={}),
        patch("agentcc.views.mcp_analytics.resolve_api_keys", return_value={}),
        patch("agentcc.views.mcp_analytics.resolve_users", return_value={}),
    ):
        resp = _dispatch_mcp(req)

    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    expected = {
        "source": "live",
        "range": "7d",
        "scope": "all",
        "summary": {
            "total_calls": 0,
            "success_rate": 0.0,
            "p50_latency_ms": 0,
            "p95_latency_ms": 0,
            "guardrail_blocks": 0,
            "errors": 0,
            "error_count": 0,
            "unique_users": 0,
            "unique_api_keys": 0,
            "active_connectors": 0,
            "estimated_spend_usd": 0.0,
            "byo_calls": 0,
            "managed_oauth_calls": 0,
        },
        "buckets": [],
        "apps": [],
        "top_apps": [],
        "top_clients": [],
        "by_user": [],
        "by_api_key": [],
        "recent_calls": [],
    }
    if "/gateways/gw-1/" in path:
        expected["gateway_id"] = "gw-1"
    assert resp.data == expected


@pytest.mark.parametrize(
    "path",
    [
        "/mcp/analytics/?range=7d&scope=all",
        "/gateways/gw-1/mcp-analytics/?range=7d&scope=all",
    ],
)
def test_mcp_analytics_live_aggregation_and_org_isolation(path):
    now = timezone.now()
    calls = _sample_tool_calls(now)
    keys_map = {
        "k1": {"key_name": "Agent Key", "key_prefix": "fi_gw_ag"},
        "k2": {"key_name": "Bot Key", "key_prefix": "fi_gw_bot"},
    }
    users_map = {
        "u1": {"email": "alice@example.com", "display_name": "Alice"},
        "u2": {"email": "bob@example.com", "display_name": "Bob"},
    }

    req = _make_request(path)
    with (
        patch("agentcc.views.mcp_analytics.AgentccToolCall.objects", _FakeQuerySet(calls)),
        patch("agentcc.views.mcp_analytics._credential_scopes_for_org", return_value={}),
        patch("agentcc.views.mcp_analytics.resolve_api_keys", return_value=keys_map),
        patch("agentcc.views.mcp_analytics.resolve_users", return_value=users_map),
    ):
        resp = _dispatch_mcp(req)

    assert resp.status_code == 200
    data = resp.data
    assert data["source"] == "live"
    # Latencies: [15, 80, 120, 250] -> median = 100, p95 = 250
    assert data["summary"] == {
        "total_calls": 4,
        "success_rate": 50.0,
        "p50_latency_ms": 100,
        "p95_latency_ms": 250,
        "guardrail_blocks": 1,
        "errors": 1,
        "error_count": 1,
        "unique_users": 2,
        "unique_api_keys": 2,
        "active_connectors": 2,
        "estimated_spend_usd": 0.5,
        "byo_calls": 2,
        "managed_oauth_calls": 2,
    }
    # 7 daily buckets returned with exact call totals matching summary
    assert len(data["buckets"]) == 7
    assert sum(b["total_calls"] for b in data["buckets"]) == 4
    assert sum(b["success_calls"] for b in data["buckets"]) == 2
    assert sum(b["errors"] for b in data["buckets"]) == 1
    assert sum(b["guardrail_blocks"] for b in data["buckets"]) == 1
    assert [c["client_id"] for c in data["top_clients"]] == ["cursor", "claude-desktop"]
    assert data["top_clients"][0]["calls"] == 3
    assert data["top_apps"] == data["apps"]

    # apps: slack (3 calls) first, github (1 call) second; stripe (org-2) excluded
    assert [a["id"] for a in data["apps"]] == ["slack", "github"]
    slack = data["apps"][0]
    assert slack["name"] == "Slack"
    assert slack["scope"] == "workspace"
    assert slack["calls"] == 3
    assert slack["success_rate"] == 66.7
    assert slack["p50_latency_ms"] == 80  # median of [15, 80, 120]
    assert slack["p95_latency_ms"] == 120
    assert slack["guardrail_blocks"] == 1
    assert slack["errors"] == 0
    assert slack["top_tool"] == "slack_post_message"
    assert slack["unique_users"] == 2
    assert slack["unique_api_keys"] == 2

    github = data["apps"][1]
    assert github["scope"] == "personal"
    assert github["errors"] == 1
    assert github["guardrail_blocks"] == 0

    # by_user
    assert [u["user_id"] for u in data["by_user"]] == ["u1", "u2"]
    assert data["by_user"][0]["email"] == "alice@example.com"
    assert data["by_user"][0]["top_connector"] == "slack"
    assert data["by_user"][0]["top_tool"] == "slack_post_message"
    assert data["by_user"][1]["guardrail_blocks"] == 1

    # by_api_key
    assert [k["api_key_id"] for k in data["by_api_key"]] == ["k1", "k2"]
    assert data["by_api_key"][0]["key_name"] == "Agent Key"
    assert data["by_api_key"][0]["key_prefix"] == "fi_gw_ag"

    # recent_calls sorted newest first: 103 -> 102 -> 101 -> 104
    assert [c["id"] for c in data["recent_calls"]] == [103, 102, 101, 104]
    assert data["recent_calls"][0]["status"] == "blocked"
    assert data["recent_calls"][0]["decision"] == "deny"
    assert data["recent_calls"][0]["error_code"] == "guardrail_blocked"
    assert data["recent_calls"][1]["status"] == "ok"
    assert data["recent_calls"][1]["decision"] == "allow"
    assert data["recent_calls"][3]["status"] == "error"


def test_mcp_analytics_filters_and_auth_refusals():
    now = timezone.now()
    calls = _sample_tool_calls(now)

    def _call(qs):
        req = _make_request(f"/mcp/analytics/?{qs}")
        with (
            patch("agentcc.views.mcp_analytics.AgentccToolCall.objects", _FakeQuerySet(calls)),
            patch("agentcc.views.mcp_analytics._credential_scopes_for_org", return_value={}),
            patch("agentcc.views.mcp_analytics.resolve_api_keys", return_value={}),
            patch("agentcc.views.mcp_analytics.resolve_users", return_value={}),
        ):
            return _dispatch_mcp(req)

    # 24h excludes github (3 days ago)
    assert _call("range=24h").data["summary"]["total_calls"] == 3
    # scope=personal keeps only github
    r_pers = _call("scope=personal")
    assert r_pers.data["summary"]["total_calls"] == 1
    assert r_pers.data["apps"][0]["id"] == "github"
    # connector_id & server_id alias both work
    assert _call("connector_id=slack").data["summary"]["total_calls"] == 3
    assert _call("server_id=github").data["summary"]["total_calls"] == 1
    # api_key_id & user_id filters
    assert _call("api_key_id=k2").data["summary"]["total_calls"] == 1
    assert _call("user_id=u2").data["summary"]["total_calls"] == 1
    # Invalid range & scope
    assert _call("range=1y").status_code == 400
    assert _call("scope=org").status_code == 400

    # Auth refusals
    assert _dispatch_mcp(_make_request("/mcp/analytics/", authenticated=False)).status_code == 401
    assert _dispatch_mcp(_make_request("/mcp/analytics/", user_level=None)).status_code == 403
    assert _dispatch_mcp(_make_request("/mcp/analytics/", org_id="org-1", ws_org_id="org-2")).status_code == 400


def test_mcp_analytics_honors_gateway_id_and_emits_hourly_buckets():
    now = timezone.now()
    calls = [
        *_sample_tool_calls(now),
        # Another gateway in the same org -> must NOT appear under gw-1
        {
            "id": 205,
            "organization_id": "org-1",
            "started_at": now - timedelta(minutes=30),
            "ts_ms": int((now - timedelta(minutes=30)).timestamp() * 1000),
            "server_id": "linear",
            "virtual_server_id": "gw-2",
            "tool": "linear_list_issues",
            "api_key_id": "k1",
            "user_id": "u1",
            "client_id": "windsurf",
            "billing_mode": "byo",
            "credential_type": "api_key",
            "billed_cost_micros": 50000,
            "outcome": "success",
            "denied_by": "",
            "is_error": False,
            "error_code": "",
            "guardrail": None,
            "latency_ms": 900,
            "credential_source": "shared",
            "evidence": {"gateway_id": "gw-2"},
        },
    ]

    with (
        patch("agentcc.views.mcp_analytics.AgentccToolCall.objects", _FakeQuerySet(calls)),
        patch("agentcc.views.mcp_analytics._credential_scopes_for_org", return_value={}),
        patch("agentcc.views.mcp_analytics.resolve_api_keys", return_value={}),
        patch("agentcc.views.mcp_analytics.resolve_users", return_value={}),
    ):
        r_gw1 = _dispatch_mcp(_make_request("/gateways/gw-1/mcp-analytics/?range=24h"))
        r_gw2 = _dispatch_mcp(_make_request("/gateways/gw-2/mcp-analytics/?range=24h"))
        r_gw3 = _dispatch_mcp(_make_request("/gateways/gw-none/mcp-analytics/?range=24h"))

    assert r_gw1.status_code == 200
    assert r_gw1.data["gateway_id"] == "gw-1"
    assert r_gw1.data["summary"]["total_calls"] == 3
    assert r_gw1.data["summary"]["p95_latency_ms"] == 120
    assert len(r_gw1.data["buckets"]) == 24
    assert sum(b["total_calls"] for b in r_gw1.data["buckets"]) == 3
    assert [a["id"] for a in r_gw1.data["apps"]] == ["slack"]

    assert r_gw2.status_code == 200
    assert r_gw2.data["gateway_id"] == "gw-2"
    assert r_gw2.data["summary"]["total_calls"] == 1
    assert r_gw2.data["summary"]["p95_latency_ms"] == 900
    assert [a["id"] for a in r_gw2.data["apps"]] == ["linear"]

    assert r_gw3.status_code == 200
    assert r_gw3.data["summary"]["total_calls"] == 0
    assert r_gw3.data["buckets"] == []


def test_mcp_ingestion_retains_physical_gateway_id_without_double_counting():
    """OME-1467: Physical gateway_id flows through mcp_tool_call_ingestion into
    evidence and isolates per-gateway counts, buckets, and p95 without default
    fallback double-counting virtual-server rows."""
    from accounts.models import Organization
    from agentcc.services import mcp_tool_call_ingestion as ingestion

    now = timezone.now()
    org = Organization(id="00000000-0000-0000-0000-000000000001")

    def _ingested_row(idx, *, gateway_id, virtual_server_id, server_id, tool, latency_ms, mins_ago):
        started = now - timedelta(minutes=mins_ago)
        rec = {
            "event_id": f"evt-{idx}",
            "org_id": "org-1",
            "tool_call_id": f"tc-{idx}",
            "request_id": f"req-{idx}",
            "ts_ms": int(started.timestamp() * 1000),
            "started_at": started.isoformat(),
            "server_id": server_id,
            "virtual_server_id": virtual_server_id,
            "tool": tool,
            "api_key_id": "k1",
            "user_id": "u1",
            "client_id": "cursor",
            "outcome": "success",
            "latency_ms": latency_ms,
            **({"gateway_id": gateway_id} if gateway_id else {}),
        }
        obj = ingestion._row(f"evt-{idx}", org, rec)
        assert obj is not None
        return {
            "id": idx,
            "organization_id": "org-1",
            "started_at": obj.started_at,
            "ts_ms": obj.ts_ms,
            "server_id": obj.server_id,
            "virtual_server_id": obj.virtual_server_id,
            "tool": obj.tool,
            "api_key_id": obj.api_key_id,
            "user_id": obj.user_id,
            "client_id": obj.client_id,
            "billing_mode": obj.billing_mode,
            "credential_type": obj.credential_type,
            "billed_cost_micros": obj.billed_cost_micros,
            "outcome": obj.outcome,
            "denied_by": obj.denied_by,
            "is_error": obj.is_error,
            "error_code": obj.error_code,
            "guardrail": obj.guardrail,
            "latency_ms": obj.latency_ms,
            "credential_source": obj.credential_source,
            "evidence": obj.evidence,
        }

    rows = [
        _ingested_row(1, gateway_id="gw-alpha", virtual_server_id="vs-shared", server_id="slack", tool="post", latency_ms=50, mins_ago=10),
        _ingested_row(2, gateway_id="gw-alpha", virtual_server_id="vs-shared", server_id="slack", tool="post", latency_ms=100, mins_ago=20),
        _ingested_row(3, gateway_id="gw-alpha", virtual_server_id="vs-shared", server_id="slack", tool="post", latency_ms=200, mins_ago=30),
        _ingested_row(4, gateway_id="gw-beta", virtual_server_id="vs-shared", server_id="github", tool="pr", latency_ms=400, mins_ago=15),
        _ingested_row(5, gateway_id="gw-beta", virtual_server_id="vs-shared", server_id="github", tool="pr", latency_ms=900, mins_ago=25),
        # Virtual-server row with empty gateway_id must NOT leak into "default"
        _ingested_row(6, gateway_id="", virtual_server_id="vs-named-only", server_id="linear", tool="list", latency_ms=150, mins_ago=5),
    ]
    assert rows[0]["evidence"]["gateway_id"] == "gw-alpha"
    assert rows[3]["evidence"]["gateway_id"] == "gw-beta"

    with (
        patch("agentcc.views.mcp_analytics.AgentccToolCall.objects", _FakeQuerySet(rows)),
        patch("agentcc.views.mcp_analytics._credential_scopes_for_org", return_value={}),
        patch("agentcc.views.mcp_analytics.resolve_api_keys", return_value={}),
        patch("agentcc.views.mcp_analytics.resolve_users", return_value={}),
    ):
        r_alpha = _dispatch_mcp(_make_request("/gateways/gw-alpha/mcp-analytics/?range=7d"))
        r_beta = _dispatch_mcp(_make_request("/gateways/gw-beta/mcp-analytics/?range=7d"))
        r_default = _dispatch_mcp(_make_request("/gateways/default/mcp-analytics/?range=7d"))
        r_all = _dispatch_mcp(_make_request("/mcp/analytics/?range=7d"))

    assert r_alpha.data["summary"]["total_calls"] == 3
    assert r_alpha.data["summary"]["p95_latency_ms"] == 200
    assert sum(b["total_calls"] for b in r_alpha.data["buckets"]) == 3

    assert r_beta.data["summary"]["total_calls"] == 2
    assert r_beta.data["summary"]["p95_latency_ms"] == 900
    assert sum(b["total_calls"] for b in r_beta.data["buckets"]) == 2

    # default must NOT double-count gw-alpha, gw-beta, or vs-named-only
    assert r_default.data["summary"]["total_calls"] == 0
    assert r_all.data["summary"]["total_calls"] == 6


# ===========================================================================
# 5. MCPToolCallListView Filters (`connector_id`, `server_id`, `api_key_id`, `user_id`)
# ===========================================================================


@pytest.mark.parametrize(
    "query, expected_ids",
    [
        ("connector_id=slack", [101, 102, 103]),
        ("server_id=github", [104]),
        ("api_key_id=k2", [103]),
        ("user_id=u1", [101, 102, 104]),
        ("connector_id=slack&user_id=u1&api_key_id=k1", [101, 102]),
    ],
)
def test_mcp_tool_call_list_view_filters(query, expected_ids):
    now = timezone.now()
    calls = _sample_tool_calls(now)
    req = _make_request(f"/mcp/tool-calls/?{query}")
    view = MCPToolCallListView()
    drf_req = view.initialize_request(req)

    with patch("agentcc.views.mcp_tool_calls.AgentccToolCall.objects", _FakeQuerySet(calls)):
        filtered = list(view._filtered_queryset(drf_req))

    assert [row["id"] for row in filtered] == expected_ids

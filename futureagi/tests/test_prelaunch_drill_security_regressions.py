"""Pre-launch defensive security & QA regression tests.

Covers the P0/P1/P2 findings verified and fixed during the Django backend,
auth, billing, gateway attribution, model_hub SSRF, Falcon AI, Observe,
and Simulate pre-launch drill.
"""

import ast
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock


def _now(hours_offset: int = 0) -> datetime:
    return datetime.now(UTC) + timedelta(hours=hours_offset)

import pytest

from agentcc.serializers.provider_credential import unsupported_credential_keys
from agentcc.services import config_push
from agentcc.views import auto_reload as auto_reload_view
from agentcc.views import managed_credits as wallet
from tfc.constants.levels import Level

FUTUREAGI_ROOT = Path(__file__).resolve().parent.parent


def test_root_urlconf_imports_cleanly():
    """Root tfc.urls and all mounted app URLconfs must import with 0 errors."""
    import importlib

    urls = importlib.import_module("tfc.urls")
    assert hasattr(urls, "urlpatterns")
    assert len(urls.urlpatterns) > 0


def test_config_push_exports_and_unsupported_credential_keys():
    """Restored config_push symbols and tuple-unpacking contract hold."""
    assert issubclass(config_push.UnsupportedProviderCredentialFields, ValueError)
    assert issubclass(config_push.ProviderConfigRefused, ValueError)
    assert callable(config_push.extra_config_secret_fallback)
    assert callable(config_push.remember_last_bulk_unbuilt)

    bad = unsupported_credential_keys(
        "openai",
        {"api_key": "sk-test", "bogus_secret_key": "val"},
        for_save=False,
    )
    assert "bogus_secret_key" in bad
    assert "api_key" not in bad


def test_auto_reload_trigger_respects_unavailable_flag(monkeypatch):
    """POST managed-credits/auto-reload/trigger/ must refuse when AUTO_RELOAD_AVAILABLE=False."""
    monkeypatch.setattr(wallet, "AUTO_RELOAD_AVAILABLE", False)
    view = auto_reload_view.ManagedCreditAutoReloadTriggerView()
    resp = view.post(MagicMock())
    assert resp.status_code == 400


@pytest.mark.parametrize(
    "bad_region",
    [
        "attacker.example/x?",
        "us-east-1.attacker.example",
        "../internal",
        "169.254.169.254",
        "us-east-1#frag",
        "",
        None,
    ],
)
def test_sagemaker_region_ssrf_blocked(bad_region):
    """validate_model_working must reject non-AWS-region strings before calling litellm."""
    from model_hub.utils.utils import validate_model_working

    res = validate_model_working(
        model_name="my-endpoint",
        api_key={
            "aws_access_key_id": "AKIA_FAKE",
            "aws_secret_access_key": "FAKE_SECRET",
            "aws_region_name": bad_region,
        },
        provider="sagemaker",
    )
    assert isinstance(res, Exception)
    assert "Invalid AWS region name" in str(res)


def test_falcon_agent_tools_override_never_falls_back_to_global_registry():
    """When tools_override is set, AgentLoop._run must only resolve from self.tools."""
    from ee.falcon_ai.agent import AgentLoop

    src = inspect.getsource(AgentLoop._run)
    assert "if tools_override is not None:" in src
    # Verify tool_registry.get is only in the else branch, not before tools_override check
    idx_override = src.index("if tools_override is not None:")
    idx_registry = src.index("tool_registry.get(tool_name)")
    assert idx_override < idx_registry


def test_falcon_oauth_callback_initializes_changed_flag():
    """OAuth callback must initialize changed = False before try to avoid UnboundLocalError."""
    from ee.falcon_ai.views_connectors import MCPConnectorOAuthCallbackView

    src = inspect.getsource(MCPConnectorOAuthCallbackView.get)
    assert "changed = False" in src
    assert src.index("changed = False") < src.index("if changed:")


def test_account_pool_analytics_restricts_non_admin_members(monkeypatch):
    """Non-admin members must only see their own attributed rows, not org-wide emails/keys."""
    from agentcc.tests.test_usage_attribution_analytics import (
        _FakeQuerySet,
        _dispatch_account_pools,
        _make_request,
    )
    from agentcc.views import account_pool_analytics as apa

    rows = [
        {
            "id": "r1",
            "organization_id": "org-1",
            "deleted": False,
            "started_at": _now(-1),
            "created_at": _now(-1),
            "provider": "openai",
            "model": "gpt-4o",
            "resolved_model": "gpt-4o",
            "api_key_id": "k1",
            "user_id": "user-member",
            "end_user": "",
            "status_code": 200,
            "is_error": False,
            "total_tokens": 100,
            "cached_tokens": 0,
            "cost": 0.01,
            "latency_ms": 120.0,
            "metadata": {"account_pool_id": "acc-1", "account_pool_scope": "workspace"},
        },
        {
            "id": "r2",
            "organization_id": "org-1",
            "deleted": False,
            "started_at": _now(-1),
            "created_at": _now(-1),
            "provider": "openai",
            "model": "gpt-4o",
            "resolved_model": "gpt-4o",
            "api_key_id": "k-other",
            "user_id": "user-other",
            "end_user": "",
            "status_code": 200,
            "is_error": False,
            "total_tokens": 900,
            "cached_tokens": 0,
            "cost": 0.99,
            "latency_ms": 200.0,
            "metadata": {"account_pool_id": "acc-1", "account_pool_scope": "workspace"},
        },
    ]
    monkeypatch.setattr(
        apa.AgentccRequestLog,
        "no_workspace_objects",
        SimpleNamespace(filter=lambda *a, **kw: _FakeQuerySet(rows).filter(*a, **kw)),
    )
    monkeypatch.setattr(apa, "_fetch_account_pool_metadata", lambda *a, **kw: {})
    monkeypatch.setattr(
        apa,
        "resolve_users",
        lambda org_id, ids: {
            uid: {"email": f"{uid}@example.com", "display_name": uid} for uid in ids
        },
    )
    monkeypatch.setattr(
        apa,
        "resolve_api_keys",
        lambda org_id, ids: {
            kid: {"key_name": f"name-{kid}", "key_prefix": kid[:6]} for kid in ids
        },
    )

    req = _make_request("/account-pools/analytics", user_level=Level.MEMBER)
    req._force_auth_user.pk = "user-member"
    req._force_auth_user.id = "user-member"
    resp = _dispatch_account_pools(req)
    assert resp.status_code == 200
    assert resp.data["summary"]["total_requests"] == 1
    assert [u["user_id"] for u in resp.data["by_user"]] == ["user-member"]
    assert all(log["user_id"] == "user-member" for log in resp.data["recent_logs"])


def test_mcp_analytics_restricts_non_admin_members(monkeypatch):
    """Non-admin members must only see their own MCP tool-call attribution."""
    from agentcc.tests.test_usage_attribution_analytics import (
        _FakeQuerySet,
        _dispatch_mcp,
        _make_request,
    )
    from agentcc.views import mcp_analytics as ma

    req = _make_request("/mcp/analytics/", user_level=Level.MEMBER)
    req._force_auth_user.pk = "user-member"
    req._force_auth_user.id = "user-member"

    rows = [
        {
            "id": 1,
            "organization": req.organization,
            "started_at": _now(-1),
            "ts_ms": int(_now(-1).timestamp() * 1000),
            "server_id": "slack",
            "tool": "post_message",
            "api_key_id": "k1",
            "user_id": "user-member",
            "outcome": "ok",
            "denied_by": "",
            "is_error": False,
            "error_code": "",
            "guardrail": {},
            "latency_ms": 40,
            "credential_source": "org_default",
            "evidence": {},
        },
        {
            "id": 2,
            "organization": req.organization,
            "started_at": _now(-1),
            "ts_ms": int(_now(-1).timestamp() * 1000),
            "server_id": "github",
            "tool": "create_issue",
            "api_key_id": "k-other",
            "user_id": "user-other",
            "outcome": "ok",
            "denied_by": "",
            "is_error": False,
            "error_code": "",
            "guardrail": {},
            "latency_ms": 50,
            "credential_source": "org_default",
            "evidence": {},
        },
    ]
    monkeypatch.setattr(
        ma.AgentccToolCall,
        "objects",
        SimpleNamespace(filter=lambda *a, **kw: _FakeQuerySet(rows).filter(*a, **kw)),
    )
    monkeypatch.setattr(
        ma.AgentccMCPCredential,
        "objects",
        SimpleNamespace(filter=lambda *a, **kw: _FakeQuerySet([])),
    )
    monkeypatch.setattr(
        ma,
        "resolve_users",
        lambda org_id, ids: {
            uid: {"email": f"{uid}@example.com", "display_name": uid} for uid in ids
        },
    )
    monkeypatch.setattr(
        ma,
        "resolve_api_keys",
        lambda org_id, ids: {
            kid: {"key_name": f"name-{kid}", "key_prefix": kid[:6]} for kid in ids
        },
    )

    resp = _dispatch_mcp(req)
    assert resp.status_code == 200
    assert resp.data["summary"]["total_calls"] == 1
    assert [u["user_id"] for u in resp.data["by_user"]] == ["user-member"]


def test_accounts_token_service_and_keys_symbols():
    """Restored login/key helpers must be importable and callable."""
    from accounts.services.token_service import accept_pending_invites
    from accounts.views.keys import _is_organization_admin

    assert callable(accept_pending_invites)
    assert callable(_is_organization_admin)


def test_trace_ingestion_has_traces_by_id():
    """tracer.utils.trace_ingestion must compile and define _traces_by_id."""
    from tracer.utils.trace_ingestion import _traces_by_id

    assert callable(_traces_by_id)


def test_simulator_agent_lookups_are_org_scoped():
    """No unscoped SimulatorAgent.objects.get(id=...) remains in the fixed views/services."""
    for rel in (
        "simulate/services/test_executor.py",
        "simulate/views/alk_simulate_ingestion.py",
        "simulate/views/run_test.py",
    ):
        text = (FUTUREAGI_ROOT / rel).read_text(encoding="utf-8")
        non_comment = "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        assert "SimulatorAgent.objects.get(" not in non_comment, (
            f"Unscoped lookup in {rel}"
        )
        ast.parse(text, filename=rel)


def test_aws_credential_kwargs_blocks_ssrf_region():
    """Inference-time aws_credential_kwargs must also reject SSRF aws_region_name."""
    from model_hub.utils.custom_model_credentials import aws_credential_kwargs

    with pytest.raises(ValueError, match="Invalid AWS region name"):
        aws_credential_kwargs(
            {
                "aws_access_key_id": "AKIA_FAKE",
                "aws_secret_access_key": "FAKE",
                "aws_region_name": "attacker.example/x?",
            },
            "sagemaker",
        )
    ok = aws_credential_kwargs(
        {
            "aws_access_key_id": "AKIA_FAKE",
            "aws_secret_access_key": "FAKE",
            "aws_region_name": "us-east-1",
        },
        "sagemaker",
    )
    assert ok["aws_region_name"] == "us-east-1"

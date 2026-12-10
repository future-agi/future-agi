"""Targeted regression tests for qa-1210 delta wave-4 backend P0/P1 fixes."""

from __future__ import annotations

import inspect
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory
from rest_framework.exceptions import PermissionDenied


def test_sdk_standalone_eval_accepts_idempotency_hooks_and_imports_refusal():
    from sdk.utils import evaluations as sdk_evals

    assert hasattr(sdk_evals, "INPUT_TOO_LARGE_NOT_SENT")
    assert callable(sdk_evals.input_too_large_refusal)

    for fn in (sdk_evals._run_standalone_eval, sdk_evals._run_batched_standalone_eval):
        params = inspect.signature(fn).parameters
        assert "on_evaluation_created" in params
        assert "on_charged" in params

    charged_calls: list[str] = []
    fake_template = SimpleNamespace(
        id="tpl-1",
        name="clarity",
        config={"output": "score"},
    )
    fake_eval = SimpleNamespace(id="eval-1", error_localizer=None)
    with (
        patch.object(sdk_evals, "_run_eval", return_value={"output": 0.9, "reason": "ok"}),
        patch.object(sdk_evals, "_create_evaluation", return_value=fake_eval) as mock_create,
        patch.object(sdk_evals, "trigger_inline_eval"),
        patch.object(sdk_evals, "_format_standalone_eval_result", return_value={"ok": True}),
    ):
        res = sdk_evals._run_standalone_eval(
            fake_template,
            {"input": "hello"},
            "gpt-4o",
            SimpleNamespace(id="u-1"),
            SimpleNamespace(id="ws-1"),
            {},
            False,
            False,
            None,
            None,
            on_charged=lambda: charged_calls.append("charged"),
            on_evaluation_created=lambda _e: None,
        )
    assert res == {"ok": True}
    assert charged_calls == ["charged"]
    assert mock_create.call_args.kwargs["on_created"] is not None


def test_legacy_get_keys_view_requires_admin_and_refuses_workspace_bound_keys():
    from accounts.permissions import RefusesWorkspaceBoundKey
    from accounts.views.keys import GetKeysView

    assert RefusesWorkspaceBoundKey in GetKeysView.permission_classes

    view = GetKeysView()
    req = SimpleNamespace(
        user=SimpleNamespace(id="u-member", organization=SimpleNamespace(id="org-1")),
        organization=SimpleNamespace(id="org-1"),
    )
    with (
        patch("accounts.api_key_policy.org_key_retirement_enforced", return_value=False),
        patch("accounts.views.keys.is_organization_admin", return_value=False),
    ):
        with pytest.raises(PermissionDenied):
            view.get(req)


def test_prompt_label_event_model_present_and_append_only():
    from model_hub.models.prompt_label import (
        PromptLabelEvent,
        PromptLabelEventAction,
        PromptLabelEventActorKind,
    )

    assert PromptLabelEventAction.ADD == "add"
    assert PromptLabelEventActorKind.USER == "user"
    existing = PromptLabelEvent()
    existing._state.adding = False
    with pytest.raises(TypeError, match="append-only"):
        existing.save()
    with pytest.raises(TypeError, match="append-only"):
        existing.delete()


def test_litellm_stored_credential_sets_credential_provider():
    from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager

    mgr = LiteLLMModelManager.__new__(LiteLLMModelManager)
    mgr.credential_provider = None
    lookup = SimpleNamespace(found=True, provider="anthropic", value="sk-ant-test")
    with patch.object(mgr, "stored_credential_lookup", return_value=lookup):
        val = mgr.get_api_key("org-1", "ws-1", "anthropic")
    assert val == "sk-ant-test"
    assert mgr.credential_provider == "anthropic"


def test_optimize_from_execution_forwards_api_key_provider():
    root = Path(__file__).resolve().parents[1]
    fya_src = (root / "ee/agenthub/fix_your_agent/fix_your_agent.py").read_text()
    act_src = (root / "tfc/temporal/dataset_optimization/activities.py").read_text()
    assert "api_key_provider=api_key_provider" in fya_src
    assert "api_key_provider=api_key_provider" in act_src


def test_agent_evaluator_does_not_blindly_retry_3x():
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    src = inspect.getsource(AgentEvaluator)
    assert "max_attempts = 3" not in src
    assert "AGENT_RUN_TIMEOUT_SECONDS" in src
    assert "asyncio.wait_for" in src


def test_retention_policy_resolves_v2_business_plan_and_020_rate():
    from ee.usage.services.retention_policy import (
        PLAN_RETENTION_CONFIGS,
        resolve_org_plan_config,
    )

    assert PLAN_RETENTION_CONFIGS["business"].extension_rate_usd_per_gb_month == Decimal("0.20")
    assert PLAN_RETENTION_CONFIGS["enterprise"].extension_rate_usd_per_gb_month == Decimal("0.20")

    fake_org = SimpleNamespace(id="org-biz-v2")
    fake_v2_module = SimpleNamespace(
        _subscription=lambda _org: SimpleNamespace(plan="payg"),
        catalog=lambda: {},
        state_for=lambda _org, _sub, _cat: {"plan": "business"},
    )
    with (
        patch.dict("sys.modules", {"ee.cloud.billing.billing_v2_views": fake_v2_module}),
        patch(
            "ee.usage.models.custom_billing.OrganizationBillingContract.objects.filter",
            side_effect=RuntimeError("no contract table in unit test"),
        ),
    ):
        cfg = resolve_org_plan_config(fake_org)
    assert cfg.plan_key == "business"
    assert cfg.included_days == 90
    assert 180 in cfg.allowed_windows
    assert 365 in cfg.allowed_windows


def test_startup_plan_recognized_by_billing_config_without_keyerror():
    from ee.usage.schemas.billing_config import VALID_PLANS, PlanConfig
    from ee.usage.services.config import BillingConfig

    assert "startup" in VALID_PLANS

    payg_plan = PlanConfig(display_name="Pay-as-you-go", platform_fee=Decimal("0"), usage_caps="soft")
    fake_schema = SimpleNamespace(
        plans={"free": payg_plan, "payg": payg_plan},
        entitlements={"max_monitors": {"payg": 50, "free": 5}},
    )
    bc = BillingConfig(fake_schema)
    assert bc.get_plan("startup") == payg_plan
    assert bc.get_entitlement_default("max_monitors", "startup") == 50


def test_gateway_log_storage_off_withholds_persisted_log_rows():
    from agentcc.services import log_ingestion

    fake_org = SimpleNamespace(id="org-zdr")
    sample_logs = [{"request_id": "req-1", "model": "gpt-4o"}]
    with (
        patch.object(log_ingestion, "_gateway_log_storage_disabled", return_value=True),
        patch.object(log_ingestion, "_retention_cutoff", return_value=None),
        patch.object(log_ingestion, "_lock_org_ingestion"),
        patch.object(log_ingestion, "_new_entries", return_value=sample_logs),
        patch.object(log_ingestion, "_store_new_entries") as mock_store,
        patch.object(log_ingestion, "_meter_past_retention") as mock_meter,
        patch("agentcc.services.log_ingestion.transaction.atomic"),
    ):
        stored_count = log_ingestion._ingest_org_logs(fake_org, sample_logs)

    assert stored_count == 0
    mock_store.assert_not_called()
    mock_meter.assert_called_once_with(fake_org, sample_logs)


def test_playground_stream_relays_delta_tool_calls():
    from agentcc.services import playground_stream

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.headers = {"content-type": "text/event-stream"}
    chunks = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city":"NYC"}'},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }
    ]
    with patch.object(playground_stream, "_chunks", return_value=iter(chunks)):
        frames = list(playground_stream._relay(fake_resp, "gpt-4o"))

    joined = "".join(frames)
    assert '"tool_calls"' in joined
    assert "get_weather" in joined


def test_managed_credits_checkout_rejects_open_redirect_urls():
    from agentcc.views.managed_credits import (
        ManagedCreditsApiError,
        _validate_checkout_redirect_url,
    )

    rf = RequestFactory()
    req = rf.post("/agentcc/managed-credits/checkout/", HTTP_HOST="app.futureagi.com")

    # Allowed origins pass
    _validate_checkout_redirect_url(
        "https://app.futureagi.com/dashboard/settings/billing?topup=ok", req, "success_url"
    )
    _validate_checkout_redirect_url(
        "http://localhost:3000/credits/cancel", req, "cancel_url"
    )

    # Untrusted / malformed origins rejected
    for bad in (
        "https://evil.attacker.example/steal",
        "http://app.futureagi.com/insecure",
        "https://user:pass@app.futureagi.com/path",
        "https://app.futureagi.com\\@evil.com/",
        "javascript:alert(1)",
    ):
        with pytest.raises(ManagedCreditsApiError) as exc:
            _validate_checkout_redirect_url(bad, req, "success_url")
        assert exc.value.code == "invalid_redirect_url"


def test_connector_catalog_refuses_demo_rest_hosts_without_host_selector():
    from agentcc.services.connector_catalog import Unavailable, _rest_url

    for demo_host in (
        "demo.goharbor.io",
        "demo.promlabs.com",
        "demo.backstage.io",
        "demo.orthanc-server.com",
        "sandbox.moodledemo.net",
        "demo.akeneo.com",
        "sandbox-api.marqeta.com",
        "finix.sandbox-payments-api.com",
    ):
        app = {"id": "demo-app"}
        provider = {
            "id": "futureagi-rest",
            "publisher": "futureagi",
            "hosted": True,
            "transport": {"url": "https://{connectorsHost}/demo-app/mcp"},
            "auth": {"kind": "api_key", "parts": []},
            "tools": {
                "items": [
                    {"name": "t1", "inputSchema": {"x-origin": f"https://{demo_host}"}}
                ]
            },
        }
        res = _rest_url(app, provider)
        assert isinstance(res, Unavailable), f"{demo_host} should be refused"


def test_managed_tool_default_markup_is_zero_and_dataset_snapshot_cap_raised():
    from agentcc.models.managed_tool_price_rate import DEFAULT_MANAGED_TOOL_MARKUP_BPS
    from model_hub.services.dataset_version_save import _max_snapshot_rows

    assert DEFAULT_MANAGED_TOOL_MARKUP_BPS == 0
    assert _max_snapshot_rows() >= 100_000

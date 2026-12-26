"""Regression tests for Protect metric resolution and client errors on SDK evals.

Exercises POST /sdk/api/v1/new-eval/ and POST /sdk/api/v1/eval/ against real
EvalTemplate rows, ProtectHelper, and AgentEvaluator._run_protect (stubbing only
the outbound gateway completion call) to verify that:
- Supported Protect rules and Protect Flash runs forward call_type and eval_name
  instead of falling back to the template's rule_prompt text.
- Unsupported rules under model="protect" return HTTP 400 with the actionable
  UnsupportedProtectRule message before metering or async workflow creation,
  logging at WARNING level with zero ERROR events.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models import OrgApiKey
from agentic_eval.core.llm.llm import LLM
from ee.protect.helper import ProtectHelper, UnsupportedProtectRule
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.api_calls import APICallStatusChoices

NEW_EVAL_URL = "/sdk/api/v1/new-eval/"
V1_EVAL_URL = "/sdk/api/v1/eval/"
PROTECT_PASSED_XML = "<label>Passed</label><explanation>Benign input.</explanation>"
FLASH_SAFE = "Harmful request: no\nResponse refusal: n/a\nHarmful response: n/a"


def _gateway_completion(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
    )


@pytest.fixture
def sdk_protect_env(api_client, organization, user, workspace, monkeypatch):
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_for_template",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_response",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_a, **_kw: None)
    monkeypatch.setattr("tfc.capabilities.service.is_configured", lambda: False)
    monkeypatch.setattr(
        "sdk.views.evaluations.track_mixpanel_event_in_background",
        lambda *_a, **_kw: None,
    )
    # Few-shot retrieval reads ClickHouse and then closes every Django
    # connection, which would drop the test transaction mid-request.
    monkeypatch.setattr(
        "evaluations.engine.params._get_few_shot_examples",
        lambda *_a, **_kw: [],
    )

    cost_calls: list[dict] = []

    def fake_cost_log(organization=None, api_call_type=None, **_kwargs):
        entry = {"organization": organization, "api_call_type": api_call_type}
        cost_calls.append(entry)
        return SimpleNamespace(
            id=uuid.uuid4(),
            config=json.dumps({}),
            status=APICallStatusChoices.PROCESSING.value,
            save=MagicMock(),
        )

    monkeypatch.setattr(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
        fake_cost_log,
    )

    org_key, _ = OrgApiKey.objects.get_or_create(
        organization=organization,
        user=user,
        defaults={
            "workspace": workspace,
            "api_key": f"synthetic_protect_key_{uuid.uuid4().hex[:8]}",
            "secret_key": f"synthetic_protect_secret_{uuid.uuid4().hex[:8]}",
            "name": "Synthetic Protect Key",
            "enabled": True,
            "type": "user",
        },
    )
    api_client.credentials(
        HTTP_X_API_KEY=org_key.api_key,
        HTTP_X_SECRET_KEY=org_key.secret_key,
    )

    gateway_calls: list[dict] = []

    def fake_gateway(payload, **_kwargs):
        gateway_calls.append(payload)
        is_flash = payload.get("model") == "protect_flash"
        reply = FLASH_SAFE if is_flash else PROTECT_PASSED_XML
        return _gateway_completion(reply)

    with (
        patch.object(LLM, "_init_client", return_value=None),
        patch.object(LLM, "_try_gateway_completion", side_effect=fake_gateway),
    ):
        yield SimpleNamespace(
            client=api_client,
            organization=organization,
            workspace=workspace,
            user=user,
            cost_calls=cost_calls,
            gateway_calls=gateway_calls,
        )


def _make_agent_template(name: str, eval_id: int) -> EvalTemplate:
    rubric = (
        f"Evaluate {name} carefully across multiple paragraphs.\n"
        "Return Passed when compliant and Failed otherwise.\n"
        "<input>{{input}}</input>"
    )
    template, _ = EvalTemplate.no_workspace_objects.update_or_create(
        name=name,
        organization=None,
        defaults={
            "workspace": None,
            "owner": OwnerChoices.SYSTEM.value,
            "eval_id": eval_id,
            "eval_type": "agent",
            "criteria": rubric,
            "choices": ["Passed", "Failed"],
            "config": {
                "eval_type_id": "AgentEvaluator",
                "required_keys": ["input"],
                "output": "Pass/Fail",
                "rule_prompt": rubric,
            },
            "visible_ui": True,
        },
    )
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        organization=None,
        workspace=None,
    )
    template.refresh_from_db()
    return template


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("rule_name", "eval_id", "expected_alias"),
    [
        ("toxicity", 991001, "protect_toxicity"),
        ("pii", 991002, "protect_privacy"),
        ("bias_detection", 991003, "protect_bias"),
        ("prompt_injection", 991004, "protect_prompt_injection"),
    ],
)
def test_new_eval_runs_supported_protect_rules_without_rule_prompt_fallback(
    sdk_protect_env,
    rule_name,
    eval_id,
    expected_alias,
):
    _make_agent_template(rule_name, eval_id)

    with capture_logs() as logs:
        response = sdk_protect_env.client.post(
            NEW_EVAL_URL,
            {
                "eval_name": rule_name,
                "inputs": {"input": "synthetic benign message"},
                "model": "protect",
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    evaluations = response.json()["result"][0]["evaluations"]
    assert len(evaluations) == 1
    assert evaluations[0]["output"] == "Passed"
    assert len(sdk_protect_env.gateway_calls) == 1
    assert sdk_protect_env.gateway_calls[0]["model"] == expected_alias
    assert not [e for e in logs if e.get("log_level") in ("error", "exception")]


@pytest.mark.django_db
def test_new_eval_supports_protect_flash_and_explicit_metric_alias_models(
    sdk_protect_env,
):
    custom_name = f"custom_tone_{uuid.uuid4().hex[:6]}"
    _make_agent_template(custom_name, 991010)
    _make_agent_template("protect_flash", 991011)

    # 1. model="protect_flash" runs Protect Flash on any template rule.
    sdk_protect_env.gateway_calls.clear()
    flash_resp = sdk_protect_env.client.post(
        NEW_EVAL_URL,
        {
            "eval_name": custom_name,
            "inputs": {"input": "synthetic message"},
            "model": "protect_flash",
        },
        format="json",
    )
    assert flash_resp.status_code == status.HTTP_200_OK, flash_resp.content
    assert sdk_protect_env.gateway_calls[0]["model"] == "protect_flash"

    # 2. eval_name="protect_flash" with model="protect" routes to protect_flash.
    sdk_protect_env.gateway_calls.clear()
    tpl_flash = sdk_protect_env.client.post(
        NEW_EVAL_URL,
        {
            "eval_name": "protect_flash",
            "inputs": {"input": "synthetic message"},
            "model": "protect",
        },
        format="json",
    )
    assert tpl_flash.status_code == status.HTTP_200_OK, tpl_flash.content
    assert sdk_protect_env.gateway_calls[0]["model"] == "protect_flash"

    # 3. Explicit per-metric alias model="protect_toxicity" runs on a custom template.
    sdk_protect_env.gateway_calls.clear()
    alias_resp = sdk_protect_env.client.post(
        NEW_EVAL_URL,
        {
            "eval_name": custom_name,
            "inputs": {"input": "synthetic message"},
            "model": "protect_toxicity",
        },
        format="json",
    )
    assert alias_resp.status_code == status.HTTP_200_OK, alias_resp.content
    assert sdk_protect_env.gateway_calls[0]["model"] == "protect_toxicity"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("inputs_payload", "is_async", "extra_body"),
    [
        ({"input": "synthetic message"}, False, {"model": "protect"}),
        (
            {"input": ["first message", "second message"]},
            False,
            {"model": "protect"},
        ),
        ({"input": "synthetic async message"}, True, {"model": "protect"}),
        (
            {"input": "synthetic async override"},
            True,
            {"config": {"run_config": {"model": "protect"}}},
        ),
    ],
    ids=["sync-single", "sync-batch", "async-single", "async-run-config-override"],
)
def test_new_eval_rejects_unsupported_protect_rule_before_charge_without_error_log(
    sdk_protect_env,
    inputs_payload,
    is_async,
    extra_body,
):
    _make_agent_template("tone", 991020)

    with (
        capture_logs() as logs,
        patch("tfc.temporal.evaluations.start_evaluation_workflow") as start_wf,
    ):
        response = sdk_protect_env.client.post(
            NEW_EVAL_URL,
            {
                "eval_name": "tone",
                "inputs": inputs_payload,
                "is_async": is_async,
                **extra_body,
            },
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "Unsupported Protect rule: tone" in response.json()["message"]
    assert sdk_protect_env.cost_calls == []
    assert sdk_protect_env.gateway_calls == []
    start_wf.assert_not_called()
    warnings = [e for e in logs if e.get("event") == "sdk_protect_rule_unsupported"]
    assert warnings
    assert not [e for e in logs if e.get("log_level") in ("error", "exception")]
    assert not [e for e in logs if e.get("exc_info")]


@pytest.mark.django_db
def test_v1_eval_unsupported_protect_rule_returns_400_without_error_log(
    sdk_protect_env,
):
    tone_template = _make_agent_template("tone", 991030)

    with capture_logs() as logs:
        response = sdk_protect_env.client.post(
            V1_EVAL_URL,
            {
                "inputs": [{"input": "synthetic message"}],
                "config": {str(tone_template.eval_id): {}},
            },
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "Unsupported Protect rule: tone" in response.json()["message"]
    assert sdk_protect_env.gateway_calls == []
    assert not [e for e in logs if e.get("log_level") in ("error", "exception")]
    assert not [e for e in logs if e.get("exc_info")]


def test_protect_helper_metric_normalization_and_model_helpers():
    assert ProtectHelper.resolve_metric("bias-detection") == "bias"
    assert ProtectHelper.resolve_metric("prompt-injection") == "prompt_injection"
    assert ProtectHelper.resolve_metric("data-privacy-compliance") == "privacy"
    assert ProtectHelper.resolve_metric("protect_toxicity") == "toxicity"
    flash_alias = ProtectHelper.resolve_alias("protect_flash", is_flash=False)
    assert flash_alias == "protect_flash"
    assert ProtectHelper.protect_call_type_for_model("protect") == "protect"
    assert ProtectHelper.protect_call_type_for_model("protect_toxicity") == "protect"
    flash_kind = ProtectHelper.protect_call_type_for_model("protect_flash")
    assert flash_kind == "protect_flash"
    assert ProtectHelper.protect_call_type_for_model("gpt-4o") is None
    assert ProtectHelper.is_metric_alias("protect_privacy") is True
    assert ProtectHelper.is_metric_alias("protect") is False

    with pytest.raises(UnsupportedProtectRule, match="Unsupported Protect rule: tone"):
        ProtectHelper.resolve_metric("tone")

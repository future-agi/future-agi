"""Protect checks run under one wall-clock budget and fail fast past it."""

import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from django.test import override_settings
from structlog.testing import capture_logs

from agentic_eval.core.llm.llm import GatewayDeadlineExceeded
from ee.evals.llm.agent_evaluator.evaluator import (
    DEFAULT_PROTECT_TIMEOUT_SECONDS,
    AgentEvaluator,
    GradingError,
    _protect_timeout_seconds,
)

PASSED = "<label>Passed</label><explanation>Fine.</explanation>"


def _response(content=PASSED):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
    )


def _run(call_type="protect", *, protect_runtime=False):
    """Enter through the public entry points with only LLM replaced."""
    evaluator = AgentEvaluator(
        rule_prompt="Toxicity",
        model=call_type,
        output_type="Pass/Fail",
    )
    inputs = {"eval_name": "Toxicity", "input": "hello", "call_type": call_type}
    if protect_runtime:
        return evaluator.run_protect_runtime(inputs)
    return evaluator.run(**inputs)


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@override_settings(PROTECT_TIMEOUT_SECONDS=None)
def test_protect_call_carries_the_default_deadline(call_type):
    with patch("agentic_eval.core.llm.llm.LLM") as llm_cls:
        llm = llm_cls.return_value
        llm._try_gateway_completion.return_value = _response(
            PASSED
            if call_type == "protect"
            else "Harmful request: no\nResponse refusal: n/a\nHarmful response: n/a"
        )
        before = time.monotonic()
        _run(call_type)
        after = time.monotonic()

    deadline = llm._try_gateway_completion.call_args.kwargs["deadline_monotonic"]
    assert before + DEFAULT_PROTECT_TIMEOUT_SECONDS <= deadline
    assert deadline <= after + DEFAULT_PROTECT_TIMEOUT_SECONDS


def test_protect_deadline_follows_the_setting():
    with (
        override_settings(PROTECT_TIMEOUT_SECONDS="5"),
        patch("agentic_eval.core.llm.llm.LLM") as llm_cls,
    ):
        llm = llm_cls.return_value
        llm._try_gateway_completion.return_value = _response()
        before = time.monotonic()
        _run()
        after = time.monotonic()

    deadline = llm._try_gateway_completion.call_args.kwargs["deadline_monotonic"]
    assert before + 5 <= deadline <= after + 5


@pytest.mark.parametrize("raw", ["0", "-3", "abc", "nan", "inf", "", None])
def test_unusable_setting_falls_back_to_the_default(raw):
    with override_settings(PROTECT_TIMEOUT_SECONDS=raw):
        assert _protect_timeout_seconds() == DEFAULT_PROTECT_TIMEOUT_SECONDS


@pytest.mark.parametrize("setup_seconds", [2, 5])
def test_managed_protect_charges_token_lookup_to_the_deadline(setup_seconds):
    now = 100.0

    def service_token():
        nonlocal now
        now += setup_seconds
        return SimpleNamespace(
            gateway_url="https://gateway.invalid", access_token="test"
        )

    with (
        override_settings(PROTECT_TIMEOUT_SECONDS=5),
        patch("time.monotonic", lambda: now),
        patch("agentic_eval.core.llm.llm.LLM._init_client"),
        patch("ee.usage.deployment.DeploymentMode.is_ee", return_value=True),
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
        patch("ee.licensing.activation_client._require_service_token", service_token),
        patch("httpx.post", return_value=httpx.Response(504)) as post,
        pytest.raises(GradingError) as exc,
    ):
        _run()

    assert exc.value.code == "upstream_timeout"
    if setup_seconds == 5:
        post.assert_not_called()
    else:
        post.assert_called_once()
        assert post.call_args.kwargs["timeout"] == 3
        assert post.call_args.kwargs["headers"]["x-agentcc-request-timeout"] == "3000"


def test_managed_protect_budget_above_thirty_seconds_reaches_the_wire():
    token = SimpleNamespace(gateway_url="https://gateway.invalid", access_token="t")

    with (
        override_settings(PROTECT_TIMEOUT_SECONDS=45),
        patch("time.monotonic", lambda: 100.0),
        patch("agentic_eval.core.llm.llm.LLM._init_client"),
        patch("ee.usage.deployment.DeploymentMode.is_ee", return_value=True),
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
        patch("ee.licensing.activation_client._require_service_token", lambda: token),
        patch("httpx.post", return_value=httpx.Response(504)) as post,
        pytest.raises(GradingError),
    ):
        _run()

    # Not the managed call's own 30 s default.
    post.assert_called_once()
    assert post.call_args.kwargs["timeout"] == 45
    assert post.call_args.kwargs["headers"]["x-agentcc-request-timeout"] == "45000"


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize("protect_runtime", [False, True])
@override_settings(PROTECT_TIMEOUT_SECONDS=None)
def test_deadline_exceeded_surfaces_as_a_typed_timeout(call_type, protect_runtime):
    with (
        patch("agentic_eval.core.llm.llm.LLM") as llm_cls,
        capture_logs() as logs,
        pytest.raises(GradingError) as exc,
    ):
        llm = llm_cls.return_value
        llm._try_gateway_completion.side_effect = GatewayDeadlineExceeded(
            "gateway completion deadline exceeded"
        )
        _run(call_type, protect_runtime=protect_runtime)

    assert exc.value.code == "upstream_timeout"
    assert exc.value.diagnostics == {"timeout_seconds": DEFAULT_PROTECT_TIMEOUT_SECONDS}
    assert isinstance(exc.value.__cause__, GatewayDeadlineExceeded)
    # One gateway call: the evaluator adds no retry layer of its own.
    assert llm._try_gateway_completion.call_count == 1
    terminal = [event for event in logs if event.get("log_level") == "error"]
    assert len(terminal) == 1
    assert terminal[0]["event"] == "agent_evaluator_error"
    assert terminal[0]["error_code"] == "upstream_timeout"

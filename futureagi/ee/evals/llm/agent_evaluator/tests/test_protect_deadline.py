"""Protect checks run under one wall-clock budget and fail fast past it."""

import time
from types import SimpleNamespace
from unittest.mock import patch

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
def test_protect_call_carries_the_default_deadline(call_type):
    with patch("agentic_eval.core.llm.llm.LLM") as llm_cls:
        llm = llm_cls.return_value
        llm._requires_managed_transport.return_value = False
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
        llm._requires_managed_transport.return_value = False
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


def test_managed_transport_keeps_its_own_bounds():
    # The managed transport refuses bounded calls; Protect must not be
    # turned into an outage there by passing it a deadline.
    with patch("agentic_eval.core.llm.llm.LLM") as llm_cls:
        llm = llm_cls.return_value
        llm._requires_managed_transport.return_value = True
        llm._try_gateway_completion.return_value = _response()
        _run()

    assert llm._try_gateway_completion.call_args.kwargs["deadline_monotonic"] is None


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize("protect_runtime", [False, True])
def test_deadline_exceeded_surfaces_as_a_typed_timeout(call_type, protect_runtime):
    with (
        patch("agentic_eval.core.llm.llm.LLM") as llm_cls,
        capture_logs() as logs,
        pytest.raises(GradingError) as exc,
    ):
        llm = llm_cls.return_value
        llm._requires_managed_transport.return_value = False
        llm._try_gateway_completion.side_effect = GatewayDeadlineExceeded(
            "tool completion deadline exceeded"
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

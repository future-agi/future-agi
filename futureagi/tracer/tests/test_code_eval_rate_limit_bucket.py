"""Unit tests verifying tracer and eval-task code evaluators use code_evaluator."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tfc.constants.api_calls import APICallTypeChoices
from tfc.tests import usage_refusal_fixtures
from tracer.services.eval_tasks.run_entry import _usage_refusal
from tracer.utils.eval import (
    _enforce_tracer_routed_usage_limit,
    _tracer_eval_api_call_type,
)

usage_refusals = usage_refusal_fixtures.usage_refusals


def test_tracer_eval_api_call_type_buckets_code_eval_under_code_evaluator():
    code_by_type = SimpleNamespace(eval_type="code", config={})
    code_by_id = SimpleNamespace(
        eval_type="llm", config={"eval_type_id": "CustomCodeEval"}
    )

    assert (
        _tracer_eval_api_call_type("turing_large", template=code_by_type)
        == APICallTypeChoices.CODE_EVALUATOR.value
    )
    assert (
        _tracer_eval_api_call_type("", template=code_by_type)
        == APICallTypeChoices.CODE_EVALUATOR.value
    )
    assert (
        _tracer_eval_api_call_type("turing_large", template=code_by_id)
        == APICallTypeChoices.CODE_EVALUATOR.value
    )


def test_tracer_eval_api_call_type_keeps_llm_eval_on_turing_large_evaluator():
    llm_template = SimpleNamespace(
        eval_type="llm", config={"eval_type_id": "CustomPromptEvaluator"}
    )

    assert (
        _tracer_eval_api_call_type("turing_large", template=llm_template)
        == APICallTypeChoices.TURING_LARGE_EVALUATOR.value
    )


def test_eval_task_usage_limit_checks_code_evaluator_bucket():
    config = SimpleNamespace(
        model="turing_large",
        config={},
        eval_template=SimpleNamespace(
            template_type="single",
            eval_type="code",
            config={"eval_type_id": "CustomCodeEval"},
        ),
    )
    project = SimpleNamespace(organization_id="org-123")
    mock_check = MagicMock(return_value=SimpleNamespace(allowed=True))

    with patch("ee.usage.services.metering.check_usage", mock_check):
        result = _usage_refusal(config, project)

    assert result is None
    mock_check.assert_called_once_with(
        "org-123", APICallTypeChoices.CODE_EVALUATOR.value
    )


@pytest.mark.requires_ee
@pytest.mark.parametrize("logged", [False, True])
def test_a_refused_tracer_eval_is_reported_once_and_still_raises(
    monkeypatch, usage_refusals, logged
):
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult

    paused = CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        reason="Usage is paused",
        dimension="ai_credits",
    )
    monkeypatch.setattr("ee.usage.services.metering.check_usage", lambda *_args: paused)
    row = MagicMock(status="processing") if logged else None

    with pytest.raises(UsageLimitExceeded) as refused:
        _enforce_tracer_routed_usage_limit(
            SimpleNamespace(id="org-1"),
            "turing_large_evaluator",
            api_call_log_row=row,
        )

    assert refused.value.check_result is paused
    if logged:
        assert row.status == "error"
        row.save.assert_called_once_with(update_fields=["status"])
    usage_refusals.assert_one_warning("org-1")

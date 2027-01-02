"""Tests that evaluation test runs honor the configured output format."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from evaluations.engine.formatting import format_eval_value
from model_hub.views.utils.evals import _resolve_test_output_type, run_eval_func


@pytest.mark.unit
@pytest.mark.parametrize(
    ("config", "template_config", "expected"),
    [
        ({"output": "Pass/Fail"}, {"output": "score"}, "Pass/Fail"),
        ({"config": {"output": "Pass/Fail"}}, {"output": "score"}, "Pass/Fail"),
        ({"config": {"output": "score"}}, {}, "score"),
        ({"config": {"output": "numeric"}}, {}, "numeric"),
        ({"config": {"output": "reason"}}, {}, "reason"),
        ({"output": None, "config": {"output": "Pass/Fail"}}, {}, "Pass/Fail"),
        ({}, {"output": "Pass/Fail"}, "Pass/Fail"),
        ({}, {}, "choices"),
    ],
)
def test_resolve_test_output_type_honors_configured_format(
    config, template_config, expected
):
    template = SimpleNamespace(config=template_config)
    assert _resolve_test_output_type(config, template) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("output_type", "raw_result", "expected"),
    [
        (
            "Pass/Fail",
            {
                "data": True,
                "failure": False,
                "reason": "Meets criteria",
                "runtime": 12,
                "model": "gpt-4o-mini",
                "metrics": [],
                "metadata": {},
            },
            "Passed",
        ),
        (
            "Pass/Fail",
            {
                "data": False,
                "failure": True,
                "reason": "Missed criteria",
                "runtime": 12,
                "model": "gpt-4o-mini",
                "metrics": [],
                "metadata": {},
            },
            "Failed",
        ),
        (
            "score",
            {
                "data": None,
                "failure": False,
                "reason": "Good score",
                "runtime": 10,
                "model": "gpt-4o-mini",
                "metrics": [{"name": "score", "value": 0.85}],
                "metadata": {},
            },
            0.85,
        ),
        (
            "reason",
            {
                "data": None,
                "failure": False,
                "reason": "Detailed explanation",
                "runtime": 10,
                "model": "gpt-4o-mini",
                "metrics": [],
                "metadata": {},
            },
            "Detailed explanation",
        ),
    ],
)
def test_run_eval_func_test_mode_formats_configured_output_type(
    output_type, raw_result, expected
):
    template = SimpleNamespace(
        id="tpl-1",
        name="custom-judge",
        config={"eval_type_id": "CustomPromptEvaluator", "output": output_type},
        choice_scores=None,
        multi_choice=False,
        choices=["Passed", "Failed"] if output_type == "Pass/Fail" else [],
        model="gpt-4o-mini",
    )
    config = {
        "name": "custom-judge",
        "template_type": "Llm",
        "config": {
            "eval_type_id": "CustomPromptEvaluator",
            "output": output_type,
            "model": "gpt-4o-mini",
        },
    }
    fake_runner = MagicMock()
    fake_runner.eval_template = template
    fake_runner.eval_instance = MagicMock()
    fake_runner.eval_instance.cost = {}
    fake_runner.eval_instance.token_usage = {}
    fake_runner.get_eval_instance.return_value = fake_runner.eval_instance
    fake_runner.map_fields.return_value = {"input": "hello"}
    fake_runner.format_output.side_effect = (
        lambda result_data, eval_template=None, **_kw: format_eval_value(
            result_data, eval_template
        )
    )
    org = SimpleNamespace(id="org-1")

    with (
        patch(
            "model_hub.views.utils.evals._prepare_eval_template_for_call",
            return_value=(template, None, False),
        ),
        patch(
            "model_hub.views.utils.evals.EvaluationRunner",
            return_value=fake_runner,
        ),
        patch(
            "model_hub.views.utils.evals._resolve_preview_examples_for_run",
            return_value=None,
        ),
        patch(
            "model_hub.views.utils.evals._get_api_call_type",
            return_value="eval_llm",
        ),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            "model_hub.views.utils.evals.log_and_deduct_cost_for_api_request",
            None,
        ),
        patch("model_hub.views.utils.evals.validate_eval_configuration"),
        patch(
            "model_hub.utils.eval_input_validation.validate_eval_inputs",
            side_effect=lambda _tpl, kw: (None, kw),
        ),
        patch(
            "model_hub.views.utils.evals.extract_raw_result",
            return_value=raw_result,
        ),
    ):
        result = run_eval_func(
            config,
            {"input": "hello"},
            template,
            org,
            type="user_built",
            model="gpt-4o-mini",
            eval_id="CustomPromptEvaluator",
            test=True,
            source="eval_playground_test",
        )

    assert result["output"] == expected
    assert result["output_type"] == output_type

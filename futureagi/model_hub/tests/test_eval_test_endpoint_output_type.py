"""A test-mode ``run_eval_func`` call formats the result by the output type the
request parser stored in the nested config, not as raw "choices"."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import model_hub.views.utils.evals as evals_module
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.evals import prepare_user_eval_config

pytestmark = [pytest.mark.unit, pytest.mark.django_db, pytest.mark.requires_ee]


@pytest.fixture
def template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="test-output-type-judge",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "v1",
            "output": "Pass/Fail",
            "config": {},
        },
    )


@pytest.fixture
def judge(monkeypatch):
    """Install a judge fake whose verdict a test sets through ``verdict``."""

    class FakeJudge:
        verdict = {"label": "Pass", "failure": False}
        metrics = None

        def __init__(self, **kwargs):
            pass

        def run(self, **_kwargs):
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": {"result": type(self).verdict["label"]},
                        "failure": type(self).verdict["failure"],
                        "reason": "because",
                        "runtime": 0.01,
                        "model": "turing_large",
                        "metrics": type(self).metrics,
                        "metadata": None,
                    }
                ]
            )

    from tfc.constants.api_calls import APICallStatusChoices

    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        return SimpleNamespace(
            log_id="log-001",
            config=json.dumps(config or {}),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )

    monkeypatch.setattr(evals_module, "CustomPromptEvaluator", FakeJudge)
    monkeypatch.setattr(
        evals_module, "log_and_deduct_cost_for_api_request", _fake_log_and_deduct
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"input": "hello"},
    )
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        lambda template, run_kwargs, **_kw: (None, run_kwargs),
    )
    return FakeJudge


def _parsed_request(output_type, **extra):
    # The request parser's output: the type has no top-level `output` key.
    return prepare_user_eval_config(
        {
            "template_type": "Futureagi",
            "criteria": "be right",
            "output_type": output_type,
            **extra,
        }
    )


def _run(config, template, organization, workspace):
    return evals_module.run_eval_func(
        config,
        {"input": "hello"},
        template,
        organization,
        workspace=workspace,
        test=True,
    )


def test_pass_fail_test_run_is_formatted_as_passed(
    template, organization, workspace, judge
):
    config = _parsed_request("Pass/Fail")
    assert "output" not in config

    result = _run(config, template, organization, workspace)

    assert result["output"] == "Passed"
    assert result["output_type"] == "Pass/Fail"


def test_failing_verdict_is_formatted_as_failed(
    template, organization, workspace, judge
):
    judge.verdict = {"label": "Fail", "failure": True}

    result = _run(_parsed_request("Pass/Fail"), template, organization, workspace)

    assert result["output"] == "Failed"


def test_reason_output_type_in_nested_config_is_honoured(
    template, organization, workspace, judge
):
    template.config = {**template.config, "output": "reason"}
    template.save(update_fields=["config"])

    result = _run(_parsed_request("reason"), template, organization, workspace)

    assert result["output"] == "because"


def test_template_output_type_is_used_when_the_request_names_none(
    template, organization, workspace, judge
):
    result = _run(_parsed_request(None), template, organization, workspace)

    assert result["output"] == "Passed"


def test_explicit_top_level_output_wins(template, organization, workspace, judge):
    config = _parsed_request("Pass/Fail")
    config["output"] = "reason"

    result = _run(config, template, organization, workspace)

    assert result["output"] == "because"


def test_no_output_type_anywhere_falls_back_to_choices(
    template, organization, workspace, judge
):
    template.config = {"eval_type_id": "CustomPromptEvaluator", "rule_prompt": "v1"}
    template.save(update_fields=["config"])

    result = _run(_parsed_request(None), template, organization, workspace)

    assert result["output"] == "Pass"


@pytest.mark.parametrize("output_type", ["score", "numeric"])
def test_metric_output_types_use_the_first_metric_value(
    template, organization, workspace, judge, output_type
):
    judge.metrics = [{"value": 0.7}]
    template.config = {**template.config, "output": output_type}
    template.save(update_fields=["config"])

    result = _run(_parsed_request(output_type), template, organization, workspace)

    assert result["output"] == 0.7


@pytest.mark.parametrize(
    ("config", "template_config", "expected"),
    [
        pytest.param({"output": "score"}, {"output": "reason"}, "score", id="top"),
        pytest.param(
            {"config": {"output": "numeric"}},
            {"output": "reason"},
            "numeric",
            id="nested",
        ),
        pytest.param({"config": None}, {"output": "reason"}, "reason", id="template"),
        pytest.param({"config": {"output": None}}, {}, "choices", id="fallback"),
    ],
)
def test_resolve_test_output_type_order(config, template_config, expected):
    template = SimpleNamespace(config=template_config)

    assert evals_module._resolve_test_output_type(config, template) == expected

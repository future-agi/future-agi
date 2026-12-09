"""`run_eval_func` must not turn an evaluator that returned no result into a pass.

An empty, missing or unreadable result raises MissingEvalResult before anything is
formatted or any usage is emitted; the API call is recorded as an error and its
reservation is reversed. A genuine verdict, a failed one included, behaves as before.
The evaluator is a fake and the usage entry points are recorders. Synthetic data only.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import model_hub.views.utils.evals as evals_module
from evaluations.engine.formatting import MissingEvalResult
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = [pytest.mark.unit, pytest.mark.django_db, pytest.mark.requires_ee]


@pytest.fixture
def template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="missing-result-judge",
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
def harness(monkeypatch):
    """Fake evaluator plus recorders for formatting, refunds and usage."""
    seen = SimpleNamespace(rows=[], formatted=[], refunds=[], usage=[])

    class FakeEvaluator:
        eval_results = None

        def __init__(self, **kwargs):
            pass

        def run(self, **_kwargs):
            return SimpleNamespace(eval_results=type(self).eval_results)

    def log_and_deduct(organization, api_call_type, config=None, **_kw):
        row = SimpleNamespace(
            log_id="log-001",
            config=json.dumps(config or {}),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )
        seen.rows.append(row)
        return row

    def format_output(*_args, **kwargs):
        seen.formatted.append(kwargs)
        return "Passed"

    monkeypatch.setattr(evals_module, "CustomPromptEvaluator", FakeEvaluator)
    monkeypatch.setattr(
        evals_module, "log_and_deduct_cost_for_api_request", log_and_deduct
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
        "model_hub.views.utils.evals.EvaluationRunner.format_output", format_output
    )
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        lambda template, run_kwargs, **_kw: (None, run_kwargs),
    )
    monkeypatch.setattr(
        "ee.usage.utils.usage_entries.refund_cost_for_api_call",
        lambda row, *args, **kwargs: seen.refunds.append(row),
    )
    # Both ways run_eval_func can emit success usage.
    monkeypatch.setattr(
        evals_module,
        "_emit_jev_usage_billed",
        lambda *args, **kwargs: seen.usage.append("jev") or 1,
    )
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda *args, **kwargs: seen.usage.append("emit"),
    )
    seen.evaluator = FakeEvaluator
    return seen


def _run(template, organization, workspace):
    return evals_module.run_eval_func(
        {"config": {}, "run_config": {}},
        {"input": "x"},
        template,
        organization,
        workspace=workspace,
    )


NO_RESULTS = [
    pytest.param([], id="empty-list"),
    pytest.param([None], id="none-in-list"),
    pytest.param([{}], id="empty-row"),
    pytest.param([[]], id="empty-wrapped-row"),
    pytest.param([{"runtime": 0.1, "model": "synthetic"}], id="runtime-only"),
    pytest.param(None, id="no-results"),
]


@pytest.mark.parametrize("eval_results", NO_RESULTS)
def test_no_result_raises_before_formatting_and_emits_no_usage(
    eval_results, template, organization, workspace, harness
):
    harness.evaluator.eval_results = eval_results

    with pytest.raises(MissingEvalResult):
        _run(template, organization, workspace)

    # Nothing was formatted (so no Passed), no usage was emitted, and the
    # API call is an error whose reservation was reversed.
    assert harness.formatted == []
    assert harness.usage == []
    [row] = harness.rows
    assert row.status == APICallStatusChoices.ERROR.value
    assert harness.refunds == [row]


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(
            {"data": {"input": "x"}, "failure": False, "reason": "ok"}, id="passed"
        ),
        pytest.param(
            {"data": {"input": "x"}, "failure": True, "reason": "wrong"}, id="failed"
        ),
    ],
)
def test_a_genuine_verdict_is_formatted_and_billed_as_before(
    result, template, organization, workspace, harness
):
    harness.evaluator.eval_results = [result]

    _run(template, organization, workspace)

    # The verdict is formatted from what the evaluator returned, and the call
    # stays a success: a failed verdict is a completed evaluation.
    [formatted] = harness.formatted
    assert formatted["result_data"]["failure"] == result["failure"]
    [row] = harness.rows
    assert row.status == APICallStatusChoices.SUCCESS.value
    assert harness.refunds == []

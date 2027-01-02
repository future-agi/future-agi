"""Exercise both eval runners through result persistence and billing settlement."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import model_hub.tasks  # noqa: F401 (initialize before tracer.utils.eval)
from agentic_eval.core_evals.fi_utils.evals_result import BatchRunResult
from evaluations.engine import runner
from model_hub.models.choices import StatusType
from model_hub.models.run_prompt import PromptEvalConfig, PromptTemplate, PromptVersion
from model_hub.views import prompt_template as workbench
from tfc.constants.api_calls import APICallStatusChoices
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.utils import eval as tracer_eval

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

NO_RESULT = "The evaluator returned no result."
result_cases = pytest.mark.parametrize(
    "batch,expected",
    [
        pytest.param(BatchRunResult(eval_results=[None]), None, id="none-entry"),
        pytest.param(BatchRunResult(eval_results=[]), None, id="empty-batch"),
        pytest.param(SimpleNamespace(), None, id="missing-list"),
        pytest.param(BatchRunResult(eval_results=["unreadable"]), None, id="not-a-row"),
        pytest.param(BatchRunResult(eval_results=[{}]), None, id="empty-row"),
        # A negative verdict is still a completed (billable) evaluation.
        pytest.param(
            BatchRunResult(eval_results=[[{"failure": True}]]), "Failed", id="graded"
        ),
    ],
)


@pytest.fixture
def evaluator(batch, eval_template, monkeypatch):
    eval_template.config = {"eval_type_id": "Contains", "output": "Pass/Fail"}
    eval_template.save(update_fields=["config"])
    instance = SimpleNamespace(run=Mock(return_value=batch))
    monkeypatch.setattr(runner, "create_eval_instance", lambda **kw: (instance, None))
    monkeypatch.setattr(
        workbench.EvaluationRunner, "_create_eval_instance", lambda *a, **kw: instance
    )
    return instance


@pytest.fixture
def check_billing(monkeypatch):
    from ee.usage.models.usage import APICallLog

    calls, events = [], []

    def reserve(organization, *, config, source, source_id, workspace, **kwargs):
        row = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            config=json.dumps(config, default=str),
            status=APICallStatusChoices.PROCESSING.value,
            source=source,
            source_id=str(source_id),
            cost=1,
            deducted_cost=1,
        )
        calls.append(row)
        return row

    monkeypatch.setattr(workbench, "log_and_deduct_cost_for_api_request", reserve)
    monkeypatch.setattr(tracer_eval, "log_and_deduct_cost_for_api_request", reserve)
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)

    def check(expected):
        [row] = calls
        row.refresh_from_db()
        output = json.loads(row.config)["output"]
        refunds = APICallLog.objects.filter(refund_parent_id=str(row.id))
        assert output["output"] == expected
        eval_events = [e for e in events if "source_id" in (e.properties or {})]
        if expected is None:
            assert row.status == APICallStatusChoices.ERROR.value
            assert output["reason"] == NO_RESULT
            assert refunds.get().cost == row.deducted_cost
            assert eval_events == []
        else:
            assert row.status == APICallStatusChoices.SUCCESS.value
            assert not refunds.exists()
            assert len(eval_events) == 1
            assert eval_events[0].properties["source_id"] == row.source_id

    return check


@result_cases
def test_workbench_result_billing(
    batch,
    expected,
    evaluator,
    eval_template,
    organization,
    workspace,
    check_billing,
    monkeypatch,
):
    prompt = PromptTemplate.objects.create(
        name="Test prompt", organization=organization, workspace=workspace
    )
    execution = PromptVersion.objects.create(
        original_template=prompt, template_version="1"
    )
    binding = PromptEvalConfig.objects.create(
        prompt_template=prompt,
        eval_template=eval_template,
        mapping={"response": "output_prompt"},
    )
    monkeypatch.setattr(workbench, "track_running_eval_count", lambda **kw: None)
    workbench.PromptTemplateViewSet().run_eval_id(
        prompt_eval_config_id=binding.id,
        response="Example response",
        messages_with_replacement=[],
        variable_combination={},
        organization_id=organization.id,
        template=prompt,
        evaluation=binding,
        eval_results=None,
        execution=execution,
        run_index=0,
        i=0,
    )

    evaluator.run.assert_called_once()
    execution.refresh_from_db()
    [result] = execution.evaluation_results[str(binding.id)]["results"]
    assert result["value"] == expected
    if expected is None:
        assert result["status"] == StatusType.ERROR.value
        assert result["meta"]["reason"] == NO_RESULT
    else:
        assert result["status"] == StatusType.COMPLETED.value
    check_billing(expected)


@result_cases
@pytest.mark.parametrize("target", ["span", "trace", "session"])
def test_tracer_result_billing(
    batch,
    expected,
    target,
    evaluator,
    custom_eval_config,
    trace,
    trace_session,
    check_billing,
):
    kwargs = {"eval_task_id": None, "run_params": {"response": "Example response"}}
    if target != "session":
        # The caller already resolved the span; no ClickHouse mirror is needed.
        observation_span = ObservationSpan.objects.create(
            id="billing-span",
            trace=trace,
            project=trace.project,
            name="Test span",
            observation_type="llm",
            status="OK",
        )
    if target == "span":
        # Span reruns update the existing row rather than creating another one.
        EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            output_bool=True,
        )
        tracer_eval._execute_evaluation(
            observation_span_id=observation_span.id,
            observation_span=observation_span,
            custom_eval_config_id=custom_eval_config.id,
            type=tracer_eval.OBSERVE,
            **kwargs,
        )
    elif target == "trace":
        tracer_eval._execute_evaluation_for_trace(
            trace=observation_span.trace,
            anchor_span=observation_span,
            custom_eval_config=custom_eval_config,
            **kwargs,
        )
    else:
        tracer_eval._execute_evaluation_for_session(
            trace_session=trace_session, custom_eval_config=custom_eval_config, **kwargs
        )

    evaluator.run.assert_called_once()
    log = EvalLogger.objects.get(custom_eval_config=custom_eval_config)
    if expected is None:
        assert log.error
        assert log.output_str == "ERROR"
        assert log.output_bool is None
        assert log.results_explanation["reason"] == NO_RESULT
    else:
        assert not log.error
        assert log.output_bool is False
    check_billing(expected)

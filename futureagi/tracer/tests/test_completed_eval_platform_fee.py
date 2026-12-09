"""A completed answer earns the platform fee even if provider USD is missing."""
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

import model_hub.tasks  # noqa: F401 -- initialize task imports before eval helpers
from agentic_eval.core_evals.fi_evals.grounded.wrapper import AnswerSimilarity
from evaluations.engine.runner import EvalResult
from tracer.models.eval_task import EvalTaskCost
from tracer.services.eval_tasks.entries import writing_onto_entry
from tracer.utils import eval as observe

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]
FEE = Decimal("0.003")


@pytest.fixture
def emitted(monkeypatch):
    config = SimpleNamespace(
        get_eval_per_run_fee=lambda: FEE,
        calculate_ai_credits=lambda usd: 100 * usd,
    )
    monkeypatch.setattr("ee.usage.services.config.BillingConfig.get", lambda: config)
    events = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    return events


def completed(evaluator, *, failure=False):
    return EvalResult(
        value=not failure, data={"input": "text"}, reason="verdict", failure=failure,
        runtime=0.01, model_used=None, metrics=None, metadata={}, output_type="Pass/Fail",
        cost=getattr(evaluator, "cost", None), token_usage={}, evaluator=evaluator,
    )


@pytest.mark.parametrize("path", ["primary", "shared"])
@pytest.mark.parametrize("owned,local", [(False, False), (True, False), (True, True)])
def test_completed_run_without_reported_usd(
    monkeypatch, custom_eval_config, organization, workspace, emitted, stub_cost_log,
    path, owned, local,
):
    from model_hub.views.utils import evals

    evaluator = AnswerSimilarity(comparator={"default": "CosineSimilarity"}) if local else SimpleNamespace()
    task, entry = uuid4(), uuid4()
    template = custom_eval_config.eval_template
    with writing_onto_entry(str(entry), task_id=str(task), config_hash="config") if owned else nullcontext():
        if path == "primary":
            target = dict(target_type="span", target_id="span", custom_eval_config=custom_eval_config)
            result, run_id, step_id = observe._run_eval_with_cost(
                lambda _: completed(evaluator), None, **target,
            )
            observe._emit_eval_billing(
                **target, result=result, billable_run_id=run_id, billable_step_id=step_id,
                org_id=str(organization.id), api_call_type="turing_large_evaluator",
                source_id=str(template.id), ws_id=str(workspace.id), api_call_log_row=None,
            )
        else:
            # No provider or analytics calls. The returned instance (not a name
            # in template config) determines whether the provider cost is known.
            evaluator.run = Mock(return_value=SimpleNamespace(eval_results=[{
                "data": {"input": "text"}, "failure": False, "reason": "ok",
            }]))
            monkeypatch.setattr(evals.EvaluationRunner, "_create_eval_instance", lambda *a, **kw: evaluator)
            monkeypatch.setattr(evals.EvaluationRunner, "map_fields", lambda *a, **kw: {"input": "text"})
            monkeypatch.setattr(evals.EvaluationRunner, "format_output", lambda *a, **kw: True)
            monkeypatch.setattr(evals.GroundTruthService, "resolve_preview_examples", lambda **kw: [])
            monkeypatch.setattr(evals, "log_and_deduct_cost_for_api_request", stub_cost_log)
            monkeypatch.setattr("ee.usage.services.metering.check_usage", lambda *a: SimpleNamespace(allowed=True))
            evals.run_eval_func(
                {}, {"input": "text"}, template, organization, workspace=workspace,
                source="tracer_composite" if owned else "eval_playground",
                usage_step={"evaluated": "span", "run": str(entry), "evaluator": "child"} if owned else None,
            )

    [event] = emitted
    assert Decimal(event.properties["raw_cost_usd"]) == FEE
    assert event.amount == float(FEE * 100)
    rows = EvalTaskCost.objects.filter(task_id=task)
    if owned:
        row = rows.get()
        assert str(row.billable_run_id) == str(event.event_id)
        assert row.cost == (FEE if local else None)
    else:
        assert not rows.exists()


def test_negative_jev_session_answer_emits_the_stable_charge(
    monkeypatch, custom_eval_config, trace_session, emitted, stub_cost_log,
):
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
    from ee.jev.metering import usage_event_id

    client = Mock()
    usage = {"input_tokens": 15, "output_tokens": 3}
    client.evaluate.return_value = {
        "model": "jev-1.13.0", "answers": {"q1": {"type": "noul", "noul": 0.1}}, "usage": usage,
    }
    client.attempts = [{"attempt": 1, "outcome": "success", "usage": usage}]
    client.gateway_request_id = None
    evaluator = JevEvaluator(rule_prompt="Judge", model="jev-latest", client=client)
    answer = evaluator._evaluate()
    assert answer["failure"] is True
    monkeypatch.setattr("evaluations.engine.run_eval", lambda _: completed(evaluator, failure=answer["failure"]))
    monkeypatch.setattr(observe, "_persist_eval_logger", Mock())
    task, entry = uuid4(), uuid4()
    with writing_onto_entry(str(entry), task_id=str(task), config_hash="config"):
        for _ in range(2):  # Redelivery must use the original charge identity.
            observe._execute_evaluation_for_session(
                trace_session=trace_session, custom_eval_config=custom_eval_config,
                eval_task_id=task, run_params={"input": "text"},
            )
    stored = observe._persist_eval_logger.call_args.args[0]
    assert not stored.get("error")
    assert stored["results_explanation"]["failure"] is True
    row = EvalTaskCost.objects.get(task_id=task)
    assert row.cost == FEE
    assert [(e.event_type, e.event_id, e.amount) for e in emitted] == [
        ("jev_evaluator", usage_event_id(str(row.billable_run_id)), float(FEE * 100)),
    ] * 2


def test_below_threshold_similarity_is_still_a_completed_session(monkeypatch, custom_eval_config, trace_session, emitted, stub_cost_log):
    evaluator = AnswerSimilarity(comparator={"default": "CosineSimilarity"})
    monkeypatch.setattr("evaluations.engine.run_eval", lambda _: completed(evaluator, failure=True))
    persisted = Mock()
    monkeypatch.setattr(observe, "_persist_eval_logger", persisted)
    observe._execute_evaluation_for_session(trace_session=trace_session, custom_eval_config=custom_eval_config,
                                           eval_task_id=None, run_params={"input": "text"})
    assert not persisted.call_args.args[0].get("error")
    assert len(emitted) == 1
    assert Decimal(emitted[0].properties["raw_cost_usd"]) == FEE

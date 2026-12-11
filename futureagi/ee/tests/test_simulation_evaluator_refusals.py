"""Fix-your-agent's SimulationEvaluator: a refused eval is "not measured".

The agent evaluator refuses an input whose first message is over the cap
before any model call. That refusal says nothing about the agent, so it must
not become a 0.0 or a neutral 0.5 in the score the optimiser climbs.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]


def _refusal():
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    return InputTooLargeNotSent()


class _FakeEval:
    """Stands in for the eval class; only ``run`` decides the outcome."""

    runs = []

    def __init__(self, **config):
        self.behaviour = config["fake_behaviour"]

    def run(self, **mapping):
        type(self).runs.append(self.behaviour)
        if self.behaviour == "refuse":
            raise _refusal()
        if self.behaviour == "error":
            raise ValueError("eval boom")
        return SimpleNamespace(
            eval_results=[{"reason": "good", "metrics": [{"value": 1.0}]}]
        )


def _config(name, behaviour, with_organization=False):
    template = SimpleNamespace(
        id=f"tpl-{name}",
        name=name,
        model=None,
        config={
            "output": "score",
            "eval_type_id": "FakeRefusalEval",
            "required_keys": [],
            "fake_behaviour": behaviour,
        },
        choice_scores=None,
        output_type_normalized="percentage",
    )
    if with_organization:
        template.organization = None
    return SimpleNamespace(
        id=f"cfg-{name}",
        name=name,
        eval_template=template,
        mapping={"output": "transcript"},
        config={},
        model=None,
    )


@pytest.fixture(autouse=True)
def fake_eval(monkeypatch):
    import agentic_eval.core_evals.fi_evals as fi_evals

    _FakeEval.runs = []
    monkeypatch.setattr(fi_evals, "FakeRefusalEval", _FakeEval, raising=False)
    return _FakeEval


def _evaluator(configs, organization=None):
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator

    return SimulationEvaluator(
        user_eval_configs=configs,
        use_synthetic=False,
        initial_agent_prompt="the prompt",
        organization=organization,
        max_parallel_evals=2,
    )


def _evaluate(configs):
    return _evaluator(configs).evaluate(
        [{"agent_prompt": "the prompt", "existing_transcript": "the transcript"}]
    )


def test_batch_returns_no_score_for_a_refused_eval():
    configs = [_config("measured_eval", "pass"), _config("refused_eval", "refuse")]

    scores, reasons, refusals = _evaluator(configs)._run_evals_batch(
        transcript="the transcript", agent_prompt="the prompt", scenario={}
    )

    assert scores == [1.0, None]
    assert reasons == ["good", f"Not measured: {_refusal()}"]
    assert refusals[0] is None
    assert refusals[1].code == "input_too_large_not_sent"


def test_refused_eval_is_left_out_of_the_score(fake_eval):
    configs = [_config("measured_eval", "pass"), _config("refused_eval", "refuse")]

    (result,) = _evaluate(configs)

    assert result.measured is True
    assert result.score == 1.0
    assert result.reason.startswith(
        "Evals: 1.00 [measured_eval: 1.00, refused_eval: not measured] ("
    )
    # The refused eval keeps its own entry, marked and without a score.
    assert result.metadata["component_evals"] == {
        "cfg-measured_eval": {"score": 1.0, "reason": "good"},
        "cfg-refused_eval": {
            "score": None,
            "reason": f"Not measured: {_refusal()}",
            "not_measured": True,
        },
    }
    assert result.metadata["not_measured"] == [
        {"eval": "refused_eval", "reason": str(_refusal())}
    ]
    assert sorted(fake_eval.runs) == ["pass", "refuse"]


def test_a_scenario_with_every_eval_refused_is_kept_not_measured(fake_eval):
    (result,) = _evaluate([_config("refused_eval", "refuse")])

    # Returned, not raised: the rest of the pass goes on without it.
    assert result.measured is False
    assert result.metadata["not_measured"] == [
        {"eval": "refused_eval", "reason": str(_refusal())}
    ]
    assert result.metadata["component_evals"] == {
        "cfg-refused_eval": {
            "score": None,
            "reason": f"Not measured: {_refusal()}",
            "not_measured": True,
        }
    }
    assert fake_eval.runs == ["refuse"]


# The runner path closes stale DB connections before it calls the eval.
@pytest.mark.django_db
def test_runner_refusal_is_not_rerun_through_the_eval_class(fake_eval):
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    runner = MagicMock(side_effect=_refusal())
    evaluator = _evaluator([], organization=SimpleNamespace(id=1))
    with (
        patch("ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func", runner),
        pytest.raises(InputTooLargeNotSent),
    ):
        evaluator._run_eval_with_config(
            eval_config=_config("refused_eval", "refuse", with_organization=True),
            transcript="the transcript",
            agent_prompt="the prompt",
            scenario={},
        )

    assert runner.call_count == 1
    assert fake_eval.runs == []


def test_other_eval_errors_still_score_zero(fake_eval):
    configs = [_config("measured_eval", "pass"), _config("broken_eval", "error")]

    (result,) = _evaluate(configs)

    assert result.score == 0.5
    assert result.reason.startswith(
        "Evals: 0.50 [measured_eval: 1.00, broken_eval: 0.00] ("
    )
    assert result.metadata["component_evals"] == {
        "cfg-measured_eval": {"score": 1.0, "reason": "good"},
        "cfg-broken_eval": {"score": 0.0, "reason": "Evaluation error: eval boom"},
    }
    assert "not_measured" not in result.metadata
    assert sorted(fake_eval.runs) == ["error", "pass"]


# The Temporal route: each scenario runs as its own activity and comes back as a
# dict, so a refusal and the "not measured" list must survive that dict. The
# activity wrapper closes stale DB connections around each scenario task.


def _scenario_task(outcome):
    from tfc.temporal.agent_prompt_optimiser import eval_activities

    evaluator = MagicMock()
    if isinstance(outcome, BaseException):
        evaluator.evaluate.side_effect = outcome
    else:
        evaluator.evaluate.return_value = [outcome]
    with (
        patch.object(eval_activities, "_reconstruct_evaluator", return_value=evaluator),
        patch.object(eval_activities, "close_old_connections"),
    ):
        return eval_activities.evaluate_scenario_task(
            {"call_execution_id": "call-1", "agent_prompt": "the prompt"}, {}
        )


@pytest.mark.django_db
def test_a_scenario_with_every_eval_refused_comes_back_refused_not_zero():
    out = _scenario_task(_refusal())

    assert "score" not in out
    assert out["refused"] == {
        "code": "input_too_large_not_sent",
        "message": str(_refusal()),
    }


@pytest.mark.django_db
def test_a_scenario_task_keeps_which_evals_were_not_measured():
    not_measured = [{"eval": "refused_eval", "reason": str(_refusal())}]
    result = SimpleNamespace(
        score=1.0,
        reason="Evals: 1.00",
        metadata={"output": "t", "component_evals": {}, "not_measured": not_measured},
        measured=True,
    )

    out = _scenario_task(result)

    assert out["score"] == 1.0
    assert out["not_measured"] == not_measured


@pytest.mark.django_db
def test_a_not_measured_scenario_comes_back_refused_not_scored():
    from ee.agent_opt.types import EvaluationResult

    not_measured = [{"eval": "refused_eval", "reason": str(_refusal())}]
    result = EvaluationResult(
        score=0.0,
        reason="Evals: not measured",
        metadata={"output": "t", "not_measured": not_measured},
        measured=False,
    )

    out = _scenario_task(result)

    # Its placeholder score never crosses the activity boundary.
    assert "score" not in out
    assert out["refused"] == {
        "code": "input_too_large_not_sent",
        "message": str(_refusal()),
    }
    assert out["not_measured"] == not_measured
    assert out["transcript"] == "t"


def _via_temporal(temporal_results):
    from tfc.temporal.agent_prompt_optimiser import eval_activities

    with (
        patch.object(
            eval_activities,
            "evaluate_scenarios_parallel",
            return_value=temporal_results,
        ),
        patch.object(eval_activities, "serialize_evaluator_config", return_value={}),
        patch.object(eval_activities, "serialize_scenario", side_effect=lambda s, p: s),
    ):
        return _evaluator([_config("measured_eval", "pass")])._evaluate_via_temporal(
            [{"agent_prompt": "the prompt"}]
        )


def test_the_temporal_route_keeps_a_refused_scenario_not_measured():
    refused = {
        "call_execution_id": "call-1",
        "agent_prompt": "the prompt",
        "refused": {"code": "input_too_large_not_sent", "message": str(_refusal())},
    }

    (result,) = _via_temporal([refused])

    assert result.measured is False
    assert result.reason == f"Not measured: {_refusal()}"
    assert result.metadata["not_measured"] == [
        {"eval": "measured_eval", "reason": str(_refusal())}
    ]
    assert result.metadata["component_evals"] == {
        "cfg-measured_eval": {
            "score": None,
            "reason": f"Not measured: {_refusal()}",
            "not_measured": True,
        }
    }


def test_the_temporal_route_keeps_which_evals_were_not_measured():
    not_measured = [{"eval": "refused_eval", "reason": str(_refusal())}]
    scored = {
        "call_execution_id": "call-1",
        "agent_prompt": "the prompt",
        "score": 1.0,
        "reason": "Evals: 1.00",
        "transcript": "t",
        "component_evals": {},
        "not_measured": not_measured,
    }

    (result,) = _via_temporal([scored])

    assert result.score == 1.0
    assert result.metadata["not_measured"] == not_measured

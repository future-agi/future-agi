"""An optimisation row whose every eval was refused unsent is not measured.

The agent evaluator refuses an input that is too large to grade before any
model call. In a dataset optimisation (and fix-your-agent's direct route) such
a row says nothing about the prompt being tried, so it must neither score nor
stop the run: an error out of ``evaluate`` used to fail the trial into a
retryable error, and every retry graded and charged the other rows again.
Only a baseline (the whole dataset) where nothing at all was measured stops
the run, and it stops for good. If a row's model call failed instead, the
stop is that failure, which the run activity retries.
"""

from unittest.mock import AsyncMock, Mock

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]

pytest.importorskip("optuna")  # Optional agent-optimizer extra (bayesian).

TOO_LARGE = "far too long to grade"
SCORES = {"row one": 1.0, "row three": 0.5}
# Configs that run a baseline and then at least one trial on every row.
OPTIMISERS = {
    "random_search": {"num_variations": 1},
    "metaprompt": {"num_rounds": 1},
    "bayesian": {"n_trials": 1, "min_examples": 1, "max_examples": 1},
}


def _refusal():
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    return InputTooLargeNotSent()


class _EvalConfig:
    def __init__(self, name="Relevance"):
        from types import SimpleNamespace

        self.name = name
        self.id = f"cfg-{name}"
        self.eval_template = SimpleNamespace(
            id=f"tpl-{name}",
            name=name,
            model="gpt-4o",
            config={"output": "score", "eval_type_id": "LlmEvaluator"},
            choice_scores=None,
            choices=[],
            multi_choice=False,
            output_type_normalized="percentage",
        )
        # The row's own column, so the grade never depends on the prompt tried.
        self.mapping = {"question": "q"}
        self.config = {}


def _rows(*questions):
    return [
        {"call_execution_id": f"row-{i}", "input": {"q": q}}
        for i, q in enumerate(questions, 1)
    ]


@pytest.fixture
def optimise(monkeypatch):
    """Run FixYourAgent's direct route on rows; record grading and trials."""
    import json

    from ee.agent_opt.generators.litellm_generator import LiteLLMGenerator
    from ee.agent_opt.optimizers import random_search
    from ee.agenthub.fix_your_agent import fix_your_agent
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    seen = {"graded": [], "passes": 0, "trials": [], "results": []}

    def judge(**kwargs):
        question = kwargs["mappings"]["question"]
        seen["graded"].append(question)
        if question == TOO_LARGE:
            raise _refusal()
        return {"output": SCORES[question], "reason": f"graded {question}"}

    real_evaluate = DirectEvaluator.evaluate

    def counted(self, inputs):
        seen["passes"] += 1
        results = real_evaluate(self, inputs)
        seen["results"].append(results)
        return results

    monkeypatch.setattr("model_hub.views.utils.evals.run_eval_func", judge)
    monkeypatch.setattr(
        "model_hub.models.evals_metric.EvalTemplate.objects.get",
        Mock(side_effect=Exception("no database template")),
    )
    monkeypatch.setattr(
        DirectEvaluator, "_call_llm_async", AsyncMock(return_value="an answer")
    )
    monkeypatch.setattr(DirectEvaluator, "evaluate", counted)
    monkeypatch.setattr(fix_your_agent, "update_agent_optimiser_run_step", Mock())
    monkeypatch.setattr(random_search, "update_agent_optimiser_run_step", Mock())
    monkeypatch.setattr(
        random_search, "_generate_variations", lambda *a, **kw: ["Answer: {{q}}"]
    )
    monkeypatch.setattr(
        LiteLLMGenerator,
        "generate",
        lambda self, prompt_vars, **kw: json.dumps(
            {"hypothesis": "synthetic", "improved_prompt": "Answer: {{q}}"}
        ),
    )

    def run(rows, optimiser="random_search"):
        def on_trial(**trial):
            seen["trials"].append(trial)

        outcome = fix_your_agent.FixYourAgent().optimize(
            initial_agent_prompt="Answer {{q}}",
            scenarios=rows,
            eval_configs=[_EvalConfig()],
            optimizer_type=optimiser,
            optimizer_config=dict(OPTIMISERS[optimiser]),
            optimization_model="gpt-4o-mini",
            api_key="synthetic-not-a-real-key",
            api_key_provider="openai",
            use_direct_evaluation=True,
            on_trial_callback=on_trial,
        )
        return outcome

    run.seen = seen
    return run


@pytest.mark.parametrize("optimiser", sorted(OPTIMISERS))
def test_a_row_with_every_eval_refused_does_not_stop_the_run(optimise, optimiser):
    outcome = optimise(_rows("row one", TOO_LARGE, "row three"), optimiser)
    seen = optimise.seen

    assert outcome is not None
    # Each pass grades each row once: nothing is graded (or charged) again.
    assert seen["passes"] >= 2
    assert len(seen["graded"]) == 3 * seen["passes"]
    # The baseline is kept, and every pass scores only the measured rows.
    baseline = seen["trials"][0]
    assert baseline["is_baseline"] is True
    assert [t["trial_data"]["average_score"] for t in seen["trials"]] == [0.75] * len(
        seen["trials"]
    )
    refused = baseline["trial_data"]["individual_results"]["row-2"]
    assert refused["measured"] is False
    assert refused["metadata"]["not_measured"] == [
        {"eval": "Relevance", "reason": str(_refusal()), "position": 0}
    ]
    measured = baseline["trial_data"]["individual_results"]["row-1"]
    assert (measured["measured"], measured["score"]) == (True, 1.0)


def test_a_pass_with_nothing_measured_stops_for_good(optimise):
    from tfc.temporal.common.evaluation_denials import terminal_evaluation_denial
    from tfc.utils.evaluation_denials import EvaluationDenied

    with pytest.raises(EvaluationDenied) as stopped:
        optimise(_rows(TOO_LARGE, TOO_LARGE, TOO_LARGE))

    # The baseline graded each row once, and nothing ran after it.
    assert optimise.seen["graded"] == [TOO_LARGE] * 3
    assert optimise.seen["trials"] == []
    assert stopped.value.code == "input_too_large_not_sent"
    assert str(_refusal()) in str(stopped.value)
    # The activity turns it into an error Temporal does not retry.
    terminal = terminal_evaluation_denial(stopped.value)
    assert terminal.non_retryable is True
    assert str(_refusal()) in str(terminal)


def test_rows_refused_whole_as_too_large_still_stop_for_good(optimise, monkeypatch):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator
    from tfc.temporal.common.evaluation_denials import terminal_evaluation_denial
    from tfc.utils.evaluation_denials import NothingMeasured

    # Refused before anything is sent: each row is left out as a whole.
    refuse = Mock(side_effect=_refusal())
    monkeypatch.setattr(DirectEvaluator, "_fill_template", refuse)

    with pytest.raises(NothingMeasured) as stopped:
        optimise(_rows("row one", "row three"))

    (baseline,) = optimise.seen["results"]
    codes = [row.metadata["not_measured_code"] for row in baseline]
    assert codes == ["input_too_large_not_sent", "input_too_large_not_sent"]
    assert optimise.seen["graded"] == []
    assert optimise.seen["trials"] == []
    assert stopped.value.code == "input_too_large_not_sent"
    assert str(_refusal()) in str(stopped.value)
    assert terminal_evaluation_denial(stopped.value).non_retryable is True


@pytest.mark.parametrize(
    "rows",
    [("row one", "row three"), (TOO_LARGE, "row one")],
    ids=["every-call-failed", "first-row-too-large"],
)
def test_a_baseline_whose_model_calls_failed_stops_to_be_retried(
    optimise, monkeypatch, rows
):
    from ee.agenthub.fix_your_agent.direct_evaluator import (
        DirectEvaluator,
        ExecutionModelCallFailed,
    )
    from tfc.utils.evaluation_denials import EvaluationDenied

    async def provider_down(self, prompt):
        if TOO_LARGE in prompt:
            return "an answer"
        raise ExecutionModelCallFailed("model call failed: Timeout: provider down")

    monkeypatch.setattr(DirectEvaluator, "_call_llm_async", provider_down)

    with pytest.raises(ExecutionModelCallFailed) as stopped:
        optimise(_rows(*rows))

    assert stopped.value.code == "model_call_failed"
    assert "provider down" in str(stopped.value)
    # Both run activities make only an EvaluationDenied terminal, so this one
    # is left to the activity's retry policy.
    assert not isinstance(stopped.value, EvaluationDenied)
    # Raised from the baseline: no empty baseline stands in, no trial runs.
    assert optimise.seen["passes"] == 1
    assert optimise.seen["trials"] == []

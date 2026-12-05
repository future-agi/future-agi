"""The agent prompt optimiser's own fallbacks refuse a configuration whose model
fields disagree, as the engine does, and report it as they report any failure:
a score of 0.0 with the error's text. No evaluator is built.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.requires_ee

MESSAGE = "This configuration names two different models."


def _template(model="gpt-4o", config_model=None):
    config = {
        "output": "score",
        "config": {"choices": []},
        "eval_type_id": "LlmEvaluator",
        "required_keys": ["input"],
    }
    if config_model is not None:
        config["model"] = config_model
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        name="model_fields",
        model=model,
        config=config,
        choice_scores=None,
        choices=[],
        multi_choice=False,
        output_type_normalized="score",
    )


@pytest.mark.parametrize("decision_model", ["jev-1.14.0", "decision/openai/gpt-6-luna"])
def test_simulation_optimiser_fallback_with_disagreeing_model_fields_builds_no_evaluator(
    decision_model,
):
    pytest.importorskip("optuna")  # optional agent-optimizer extra
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator
    from evaluations.engine.instance import refuse_decision_model

    evaluator = SimulationEvaluator.__new__(SimulationEvaluator)
    evaluator.organization = SimpleNamespace(id="fixture-org")
    evaluator.workspace = None
    evaluator.eval_source = "test"
    template = _template()
    config = SimpleNamespace(
        eval_template=template,
        model=decision_model,
        mapping={"input": "transcript"},
        config={},
    )

    def engine_refuses(**kwargs):
        refuse_decision_model(kwargs["model"])

    with (
        patch("django.db.close_old_connections"),
        patch.object(evaluator, "_should_use_eval_runner", return_value=True),
        patch.object(
            evaluator, "_resolve_eval_template_for_runner", return_value=template
        ),
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
            side_effect=engine_refuses,
        ),
        # A built-in template: the fallback's owner check finds no owner.
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent._saved_template_scope",
            return_value=(None, None),
        ),
        patch("agentic_eval.core_evals.fi_evals.LlmEvaluator") as fallback,
    ):
        fallback.__name__ = "LlmEvaluator"
        score, reason = evaluator._run_eval_with_config(config, "hello", "prompt", {})

    fallback.assert_not_called()
    assert score == 0.0
    assert MESSAGE in reason


def test_direct_evaluator_fallback_on_a_template_naming_a_decision_model_builds_no_evaluator():
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    evaluator = DirectEvaluator.__new__(DirectEvaluator)
    evaluator.organization = None
    evaluator.workspace = None
    evaluator.eval_source = "test"
    evaluator.execution_model = "gpt-4o"
    template = _template(config_model="jev-1.14.0")

    with patch("agentic_eval.core_evals.fi_evals.LlmEvaluator") as fallback:
        score, reason = evaluator._run_eval_direct(template, {"input": "hello"})

    fallback.assert_not_called()
    assert score == 0.0
    assert MESSAGE in reason

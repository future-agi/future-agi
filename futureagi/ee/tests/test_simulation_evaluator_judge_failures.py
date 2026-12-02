"""A failing issue judge must not be scored as a neutral 0.5."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def _issue_score(judge):
    from ee.agenthub.fix_your_agent import fix_your_agent as module

    evaluator = module.SimulationEvaluator.__new__(module.SimulationEvaluator)
    evaluator.max_parallel_evals = 2
    evaluator.issues = [
        {"heading": "broken", "priority": "high"},
        {"heading": "fine", "priority": "low"},
    ]
    llm = MagicMock()
    llm._get_completion_content.side_effect = judge
    with patch.object(module, "LLM", return_value=llm):
        return evaluator._evaluate_against_issues_batch("prompt", "transcript")


def _judge(messages):
    if "Issue: broken" in messages[0]["content"]:
        raise RuntimeError("judge unavailable")
    return "0.9"


@pytest.mark.unit
def test_failed_issue_is_left_out_of_the_average():
    assert _issue_score(_judge) == pytest.approx(0.9)


@pytest.mark.unit
def test_all_issue_judges_failing_raises_instead_of_neutral_score():
    with pytest.raises(RuntimeError, match="no score"):
        _issue_score(RuntimeError("judge unavailable"))


TRANSCRIPT = "agent: hello\ncustomer: hi"


def _evaluate_with_failing_judge(eval_configs, eval_score=0.0):
    """evaluate() on the existing-transcript path; every issue judge call fails."""
    from ee.agenthub.fix_your_agent import fix_your_agent as module

    evaluator = module.SimulationEvaluator.__new__(module.SimulationEvaluator)
    evaluator.max_parallel_evals = 2
    evaluator.issues = [
        {"heading": "broken", "priority": "high"},
        {"heading": "fine", "priority": "low"},
    ]
    evaluator.user_eval_configs = eval_configs
    evaluator.use_evals = True
    evaluator.use_issues = True
    evaluator.use_temporal_evaluation = False
    evaluator.initial_agent_prompt = "prompt"
    llm = MagicMock()
    llm._get_completion_content.side_effect = RuntimeError("judge unavailable")
    inputs = [
        {
            "agent_prompt": "prompt",
            "existing_transcript": TRANSCRIPT,
            "call_execution_id": "call-1",
        }
    ]
    with (
        patch.object(module, "LLM", return_value=llm),
        patch.object(
            evaluator, "_run_eval_with_config", return_value=(eval_score, "ok")
        ),
    ):
        return evaluator.evaluate(inputs)


@pytest.mark.unit
def test_evaluate_marks_input_unscored_when_no_component_scored():
    from ee.agent_opt.types import SCORING_FAILED

    [result] = _evaluate_with_failing_judge(eval_configs=[])

    assert result.metadata.get(SCORING_FAILED) is True
    assert result.metadata["output"] == TRANSCRIPT


@pytest.mark.unit
def test_evaluate_scores_from_eval_configs_when_issue_judge_fails():
    from ee.agent_opt.types import SCORING_FAILED

    config = SimpleNamespace(name="quality", id="cfg-1")
    [result] = _evaluate_with_failing_judge(eval_configs=[config], eval_score=0.8)

    assert result.score == pytest.approx(0.8)
    assert SCORING_FAILED not in result.metadata
    assert result.metadata["component_evals"]["cfg-1"]["score"] == pytest.approx(0.8)
    assert result.metadata["output"] == TRANSCRIPT


def _simulation_evaluator(eval_configs):
    """Evaluator with no issues; evals run on the existing transcript."""
    from ee.agenthub.fix_your_agent import fix_your_agent as module

    evaluator = module.SimulationEvaluator.__new__(module.SimulationEvaluator)
    evaluator.max_parallel_evals = 2
    evaluator.issues = []
    evaluator.user_eval_configs = eval_configs
    evaluator.use_evals = True
    evaluator.use_issues = True
    evaluator.use_synthetic = False
    evaluator.use_temporal_evaluation = False
    evaluator.initial_agent_prompt = "prompt"
    evaluator.organization = None
    evaluator.workspace = None
    evaluator.eval_source = "test"
    evaluator.eval_lookup = {}
    evaluator._eval_template_cache = {}
    return evaluator


def _input():
    return {
        "agent_prompt": "prompt",
        "existing_transcript": TRANSCRIPT,
        "call_execution_id": "call-1",
    }


class _RaisingEval:
    def __init__(self, **config):
        pass

    def run(self, **kwargs):
        raise RuntimeError("provider timeout")


@pytest.mark.unit
def test_failed_eval_call_leaves_input_unscored():
    from ee.agent_opt.types import SCORING_FAILED

    template = SimpleNamespace(
        name="quality", model=None, config={"eval_type_id": "SyntheticRaisingEval"}
    )
    config = SimpleNamespace(
        name="quality",
        id="cfg-1",
        eval_template=template,
        mapping={"output": "transcript"},
        config={},
        model=None,
    )
    evaluator = _simulation_evaluator([config])
    with patch(
        "agentic_eval.core_evals.fi_evals.SyntheticRaisingEval",
        _RaisingEval,
        create=True,
    ):
        [result] = evaluator.evaluate([_input()])

    assert result.metadata.get(SCORING_FAILED) is True
    assert result.metadata["component_evals"] == {}
    assert "quality: unscored" in result.reason


@pytest.mark.unit
def test_failed_runner_eval_without_direct_class_leaves_input_unscored():
    from ee.agent_opt.types import SCORING_FAILED
    from ee.agenthub.fix_your_agent import fix_your_agent as module

    template = SimpleNamespace(
        id="tpl-1",
        name="quality",
        model=None,
        organization=None,
        config={"eval_type_id": "SyntheticMissingEval"},
    )
    config = SimpleNamespace(
        name="quality",
        id="cfg-1",
        eval_template=template,
        mapping={"output": "transcript"},
        config={},
        model=None,
    )
    evaluator = _simulation_evaluator([config])
    evaluator.organization = SimpleNamespace(id="org-1")
    runner = MagicMock(side_effect=RuntimeError("provider timeout"))
    with patch.object(module, "run_eval_func", runner):
        [result] = evaluator.evaluate([_input()])

    runner.assert_called_once()
    assert result.metadata.get(SCORING_FAILED) is True
    assert result.metadata["component_evals"] == {}
    assert "quality: unscored" in result.reason


@pytest.mark.unit
def test_failed_eval_is_left_out_of_the_input_score():
    from ee.agent_opt.types import SCORING_FAILED

    def run_eval(eval_config, **kwargs):
        if eval_config.id == "cfg-broken":
            raise RuntimeError("provider timeout")
        return 0.8, "ok"

    configs = [
        SimpleNamespace(name="quality", id="cfg-1"),
        SimpleNamespace(name="broken", id="cfg-broken"),
    ]
    evaluator = _simulation_evaluator(configs)
    with patch.object(evaluator, "_run_eval_with_config", side_effect=run_eval):
        [result] = evaluator.evaluate([_input()])

    assert result.score == pytest.approx(0.8)
    assert SCORING_FAILED not in result.metadata
    assert list(result.metadata["component_evals"]) == ["cfg-1"]


@pytest.mark.unit
def test_failed_simulation_marks_input_unscored():
    from ee.agent_opt.types import SCORING_FAILED

    evaluator = _simulation_evaluator([])
    # A changed prompt needs a new simulation; the real one is not available.
    [result] = evaluator.evaluate([{"agent_prompt": "changed prompt"}])

    assert result.metadata.get(SCORING_FAILED) is True
    assert result.reason.startswith("Evaluation failed:")


class _FixedResults:
    def __init__(self, results):
        self.results = results

    def evaluate(self, inputs):
        return self.results


class _PassThroughMapper:
    def map(self, generated_output, example):
        return {**example, "agent_prompt": generated_output}


def _metaprompt_trial(results):
    from ee.agent_opt.optimizers.metaprompt import MetaPromptOptimizer

    dataset = [{"call_execution_id": f"call-{n}"} for n in range(len(results))]
    optimizer = MetaPromptOptimizer(teacher_generator=MagicMock())
    return optimizer._score_prompt(
        "prompt", _FixedResults(results), _PassThroughMapper(), dataset
    )


@pytest.mark.unit
def test_trial_average_leaves_out_unscored_results():
    from ee.agent_opt.types import SCORING_FAILED, EvaluationResult

    history = _metaprompt_trial(
        [
            EvaluationResult(score=0.6, reason="scored"),
            EvaluationResult(
                score=0.0, reason="unscored", metadata={SCORING_FAILED: True}
            ),
        ]
    )

    assert history.average_score == pytest.approx(0.6)


@pytest.mark.unit
def test_trial_with_no_scored_result_takes_the_failure_path():
    from ee.agent_opt.types import SCORING_FAILED, EvaluationResult

    unscored = EvaluationResult(
        score=0.0, reason="unscored", metadata={SCORING_FAILED: True}
    )

    assert _metaprompt_trial([unscored, unscored]) is None

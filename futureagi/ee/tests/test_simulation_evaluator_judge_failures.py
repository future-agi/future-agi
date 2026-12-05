"""A failing issue judge must not be scored as a neutral 0.5."""

import json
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


VERDICT_CONFIG = {"output": "Pass/Fail", "eval_type_id": "SyntheticVerdictEval"}
REVERSED_AGENT_VERDICT_CONFIG = {
    "output": "Pass/Fail",
    "eval_type_id": "AgentEvaluator",
    "reverse_output": True,
}


def _pass_fail_template(config=None):
    """A template rebuilt from execution data: no normalized output type."""
    from model_hub.models.evals_metric import EvalTemplate

    return EvalTemplate(
        id="00000000-0000-0000-0000-0000000000a1",
        name="verdict",
        config=dict(config or VERDICT_CONFIG),
    )


def _verdict_config(template, model=None, binding=None):
    return SimpleNamespace(
        name="verdict",
        id="cfg-verdict",
        eval_template=template,
        mapping={"output": "transcript"},
        config=dict(binding or {}),
        model=model,
        error_localizer=False,
        kb_id=None,
    )


def _verdict_template(shape, config=None):
    template = _pass_fail_template(config)
    if shape == "template":
        return template
    from tfc.temporal.agent_prompt_optimiser.eval_activities import (
        EvalConfigProxy,
        serialize_eval_config,
    )

    # The same round trip a Temporal scenario task receives.
    wire = json.loads(json.dumps(serialize_eval_config(_verdict_config(template))))
    return EvalConfigProxy(wire).eval_template


def _run_verdict_eval(evaluator, template, model=None, binding=None):
    return evaluator._run_eval_with_config(
        eval_config=_verdict_config(template, model=model, binding=binding),
        transcript=TRANSCRIPT,
        agent_prompt="prompt",
        scenario={},
    )


class _OrdinaryEval:
    """An evaluator that leaves ``reverse_output`` to its caller."""

    def __init__(self, **config):
        self.config = config


def _self_reversing_eval(reverse_output):
    """The agent and decision evaluators keep the effective setting here."""
    return SimpleNamespace(_reverse_output=reverse_output)


def _reporting_runner(runner_output, evaluator=None):
    """Stands in for ``run_eval_func``: reports the evaluator it built."""

    def run(*args, **kwargs):
        on_evaluator = kwargs.get("on_evaluator")
        if on_evaluator is not None:
            on_evaluator(evaluator if evaluator is not None else _OrdinaryEval())
        return runner_output

    return run


def _runner_score(
    shape, runner_output, config=None, model=None, binding=None, ran=None
):
    """Score through the runner path.

    ``runner_output`` is either the payload the runner returns (with ``ran``
    as the evaluator it reports) or a callable standing in for the runner.
    """
    from ee.agenthub.fix_your_agent import fix_your_agent as module

    template = _verdict_template(shape, config)
    evaluator = _simulation_evaluator([_verdict_config(template, model=model)])
    evaluator.organization = SimpleNamespace(id="org-1")
    # The runner resolves a proxy from the database; skip that lookup.
    evaluator._eval_template_cache[str(template.id)] = _pass_fail_template(config)
    if callable(runner_output):
        runner = MagicMock(side_effect=runner_output)
    else:
        runner = MagicMock(side_effect=_reporting_runner(runner_output, ran))
    with patch.object(module, "run_eval_func", runner):
        score, reason = _run_verdict_eval(
            evaluator, template, model=model, binding=binding
        )
    runner.assert_called_once()
    return score, reason


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
@pytest.mark.parametrize("verdict, expected", [("Passed", 1.0), ("Failed", 0.0)])
def test_returned_pass_fail_verdict_is_scored(shape, verdict, expected):
    runner_output = {"output": verdict, "reason": "verdict given"}
    score, reason = _runner_score(shape, runner_output)

    assert score == expected
    assert reason == "verdict given"


def _verdict_eval(eval_results):
    class _VerdictEval:
        def __init__(self, **config):
            pass

        def run(self, **kwargs):
            return SimpleNamespace(eval_results=eval_results)

    return _VerdictEval


def _reversing_verdict_eval(judge_verdict):
    """Applies reverse_output to its own failure bit, as the agent evaluator does."""

    class _ReversingVerdictEval:
        def __init__(self, reverse_output=False, **config):
            self._reverse_output = bool(reverse_output)

        def run(self, **kwargs):
            failure = judge_verdict == "Fail"
            if self._reverse_output:
                failure = not failure
            entry = {
                "data": judge_verdict,
                "failure": failure,
                "reason": "verdict given",
            }
            return SimpleNamespace(eval_results=[entry])

    return _ReversingVerdictEval


def _direct_score(shape, eval_results=None, config=None, eval_class=None):
    template = _verdict_template(shape, config)
    eval_type_id = template.config["eval_type_id"]
    # No organization: the eval class runs directly.
    evaluator = _simulation_evaluator([_verdict_config(template)])
    with patch(
        f"agentic_eval.core_evals.fi_evals.{eval_type_id}",
        eval_class or _verdict_eval(eval_results),
        create=True,
    ):
        return _run_verdict_eval(evaluator, template)


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
@pytest.mark.parametrize("failure, expected", [(False, 1.0), (True, 0.0)])
def test_direct_pass_fail_verdict_is_scored(shape, failure, expected):
    entry = {"data": "verdict", "failure": failure, "reason": "verdict given"}
    score, reason = _direct_score(shape, [entry])

    assert score == expected
    assert reason == "verdict given"


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
@pytest.mark.parametrize("eval_results", [[], [None], [[]]])
def test_direct_eval_with_no_result_entry_is_unscored(shape, eval_results):
    # Without an entry there is no failure flag, so it must not read as Passed.
    score, _ = _direct_score(shape, eval_results)

    assert score is None


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_direct_entry_with_no_score_reading_stays_neutral(shape):
    config = {"output": "score", "eval_type_id": "SyntheticVerdictEval"}
    entry = {"data": "free text", "failure": False, "metrics": [], "reason": "text"}
    score, reason = _direct_score(shape, [entry], config=config)

    assert score == 0.5
    assert reason == "text"


@pytest.mark.unit
@pytest.mark.parametrize("output", ["free text", None])
def test_returned_output_with_no_score_reading_stays_neutral(output):
    score, _ = _runner_score("proxy", {"output": output, "reason": "text"})

    assert score == 0.5


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
@pytest.mark.parametrize("verdict, expected", [("Failed", 0.0), ("Passed", 1.0)])
def test_runner_verdict_reversed_by_evaluator_is_not_reversed_again(
    shape, verdict, expected
):
    # With reverse_output the agent evaluator turns a judge "Pass" into
    # "Failed" itself; that verdict is final.
    score, _ = _runner_score(
        shape,
        {"output": verdict},
        config=REVERSED_AGENT_VERDICT_CONFIG,
        ran=_self_reversing_eval(True),
    )

    assert score == expected


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_runner_verdict_is_reversed_when_binding_turns_evaluator_reversal_off(shape):
    binding = {"run_config": {"reverse_output": False}}
    score, _ = _runner_score(
        shape,
        {"output": "Failed"},
        config=REVERSED_AGENT_VERDICT_CONFIG,
        binding=binding,
        ran=_self_reversing_eval(False),
    )

    assert score == 1.0


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_runner_verdict_from_decision_model_is_not_reversed_again(shape):
    from evaluations.decision_models import DECISION_MODELS

    config = {**VERDICT_CONFIG, "reverse_output": True}
    score, _ = _runner_score(
        shape,
        {"output": "Failed"},
        config=config,
        model=next(iter(DECISION_MODELS)),
        ran=_self_reversing_eval(True),
    )

    assert score == 0.0


JUDGED_VERDICT_CONFIG = {
    "output": "Pass/Fail",
    "eval_type_id": "CustomPromptEvaluator",
    "rule_prompt": "Judge {{input}}",
    "required_keys": ["input"],
    "reverse_output": True,
}


def _default_version(model=None, **snapshot):
    return SimpleNamespace(
        model=model,
        config_snapshot=snapshot,
        prompt_messages=[],
        pass_threshold=None,
        choice_scores=None,
    )


def _engine_runner(default_version, built, judge_verdict="Pass"):
    """Stands in for ``run_eval_func`` around the real evaluator selection.

    The evaluator is built by ``create_eval_instance`` from the template,
    its default version and the binding, as ``run_eval_func`` builds it,
    kept in ``built`` and reported to the caller. The returned verdict is
    the one that evaluator gives for the judge's answer: the decision
    evaluators flip their own failure bit with ``reverse_output``, the
    others do not.
    """
    from copy import deepcopy

    from evaluations.engine.instance import create_eval_instance

    def run(config, mappings, template, org, model=None, **kwargs):
        engine_template = SimpleNamespace(
            config=dict(template.config),
            organization=SimpleNamespace(id="org-1"),
            workspace=None,
            choice_scores=None,
            choices=[],
            pass_threshold=0.5,
            multi_choice=False,
        )
        with (
            patch(
                "evaluations.engine.instance.resolve_version",
                return_value=default_version,
            ),
            patch("tfc.capabilities.service.check_or_raise"),
            patch(
                "evaluations.engine.instance._get_typesafe_api_key",
                return_value="org-key",
            ),
        ):
            instance, _ = create_eval_instance(
                _OrdinaryEval,
                engine_template,
                config=deepcopy(config.get("config") or {}),
                model=model,
                runtime_config=config,
            )
        built.append(instance)
        on_evaluator = kwargs.get("on_evaluator")
        if on_evaluator is not None:
            on_evaluator(instance)
        failure = judge_verdict == "Fail"
        if getattr(instance, "_reverse_output", False) is True:
            failure = not failure
        return {"output": "Failed" if failure else "Passed", "reason": "judged"}

    return run


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_runner_verdict_from_default_version_decision_model_is_not_reversed_again(
    shape,
):
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator

    # Only the default version names the decision model. The engine runs the
    # Jev evaluator, which turns the judge's "Pass" into "Failed" itself.
    built = []
    score, reason = _runner_score(
        shape,
        _engine_runner(_default_version(model="jev-latest"), built),
        config=JUDGED_VERDICT_CONFIG,
    )

    [instance] = built
    assert isinstance(instance, JevEvaluator)
    assert instance._reverse_output is True
    assert reason == "judged"
    assert score == 0.0


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_runner_verdict_is_reversed_when_default_version_runs_an_ordinary_evaluator(
    shape,
):
    # template.config names a decision model, but the default version's model
    # wins and runs an evaluator that leaves reverse_output to the caller.
    config = {**JUDGED_VERDICT_CONFIG, "model": "jev-latest"}
    built = []
    score, reason = _runner_score(
        shape,
        _engine_runner(_default_version(model="turing_large"), built),
        config=config,
    )

    [instance] = built
    assert type(instance) is _OrdinaryEval
    assert reason == "judged"
    assert score == 0.0


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_runner_verdict_is_reversed_when_default_version_turns_reversal_off(shape):
    # The decision evaluator runs with the default version's
    # reverse_output=False and does not flip; the caller applies the
    # template's reverse_output once, as when the binding turns it off.
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator

    config = {**JUDGED_VERDICT_CONFIG, "model": "jev-latest"}
    built = []
    score, reason = _runner_score(
        shape,
        _engine_runner(_default_version(reverse_output=False), built),
        config=config,
    )

    [instance] = built
    assert isinstance(instance, JevEvaluator)
    assert instance._reverse_output is False
    assert reason == "judged"
    assert score == 0.0


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_runner_verdict_from_non_reversing_evaluator_is_reversed(shape):
    config = {**VERDICT_CONFIG, "reverse_output": True}
    score, _ = _runner_score(shape, {"output": "Failed"}, config=config)

    assert score == 1.0


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_runner_raw_score_from_agent_evaluator_is_reversed(shape):
    config = {**REVERSED_AGENT_VERDICT_CONFIG, "output": "score"}
    score, _ = _runner_score(
        shape, {"output": 0.2}, config=config, ran=_self_reversing_eval(True)
    )

    assert score == pytest.approx(0.8)


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_runner_raw_score_is_reversed_when_binding_turns_reversal_on(shape):
    # The template leaves reverse_output off and the binding turns it on: the
    # agent evaluator runs with it but leaves the raw score unflipped.
    config = {"output": "score", "eval_type_id": "AgentEvaluator"}
    binding = {"run_config": {"reverse_output": True}}
    score, _ = _runner_score(
        shape,
        {"output": 0.2},
        config=config,
        binding=binding,
        ran=_self_reversing_eval(True),
    )

    assert score == pytest.approx(0.8)


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
@pytest.mark.parametrize("judge_verdict, expected", [("Pass", 0.0), ("Fail", 1.0)])
def test_direct_verdict_reversed_by_evaluator_is_not_reversed_again(
    shape, judge_verdict, expected
):
    score, reason = _direct_score(
        shape,
        config=REVERSED_AGENT_VERDICT_CONFIG,
        eval_class=_reversing_verdict_eval(judge_verdict),
    )

    assert score == expected
    assert reason == "verdict given"


@pytest.mark.unit
@pytest.mark.parametrize("shape", ["template", "proxy"])
def test_direct_verdict_from_non_reversing_evaluator_is_reversed(shape):
    config = {**VERDICT_CONFIG, "reverse_output": True}
    entry = {"data": "verdict", "failure": True, "reason": "verdict given"}
    score, _ = _direct_score(shape, [entry], config=config)

    assert score == 1.0


@pytest.mark.unit
def test_runner_error_result_is_unscored():
    score, reason = _runner_score("proxy", "provider error")

    assert score is None
    assert reason == "provider error"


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


def _candidate_trial(optimizer_name, results):
    """Score one candidate prompt; ``None`` when the optimizer skipped it."""
    dataset = [{"call_execution_id": f"call-{n}"} for n in range(len(results))]
    evaluator, mapper = _FixedResults(results), _PassThroughMapper()
    if optimizer_name == "bayesian":
        from ee.agent_opt.optimizers.bayesian_search import BayesianSearchOptimizer

        return BayesianSearchOptimizer()._score_prompt(
            "prompt", evaluator, mapper, dataset
        )
    if optimizer_name == "protegi":
        from ee.agent_opt.optimizers.protegi import ProTeGi

        optimizer = ProTeGi(teacher_generator=MagicMock())
    else:
        from ee.agent_opt.optimizers.promptwizard import PromptWizardOptimizer

        optimizer = PromptWizardOptimizer(teacher_generator=MagicMock())
    histories = optimizer._score_candidates(["prompt"], evaluator, mapper, dataset)
    return histories[0] if histories else None


CANDIDATE_OPTIMIZERS = ["bayesian", "promptwizard", "protegi"]


@pytest.mark.unit
@pytest.mark.parametrize("optimizer_name", CANDIDATE_OPTIMIZERS)
def test_candidate_average_leaves_out_unscored_results(optimizer_name):
    from ee.agent_opt.types import SCORING_FAILED, EvaluationResult

    history = _candidate_trial(
        optimizer_name,
        [
            EvaluationResult(score=0.6, reason="scored"),
            EvaluationResult(
                score=0.0, reason="unscored", metadata={SCORING_FAILED: True}
            ),
        ],
    )

    assert history.average_score == pytest.approx(0.6)


@pytest.mark.unit
@pytest.mark.parametrize("optimizer_name", CANDIDATE_OPTIMIZERS)
def test_candidate_with_no_scored_result_is_skipped(optimizer_name):
    from ee.agent_opt.types import SCORING_FAILED, EvaluationResult

    unscored = EvaluationResult(
        score=0.0, reason="unscored", metadata={SCORING_FAILED: True}
    )

    assert _candidate_trial(optimizer_name, [unscored, unscored]) is None

"""Regression tests for DirectEvaluator scoring integration with score_eval_output.

Covers the review fixes on TH-6388:
- Labeled ``choices`` templates with ``choice_scores`` populated now flow
  through the scorer instead of hedging at ``0.5`` (both in the
  ``run_eval_func`` path and the direct-eval-class fallback path).
- Nested-list ``eval_results`` shapes ``[[{...}]]`` no longer crash the
  reason extraction after scoring.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


class _RunResult:
    def __init__(self, eval_results):
        self.eval_results = eval_results


def _eval_template(
    output="choices",
    choices=None,
    choice_scores=None,
    output_type_normalized="deterministic",
    template_id="00000000-0000-0000-0000-000000000001",
    name="test_eval",
    model="gpt-4o",
):
    return SimpleNamespace(
        id=template_id,
        name=name,
        model=model,
        config={
            "output": output,
            "config": {"choices": choices or []},
            "eval_type_id": "LlmEvaluator",
        },
        choice_scores=choice_scores,
        choices=choices or [],
        multi_choice=False,
        output_type_normalized=output_type_normalized,
    )


def _direct_evaluator():
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    ev = DirectEvaluator.__new__(DirectEvaluator)
    ev.organization = None
    ev.workspace = None
    ev.eval_source = "test"
    ev.execution_model = "gpt-4o"
    return ev


class _EvalConfig:
    def __init__(self, eval_template):
        self.eval_template = eval_template
        self.mapping = {"output_text": "output"}
        self.config = {"eval_type_id": "LlmEvaluator"}


@pytest.mark.unit
class TestChoicesSkipGateWithConfig:
    """Labeled choices with choice_scores should reach the scorer via the
    ``run_eval_func`` path in ``_run_eval_with_config``.
    """

    def test_labeled_choices_with_choice_scores_bypass_skip(self):
        template = _eval_template(
            output="choices",
            choices=["good", "bad", "ok"],
            choice_scores={"good": 1.0, "bad": 0.0, "ok": 0.5},
        )
        # run_eval_func returns the post-format_eval_value payload.
        fake_eval_result = {"output": {"score": 1.0, "choice": "good"}, "reason": "r"}
        with (
            patch(
                "model_hub.views.utils.evals.run_eval_func",
                return_value=fake_eval_result,
            ),
            patch(
                "model_hub.models.evals_metric.EvalTemplate.objects.get",
                side_effect=Exception("skip DB fetch"),
            ),
        ):
            score, reason = _direct_evaluator()._run_eval_with_config(
                _EvalConfig(template), {}, "output_text", "prompt"
            )
        assert score == 1.0
        assert reason == "r"

    def test_labeled_choices_without_choice_scores_still_hedges(self):
        template = _eval_template(
            output="choices",
            choices=["good", "bad"],
            choice_scores=None,
        )
        score, reason = _direct_evaluator()._run_eval_with_config(
            _EvalConfig(template), {}, "output_text", "prompt"
        )
        assert score == 0.5
        assert reason == "skipped_choices"

    def test_numeric_choices_still_bypass_skip(self):
        template = _eval_template(
            output="choices",
            choices=["0.0", "0.5", "1.0"],
            choice_scores=None,
        )
        fake_eval_result = {"output": "0.5", "reason": "r"}
        with (
            patch(
                "model_hub.views.utils.evals.run_eval_func",
                return_value=fake_eval_result,
            ),
            patch(
                "model_hub.models.evals_metric.EvalTemplate.objects.get",
                side_effect=Exception("skip DB fetch"),
            ),
        ):
            score, _ = _direct_evaluator()._run_eval_with_config(
                _EvalConfig(template), {}, "output_text", "prompt"
            )
        assert score == 0.5


@pytest.mark.unit
class TestNestedListResultReasonExtraction:
    """``_run_eval_direct`` must not crash extracting the reason when the
    evaluator returns a nested-list ``eval_results`` shape.
    """

    def test_nested_list_result_reason_unwrapped(self):
        template = _eval_template(output="score", output_type_normalized="percentage")
        result = _RunResult(
            eval_results=[
                [
                    {
                        "data": None,
                        "failure": False,
                        "reason": "nested_reason",
                        "runtime": 0,
                        "model": "gpt-4o",
                        "metrics": [{"value": 0.72}],
                        "metadata": {},
                    }
                ]
            ]
        )
        fake_eval_class = MagicMock()
        fake_eval_class.return_value.run.return_value = result

        # Route _run_eval_direct's getattr(fi_evals, eval_type_id) lookup onto
        # our fake by adding the id to the fi_evals namespace for the call.
        import agentic_eval.core_evals.fi_evals as fi_evals

        original = getattr(fi_evals, "LlmEvaluator", None)
        fi_evals.LlmEvaluator = fake_eval_class
        try:
            score, reason = _direct_evaluator()._run_eval_direct(
                template, {"output_text": "x"}
            )
        finally:
            if original is None:
                del fi_evals.LlmEvaluator
            else:
                fi_evals.LlmEvaluator = original

        assert score == 0.72
        assert reason == "nested_reason"


def _reversing_template(model, config, output_type_normalized="pass_fail"):
    return SimpleNamespace(
        id="00000000-0000-0000-0000-0000000000a2",
        name="verdict",
        model=model,
        config=dict(config),
        choice_scores=None,
        choices=[],
        multi_choice=False,
        output_type_normalized=output_type_normalized,
    )


def _runner_path_score(template, runner):
    """Score through ``run_eval_func``, with ``runner`` standing in for it."""
    with (
        patch("model_hub.views.utils.evals.run_eval_func", side_effect=runner),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
    ):
        return _direct_evaluator()._run_eval_with_config(
            _EvalConfig(template), {}, "output_text", "prompt"
        )


@pytest.mark.unit
class TestReverseOutputAppliedOnce:
    """``reverse_output`` is applied once, whether or not the evaluator that
    ran applies it to its own failure bit.
    """

    @pytest.mark.parametrize("judge_verdict, expected", [("Pass", 0.0), ("Fail", 1.0)])
    def test_verdict_reversed_by_decision_evaluator_is_not_reversed_again(
        self, judge_verdict, expected
    ):
        from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
        from ee.tests.test_simulation_evaluator_judge_failures import (
            JUDGED_VERDICT_CONFIG,
            _default_version,
            _engine_runner,
        )

        # The engine builds the Jev evaluator, which turns the judge's "Pass"
        # into "Failed" itself; that verdict is final.
        built = []
        template = _reversing_template("jev-latest", JUDGED_VERDICT_CONFIG)
        score, reason = _runner_path_score(
            template, _engine_runner(_default_version(), built, judge_verdict)
        )

        [instance] = built
        assert isinstance(instance, JevEvaluator)
        assert instance._reverse_output is True
        assert reason == "judged"
        assert score == expected

    @pytest.mark.parametrize("judge_verdict, expected", [("Pass", 0.0), ("Fail", 1.0)])
    def test_verdict_from_non_reversing_evaluator_is_reversed(
        self, judge_verdict, expected
    ):
        from ee.tests.test_simulation_evaluator_judge_failures import (
            JUDGED_VERDICT_CONFIG,
            _default_version,
            _engine_runner,
            _OrdinaryEval,
        )

        built = []
        template = _reversing_template("turing_large", JUDGED_VERDICT_CONFIG)
        score, reason = _runner_path_score(
            template, _engine_runner(_default_version(), built, judge_verdict)
        )

        [instance] = built
        assert type(instance) is _OrdinaryEval
        assert reason == "judged"
        assert score == expected

    @pytest.mark.parametrize("template_reverse", [True, False])
    def test_raw_score_from_reversing_evaluator_is_reversed(self, template_reverse):
        # The evaluator flips only its failure bit, never the raw score. Its
        # reverse_output may come from the binding when the template's is off.
        config = {
            "output": "score",
            "eval_type_id": "AgentEvaluator",
            "reverse_output": template_reverse,
        }
        template = _reversing_template("gpt-4o", config, "percentage")

        def runner(**kwargs):
            kwargs["on_evaluator"](SimpleNamespace(_reverse_output=True))
            return {"output": 0.2, "reason": "r"}

        score, _ = _runner_path_score(template, runner)

        assert score == pytest.approx(0.8)

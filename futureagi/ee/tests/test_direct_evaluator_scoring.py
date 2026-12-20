"""Regression tests for DirectEvaluator scoring integration with score_eval_output.

Covers the review fixes on TH-6388:
- Labeled ``choices`` templates with ``choice_scores`` populated now flow
  through the scorer instead of hedging at ``0.5`` (both in the
  ``run_eval_func`` path and the direct-eval-class fallback path).
- Nested-list ``eval_results`` shapes ``[[{...}]]`` no longer crash the
  reason extraction after scoring.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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


# ── A refused eval is "not measured", never 0.0 ─────────────────────────────


def _refusal():
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    return InputTooLargeNotSent()


class _NamedEvalConfig:
    def __init__(self, name):
        self.name = name
        self.eval_template = _eval_template(
            output="score", output_type_normalized="percentage", name=name
        )
        self.mapping = {"output_text": "output"}
        self.config = {}


class _RefusingEvalClass:
    """The eval class the fallback would instantiate; it refuses, as the real one would."""

    runs = 0

    def __init__(self, **config):
        pass

    def run(self, **mapping):
        type(self).runs += 1
        raise _refusal()


def _evaluator_with(configs):
    ev = _direct_evaluator()
    ev.user_eval_configs = configs
    ev.template_variables = None
    ev.initial_agent_prompt = ""
    ev.max_parallel_evals = 2
    return ev


@pytest.fixture
def refusing_eval_class(monkeypatch):
    import agentic_eval.core_evals.fi_evals as fi_evals

    _RefusingEvalClass.runs = 0
    monkeypatch.setattr(fi_evals, "LlmEvaluator", _RefusingEvalClass, raising=False)
    return _RefusingEvalClass


def _fake_run_eval_func(**kwargs):
    if kwargs["template"].name == "refused_eval":
        raise _refusal()
    if kwargs["template"].name == "broken_eval":
        raise ValueError("runner boom")
    return {"output": 1.0, "reason": "good"}


def _evaluate(configs, run_eval_func=_fake_run_eval_func):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    runner = MagicMock(side_effect=run_eval_func)
    with (
        patch("model_hub.views.utils.evals.run_eval_func", runner),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
        patch.object(
            DirectEvaluator,
            "_call_llm_async",
            AsyncMock(return_value="the answer"),
        ),
    ):
        results = _evaluator_with(configs).evaluate(
            [{"agent_prompt": "Answer {q}", "input": {"q": "why"}}]
        )
    return results, runner


@pytest.mark.unit
@pytest.mark.requires_ee
class TestRefusedEvalIsNotMeasured:
    def test_refused_eval_is_left_out_of_the_average(self, refusing_eval_class):
        (result,), runner = _evaluate(
            [_NamedEvalConfig("measured_eval"), _NamedEvalConfig("refused_eval")]
        )

        refusal_text = str(_refusal())
        not_measured = f"Not measured: refused_eval ({refusal_text})"
        assert result.measured is True
        assert result.score == 1.0
        # The refused eval keeps its place: scores match evals by position.
        assert result.metadata["individual_scores"] == [
            (1.0, "good"),
            (None, not_measured),
        ]
        assert result.metadata["not_measured"] == [
            {"eval": "refused_eval", "reason": refusal_text, "position": 1}
        ]
        assert result.reason == f"good; {not_measured}"
        assert runner.call_count == 2
        assert refusing_eval_class.runs == 0

    def test_a_refused_eval_between_two_keeps_the_last_in_its_place(
        self, refusing_eval_class
    ):
        (result,), _ = _evaluate(
            [
                _NamedEvalConfig("first_eval"),
                _NamedEvalConfig("refused_eval"),
                _NamedEvalConfig("last_eval"),
            ]
        )

        scores = result.metadata["individual_scores"]
        assert [score for score, _ in scores] == [1.0, None, 1.0]
        assert [item["position"] for item in result.metadata["not_measured"]] == [1]
        assert result.score == 1.0

    def test_a_row_with_every_eval_refused_is_kept_not_measured(
        self, refusing_eval_class
    ):
        refusal_text = str(_refusal())
        (result,), runner = _evaluate([_NamedEvalConfig("refused_eval")])

        # Returned, not raised: the rest of the pass goes on without it.
        assert result.measured is False
        assert result.metadata["not_measured"] == [
            {"eval": "refused_eval", "reason": refusal_text, "position": 0}
        ]
        assert result.metadata["individual_scores"] == [
            (None, f"Not measured: refused_eval ({refusal_text})")
        ]
        assert result.reason == f"Not measured: refused_eval ({refusal_text})"
        assert runner.call_count == 1
        assert refusing_eval_class.runs == 0

    def test_runner_refusal_is_not_sent_to_the_fallback(self, refusing_eval_class):
        from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

        runner = MagicMock(side_effect=_refusal())
        with (
            patch("model_hub.views.utils.evals.run_eval_func", runner),
            patch(
                "model_hub.models.evals_metric.EvalTemplate.objects.get",
                side_effect=Exception("skip DB fetch"),
            ),
            pytest.raises(InputTooLargeNotSent),
        ):
            _direct_evaluator()._run_eval_with_config(
                _NamedEvalConfig("refused_eval"), {}, "output_text", "prompt"
            )

        assert runner.call_count == 1
        assert refusing_eval_class.runs == 0

    def test_fallback_refusal_is_raised_not_scored(self, refusing_eval_class):
        from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

        template = _eval_template(output="score", output_type_normalized="percentage")
        with pytest.raises(InputTooLargeNotSent):
            _direct_evaluator()._run_eval_direct(template, {"output_text": "x"})

        assert refusing_eval_class.runs == 1

    def test_runner_errors_do_not_fall_back_to_direct_eval(self, monkeypatch):
        import agentic_eval.core_evals.fi_evals as fi_evals

        fallback = MagicMock()
        fallback.return_value.run.side_effect = ValueError("fallback boom")
        monkeypatch.setattr(fi_evals, "LlmEvaluator", fallback, raising=False)

        (result,), runner = _evaluate(
            [_NamedEvalConfig("measured_eval"), _NamedEvalConfig("broken_eval")]
        )

        expected_reason = "Judge unavailable: organization judge credential is missing"
        not_measured = f"Not measured: broken_eval ({expected_reason})"
        assert result.measured is True
        assert result.score == 1.0
        assert result.reason == f"good; {not_measured}"
        assert result.metadata["individual_scores"] == [
            (1.0, "good"),
            (None, not_measured),
        ]
        assert result.metadata["not_measured"] == [
            {"eval": "broken_eval", "reason": expected_reason, "position": 1}
        ]
        assert runner.call_count == 2
        fallback.assert_not_called()
        assert fallback.return_value.run.call_count == 0

"""Regression tests for failed judge / eval calls and reverse_output scoring.

Covers:
- Issue judge failures (partial, unparseable, all failed with/without eval configs)
- Failed eval-config calls (provider exception, error string, runner error with no
  direct class, empty eval_results)
- Simulation failure producing an unmeasured result (measured=False)
- Baseline _stop_if_nothing_measured raising retryable ExecutionModelCallFailed
- Temporal evaluate_scenario_task & _evaluate_via_temporal round-trip
- ScoringTemplate / reverse_score / DirectEvaluator single-reversal parity
"""

from __future__ import annotations

import importlib.util
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ee.agent_opt.types import EvaluationResult, average_score
from ee.agenthub.fix_your_agent.direct_evaluator import (
    DirectEvaluator,
    ExecutionModelCallFailed,
)
from evaluations.engine.refusals import MODEL_CALL_FAILED

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]


def _import_fix_your_agent():
    if "optuna" not in sys.modules and importlib.util.find_spec("optuna") is None:
        sys.modules["optuna"] = MagicMock()
    if "gepa" not in sys.modules and importlib.util.find_spec("gepa") is None:
        gepa_stub = MagicMock()
        sys.modules["gepa"] = gepa_stub
        sys.modules["gepa.optimize_anything"] = gepa_stub.optimize_anything
    from ee.agenthub.fix_your_agent.fix_your_agent import (
        SimulationEvaluator,
        _stop_if_nothing_measured,
    )

    return SimulationEvaluator, _stop_if_nothing_measured


def _eval_config(
    name: str,
    type_id: str = "custom_eval",
    *,
    output: str = "Numeric",
    reverse_output: bool = False,
    template_id: str | None = None,
) -> SimpleNamespace:
    template = SimpleNamespace(
        id=template_id or f"tpl-{name}",
        name=name,
        model="gpt-4o",
        config={
            "type_id": type_id,
            "output": output,
            "reverse_output": reverse_output,
            "required_keys": [],
            "mapping": {"output": "transcript"},
        },
    )
    return SimpleNamespace(
        id=f"cfg-{name}",
        name=name,
        model=None,
        eval_template=template,
        config={},
        mapping={"output": "output"},
        error_localizer=False,
    )


def _sim_input(prompt: str = "Be helpful", transcript: str = "Agent: hi") -> dict:
    return {
        "agent_prompt": prompt,
        "existing_transcript": transcript,
        "call_execution_id": "call-1",
    }


def _issue(heading: str, priority: str = "medium") -> dict:
    return {
        "heading": heading,
        "priority": priority,
        "recommendation": f"Avoid {heading}",
        "breaking_points": [],
    }


class TestIssueJudgeFailures:
    def test_partial_issue_failure_leaves_failed_issue_out_of_average(self):
        SimulationEvaluator, _ = _import_fix_your_agent()
        evaluator = SimulationEvaluator(
            issues=[_issue("i1"), _issue("i2")],
            use_synthetic=False,
            use_issues=True,
            use_evals=False,
            initial_agent_prompt="Be helpful",
        )
        responses = iter(["0.9", RuntimeError("provider timeout")])

        def fake_completion(**_kwargs):
            nxt = next(responses)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        mock_llm = MagicMock()
        mock_llm._get_completion_content.side_effect = fake_completion

        with patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.LLM", return_value=mock_llm
        ):
            (res,) = evaluator.evaluate([_sim_input()])

        assert res.measured is True
        assert res.score == pytest.approx(0.9)

    def test_unparseable_issue_response_is_unscored_not_half(self):
        SimulationEvaluator, _ = _import_fix_your_agent()
        evaluator = SimulationEvaluator(
            issues=[_issue("i1")],
            use_synthetic=False,
            use_issues=True,
            use_evals=False,
            initial_agent_prompt="Be helpful",
        )
        mock_llm = MagicMock()
        mock_llm._get_completion_content.return_value = "not a number"

        with patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.LLM", return_value=mock_llm
        ):
            (res,) = evaluator.evaluate([_sim_input()])

        assert res.measured is False
        assert res.score == 0.0
        assert res.metadata["not_measured_code"] == MODEL_CALL_FAILED
        assert "Issues: not measured" in res.reason

    def test_all_issue_judges_fail_still_runs_eval_configs(self):
        SimulationEvaluator, _ = _import_fix_your_agent()
        cfg = _eval_config("tone_eval")
        evaluator = SimulationEvaluator(
            user_eval_configs=[cfg],
            issues=[_issue("i1")],
            use_synthetic=False,
            use_issues=True,
            use_evals=True,
            initial_agent_prompt="Be helpful",
        )
        mock_llm = MagicMock()
        mock_llm._get_completion_content.side_effect = RuntimeError("judge outage")

        with (
            patch(
                "ee.agenthub.fix_your_agent.fix_your_agent.LLM", return_value=mock_llm
            ),
            patch.object(
                evaluator, "_run_eval_with_config", return_value=(0.8, "good tone")
            ) as mock_eval,
        ):
            (res,) = evaluator.evaluate([_sim_input()])

        mock_eval.assert_called_once()
        assert res.measured is True
        assert res.score == pytest.approx(0.8)
        assert "Issues: not measured" in res.reason
        assert res.metadata["component_evals"] == {
            "cfg-tone_eval": {"score": 0.8, "reason": "good tone"}
        }


class TestEvalConfigAndSimulationFailures:
    def test_all_eval_configs_fail_returns_unmeasured_and_baseline_stops_retryable(
        self,
    ):
        SimulationEvaluator, _stop_if_nothing_measured = _import_fix_your_agent()
        cfg = _eval_config("broken_eval")
        evaluator = SimulationEvaluator(
            user_eval_configs=[cfg],
            use_synthetic=False,
            use_issues=False,
            use_evals=True,
            initial_agent_prompt="Be helpful",
        )

        with patch.object(
            evaluator, "_run_eval_with_config", side_effect=RuntimeError("boom")
        ):
            results = evaluator.evaluate([_sim_input()])

        assert len(results) == 1
        res = results[0]
        assert res.measured is False
        assert res.score == 0.0
        assert res.metadata["not_measured_code"] == MODEL_CALL_FAILED
        assert res.metadata["component_evals"] == {}
        assert average_score(results) == 0.0

        with pytest.raises(ExecutionModelCallFailed):
            _stop_if_nothing_measured(results)

    def test_runner_error_string_and_unknown_format_are_unscored(self):
        SimulationEvaluator, _ = _import_fix_your_agent()
        cfg = _eval_config("runner_eval")
        evaluator = SimulationEvaluator(
            user_eval_configs=[cfg],
            use_synthetic=False,
            use_issues=False,
            use_evals=True,
            organization=SimpleNamespace(id=1),
            initial_agent_prompt="Be helpful",
        )

        with (
            patch.object(evaluator, "_should_use_eval_runner", return_value=True),
            patch.object(
                evaluator,
                "_resolve_eval_template_for_runner",
                return_value=cfg.eval_template,
            ),
            patch(
                "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
                return_value="error string",
            ),
        ):
            score, reason = evaluator._run_eval_with_config(cfg, "t", "p", {})

        assert score is None
        assert reason == "evaluation failed"

    def test_runner_exception_without_direct_class_is_unscored_not_half(self):
        SimulationEvaluator, _ = _import_fix_your_agent()
        cfg = _eval_config("missing_direct_eval", type_id="nonexistent_eval_type_xyz")
        evaluator = SimulationEvaluator(
            user_eval_configs=[cfg],
            use_synthetic=False,
            use_issues=False,
            use_evals=True,
            organization=SimpleNamespace(id=1),
            initial_agent_prompt="Be helpful",
        )

        with (
            patch.object(evaluator, "_should_use_eval_runner", return_value=True),
            patch.object(
                evaluator,
                "_resolve_eval_template_for_runner",
                return_value=cfg.eval_template,
            ),
            patch(
                "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
                side_effect=RuntimeError("provider 503"),
            ),
        ):
            score, reason = evaluator._run_eval_with_config(cfg, "t", "p", {})

        assert score is None
        assert reason != "no eval found"

    def test_empty_eval_results_is_unscored(self):
        SimulationEvaluator, _ = _import_fix_your_agent()
        evaluator = SimulationEvaluator(
            use_synthetic=False, use_issues=False, use_evals=False
        )
        tpl = SimpleNamespace(config={"output": "Numeric"})
        score, reason = evaluator._extract_score_from_eval_result(
            SimpleNamespace(eval_results=[]), tpl
        )
        assert score is None
        assert reason == "Eval returned no result"

    def test_simulation_failure_returns_unmeasured(self):
        SimulationEvaluator, _ = _import_fix_your_agent()
        with patch("ee.agenthub.fix_your_agent.fix_your_agent.TranscriptSimulator"):
            evaluator = SimulationEvaluator(
                issues=[_issue("i1")],
                use_issues=True,
                use_evals=False,
                use_synthetic=True,
                initial_agent_prompt="old prompt",
            )

        with patch.object(
            evaluator, "_run_synthetic_simulation", side_effect=RuntimeError("sim down")
        ):
            (res,) = evaluator.evaluate([{"agent_prompt": "new prompt"}])

        assert res.measured is False
        assert res.score == 0.0
        assert res.metadata["not_measured_code"] == MODEL_CALL_FAILED

    def test_mixed_measured_and_unmeasured_average_excludes_unmeasured(self):
        measured_ok = EvaluationResult(score=0.8, reason="ok", measured=True)
        unmeasured_fail = EvaluationResult(
            score=0.0,
            reason="evaluation failed",
            metadata={"not_measured_code": MODEL_CALL_FAILED},
            measured=False,
        )
        assert average_score([measured_ok, unmeasured_fail]) == pytest.approx(0.8)


class TestTemporalUnmeasuredRoundTrip:
    def test_temporal_activity_preserves_unmeasured_failure(self):
        SimulationEvaluator, _ = _import_fix_your_agent()
        from tfc.temporal.agent_prompt_optimiser import eval_activities

        fake_eval = MagicMock()
        fake_eval.evaluate.return_value = [
            EvaluationResult(
                score=0.0,
                reason="Issues: not measured (evaluation failed)",
                metadata={
                    "component_evals": {},
                    "input": "prompt",
                    "output": "transcript",
                    "not_measured_code": MODEL_CALL_FAILED,
                },
                measured=False,
            )
        ]

        with (
            patch.object(eval_activities, "close_old_connections"),
            patch.object(
                eval_activities, "_reconstruct_evaluator", return_value=fake_eval
            ),
        ):
            payload = eval_activities.evaluate_scenario_task._original_func(
                scenario={"call_execution_id": "c1", "agent_prompt": "prompt"},
                evaluator_config={},
            )

        assert payload["measured"] is False
        assert payload["not_measured_code"] == MODEL_CALL_FAILED
        assert "refused" not in payload

        evaluator = SimulationEvaluator(
            use_synthetic=False, use_issues=False, use_evals=False
        )
        with (
            patch.object(
                eval_activities, "serialize_evaluator_config", return_value={}
            ),
            patch.object(
                eval_activities, "serialize_scenario", side_effect=lambda x, _p: x
            ),
            patch.object(
                eval_activities, "evaluate_scenarios_parallel", return_value=[payload]
            ),
        ):
            (res,) = evaluator._evaluate_via_temporal(
                [{"call_execution_id": "c1", "agent_prompt": "prompt"}]
            )

        assert res.measured is False
        assert res.score == 0.0
        assert res.metadata["not_measured_code"] == MODEL_CALL_FAILED


class TestReverseOutputAndScoringTemplate:
    def test_scoring_template_infers_pass_fail_from_config(self):
        from ee.agenthub.fix_your_agent.eval_scoring import ScoringTemplate

        proxy = SimpleNamespace(config={"output": "Pass/Fail", "reverse_output": True})
        st = ScoringTemplate(proxy)
        assert st.output_type_normalized == "pass_fail"

    def test_reverse_score_does_not_double_flip_pass_fail_when_evaluator_reverses(self):
        from ee.agenthub.fix_your_agent.eval_scoring import (
            ScoringTemplate,
            evaluator_reverses,
            reverse_score,
        )

        tpl = SimpleNamespace(config={"output": "Pass/Fail", "reverse_output": True})
        st = ScoringTemplate(tpl)
        instance = SimpleNamespace(_reverse_output=True)
        assert evaluator_reverses(instance) is True
        assert reverse_score(1.0, tpl, st, evaluator_reverses=True) == 1.0
        assert reverse_score(0.0, tpl, st, evaluator_reverses=True) == 0.0

    def test_reverse_score_flips_once_when_evaluator_does_not_reverse(self):
        from ee.agenthub.fix_your_agent.eval_scoring import (
            ScoringTemplate,
            reverse_score,
        )

        tpl = SimpleNamespace(config={"output": "Pass/Fail", "reverse_output": True})
        st = ScoringTemplate(tpl)
        assert reverse_score(1.0, tpl, st, evaluator_reverses=False) == 0.0
        assert reverse_score(None, tpl, st, evaluator_reverses=False) is None

    def test_direct_evaluator_passes_on_evaluator_and_avoids_double_reverse(self):
        cfg = _eval_config(
            "pf_eval", output="Pass/Fail", reverse_output=True, template_id="tpl-pf"
        )
        evaluator = DirectEvaluator(
            user_eval_configs=[cfg],
            execution_model="gpt-4o",
            organization=SimpleNamespace(id=1),
        )

        def fake_run_eval_func(**kwargs):
            on_ev = kwargs.get("on_evaluator")
            assert on_ev is not None
            on_ev(SimpleNamespace(_reverse_output=True))
            return {"output": "Passed", "reason": "ok"}

        with (
            patch(
                "model_hub.views.utils.evals.run_eval_func",
                side_effect=fake_run_eval_func,
            ),
            patch(
                "model_hub.services.optimiser_eval_template.template_for_optimiser_eval",
                return_value=SimpleNamespace(
                    template=cfg.eval_template, built_from_row=False, version=None
                ),
            ),
        ):
            score, reason = evaluator._run_eval_with_config(
                cfg, {"input": "hi"}, "hello", "Be helpful"
            )

        assert score == 1.0
        assert reason == "ok"

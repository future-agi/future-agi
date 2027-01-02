"""Tests for choices score formatting in ``format_eval_value``.

Pins the multi-choice score formula: when the LLM returns a list of picks
and ``choice_scores`` are declared, the formatted score is the mean of
the per-pick scores (unknown labels skipped). This must match the
pass/fail formula in ``compute_choices_failure`` so the displayed score
and the failure verdict are derived from the same numbers.
"""

from types import SimpleNamespace

from evaluations.engine.formatting import format_eval_value


def _template(choice_scores, choices=None, multi_choice=True):
    return SimpleNamespace(
        config={"output": "choices"},
        choice_scores=choice_scores,
        choices=choices or list(choice_scores.keys()),
        multi_choice=multi_choice,
    )


CHOICE_SCORES = {"Love": 1.0, "Anger": 0.0, "Sadness": 0.0, "Neutral": 0.5}


def _result(picks):
    return {"data": picks, "output": "choices"}


def test_multi_choice_score_is_mean_of_picks():
    value = format_eval_value(
        _result(["Love", "Anger", "Sadness"]), _template(CHOICE_SCORES)
    )
    assert value["choices"] == ["Love", "Anger", "Sadness"]
    assert value["score"] == (1.0 + 0.0 + 0.0) / 3


def test_multi_choice_score_all_pass_labels_is_one():
    value = format_eval_value(_result(["Love"]), _template(CHOICE_SCORES))
    assert value["score"] == 1.0
    assert value["choices"] == ["Love"]


def test_multi_choice_score_unknown_label_is_skipped():
    value = format_eval_value(_result(["Love", "Foo"]), _template(CHOICE_SCORES))
    # "Foo" not in choice_scores → skipped; mean over remaining = 1.0
    assert value["score"] == 1.0


def test_multi_choice_score_all_unknown_is_zero():
    value = format_eval_value(_result(["Foo", "Bar"]), _template(CHOICE_SCORES))
    assert value["score"] == 0.0
    assert value["choices"] == ["Foo", "Bar"]


def test_multi_choice_score_case_insensitive():
    value = format_eval_value(_result(["love", "anger"]), _template(CHOICE_SCORES))
    assert value["score"] == 0.5


def test_single_choice_string_path_unchanged():
    value = format_eval_value(_result("Love"), _template(CHOICE_SCORES))
    assert value == {"score": 1.0, "choice": "Love"}


def test_single_choice_list_clamps_to_first_choice():
    value = format_eval_value(
        _result(["Love", "Anger"]),
        _template(CHOICE_SCORES, multi_choice=False),
    )
    assert value == {"score": 1.0, "choice": "Love"}


def test_multi_choice_deduplicates_repeated_picks():
    value = format_eval_value(
        _result(["Love", "love", "Anger"]),
        _template(CHOICE_SCORES, multi_choice=True),
    )
    assert value["choices"] == ["Love", "Anger"]
    assert value["score"] == 0.5


def test_duplicate_picks_score_matches_compute_choices_failure():
    from agentic_eval.core.utils.llm_payloads import compute_choices_failure

    picks = ["Love", "love", "Anger"]
    threshold = 0.6
    formatted = format_eval_value(
        _result(picks),
        _template(CHOICE_SCORES, multi_choice=True),
    )
    failure = compute_choices_failure(
        picks,
        list(CHOICE_SCORES.keys()),
        CHOICE_SCORES,
        threshold,
        multi_choice=True,
    )
    assert formatted["score"] == 0.5
    assert failure is (formatted["score"] < threshold)
    assert failure is True


def test_runner_forwards_binding_multi_choice_override_to_formatter():
    from unittest.mock import MagicMock, patch

    from evaluations.engine.runner import EvalRequest, run_eval

    template = SimpleNamespace(
        name="Single Choice Template",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "choices"},
        choice_scores=CHOICE_SCORES,
        choices=list(CHOICE_SCORES.keys()),
        multi_choice=False,
    )
    inst = MagicMock(spec=["run", "cost", "token_usage", "_multi_choice"])
    inst._multi_choice = True
    inst.run.return_value = SimpleNamespace(
        eval_results=[
            {
                "data": {"result": ["Anger", "Love", "Love"]},
                "failure": False,
                "reason": "ok",
                "output": "choices",
            }
        ]
    )
    inst.cost = None
    inst.token_usage = None

    with (
        patch("evaluations.engine.runner.get_eval_class", return_value=MagicMock()),
        patch(
            "evaluations.engine.runner.create_eval_instance",
            return_value=(inst, None),
        ),
        patch("evaluations.engine.runner.prepare_run_params", return_value={}),
        patch(
            "evaluations.engine.preprocessing.preprocess_inputs",
            side_effect=lambda _n, p, **_: p,
        ),
    ):
        result = run_eval(
            EvalRequest(
                eval_template=template,
                inputs={},
                runtime_config={"run_config": {"multi_choice": True}},
                use_working_copy=True,
            )
        )

    assert result.value == {"score": 0.5, "choices": ["Anger", "Love"]}


def test_eval_runner_format_output_row_none_forwards_effective_multi_choice():
    """EvaluationRunner.format_output(row=None) respects binding run_config.multi_choice=True
    on a single-choice template instead of clamping to the first pick."""
    from evaluations.engine.runner import _resolve_effective_multi_choice
    from model_hub.views.eval_runner import EvaluationRunner

    template = SimpleNamespace(
        name="Single Choice Template",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "choices"},
        choice_scores=CHOICE_SCORES,
        choices=list(CHOICE_SCORES.keys()),
        multi_choice=False,
    )
    response = {
        "data": {"result": ["Anger", "Love", "Love"]},
        "failure": False,
        "reason": "ok",
        "output": "choices",
    }

    # Explicit multi_choice resolved from binding runtime_config (prompt_template / external_eval path)
    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.eval_template = template
    effective_mc = _resolve_effective_multi_choice(
        SimpleNamespace(),
        template,
        runtime_config={"run_config": {"multi_choice": True}},
    )
    assert effective_mc is True
    formatted = runner.format_output(
        result_data=response,
        row=None,
        eval_template=template,
        multi_choice=effective_mc,
    )
    assert formatted == {"score": 0.5, "choices": ["Anger", "Love"]}

    # Implicit resolution from runner.eval_instance._multi_choice when multi_choice is omitted
    runner_with_inst = EvaluationRunner.__new__(EvaluationRunner)
    runner_with_inst.eval_template = template
    runner_with_inst.eval_instance = SimpleNamespace(_multi_choice=True)
    formatted_implicit = runner_with_inst.format_output(
        result_data=response,
        row=None,
        eval_template=template,
    )
    assert formatted_implicit == {"score": 0.5, "choices": ["Anger", "Love"]}


def test_run_eval_func_forwards_binding_multi_choice_override():
    """run_eval_func sets runner.eval_instance via _create_eval_instance so
    runner.format_output(result_data=response, eval_template=template) honors
    a binding run_config.multi_choice=True override on a single-choice template."""
    from contextlib import ExitStack
    from unittest.mock import MagicMock, patch

    from model_hub.views.utils.evals import run_eval_func

    template = SimpleNamespace(
        id="tpl-1",
        name="Single Choice Template",
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "choices",
            "required_keys": ["input"],
        },
        choice_scores=CHOICE_SCORES,
        choices=list(CHOICE_SCORES.keys()),
        multi_choice=False,
    )
    org = SimpleNamespace(id="org-1")

    inst = MagicMock(spec=["run", "cost", "token_usage", "_multi_choice"])
    inst._multi_choice = True
    inst.run.return_value = SimpleNamespace(
        eval_results=[
            {
                "data": {"result": ["Anger", "Love", "Love"]},
                "failure": False,
                "reason": "ok",
                "output": "choices",
            }
        ]
    )
    inst.cost = None
    inst.token_usage = None

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "model_hub.views.utils.evals._prepare_eval_template_for_call",
                return_value=(template, None, False),
            )
        )
        stack.enter_context(
            patch(
                "evaluations.engine.registry.get_eval_class",
                return_value=MagicMock(),
            )
        )
        create_inst = stack.enter_context(
            patch(
                "evaluations.engine.instance.create_eval_instance",
                return_value=(inst, None),
            )
        )
        stack.enter_context(
            patch(
                "evaluations.engine.version_switch.build_from_version_enabled",
                return_value=False,
            )
        )
        stack.enter_context(
            patch(
                "model_hub.views.utils.evals.log_and_deduct_cost_for_api_request",
                None,
            )
        )
        stack.enter_context(
            patch(
                "model_hub.utils.eval_input_validation.validate_eval_inputs",
                side_effect=lambda _t, kw: (None, kw),
            )
        )
        stack.enter_context(
            patch("model_hub.views.utils.evals.validate_eval_configuration")
        )
        stack.enter_context(
            patch(
                "model_hub.views.utils.evals._get_api_call_type",
                return_value="llm_eval",
            )
        )
        try:
            import ee.usage.services.metering  # noqa: F401
        except ImportError:
            pass
        else:
            stack.enter_context(
                patch(
                    "ee.usage.services.metering.check_usage",
                    return_value=SimpleNamespace(allowed=True),
                )
            )
        result = run_eval_func(
            config={"run_config": {"multi_choice": True}},
            mappings={"input": "hello"},
            template=template,
            org=org,
            use_working_copy=True,
            with_examples=False,
        )

    assert create_inst.called
    assert result["output"] == {"score": 0.5, "choices": ["Anger", "Love"]}

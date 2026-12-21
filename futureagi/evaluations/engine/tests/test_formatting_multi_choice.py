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
            side_effect=lambda _n, p: p,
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

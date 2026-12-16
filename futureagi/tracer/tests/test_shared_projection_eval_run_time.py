"""A shared trace's eval scores carry no write time (fi-security ruling)."""

from tracer.utils.shared_trace_projection import _eval_score


def _keep(value):
    return value


def test_a_shared_eval_score_carries_no_created_at():
    score = {
        "eval_name": "judge",
        "score": 100,
        "status": "completed",
        "created_at": "2026-11-24T05:38:14+00:00",
    }
    projected = _eval_score(score, _keep)
    assert "created_at" not in projected
    assert projected["score"] == 100


def test_a_shared_eval_score_carries_no_judge_model():
    score = {"eval_name": "judge", "status": "completed", "judge_model": "mock-judge-1"}
    assert _eval_score(score, _keep) == {"eval_name": "judge", "status": "completed"}


def test_a_shared_eval_score_without_created_at_is_unchanged_in_shape():
    score = {"eval_name": "judge", "score": 0, "status": "completed"}
    assert set(_eval_score(score, _keep)) == set(score)


def _mark(value):
    return f"<{value}>"


def test_an_unknown_key_on_a_stored_score_is_absent_from_the_shared_view():
    score = {"eval_name": "judge", "status": "completed", "added_later": "x"}
    assert "added_later" not in _eval_score(score, _keep)


def test_explanation_is_kept_but_redacted_and_structure_is_kept_as_is():
    score = {
        "eval_name": "judge",
        "not_assessed": False,
        "explanation": "saw the input",
        "result": "free text",
    }
    projected = _eval_score(score, _mark)
    assert projected["eval_name"] == "judge"
    assert projected["not_assessed"] is False
    assert projected["explanation"] == "<saw the input>"
    assert projected["result"] == "<free text>"


def test_a_choices_result_is_kept_as_is():
    projected = _eval_score({"result": ["a", "b"]}, _mark)
    assert projected["result"] == ["a", "b"]


def test_a_skip_reason_is_redacted_like_other_text():
    # A skip reason can name the project's configured trace fields and keys
    # (EvalSkippedMissingAttribute, EvalSkippedEmptyTraceInput), not only a
    # fixed code, so it is text a link holder sees only through redaction.
    reason = "missing_required_attribute: user.email"
    projected = _eval_score({"skipped_reason": reason}, _mark)
    assert projected["skipped_reason"] == f"<{reason}>"

"""A code evaluator may return metadata and an explanation with its score.

A plain bool or number return is unchanged. A dict return may carry
``metadata`` (a JSON object with text keys, at most 16 KB serialized) and an
``explanation`` (shown where an evaluator's reason shows). Metadata is data:
it is kept as given and never reaches the score fields.
"""

import json
from unittest import mock

import pytest

from agentic_eval.core_evals.fi_evals.function import functions
from agentic_eval.core_evals.fi_evals.function.wrapper import CustomCodeEval

LIMIT = 16 * 1024


def run_code(data):
    with (
        mock.patch.object(
            functions.CodeExecution,
            "execute",
            return_value={"status": "success", "data": data},
        ),
        mock.patch.object(functions, "refuse_internal_service_code"),
    ):
        return functions.custom_code_eval("def evaluate(**k): pass", "python")


def evaluate(data):
    with (
        mock.patch.object(
            functions.CodeExecution,
            "execute",
            return_value={"status": "success", "data": data},
        ),
        mock.patch.object(functions, "refuse_internal_service_code"),
    ):
        return CustomCodeEval(code="def evaluate(**k): pass")._evaluate(output="x")


def test_dict_return_keeps_metadata():
    out = run_code({"score": 1, "metadata": {"tokens": 12, "tags": ["a", "b"]}})

    assert out["result"] == 1.0
    assert out["metadata"] == {"tokens": 12, "tags": ["a", "b"]}


def test_metadata_reaches_the_evaluator_result():
    result = evaluate({"score": True, "metadata": {"source": "unit"}})

    assert result["metadata"] == {"source": "unit"}
    assert result["metrics"][0]["value"] == 1.0


def test_plain_returns_are_unchanged():
    assert run_code(True) == {"result": 1.0, "reason": "Custom code eval passed"}
    assert run_code(0.25) == {
        "result": 0.25,
        "reason": "Custom code eval score: 0.25",
    }
    assert run_code({"score": 0.5, "reason": "ok"}) == {
        "result": 0.5,
        "reason": "ok",
    }
    assert evaluate(True)["metadata"] is None


def test_explanation_is_the_reason():
    out = run_code({"score": 0, "explanation": "missing the required field"})

    assert out["reason"] == "missing the required field"
    assert evaluate({"score": 0, "explanation": "why"})["reason"] == "why"


def test_metadata_never_changes_the_score_fields():
    out = run_code(
        {"score": 0.25, "metadata": {"score": 1, "result": 1, "reason": "forged"}}
    )

    assert out["result"] == 0.25
    assert out["reason"] != "forged"
    assert out["metadata"] == {"score": 1, "result": 1, "reason": "forged"}


@pytest.mark.parametrize("bad", [[1, 2], "text", 7, True])
def test_non_object_metadata_is_refused(bad):
    with pytest.raises(ValueError, match="metadata"):
        run_code({"score": 1, "metadata": bad})


def test_non_text_metadata_keys_are_refused():
    with pytest.raises(ValueError, match="metadata"):
        run_code({"score": 1, "metadata": {1: "a"}})


def test_nested_non_text_metadata_keys_are_refused():
    with pytest.raises(ValueError, match="metadata"):
        run_code({"score": 1, "metadata": {"a": {2: "b"}}})


def test_oversize_metadata_is_refused_with_a_plain_error():
    big = {"blob": "x" * LIMIT}

    with pytest.raises(ValueError, match="16 KB"):
        run_code({"score": 1, "metadata": big})
    with pytest.raises(ValueError, match="16 KB"):
        evaluate({"score": 1, "metadata": big})


def test_metadata_at_the_limit_is_kept():
    overhead = len(json.dumps({"blob": ""}))
    meta = {"blob": "x" * (LIMIT - overhead)}
    assert len(json.dumps(meta)) == LIMIT

    assert run_code({"score": 1, "metadata": meta})["metadata"] == meta


def test_metadata_that_is_not_json_is_refused():
    with pytest.raises(ValueError, match="metadata"):
        run_code({"score": 1, "metadata": {"a": {1, 2}}})

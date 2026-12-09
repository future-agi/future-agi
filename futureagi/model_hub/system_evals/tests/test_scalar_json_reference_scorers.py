"""Regression tests for scalar and single JSON reference handling in scorers."""

from __future__ import annotations

import builtins
from functools import cache
from pathlib import Path

import pytest
import yaml

from agentic_eval.core_evals.fi_evals.function.functions import (
    _parse_reference_and_hypothesis,
    calculate_mean_average_precision,
    calculate_meteor,
    hit_rate,
    mean_reciprocal_rank,
    ndcg_at_k,
    non_llm_context_precision,
    non_llm_context_recall,
    precision_at_k,
    recall_at_k,
    recall_score,
)
from agentic_eval.core_evals.fi_evals.function.wrapper import (
    HitRate,
    MeanAveragePrecision,
    MeteorScore,
    Mrr,
    NdcgAtK,
    NonLlmContextPrecision,
    NonLlmContextRecall,
    PrecisionAtK,
    RecallAtK,
    RecallScore,
)

FUNCTION_DIR = Path(__file__).resolve().parent.parent / "function"


@cache
def _load_yaml_eval(name: str):
    path = FUNCTION_DIR / f"{name}.yaml"
    code = yaml.safe_load(path.read_text())["config"]["code"]
    namespace: dict = {}
    builtins.exec(compile(code, str(path), "exec"), namespace)
    return namespace["evaluate"]


@pytest.mark.parametrize(
    ("raw_ref", "raw_hyp", "expected_ref", "expected_hyp"),
    [
        pytest.param(
            '"doc1"',
            '["doc1", "doc2"]',
            ["doc1"],
            ["doc1", "doc2"],
            id="json-string-ref",
        ),
        pytest.param('"doc1"', '"doc1"', ["doc1"], ["doc1"], id="json-string-both"),
        pytest.param("42", "[42, 99]", [42], [42, 99], id="json-int-ref"),
        pytest.param("3.5", "[3.5, 1.0]", [3.5], [3.5, 1.0], id="json-float-ref"),
        pytest.param(
            "true",
            "[true, false]",
            [True],
            [True, False],
            id="json-bool-ref",
        ),
        pytest.param(
            "'doc1'",
            "['doc1', 'doc2']",
            ["doc1"],
            ["doc1", "doc2"],
            id="python-string-literal",
        ),
        pytest.param(
            "('doc1', 'doc2')",
            "['doc1']",
            ["doc1", "doc2"],
            ["doc1"],
            id="python-tuple-literal",
        ),
        pytest.param(42, [42, 99], [42], [42, 99], id="native-int-ref"),
        pytest.param(
            ("doc1",),
            ["doc1", "doc2"],
            ["doc1"],
            ["doc1", "doc2"],
            id="native-tuple-ref",
        ),
        pytest.param(
            {"doc1"},
            ["doc1", "doc2"],
            ["doc1"],
            ["doc1", "doc2"],
            id="native-set-ref",
        ),
    ],
)
def test_parse_reference_and_hypothesis_accepts_scalar_json_inputs(
    raw_ref, raw_hyp, expected_ref, expected_hyp
):
    parsed_ref, parsed_hyp = _parse_reference_and_hypothesis(raw_ref, raw_hyp)
    assert parsed_ref == expected_ref
    assert parsed_hyp == expected_hyp


@pytest.mark.parametrize(
    ("bad_ref", "hyp"),
    [
        pytest.param(None, ["doc1"], id="none-ref"),
        pytest.param("null", '["doc1"]', id="json-null-ref"),
        pytest.param('{"id": "doc1"}', '["doc1"]', id="json-object-ref"),
        pytest.param({"id": "doc1"}, ["doc1"], id="dict-ref"),
    ],
)
def test_parse_reference_and_hypothesis_rejects_null_and_object_inputs(bad_ref, hyp):
    with pytest.raises(ValueError, match="Expected List format"):
        _parse_reference_and_hypothesis(bad_ref, hyp)


@pytest.mark.parametrize(
    ("scorer", "reference", "hypothesis", "expected"),
    [
        pytest.param(
            recall_score, '"doc1"', '["doc1", "doc2"]', 1.0, id="recall-score"
        ),
        pytest.param(recall_at_k, '"doc1"', '["doc1", "doc2"]', 1.0, id="recall-at-k"),
        pytest.param(
            precision_at_k, '"doc1"', '["doc1", "doc2"]', 0.5, id="precision-at-k"
        ),
        pytest.param(ndcg_at_k, '"doc1"', '["doc1", "doc2"]', 1.0, id="ndcg-at-k"),
        pytest.param(
            mean_reciprocal_rank, '"doc1"', '["doc2", "doc1"]', 0.5, id="mrr"
        ),
        pytest.param(hit_rate, '"doc1"', '["doc2", "doc1"]', 1.0, id="hit-rate"),
        pytest.param(
            calculate_mean_average_precision,
            '"doc1"',
            '["doc2", "doc1"]',
            0.5,
            id="map",
        ),
    ],
)
def test_retrieval_scorers_accept_scalar_json_string_reference(
    scorer, reference, hypothesis, expected
):
    result = scorer(reference, hypothesis)
    assert result["result"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("scorer", "expected"),
    [
        pytest.param(recall_score, 1.0, id="recall-score"),
        pytest.param(recall_at_k, 1.0, id="recall-at-k"),
        pytest.param(precision_at_k, 0.5, id="precision-at-k"),
        pytest.param(ndcg_at_k, 1.0, id="ndcg-at-k"),
        pytest.param(mean_reciprocal_rank, 1.0, id="mrr"),
        pytest.param(hit_rate, 1.0, id="hit-rate"),
        pytest.param(calculate_mean_average_precision, 1.0, id="map"),
    ],
)
def test_retrieval_scorers_accept_scalar_json_number_reference(scorer, expected):
    result = scorer("42", "[42, 99]")
    assert result["result"] == pytest.approx(expected)


def test_non_llm_context_scorers_accept_scalar_json_reference():
    assert non_llm_context_precision('["doc1", "doc2"]', '"doc1"')["result"] == (
        pytest.approx(0.5)
    )
    assert non_llm_context_recall('["doc1", "doc2"]', '"doc1"')["result"] == (
        pytest.approx(1.0)
    )
    assert non_llm_context_precision('["42", "99"]', "42")["result"] == (
        pytest.approx(0.5)
    )
    assert non_llm_context_recall('["42", "99"]', "42")["result"] == pytest.approx(1.0)
    assert non_llm_context_precision('["doc1"]', "null")["result"] == pytest.approx(0.0)
    assert non_llm_context_recall("42", "42")["result"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("evaluator", "kwargs", "expected"),
    [
        pytest.param(
            RecallScore(),
            {"reference": '"doc1"', "hypothesis": '["doc1", "doc2"]'},
            1.0,
            id="recall-score",
        ),
        pytest.param(
            RecallAtK(k=1),
            {"reference": '"doc1"', "hypothesis": '["doc1", "doc2"]'},
            1.0,
            id="recall-at-k",
        ),
        pytest.param(
            PrecisionAtK(k=2),
            {"reference": '"doc1"', "hypothesis": '["doc1", "doc2"]'},
            0.5,
            id="precision-at-k",
        ),
        pytest.param(
            NdcgAtK(),
            {"reference": '"doc1"', "hypothesis": '["doc1", "doc2"]'},
            1.0,
            id="ndcg-at-k",
        ),
        pytest.param(
            Mrr(),
            {"reference": '"doc1"', "hypothesis": '["doc2", "doc1"]'},
            0.5,
            id="mrr",
        ),
        pytest.param(
            HitRate(),
            {"reference": '"doc1"', "hypothesis": '["doc2", "doc1"]'},
            1.0,
            id="hit-rate",
        ),
        pytest.param(
            MeanAveragePrecision(),
            {"reference": '"doc1"', "hypothesis": '["doc2", "doc1"]'},
            0.5,
            id="map",
        ),
        pytest.param(
            NonLlmContextPrecision(),
            {"output": '["doc1", "doc2"]', "expected": '"doc1"'},
            0.5,
            id="context-precision",
        ),
        pytest.param(
            NonLlmContextRecall(),
            {"output": '["doc1", "doc2"]', "expected": '"doc1"'},
            1.0,
            id="context-recall",
        ),
    ],
)
def test_wrapper_evaluators_score_scalar_json_reference(evaluator, kwargs, expected):
    result = evaluator._evaluate(**kwargs)
    assert result["metrics"][0]["value"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("name", "reference", "hypothesis", "expected"),
    [
        pytest.param(
            "recall_score", '"doc1"', '["doc1", "doc2"]', 1.0, id="recall-score"
        ),
        pytest.param("recall_at_k", '"doc1"', '["doc1", "doc2"]', 1.0, id="recall-at-k"),
        pytest.param(
            "precision_at_k", '"doc1"', '["doc1", "doc2"]', 0.5, id="precision-at-k"
        ),
        pytest.param("ndcg_at_k", '"doc1"', '["doc1", "doc2"]', 1.0, id="ndcg-at-k"),
        pytest.param("mrr", '"doc1"', '["doc2", "doc1"]', 0.5, id="mrr"),
        pytest.param("hit_rate", '"doc1"', '["doc2", "doc1"]', 1.0, id="hit-rate"),
        pytest.param(
            "mean_average_precision", '"doc1"', '["doc2", "doc1"]', 0.5, id="map"
        ),
    ],
)
def test_yaml_retrieval_scorers_accept_scalar_json_string_reference(
    name, reference, hypothesis, expected
):
    ev = _load_yaml_eval(name)
    result = ev(
        None, hypothesis, reference, None, reference=reference, hypothesis=hypothesis
    )
    assert result["score"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("name", "reference", "hypothesis", "expected"),
    [
        pytest.param("recall_score", "42", "[42, 99]", 1.0, id="recall-score"),
        pytest.param("recall_at_k", "42", "[42, 99]", 1.0, id="recall-at-k"),
        pytest.param("precision_at_k", "42", "[42, 99]", 0.5, id="precision-at-k"),
        pytest.param("ndcg_at_k", "42", "[42, 99]", 1.0, id="ndcg-at-k"),
        pytest.param("mrr", "42", "[99, 42]", 0.5, id="mrr"),
        pytest.param("hit_rate", "42", "[99, 42]", 1.0, id="hit-rate"),
        pytest.param("mean_average_precision", "42", "[99, 42]", 0.5, id="map"),
    ],
)
def test_yaml_retrieval_scorers_accept_scalar_json_number_reference(
    name, reference, hypothesis, expected
):
    ev = _load_yaml_eval(name)
    result = ev(
        None, hypothesis, reference, None, reference=reference, hypothesis=hypothesis
    )
    assert result["score"] == pytest.approx(expected)


def test_yaml_non_llm_context_scorers_accept_scalar_json_reference():
    precision = _load_yaml_eval("non_llm_context_precision")
    recall = _load_yaml_eval("non_llm_context_recall")

    assert precision(None, '["doc1", "doc2"]', '"doc1"', None)["score"] == (
        pytest.approx(0.5)
    )
    assert recall(None, '["doc1", "doc2"]', '"doc1"', None)["score"] == (
        pytest.approx(1.0)
    )
    assert precision(None, '["42", "99"]', "42", None)["score"] == pytest.approx(0.5)
    assert recall(None, '["42", "99"]', "42", None)["score"] == pytest.approx(1.0)
    assert precision(None, '["doc1"]', "null", None)["score"] == pytest.approx(0.0)
    assert recall(None, "42", "42", None)["score"] == pytest.approx(1.0)


def test_meteor_scores_scalar_reference_without_raising():
    plain = calculate_meteor("the cat sat on the mat", "the cat sat on the mat")
    assert 0.95 < plain["result"] <= 1.0

    quoted = calculate_meteor('"the cat sat on the mat"', '"the cat sat on the mat"')
    assert 0.95 < quoted["result"] <= 1.0

    numeric = calculate_meteor("42", "42")
    assert 0.0 < numeric["result"] <= 1.0

    wrapped = MeteorScore()._evaluate(
        reference="the cat sat on the mat",
        hypothesis="the cat sat on the mat",
    )
    assert wrapped["metrics"][0]["value"] > 0.95


def test_multi_query_mrr_and_hit_rate_remain_unchanged():
    assert mean_reciprocal_rank('[["a"], ["b"]]', '[["x", "a"], ["b", "y"]]')[
        "result"
    ] == pytest.approx(0.75)
    assert hit_rate('[["a"], ["b"]]', '[["x", "a"], ["y", "z"]]')[
        "result"
    ] == pytest.approx(0.5)
    assert calculate_mean_average_precision(
        '[["a"], ["b"]]', '[["x", "a"], ["b", "y"]]'
    )["result"] == pytest.approx(0.75)

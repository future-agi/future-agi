"""Optional AP@k cutoff on MAP and opt-in noise score on context precision.

Each case runs through the Python function, the catalog YAML via exec, and the
catalog YAML in the sandbox; all three must agree exactly.
"""

from __future__ import annotations

import builtins
import json
from pathlib import Path

import pytest
import yaml

from agentic_eval.core_evals.fi_evals.function.functions import (
    calculate_mean_average_precision,
    custom_code_eval,
    non_llm_context_precision,
)
from agentic_eval.core_evals.fi_evals.function.wrapper import (
    MeanAveragePrecision,
    NonLlmContextPrecision,
)
from agentic_eval.core_evals.fi_utils import sandbox
from model_hub.utils.function_eval_params import normalize_function_params

YAML_DIR = Path(__file__).resolve().parent.parent / "function"


def _config(name):
    return yaml.safe_load((YAML_DIR / f"{name}.yaml").read_text())["config"]


def _load_eval(name):
    namespace: dict = {}
    code = compile(_config(name)["code"], str(YAML_DIR / f"{name}.yaml"), "exec")
    vars(builtins)["exec"](code, namespace)
    return namespace["evaluate"]


def _run_like_the_executor(code: str, input_data: dict) -> dict:
    import inspect

    namespace: dict = {}
    vars(builtins)["exec"](compile(code, "<code-executor>", "exec"), namespace)
    fn = namespace.get("evaluate") or namespace.get("main")
    std = {
        "input": None,
        "output": None,
        "expected": None,
        "context": {"row": dict(input_data)},
    }
    call_args = {}
    for name in inspect.signature(fn).parameters:
        if name == "kwargs":
            continue
        call_args[name] = input_data.get(name, std.get(name))
    for key, value in input_data.items():
        if key not in call_args:
            call_args[key] = value
    try:
        result = fn(**call_args)
    except Exception as exc:
        return {"status": "error", "data": f"Runtime error: {exc}"}
    if isinstance(result, dict) and "score" in result:
        result["result"] = result.pop("score")
    return {"status": "success", "data": result}


@pytest.fixture
def local_sandbox(monkeypatch):

    class _Response:
        def __init__(self, body: bytes):
            self.body = body

        def read(self, limit: int = -1) -> bytes:
            return self.body if limit < 0 else self.body[:limit]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, timeout=None):
        payload = json.loads(request.data)
        answer = _run_like_the_executor(
            payload["code"], payload.get("input_data") or {}
        )
        return _Response(json.dumps(answer).encode())

    monkeypatch.setattr(sandbox.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor.test:8060")


# (hypothesis, reference, k, score, reason)
MAP_AT_K = [
    # One relevant item, perfect ranking: 1.0 at any k.
    (
        ["a", "x", "y", "z", "w"],
        ["a"],
        5,
        1.0,
        "MAP@5: 1.0000 (1 relevant in top 5 of 5 retrieved)",
    ),
    # Divided by min(k, relevant) = 2, not by the 3 relevant items.
    (
        ["a", "b", "c"],
        ["a", "b", "c"],
        2,
        1.0,
        "MAP@2: 1.0000 (2 relevant in top 2 of 3 retrieved)",
    ),
    # Divided by min(k, relevant) = 3, not by the 1 hit.
    (
        ["a", "x", "y"],
        ["a", "b", "c"],
        5,
        1 / 3,
        "MAP@5: 0.3333 (1 relevant in top 3 of 3 retrieved)",
    ),
    (["x", "a"], ["a"], 1, 0.0, "MAP@1: 0.0000 (0 relevant in top 1 of 2 retrieved)"),
    (["x", "a"], ["a"], 2, 0.5, "MAP@2: 0.5000 (1 relevant in top 2 of 2 retrieved)"),
    (
        ["x", "a"],
        ["a"],
        "2",
        0.5,
        "MAP@2: 0.5000 (1 relevant in top 2 of 2 retrieved)",
    ),
    (
        ["a", "x", "b"],
        ["a", "b"],
        2,
        0.5,
        "MAP@2: 0.5000 (1 relevant in top 2 of 3 retrieved)",
    ),
    # k past both lists: the same score as without k.
    (
        ["a", "x", "b"],
        ["a", "b"],
        10,
        (1 / 1 + 2 / 3) / 2,
        "MAP@10: 0.8333 (2 relevant in top 3 of 3 retrieved)",
    ),
    # A repeated retrieval is credited once, in Python too.
    (["a", "a"], ["a"], 2, 1.0, "MAP@2: 1.0000 (1 relevant in top 2 of 2 retrieved)"),
]


@pytest.mark.parametrize(("hypothesis", "reference", "k", "score", "reason"), MAP_AT_K)
def test_map_at_k_python_and_catalog_agree(hypothesis, reference, k, score, reason):
    expected = {"result": score, "reason": reason}
    assert calculate_mean_average_precision(reference, hypothesis, k=k) == expected
    evaluate = _load_eval("mean_average_precision")
    assert evaluate(None, hypothesis, reference, None, k=k) == {
        "score": score,
        "reason": reason,
    }


@pytest.mark.parametrize(("hypothesis", "reference", "k", "score", "reason"), MAP_AT_K)
def test_map_at_k_in_sandbox(hypothesis, reference, k, score, reason, local_sandbox):
    code = _config("mean_average_precision")["code"]
    result = custom_code_eval(code, hypothesis=hypothesis, reference=reference, k=k)
    assert result == {"result": score, "reason": reason}


def test_map_at_k_keeps_empty_reference_returns():
    assert calculate_mean_average_precision([], ["a"], k=2) == {
        "result": 0.0,
        "reason": "Empty ground truth",
    }
    evaluate = _load_eval("mean_average_precision")
    assert evaluate(None, ["a"], [], None, k=2) == {
        "score": 0.0,
        "reason": "Empty reference",
    }


def test_python_map_at_k_scores_each_query():
    reference = [["a", "b"], ["c"]]
    hypothesis = [["x", "a", "b"], ["c"]]
    # Query 1: "a" at rank 2 in the top 2, over min(2, 2); query 2: perfect.
    assert calculate_mean_average_precision(reference, hypothesis, k=2) == {
        "result": ((1 / 2) / 2 + 1.0) / 2,
        "reason": "MAP@2: 0.6250 across 2 queries",
    }
    assert calculate_mean_average_precision([[]], [["a"]], k=2) == {
        "result": 0.0,
        "reason": "MAP@2: 0.0000 across 1 queries",
    }
    with pytest.raises(ValueError, match="MAP requires equal number of queries"):
        calculate_mean_average_precision([["a"]], [["a"], ["b"]], k=2)


def test_catalog_map_at_k_treats_inner_lists_as_items():
    # Known gap, with and without k: the catalog code has no per-query branch,
    # so each inner list is one item matched by str(). Python scores per query
    # (0.625 above); the catalog finds only ['c'], at rank 2.
    evaluate = _load_eval("mean_average_precision")
    reference = [["a", "b"], ["c"]]
    hypothesis = [["x", "a", "b"], ["c"]]
    assert evaluate(None, hypothesis, reference, None, k=2) == {
        "score": 0.25,
        "reason": "MAP@2: 0.2500 (1 relevant in top 2 of 2 retrieved)",
    }


def test_map_wrapper_passes_k_only_when_set():
    assert MeanAveragePrecision().to_config() is None
    assert MeanAveragePrecision(k=3).to_config() == {"k": 3}
    result = MeanAveragePrecision(k=2)._evaluate(reference=["a"], hypothesis=["x", "a"])
    assert result["metrics"][0]["value"] == 0.5
    assert result["reason"] == "MAP@2: 0.5000 (1 relevant in top 2 of 2 retrieved)"


def _noise_reason(score, sensitivity, noise, total):
    return (
        f"Noise score: {score:.4f} (sensitivity={sensitivity:.4f}; "
        f"{noise}/{total} response tokens appear in retrieved contexts but not "
        "in reference_answer; lexical, not causal)"
    )


# (response, retrieved contexts, reference_answer, score, noise, total)
NOISE = [
    ("cat dog", ["cat dog"], "cat", 0.5, 1, 2),
    ("cat", ["cat dog"], "cat", 1.0, 0, 1),
    ("dog", ["cat dog"], "cat", 0.0, 1, 1),
    # Each token counts up to its count in the contexts.
    ("dog dog dog cat", ["dog"], "cat", 0.75, 1, 4),
    # A token missing from the contexts is not noise.
    ("bird", ["cat"], "", 1.0, 0, 1),
    ("", ["cat"], "cat", 1.0, 0, 0),
    # Scored before the "No retrieved contexts" return.
    ("cat", [], "dog", 1.0, 0, 1),
    ("Dog!", ["dog"], "cat", 0.0, 1, 1),
    ("cat dog", '["cat", "dog"]', "cat", 0.5, 1, 2),
    ("cat dog", "cat\ndog", ["cat"], 0.5, 1, 2),
]


@pytest.mark.parametrize(
    ("response", "contexts", "answer", "score", "noise", "total"), NOISE
)
def test_noise_score_python_and_catalog_agree(
    response, contexts, answer, score, noise, total
):
    reason = _noise_reason(score, 1.0 - score, noise, total)
    inputs = {"response": response, "reference_answer": answer, "noise_score": True}
    # The reference contexts are not used by the noise score.
    assert non_llm_context_precision(contexts, ["zzz"], **inputs) == {
        "result": score,
        "reason": reason,
    }
    evaluate = _load_eval("non_llm_context_precision")
    assert evaluate(None, contexts, ["zzz"], None, **inputs) == {
        "score": score,
        "reason": reason,
    }


@pytest.mark.parametrize(
    ("response", "contexts", "answer", "score", "noise", "total"), NOISE
)
def test_noise_score_in_sandbox(
    response, contexts, answer, score, noise, total, local_sandbox
):
    code = _config("non_llm_context_precision")["code"]
    result = custom_code_eval(
        code,
        output=contexts,
        expected=["zzz"],
        response=response,
        reference_answer=answer,
        noise_score=True,
    )
    reason = _noise_reason(score, 1.0 - score, noise, total)
    assert result == {"result": score, "reason": reason}


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ({"noise_score": True, "reference_answer": "a"}, "'response' input"),
        ({"noise_score": True, "response": "a"}, "'reference_answer' input"),
        (
            {"noise_score": True, "response": None, "reference_answer": "a"},
            "'response' input",
        ),
        (
            {"noise_score": "yes", "response": "a", "reference_answer": "a"},
            "noise_score must be a boolean",
        ),
    ],
)
def test_noise_score_rejects_bad_inputs(inputs, message, local_sandbox):
    with pytest.raises(ValueError, match=message):
        non_llm_context_precision(["a"], ["a"], **inputs)
    with pytest.raises(ValueError, match=message):
        _load_eval("non_llm_context_precision")(None, ["a"], ["a"], None, **inputs)
    code = _config("non_llm_context_precision")["code"]
    with pytest.raises(ValueError, match="Code eval input validation failed"):
        custom_code_eval(code, output=["a"], expected=["a"], **inputs)


def test_context_precision_wrapper_passes_noise_score_only_when_set():
    assert NonLlmContextPrecision().to_config() is None
    assert NonLlmContextPrecision(noise_score=True).to_config() == {"noise_score": True}
    result = NonLlmContextPrecision(noise_score=True)._evaluate(
        output=["cat dog"],
        expected=["zzz"],
        response="cat dog",
        reference_answer="cat",
    )
    assert result["metrics"][0]["value"] == 0.5
    assert result["reason"] == _noise_reason(0.5, 0.5, 1, 2)


def test_catalog_declares_the_optional_params():
    map_config = _config("mean_average_precision")
    assert map_config["required_keys"] == ["reference", "hypothesis"]
    assert map_config["function_params_schema"] == {
        "k": {"type": "integer", "default": None, "nullable": True, "minimum": 1}
    }
    assert {"hypothesis", "reference", "k"} <= set(map_config["config_params_desc"])

    ctx_config = _config("non_llm_context_precision")
    # Optional keys are listed in required_keys too, as the agent evals do: the
    # mapping form builds its schema from required_keys and makes the optional
    # ones nullable, so a key only in optional_keys would be dropped on submit.
    assert ctx_config["required_keys"] == [
        "output",
        "expected",
        "response",
        "reference_answer",
    ]
    assert ctx_config["optional_keys"] == ["response", "reference_answer"]
    assert set(ctx_config["optional_keys"]) <= set(ctx_config["required_keys"])
    assert ctx_config["function_params_schema"] == {
        "noise_score": {"type": "boolean", "default": None, "nullable": True}
    }
    assert {
        "output",
        "expected",
        "response",
        "reference_answer",
        "noise_score",
    } <= set(ctx_config["config_params_desc"])


def test_catalog_params_normalise_to_unset_by_default():
    map_config = _config("mean_average_precision")
    assert normalize_function_params(map_config, {}) == {"k": None}
    assert normalize_function_params(map_config, {"k": None}) == {"k": None}
    assert normalize_function_params(map_config, {"k": "3"}) == {"k": 3}
    with pytest.raises(ValueError, match="k must be >= 1"):
        normalize_function_params(map_config, {"k": 0})

    ctx_config = _config("non_llm_context_precision")
    unset = {"noise_score": None}
    assert normalize_function_params(ctx_config, {}) == unset
    assert normalize_function_params(ctx_config, unset) == unset
    assert normalize_function_params(ctx_config, {"noise_score": False}) == {
        "noise_score": False
    }
    with pytest.raises(ValueError, match="noise_score must be a boolean"):
        normalize_function_params(ctx_config, {"noise_score": "yes"})

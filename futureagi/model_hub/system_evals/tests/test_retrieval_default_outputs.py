"""Retrieval evals keep their exact outputs when the optional params are unset.

The expected values were worked out from the code as it was before
mean_average_precision gained ``k`` and non_llm_context_precision gained
``noise_score``. Floats use the same arithmetic as the code, so every
comparison is exact. The Python functions and the catalog YAML already
differ on some inputs; these tables pin both as they are.
"""

from __future__ import annotations

import builtins
import json
import re
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml

from agentic_eval.core_evals.fi_evals.function.functions import (
    calculate_mean_average_precision,
    custom_code_eval,
    non_llm_context_precision,
    non_llm_context_recall,
    precision_at_k,
)
from agentic_eval.core_evals.fi_utils import sandbox

YAML_DIR = Path(__file__).resolve().parent.parent / "function"

# Unset params as callers send them: absent (old bindings), explicit None (new
# bindings normalise the schema default), and off with the new inputs present.
NOISE_OFF = [
    {},
    {"noise_score": None},
    {"noise_score": False, "response": "x", "reference_answer": "y"},
]
# Invalid k values fall back to no cutoff, like _parse_k for the other @k evals.
K_OFF = [{}, {"k": None}, {"k": 0}, {"k": -1}, {"k": "abc"}]


class Raises(NamedTuple):
    error: type[Exception]
    message: str | None = None


def _expand(rows):
    return [
        pytest.param(name, args, expected, variant, id=f"{name}-{index}-{j}")
        for index, (name, args, expected, variants) in enumerate(rows)
        for j, variant in enumerate(variants)
    ]


PYTHON = {
    "non_llm_context_precision": non_llm_context_precision,
    "non_llm_context_recall": non_llm_context_recall,
    "precision_at_k": precision_at_k,
    "mean_average_precision": calculate_mean_average_precision,
}

# Python argument order: context evals (output, expected); precision_at_k
# (reference, hypothesis, k); MAP (reference, hypothesis).
PYTHON_ROWS = [
    (
        "non_llm_context_precision",
        (["a", "b", "c"], ["a", "c"]),
        {"result": 2 / 3, "reason": "Context Precision: 0.6667 (2/3 relevant)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        (" DOC1 \n\n doc2 ", '["doc1", "DOC2"]'),
        {"result": 1.0, "reason": "Context Precision: 1.0000 (2/2 relevant)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        ([], ["a"]),
        {"result": 0.0, "reason": "No retrieved contexts"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        ('"abc"', '"cab"'),
        {"result": 1.0, "reason": "Context Precision: 1.0000 (3/3 relevant)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        ('["42", "7"]', 42),
        {"result": 0.5, "reason": "Context Precision: 0.5000 (1/2 relevant)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        ("0", ["0"]),
        {"result": 0.0, "reason": "No retrieved contexts"},
        NOISE_OFF,
    ),
    ("non_llm_context_precision", ("42", ["42"]), Raises(TypeError), NOISE_OFF),
    (
        "non_llm_context_precision",
        (["x"], []),
        {"result": 0.0, "reason": "Context Precision: 0.0000 (0/1 relevant)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_recall",
        (["a", "b", "c"], ["a", "c", "d"]),
        {"result": 2 / 3, "reason": "Context Recall: 0.6667 (2/3 found)"},
        [{}],
    ),
    (
        "non_llm_context_recall",
        ([], []),
        {"result": 1.0, "reason": "No reference contexts"},
        [{}],
    ),
    (
        "non_llm_context_recall",
        (["a"], []),
        {"result": 0.0, "reason": "No reference contexts"},
        [{}],
    ),
    (
        "non_llm_context_recall",
        ('"abc"', '"cab"'),
        {"result": 1.0, "reason": "Context Recall: 1.0000 (3/3 found)"},
        [{}],
    ),
    (
        "precision_at_k",
        (["a", "b"], ["a", "x", "b"], None),
        {"result": 2 / 3, "reason": "Precision@3: 0.6666666666666666"},
        [{}],
    ),
    (
        "precision_at_k",
        (["a", "b"], ["a", "x", "b"], 1),
        {"result": 1.0, "reason": "Precision@1: 1.0"},
        [{}],
    ),
    (
        "precision_at_k",
        (["a", "b"], ["a", "x", "b"], 5),
        {"result": 0.4, "reason": "Precision@5: 0.4"},
        [{}],
    ),
    (
        "precision_at_k",
        (["a", "b"], ["a", "x", "b"], 0),
        {"result": 2 / 3, "reason": "Precision@3: 0.6666666666666666"},
        [{}],
    ),
    (
        "precision_at_k",
        (["a"], ["a", "a"], None),
        {"result": 0.5, "reason": "Precision@2: 0.5"},
        [{}],
    ),
    (
        "precision_at_k",
        (["a"], [], None),
        {"result": 0.0, "reason": "Precision@1: 0.0"},
        [{}],
    ),
    (
        "precision_at_k",
        ([], ["a"], None),
        Raises(
            ValueError,
            "Precision@k requires at least one ground-truth relevant item.",
        ),
        [{}],
    ),
    (
        "mean_average_precision",
        (["a", "b"], ["a", "x", "b"]),
        {
            "result": (1 / 1 + 2 / 3) / 2,
            "reason": "AP: 0.8333 (2 relevant in 3 retrieved)",
        },
        K_OFF,
    ),
    (
        "mean_average_precision",
        (["a"], ["a", "a"]),
        {"result": 2.0, "reason": "AP: 2.0000 (2 relevant in 2 retrieved)"},
        K_OFF,
    ),
    (
        "mean_average_precision",
        ([], ["a"]),
        {"result": 0.0, "reason": "Empty ground truth"},
        K_OFF,
    ),
    (
        "mean_average_precision",
        (["a"], []),
        {"result": 0.0, "reason": "AP: 0.0000 (0 relevant in 0 retrieved)"},
        K_OFF,
    ),
    (
        "mean_average_precision",
        ([["a"], ["b", "c"]], [["a", "x"], ["c", "b"]]),
        {"result": 1.0, "reason": "MAP: 1.0000 across 2 queries"},
        K_OFF,
    ),
    (
        "mean_average_precision",
        ([[]], [["a"]]),
        {"result": 0.0, "reason": "MAP: 0.0000 across 1 queries"},
        K_OFF,
    ),
    (
        "mean_average_precision",
        ([["a"]], [["a"], ["b"]]),
        Raises(ValueError, "MAP requires equal number of queries"),
        K_OFF,
    ),
]

# YAML argument order: evaluate(None, output_or_hypothesis, expected_or_reference,
# None, **variant). Each "score" is also the custom_code_eval "result".
YAML_ROWS = [
    (
        "non_llm_context_precision",
        (["a", "b", "c"], ["a", "c"]),
        {"score": 2 / 3, "reason": "Context Precision: 0.6667 (2/3)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        ('"abc"', '"cab"'),
        {"score": 0.0, "reason": "Context Precision: 0.0000 (0/1)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        ([], ["a"]),
        {"score": 0.0, "reason": "No retrieved contexts"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        ("0", ["0"]),
        {"score": 1.0, "reason": "Context Precision: 1.0000 (1/1)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        ('["42", "7"]', 42),
        {"score": 0.5, "reason": "Context Precision: 0.5000 (1/2)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_precision",
        (" DOC1 \n\n doc2 ", '["doc1", "DOC2"]'),
        {"score": 1.0, "reason": "Context Precision: 1.0000 (2/2)"},
        NOISE_OFF,
    ),
    (
        "non_llm_context_recall",
        (["a", "b", "c"], ["a", "c", "d"]),
        {"score": 2 / 3, "reason": "Context Recall: 0.6667 (2/3)"},
        [{}],
    ),
    (
        "non_llm_context_recall",
        ([], []),
        {"score": 1.0, "reason": "No reference contexts"},
        [{}],
    ),
    (
        "non_llm_context_recall",
        ('"abc"', '"cab"'),
        {"score": 0.0, "reason": "Context Recall: 0.0000 (0/1)"},
        [{}],
    ),
    (
        "precision_at_k",
        (["a", "x", "b"], ["a", "b"]),
        {
            "score": 2 / 3,
            "reason": "Precision@3: 0.667 (2/3 retrieved items are relevant)",
        },
        [{}],
    ),
    (
        "precision_at_k",
        (["a", "x", "b"], ["a", "b"]),
        {
            "score": 1.0,
            "reason": "Precision@1: 1.000 (1/1 retrieved items are relevant)",
        },
        [{"k": 1}],
    ),
    (
        "precision_at_k",
        (["a", "x", "b"], ["a", "b"]),
        {
            "score": 2 / 3,
            "reason": "Precision@5: 0.667 (2/3 retrieved items are relevant)",
        },
        [{"k": 5}],
    ),
    (
        "precision_at_k",
        (["a", "a"], ["a"]),
        {
            "score": 1.0,
            "reason": "Precision@2: 1.000 (2/2 retrieved items are relevant)",
        },
        [{}],
    ),
    (
        "precision_at_k",
        ([], ["a"]),
        {"score": 0.0, "reason": "No retrieved items to evaluate"},
        [{}],
    ),
    (
        "precision_at_k",
        (["a"], []),
        {
            "score": 0.0,
            "reason": "Precision@1: 0.000 (0/1 retrieved items are relevant)",
        },
        [{}],
    ),
    (
        "mean_average_precision",
        (["a", "x", "b"], ["a", "b"]),
        {
            "score": (1 / 1 + 2 / 3) / 2,
            "reason": "MAP: 0.8333 (2 relevant in 3 retrieved)",
        },
        K_OFF,
    ),
    (
        "mean_average_precision",
        (["a", "a"], ["a"]),
        {"score": 1.0, "reason": "MAP: 1.0000 (1 relevant in 2 retrieved)"},
        K_OFF,
    ),
    (
        "mean_average_precision",
        (["a"], []),
        {"score": 0.0, "reason": "Empty reference"},
        K_OFF,
    ),
    (
        "mean_average_precision",
        ([], ["a"]),
        {"score": 0.0, "reason": "MAP: 0.0000 (0 relevant in 0 retrieved)"},
        K_OFF,
    ),
]


def _eval_code(name):
    path = YAML_DIR / f"{name}.yaml"
    return yaml.safe_load(path.read_text())["config"]["code"]


def _load_eval(name):
    namespace: dict = {}
    code = compile(_eval_code(name), str(YAML_DIR / f"{name}.yaml"), "exec")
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


@pytest.mark.parametrize(("name", "args", "expected", "variant"), _expand(PYTHON_ROWS))
def test_python_function_output_is_unchanged(name, args, expected, variant):
    def call():
        return PYTHON[name](*args, **variant)

    if isinstance(expected, Raises):
        match = re.escape(expected.message) if expected.message else None
        with pytest.raises(expected.error, match=match):
            call()
    else:
        assert call() == expected


@pytest.mark.parametrize(("name", "args", "expected", "variant"), _expand(YAML_ROWS))
def test_catalog_code_output_is_unchanged(name, args, expected, variant):
    evaluate = _load_eval(name)
    assert evaluate(None, *args, None, **variant) == expected


@pytest.mark.parametrize(("name", "args", "expected", "variant"), _expand(YAML_ROWS))
def test_catalog_code_in_sandbox_output_is_unchanged(
    name, args, expected, variant, local_sandbox
):
    output, expected_input = args
    result = custom_code_eval(
        _eval_code(name), output=output, expected=expected_input, **variant
    )
    assert result == {"result": expected["score"], "reason": expected["reason"]}

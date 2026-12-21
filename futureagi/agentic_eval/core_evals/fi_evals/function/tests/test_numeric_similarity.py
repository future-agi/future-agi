from pathlib import Path

import pytest
import yaml

from agentic_eval.core_evals.fi_evals.function.functions import (
    calculate_numeric_similarity,
)
from agentic_eval.core_evals.fi_evals.function.wrapper import NumericSimilarity


@pytest.fixture(scope="module")
def builtin_score():
    path = (
        Path(__file__).resolve().parents[5]
        / "model_hub/system_evals/function/numeric_similarity.yaml"
    )
    code = yaml.safe_load(path.read_text())["config"]["code"]
    namespace = {}
    exec(compile(code, str(path), "exec"), namespace)
    return namespace["evaluate"]


@pytest.mark.parametrize("via_wrapper", [False, True], ids=["function", "wrapper"])
@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("-5", "-10"),
        ("100", "-50"),
        ("-3", "2"),
        ("0", "0"),
        ("0.2", "0.4"),
        ("0.5", "1.0"),
        ("1", "3"),
    ],
)
def test_numeric_score_matches_builtin(output, expected, via_wrapper, builtin_score):
    reference = builtin_score(
        input=None, output=output, expected=expected, context=None
    )
    if via_wrapper:
        result = NumericSimilarity()._evaluate(output=output, expected=expected)
        score = result["metrics"][0]["value"]
    else:
        score = calculate_numeric_similarity(output, expected)["result"]
    assert score == reference["score"]


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("1,234", "1234"),
        ("$1,234.56", "1234.56"),
        ("1.5E3", "1500"),
        ("Rs.500", "500"),
        ("lower bound 2..10", "2"),
        ("version 1.2", "1"),
        ("invoice ID 1234567890123456", "invoice ID 1234567890123457"),
        ("9007199254740993", "9007199254740992"),
        ("1e999", "1"),
        ("1e-9999999999999999999", "0"),
        ("no number", "5"),
        ("", "5"),
        (None, "5"),
        (3, 3.0),
    ],
)
def test_sdk_parser_matches_builtin(output, expected, builtin_score):
    reference = builtin_score(
        input=None, output=output, expected=expected, context=None
    )
    assert (
        calculate_numeric_similarity(output, expected)["result"] == reference["score"]
    )

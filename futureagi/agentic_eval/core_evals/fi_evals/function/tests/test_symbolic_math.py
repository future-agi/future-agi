import builtins

import pytest

from agentic_eval.core_evals.fi_evals.function.functions import (
    calculate_symbolic_math,
)
from agentic_eval.core_evals.fi_evals.function.wrapper import SymbolicMath

BOTH_PATHS = pytest.mark.parametrize(
    "via_wrapper", [False, True], ids=["function", "wrapper"]
)

EQUAL_CASES = [
    ("1/2", "0.5"),
    ("2*(3+4)", "14"),
    ("2**10", "1024"),
    ("\\frac{1}{2}", "1/2"),
    ("x = 3/6", "1/2"),
    ("1,000", "1000"),
    ("0.1+0.2", "3/10"),
]

FORMATTED_EQUAL_CASES = [
    ("$2^{10}$", "1024"),
    ("\\(2 \\cdot 3\\)", "6"),
    ("2 \\times 3", "6"),
    ("2 \N{MULTIPLICATION SIGN} 3", "6"),
    ("2 x 3", "6"),
    ("(1+1) x (2+1)", "6"),
    ("\\boxed{\\frac{3}{4}}", "0.75"),
    ("\\boxed{x = \\frac{3}{6}}", "1/2"),
    ("\\left(\\frac{1}{2}\\right)^2", "1/4"),
    ("-\\frac{1}{2}", "-0.5"),
    ("12,345,678", "12345678"),
    ("1234567", "1,234,567"),
    ("2**-1", "1/2"),
]

UNEQUAL_CASES = [("1/3", "0.333"), ("2", "3")]

REFUSED_CASES = [
    ("abc", "1", "output: unsupported characters"),
    ("__import__('os')", "1", "output: unsupported characters"),
    ("1/0", "1", "output: division by zero"),
    ("9**9**9", "1", "output: exponent larger than 64"),
    ("", "1", "output: empty"),
    (None, "1", "output: missing"),
    ("1", None, "expected: missing"),
    ("2(3)", "6", "output: unsupported syntax"),
    ("7//2", "3", "output: unsupported operator"),
    ("4**(1/2)", "2", "output: non-integer exponent"),
    ("0**-1", "1", "output: division by zero"),
    ("1,2", "12", "output: unsupported characters"),
    ("3 != 5", "5", "output: unsupported relation"),
    ("x \\not= 5", "5", "output: unsupported relation"),
    ("x =/= 5", "5", "output: unsupported relation"),
    ("x /= 5", "5", "output: unsupported relation"),
    ("x ~= 5", "5", "output: unsupported relation"),
    ("x \\neq 5", "5", "output: unsupported relation"),
    ("x ≠ 5", "5", "output: unsupported relation"),
    ("\\frac{1}", "1", "output: malformed"),
    ("1.2.3", "1", "output: not a valid arithmetic expression"),
    ("1\\left2", "12", "output: not a valid arithmetic expression"),
    ("0x10", "16", "output: unsupported characters"),
    ("2x3", "6", "output: unsupported characters"),
]

ALL_CASES = (
    EQUAL_CASES
    + FORMATTED_EQUAL_CASES
    + UNEQUAL_CASES
    + [case[:2] for case in REFUSED_CASES]
)


def _score(output, expected, via_wrapper):
    """Return (score, reason) from the function or through the evaluator wrapper."""
    if via_wrapper:
        result = SymbolicMath()._evaluate(output=output, expected=expected)
        return result["metrics"][0]["value"], result["reason"]
    result = calculate_symbolic_math(output, expected)
    return result["result"], result["reason"]


@BOTH_PATHS
@pytest.mark.parametrize(("output", "expected"), EQUAL_CASES)
def test_equal_answers_score_one(output, expected, via_wrapper):
    score, reason = _score(output, expected, via_wrapper)
    assert score == 1.0
    assert reason.startswith("Exactly equal: ")


@BOTH_PATHS
@pytest.mark.parametrize(("output", "expected"), FORMATTED_EQUAL_CASES)
def test_latex_and_answer_formats_are_normalized(output, expected, via_wrapper):
    score, reason = _score(output, expected, via_wrapper)
    assert score == 1.0
    assert reason.startswith("Exactly equal: ")


@BOTH_PATHS
@pytest.mark.parametrize(("output", "expected"), UNEQUAL_CASES)
def test_unequal_answers_score_zero(output, expected, via_wrapper):
    score, reason = _score(output, expected, via_wrapper)
    assert score == 0.0
    assert reason.startswith("Not equal: ")


@BOTH_PATHS
@pytest.mark.parametrize(
    ("output", "expected", "reason"),
    [
        ("1/2", "0.5", "Exactly equal: 1/2 == 1/2"),
        ("2*(3+4)", "14", "Exactly equal: 14 == 14"),
        ("0.1+0.2", "3/10", "Exactly equal: 3/10 == 3/10"),
        ("1/3", "0.333", "Not equal: 1/3 != 333/1000"),
        ("2", "3", "Not equal: 2 != 3"),
    ],
)
def test_reason_shows_exact_values(output, expected, reason, via_wrapper):
    assert _score(output, expected, via_wrapper)[1] == reason


@BOTH_PATHS
def test_reason_shortens_a_long_value(via_wrapper):
    long_value = "7" + "0" * 150
    score, reason = _score(long_value, "1", via_wrapper)
    assert score == 0.0
    assert reason == f"Not equal: {'7' + '0' * 19}...{'0' * 12} (151 characters) != 1"


@BOTH_PATHS
@pytest.mark.parametrize(
    "deep",
    ["(" * 240 + "1" + ")" * 240, "-" * 499 + "1"],
    ids=["nested-parentheses", "minus-chain"],
)
def test_deeply_nested_input_scores_zero_without_raising(deep, via_wrapper):
    score, reason = _score(deep, "1", via_wrapper)
    assert score == 0.0
    assert reason.startswith("Cannot evaluate symbolic math: output: ")


@BOTH_PATHS
@pytest.mark.parametrize(("output", "expected", "fragment"), REFUSED_CASES)
def test_refused_input_scores_zero_without_raising(
    output, expected, fragment, via_wrapper
):
    score, reason = _score(output, expected, via_wrapper)
    assert score == 0.0
    assert reason.startswith("Cannot evaluate symbolic math: ")
    assert fragment in reason


def test_input_that_cannot_be_printed_scores_zero_without_raising():
    class Unprintable:
        def __str__(self):
            raise ValueError("cannot be printed")

    score, reason = _score(Unprintable(), "1", via_wrapper=False)
    assert score == 0.0
    assert "output: not a valid arithmetic expression" in reason


@BOTH_PATHS
def test_input_length_limit(via_wrapper):
    at_limit = "1" + "0" * 499
    assert len(at_limit) == 500
    assert _score(at_limit, at_limit, via_wrapper)[0] == 1.0

    over_limit = at_limit + "0"
    score, reason = _score(over_limit, "1", via_wrapper)
    assert score == 0.0
    assert "output: longer than 500 characters" in reason
    score, reason = _score("1", over_limit, via_wrapper)
    assert score == 0.0
    assert "expected: longer than 500 characters" in reason


@BOTH_PATHS
def test_node_count_limit(via_wrapper):
    # Far under and far over 200 nodes, whether or not operator nodes count.
    assert _score("+".join(["1"] * 50), "50", via_wrapper)[0] == 1.0

    score, reason = _score("+".join(["1"] * 101), "101", via_wrapper)
    assert score == 0.0
    assert "output: more than 200 expression nodes" in reason


@BOTH_PATHS
def test_exponent_size_limit(via_wrapper):
    assert _score("2**64", "18446744073709551616", via_wrapper)[0] == 1.0
    assert _score("2**-64", "1/18446744073709551616", via_wrapper)[0] == 1.0

    score, reason = _score("2**65", "36893488147419103232", via_wrapper)
    assert score == 0.0
    assert "output: exponent larger than 64 in magnitude" in reason
    score, reason = _score("2**-65", "1/36893488147419103232", via_wrapper)
    assert score == 0.0
    assert "output: exponent larger than 64 in magnitude" in reason


@BOTH_PATHS
def test_power_base_size_limit(via_wrapper):
    assert _score("1000000**2", "1000000000000", via_wrapper)[0] == 1.0

    score, reason = _score("1000001**2", "1000002000001", via_wrapper)
    assert score == 0.0
    assert "output: power base larger than 1000000" in reason
    # A base produced by an earlier power, or a large denominator, is refused too.
    score, reason = _score("(2**20)**2", "1099511627776", via_wrapper)
    assert score == 0.0
    assert "output: power base larger than 1000000" in reason
    score, reason = _score("(1/1000001)**2", "0", via_wrapper)
    assert score == 0.0
    assert "output: power base larger than 1000000" in reason


@BOTH_PATHS
def test_intermediate_bit_length_limit(via_wrapper):
    # (10**6)**64 is about 1276 bits: three factors stay under 4096, four do not.
    three = "*".join(["1000000**64"] * 3)
    assert _score(three, three, via_wrapper)[0] == 1.0

    four = "*".join(["1000000**64"] * 4)
    score, reason = _score(four, "1", via_wrapper)
    assert score == 0.0
    assert "output: intermediate value longer than 4096 bits" in reason


@BOTH_PATHS
def test_step_budget_limit(via_wrapper):
    # Each 2**64 costs 67 steps (three nodes plus one per unit of exponent), so
    # 14 terms use 951 steps and 16 terms 1087, inside every other limit.
    assert _score("+".join(["2**64"] * 14), "14*2**64", via_wrapper)[0] == 1.0

    score, reason = _score("+".join(["2**64"] * 16), "16*2**64", via_wrapper)
    assert score == 0.0
    assert "output: more than 1000 evaluation steps" in reason


@pytest.mark.parametrize(("output", "expected"), ALL_CASES)
def test_wrapper_agrees_with_function(output, expected):
    direct = calculate_symbolic_math(output, expected)
    wrapped = SymbolicMath()._evaluate(output=output, expected=expected)
    assert wrapped["metrics"][0]["value"] == direct["result"]
    assert wrapped["reason"] == direct["reason"]


def test_builtin_eval_and_exec_are_never_used(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the symbolic math evaluator must not run code")

    monkeypatch.setattr(builtins, "eval", refuse)
    monkeypatch.setattr(builtins, "exec", refuse)
    assert calculate_symbolic_math("2*(3+4)", "14")["result"] == 1.0
    assert calculate_symbolic_math("__import__('os')", "1")["result"] == 0.0

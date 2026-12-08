"""Tests for the opt-in SymbolicMath function evaluator.

Covers both environments requested in #4053:
1. With the optional ``math`` extra (SymPy) installed: exact numbers, common
   answer wrappers (``\\boxed{...}``, ``$...$``), documented algebraic
   equivalences, genuine inequalities, numeric tolerance opt-in, and explicit
   ``unsupported`` reporting for out-of-scope / adversarial inputs.
2. Without the ``math`` extra installed: clear ``unsupported: install the
   `math` extra`` result without raising or reporting unequal.
"""

from __future__ import annotations

import json

import pytest

from agentic_eval.core_evals.fi_evals.eval_type import FunctionEvalTypeId
from agentic_eval.core_evals.fi_evals.function.function_evaluator import (
    FunctionEvaluator,
)
from agentic_eval.core_evals.fi_evals.function.functions import operations
from agentic_eval.core_evals.fi_evals.function.symbolic_math import (
    UNSUPPORTED_MISSING_EXTRA_REASON,
    calculate_symbolic_math,
)
from agentic_eval.core_evals.fi_evals.function.wrapper import SymbolicMath
from tfc.utils import lazy_extras


def _assert_unsupported_eval_result(eval_result: dict, expected_substring: str) -> None:
    assert eval_result["failure"] is None
    assert eval_result["metrics"] == []
    assert eval_result["metadata"] is not None
    assert json.loads(eval_result["metadata"]) == {"status": "unsupported"}
    assert eval_result["reason"].startswith("unsupported:")
    assert expected_substring in eval_result["reason"]


class TestSymbolicMathMissingExtra:
    """Behavior when the optional ``math`` extra (SymPy) is not installed."""

    def test_function_returns_unsupported_install_hint(self, monkeypatch):
        def _missing_sympy(module_path: str, extras_group: str):
            raise ImportError(f"missing {module_path} from {extras_group}")

        monkeypatch.setattr(lazy_extras, "load_extra", _missing_sympy)

        res = calculate_symbolic_math("1/2", "0.5")
        assert res["result"] is None
        assert res["status"] == "unsupported"
        assert res["reason"] == UNSUPPORTED_MISSING_EXTRA_REASON

    @pytest.mark.parametrize(
        "evaluator",
        [
            SymbolicMath(),
            FunctionEvaluator(function_name=FunctionEvalTypeId.SYMBOLIC_MATH.value),
        ],
        ids=["wrapper", "generic_function_evaluator"],
    )
    def test_wrapper_returns_unsupported_without_failing(self, monkeypatch, evaluator):
        def _missing_sympy(module_path: str, extras_group: str):
            raise ImportError(f"missing {module_path} from {extras_group}")

        monkeypatch.setattr(lazy_extras, "load_extra", _missing_sympy)

        eval_result = evaluator._evaluate(output=r"\boxed{\frac{1}{2}}", expected="0.5")
        _assert_unsupported_eval_result(eval_result, "install the `math` extra")


class TestSymbolicMathWithSympy:
    """Behavior when SymPy (the optional ``math`` extra) is installed."""

    @pytest.fixture(autouse=True)
    def _require_sympy(self):
        pytest.importorskip("sympy")

    def test_registered_in_operations_and_enum(self):
        assert FunctionEvalTypeId.SYMBOLIC_MATH.value == "SymbolicMath"
        assert operations["SymbolicMath"] is calculate_symbolic_math

    @pytest.mark.parametrize("via_wrapper", [False, True], ids=["function", "wrapper"])
    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            ("1/2", "0.5"),
            ("-3/6", "-0.5"),
            ("1e-3", "1/1000"),
            (r"\frac{1}{2}", "0.5"),
            (r"\dfrac{3}{4}", "0.75"),
            (r"\boxed{\frac{2}{4}}", "0.5"),
            (
                r"Step 1: \boxed{1}. Therefore the final answer is \boxed{\frac{1}{2}}.",
                "0.5",
            ),
            (r"$\frac{1}{2}$", "0.5"),
            (r"\( \sqrt{8} \)", r"2\sqrt{2}"),
            ("(x + 1)^2", "x^2 + 2*x + 1"),
            ("(a - b)(a + b)", "a^2 - b^2"),
            ("(x^2 - 1)/(x - 1)", "x + 1"),
            ("sqrt(8)", "2*sqrt(2)"),
            (r"\sqrt{12}", r"2\sqrt{3}"),
            ("sin(x)^2 + cos(x)^2", "1"),
            (r"\sin^2(x) + \cos^2(x)", "1"),
            ("ln(e)", "1"),
            (r"2\pi", "2*pi"),
            (10**30, str(10**30)),
        ],
    )
    def test_equivalent_expressions_pass(self, output, expected, via_wrapper):
        if via_wrapper:
            res = SymbolicMath()._evaluate(output=output, expected=expected)
            assert res["failure"] is False
            assert res["metrics"][0]["value"] == 1.0
        else:
            res = calculate_symbolic_math(output, expected)
            assert res["result"] is True
            assert res["status"] == "equal"

    @pytest.mark.parametrize("via_wrapper", [False, True], ids=["function", "wrapper"])
    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            ("1/2", "1/3"),
            ("0.5", "0.51"),
            ("x + 1", "x + 2"),
            ("x", "y"),
            ("sin(x)", "cos(x)"),
            (r"\boxed{3}", "4"),
        ],
    )
    def test_unequal_expressions_fail(self, output, expected, via_wrapper):
        if via_wrapper:
            res = SymbolicMath()._evaluate(output=output, expected=expected)
            assert res["failure"] is True
            assert res["metrics"][0]["value"] == 0.0
        else:
            res = calculate_symbolic_math(output, expected)
            assert res["result"] is False
            assert res["status"] == "unequal"

    @pytest.mark.parametrize("via_wrapper", [False, True], ids=["function", "wrapper"])
    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            ("x + 1 = 3", "x = 2"),
            ("x > 2", "x > 2"),
            (r"x \le 5", r"x \le 5"),
            (r"\int_0^1 x dx", "1/2"),
            (r"\sum_{k=1}^n k", "n(n+1)/2"),
            (r"\begin{pmatrix} 1 \\ 2 \end{pmatrix}", "1"),
            ("hello world", "hello world"),
            ("1, 2", "1, 2"),
            ("1/0", "1/0"),
            ("", "1"),
            (None, "1"),
            (True, "1"),
            ("2^(2^20)", "2^(2^20)"),
            ("2^1000", "2^1000"),
            ("(" * 40 + "1" + ")" * 40, "1"),
            ("1+" * 300 + "1", "1"),
            (r"\boxed{1/2", "1/2"),
        ],
    )
    def test_out_of_scope_inputs_report_unsupported_not_unequal(
        self, output, expected, via_wrapper
    ):
        if via_wrapper:
            res = SymbolicMath()._evaluate(output=output, expected=expected)
            _assert_unsupported_eval_result(res, "unsupported:")
        else:
            res = calculate_symbolic_math(output, expected)
            assert res["result"] is None
            assert res["status"] == "unsupported"
            assert res["reason"].startswith("unsupported:")

    def test_extract_boxed_can_be_disabled(self):
        res = calculate_symbolic_math(r"\boxed{1/2}", "0.5", extract_boxed=False)
        assert res["result"] is None
        assert res["status"] == "unsupported"

    def test_optional_numeric_tolerance_for_constants(self):
        exact = calculate_symbolic_math("3.14159", r"\pi")
        assert exact["result"] is False
        assert exact["status"] == "unequal"

        tolerant = SymbolicMath(abs_tol=1e-4)._evaluate(
            output="3.14159", expected=r"\pi"
        )
        assert tolerant["failure"] is False
        assert tolerant["metrics"][0]["value"] == 1.0

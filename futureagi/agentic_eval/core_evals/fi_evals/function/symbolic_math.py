"""Deterministic symbolic mathematical equivalence evaluator.

Supported subset (opt-in via the optional ``math`` extra, which installs SymPy):
- Exact numbers: arbitrary-precision integers (up to 100 digits), decimals, and
  exact fractions (e.g. ``1/2 == 0.5``, ``\\frac{1}{2} == 0.5``).
- Common answer wrappers (when ``extract_boxed=True``): ``\\boxed{...}``,
  ``\\fbox{...}``, ``$...$``, ``$$...$$``, ``\\(...\\)``, and ``\\[...\\]``.
- Documented algebraic subset: arithmetic operators (``+``, ``-``, ``*``, ``/``,
  ``^``/``**``, implicit multiplication), constants (``pi``/``\\pi``, ``e``),
  radicals (``sqrt``/``\\sqrt``), ``abs``, logarithms (``log``, ``ln``),
  exponential (``exp``), and elementary trig functions (``sin``, ``cos``,
  ``tan``) over single-letter variables.

Out-of-scope inputs (reported as ``unsupported``, never ``unequal``):
- Equations (``=``) and inequalities (``<``, ``>``, ``<=``, ``>=``, ``!=``).
- Calculus, matrices, sets, tuples, infinities, prose, or unsupported LaTeX.
- Inputs exceeding length, nesting, complexity, or exponent bounds.
- Missing ``math`` extra (returns ``"unsupported: install the `math` extra"``).
"""

from __future__ import annotations

import json
import math
import re
from tokenize import TokenError
from typing import Any

DEFAULT_MAX_LENGTH = 512
_MAX_NESTING_DEPTH = 32
_MAX_AST_OPS = 128
_MAX_EXPONENT = 100
_MAX_INTEGER_DIGITS = 100
_MAX_LATEX_REWRITE_PASSES = 32

UNSUPPORTED_MISSING_EXTRA_REASON = "unsupported: install the `math` extra"

_ALLOWED_MULTI_CHAR_TOKENS = frozenset(
    {"pi", "sqrt", "abs", "sin", "cos", "tan", "log", "ln", "exp"}
)

_RELATION_PATTERN = re.compile(
    r"(?:<=|>=|!=|<>|==|[=<>≤≥≠≈≡]|\\(?:le|leq|ge|geq|ne|neq|approx|equiv|sim|simeq|propto|lt|gt)\b)"
)

_UNSUPPORTED_CONSTRUCT_PATTERN = re.compile(
    r"(?:\\(?:int|iint|iiint|oint|sum|prod|lim|begin|end|infty|partial|nabla|"
    r"forall|exists|in|notin|subset|subseteq|supset|cup|cap|to|rightarrow|"
    r"leftarrow|implies|iff|pm|mp|binom|choose|vec|hat|bar|dot|overline|"
    r"underline|text|mathrm|mathbf|operatorname)\b|"
    r"[∞,;:\[\]]|__)"
)

_TRIG_POWER_PATTERN = re.compile(
    r"\b(sin|cos|tan)\s*\^\s*(\{[^}]+\}|\d+)\s*\(([^()]+)\)"
)

_LATEX_SPACER_PATTERN = re.compile(
    r"\\(?:left|right|big|Big|bigg|Bigg|quad|qquad|[,;:! ])"
)


def _unsupported(reason: str) -> dict[str, Any]:
    return {
        "result": None,
        "status": "unsupported",
        "reason": reason
        if reason.startswith("unsupported:")
        else f"unsupported: {reason}",
    }


def _load_sympy() -> tuple[Any, Any, Any] | None:
    """Lazy-load SymPy through the shared lazy_extras boundary."""
    from tfc.utils.lazy_extras import load_extra

    try:
        sympy = load_extra("sympy", "math")
        sympy_parser = load_extra("sympy.parsing.sympy_parser", "math")
        sympy_core = load_extra("sympy.core.sympify", "math")
    except ImportError:
        return None
    return sympy, sympy_parser, sympy_core


def _extract_braced_group(text: str, open_brace_idx: int) -> tuple[str, int] | None:
    """Return ``(inner_content, close_brace_idx)`` for a balanced ``{...}`` group."""
    if open_brace_idx >= len(text) or text[open_brace_idx] != "{":
        return None
    depth = 0
    for idx in range(open_brace_idx, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : idx], idx
    return None


def _extract_last_boxed(text: str) -> tuple[str, bool, bool]:
    """Extract the last ``\\boxed{...}`` or ``\\fbox{...}`` body if present.

    Returns ``(extracted_text, found, malformed)``.
    """
    matches = list(re.finditer(r"\\(?:boxed|fbox)\s*\{", text))
    if not matches:
        return text, False, False
    last = matches[-1]
    brace_start = last.end() - 1
    group = _extract_braced_group(text, brace_start)
    if group is None:
        return text, True, True
    inner, _ = group
    return inner.strip(), True, False


def _strip_math_delimiters(text: str) -> str:
    """Strip outer ``$$...$$``, ``$...$``, ``\\[...\\]``, and ``\\(...\\)`` wrappers."""
    current = text.strip()
    for _ in range(4):
        updated = current
        if updated.startswith("$$") and updated.endswith("$$") and len(updated) > 4:
            updated = updated[2:-2].strip()
        elif updated.startswith("$") and updated.endswith("$") and len(updated) > 2:
            if updated[1:-1].count("$") == 0:
                updated = updated[1:-1].strip()
        elif updated.startswith(r"\[") and updated.endswith(r"\]") and len(updated) > 4:
            updated = updated[2:-2].strip()
        elif updated.startswith(r"\(") and updated.endswith(r"\)") and len(updated) > 4:
            updated = updated[2:-2].strip()
        if updated == current:
            break
        current = updated
    return current


def _check_nesting_and_balance(text: str) -> bool:
    """Verify parentheses and braces are balanced and within depth limits."""
    stack: list[str] = []
    pairs = {")": "(", "}": "{"}
    for ch in text:
        if ch in "({":
            stack.append(ch)
            if len(stack) > _MAX_NESTING_DEPTH:
                return False
        elif ch in ")}":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not stack


def _rewrite_latex_frac(text: str) -> tuple[str, bool]:
    """Rewrite ``\\frac{a}{b}`` (and ``\\dfrac``/``\\tfrac``/``\\cfrac``) to ``((a)/(b))``."""
    current = re.sub(r"\\(?:d|t|c)frac\b", r"\\frac", text)
    for _ in range(_MAX_LATEX_REWRITE_PASSES):
        match = re.search(r"\\frac\s*\{", current)
        if not match:
            return current, True
        num_start = match.end() - 1
        num_group = _extract_braced_group(current, num_start)
        if num_group is None:
            return current, False
        num_inner, num_end = num_group
        den_start = num_end + 1
        while den_start < len(current) and current[den_start].isspace():
            den_start += 1
        den_group = _extract_braced_group(current, den_start)
        if den_group is None:
            return current, False
        den_inner, den_end = den_group
        if not num_inner.strip() or not den_inner.strip():
            return current, False
        current = (
            f"{current[: match.start()]}(({num_inner})/({den_inner}))"
            f"{current[den_end + 1 :]}"
        )
    return current, False


def _rewrite_latex_sqrt(text: str) -> tuple[str, bool]:
    """Rewrite ``\\sqrt{a}`` to ``sqrt(a)``."""
    current = text
    for _ in range(_MAX_LATEX_REWRITE_PASSES):
        match = re.search(r"\\sqrt\s*\{", current)
        if not match:
            return current, True
        brace_start = match.end() - 1
        group = _extract_braced_group(current, brace_start)
        if group is None:
            return current, False
        inner, end_idx = group
        if not inner.strip():
            return current, False
        current = f"{current[: match.start()]}sqrt({inner}){current[end_idx + 1 :]}"
    return current, False


def _normalize_expression(
    raw: Any,
    *,
    extract_boxed: bool,
    max_length: int,
) -> tuple[str | None, str | None]:
    """Validate, unwrap, and normalize an input expression.

    Returns ``(normalized_expr, unsupported_reason)``.
    """
    if raw is None or isinstance(raw, bool):
        return None, "missing or boolean input is outside the supported subset"
    if isinstance(raw, int):
        text = str(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            return None, "non-finite float is outside the supported subset"
        text = repr(raw)
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return None, f"input type {type(raw).__name__} is outside the supported subset"

    if not text:
        return None, "empty expression"
    if len(text) > max_length:
        return None, f"expression exceeds max_length ({max_length})"

    if extract_boxed:
        text = _strip_math_delimiters(text)
        extracted, found_boxed, malformed_boxed = _extract_last_boxed(text)
        if malformed_boxed:
            return None, "malformed \\boxed{} wrapper"
        if found_boxed:
            text = _strip_math_delimiters(extracted)
        else:
            text = _strip_math_delimiters(text)

    text = text.strip()
    if text.endswith(".") and not re.search(r"\d\.$", text):
        text = text[:-1].strip()
    if not text:
        return None, "empty expression after unwrapping"

    if _RELATION_PATTERN.search(text):
        return None, "equations and inequalities are outside the supported subset"
    if _UNSUPPORTED_CONSTRUCT_PATTERN.search(text):
        return None, "expression uses constructs outside the supported subset"

    # Normalize common Unicode math symbols
    text = (
        text.replace("\u2212", "-")
        .replace("\u00d7", "*")
        .replace("\u00b7", "*")
        .replace("\u00f7", "/")
        .replace("\u03c0", "pi")
    )

    text = _LATEX_SPACER_PATTERN.sub(" ", text)

    # Rewrite supported LaTeX operators and functions
    text, ok_frac = _rewrite_latex_frac(text)
    if not ok_frac:
        return None, "malformed or overly nested \\frac expression"
    text, ok_sqrt = _rewrite_latex_sqrt(text)
    if not ok_sqrt:
        return None, "malformed or overly nested \\sqrt expression"

    text = re.sub(r"\\(?:cdot|times)\b", "*", text)
    text = re.sub(r"\\div\b", "/", text)
    text = re.sub(r"\\pi\b", "pi", text)
    text = re.sub(r"\\(sin|cos|tan|ln|log|exp|abs)\b", r"\1", text)

    if "\\" in text:
        return None, "unsupported LaTeX command in expression"

    if not _check_nesting_and_balance(text):
        return None, "unbalanced or overly nested delimiters"

    # Rewrite sin^2(x), cos^{2}(x), tan^2(x) -> (sin(x))^(2)
    text = _TRIG_POWER_PATTERN.sub(r"(\1(\3))^(\2)", text)

    # Convert LaTeX grouping braces into parentheses
    text = text.replace("{", "(").replace("}", ")")

    # Allowlist check on characters and identifiers
    if not re.fullmatch(r"[0-9A-Za-z_+\-*/^().\s]+", text):
        return None, "unsupported characters in expression"

    # Reject scientific-notation ambiguities separately from unknown words
    for tok in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", text):
        word = tok.group(0)
        # Allow scientific notation exponent like 1e-3 / 2E5
        if word in ("e", "E") and tok.start() > 0 and text[tok.start() - 1].isdigit():
            continue
        if len(word) == 1:
            if word == "I":
                return None, "complex unit I is outside the supported subset"
            continue
        if word not in _ALLOWED_MULTI_CHAR_TOKENS:
            return None, f"unsupported identifier '{word}' outside the supported subset"

    # Reject adjacent standalone words (e.g. "x y" is fine, but guard huge integer literals)
    for num_match in re.finditer(r"\d+", text):
        if len(num_match.group(0)) > _MAX_INTEGER_DIGITS:
            return None, "integer literal exceeds safe digit bound"

    return text, None


def _validate_sympy_tree(sympy: Any, expr: Any) -> str | None:
    """Inspect an unevaluated SymPy expression tree for safety and subset compliance."""
    if sympy.count_ops(expr) > _MAX_AST_OPS:
        return "expression exceeds complexity limit"

    allowed_funcs = (
        sympy.Abs,
        sympy.sin,
        sympy.cos,
        sympy.tan,
        sympy.log,
        sympy.exp,
    )
    allowed_node_types = (sympy.Basic,)
    forbidden_types = (
        sympy.Equality,
        sympy.Unequality,
        sympy.StrictLessThan,
        sympy.StrictGreaterThan,
        sympy.LessThan,
        sympy.GreaterThan,
        sympy.Derivative,
        sympy.Integral,
        sympy.Limit,
        sympy.Sum,
        sympy.Product,
        sympy.Piecewise,
    )

    for node in sympy.preorder_traversal(expr):
        if not isinstance(node, allowed_node_types):
            return "expression contains unsupported object"
        if isinstance(node, forbidden_types):
            return "expression uses constructs outside the supported subset"
        if node in (sympy.oo, -sympy.oo, sympy.zoo, sympy.nan, sympy.I):
            return "non-finite or complex constant is outside the supported subset"
        if isinstance(node, sympy.Function) and not isinstance(node, allowed_funcs):
            return f"unsupported function '{type(node).__name__}'"
        if (
            isinstance(node, sympy.Integer)
            and len(str(abs(int(node)))) > _MAX_INTEGER_DIGITS
        ):
            return "integer exceeds safe digit bound"
        if isinstance(node, sympy.Pow):
            exponent = node.exp
            if exponent.has(sympy.Pow):
                return "nested exponent tower exceeds safe bound"
            if exponent.is_number:
                try:
                    exp_val = abs(complex(exponent.evalf()))
                except (TypeError, ValueError, OverflowError):
                    return "exponent cannot be bounded safely"
                if not math.isfinite(exp_val) or exp_val > _MAX_EXPONENT:
                    return f"exponent exceeds safe bound ({_MAX_EXPONENT})"

    return None


def _parse_safe_expression(
    sympy: Any,
    sympy_parser: Any,
    sympy_core: Any,
    normalized: str,
) -> tuple[Any | None, str | None]:
    """Parse a normalized string into a validated SymPy expression."""
    local_dict: dict[str, Any] = {
        "pi": sympy.pi,
        "e": sympy.E,
        "sqrt": sympy.sqrt,
        "abs": sympy.Abs,
        "sin": sympy.sin,
        "cos": sympy.cos,
        "tan": sympy.tan,
        "log": sympy.log,
        "ln": sympy.log,
        "exp": sympy.exp,
    }
    for code in range(ord("a"), ord("z") + 1):
        ch = chr(code)
        if ch not in local_dict:
            local_dict[ch] = sympy.Symbol(ch)
    for code in range(ord("A"), ord("Z") + 1):
        ch = chr(code)
        if ch != "I":
            local_dict[ch] = sympy.Symbol(ch)

    global_dict: dict[str, Any] = {
        "Add": sympy.Add,
        "Mul": sympy.Mul,
        "Pow": sympy.Pow,
        "Symbol": sympy.Symbol,
        "Integer": sympy.Integer,
        "Rational": sympy.Rational,
        "Float": sympy.Float,
        "Function": sympy.Function,
    }

    transformations = (
        *sympy_parser.standard_transformations,
        sympy_parser.implicit_multiplication_application,
        sympy_parser.convert_xor,
        sympy_parser.rationalize,
    )

    try:
        unevaluated = sympy_parser.parse_expr(
            normalized,
            local_dict=local_dict,
            global_dict=global_dict,
            transformations=transformations,
            evaluate=False,
        )
    except (
        SyntaxError,
        TypeError,
        ValueError,
        NameError,
        TokenError,
        AttributeError,
        sympy_core.SympifyError,
    ):
        return None, "expression could not be parsed within the supported subset"

    if not isinstance(unevaluated, sympy.Basic):
        return None, "parsed result is outside the supported subset"

    tree_error = _validate_sympy_tree(sympy, unevaluated)
    if tree_error is not None:
        return None, tree_error

    try:
        evaluated = unevaluated.doit()
    except (ZeroDivisionError, ValueError, TypeError, OverflowError):
        return None, "expression failed safe evaluation"

    if evaluated.has(sympy.zoo, sympy.oo, -sympy.oo, sympy.nan):
        return None, "expression evaluates to a non-finite value"

    return evaluated, None


def _within_numeric_tolerance(
    expr_out: Any,
    expr_exp: Any,
    *,
    abs_tol: float | None,
    rel_tol: float | None,
) -> bool:
    """Check numeric proximity for constant real expressions when tolerance is opted in."""
    if abs_tol is None and rel_tol is None:
        return False
    if expr_out.free_symbols or expr_exp.free_symbols:
        return False
    try:
        val_out = complex(expr_out.evalf(50))
        val_exp = complex(expr_exp.evalf(50))
    except (TypeError, ValueError, OverflowError):
        return False
    if abs(val_out.imag) > 1e-12 or abs(val_exp.imag) > 1e-12:
        return False
    a = val_out.real
    b = val_exp.real
    if not (math.isfinite(a) and math.isfinite(b)):
        return False
    a_tol = max(0.0, float(abs_tol)) if abs_tol is not None else 0.0
    r_tol = max(0.0, float(rel_tol)) if rel_tol is not None else 0.0
    return abs(a - b) <= max(a_tol, r_tol * max(abs(a), abs(b)))


def calculate_symbolic_math(
    output: Any,
    expected: Any,
    *,
    extract_boxed: bool = True,
    abs_tol: float | None = None,
    rel_tol: float | None = None,
    max_length: int = DEFAULT_MAX_LENGTH,
    **kwargs: Any,
) -> dict[str, Any]:
    """Deterministically verify symbolic equivalence within the documented math subset.

    Returns a dict with ``result`` (``True`` / ``False`` / ``None``), ``status``
    (``"equal"`` / ``"unequal"`` / ``"unsupported"``), and a diagnostic ``reason``.
    """
    del kwargs  # unused extra datapoint fields forwarded by FunctionEvaluator

    loaded = _load_sympy()
    if loaded is None:
        return _unsupported(UNSUPPORTED_MISSING_EXTRA_REASON)
    sympy, sympy_parser, sympy_core = loaded

    if max_length <= 0:
        return _unsupported("max_length must be positive")

    norm_out, err_out = _normalize_expression(
        output, extract_boxed=extract_boxed, max_length=max_length
    )
    if err_out is not None or norm_out is None:
        return _unsupported(f"output {err_out}")

    norm_exp, err_exp = _normalize_expression(
        expected, extract_boxed=extract_boxed, max_length=max_length
    )
    if err_exp is not None or norm_exp is None:
        return _unsupported(f"expected {err_exp}")

    expr_out, parse_err_out = _parse_safe_expression(
        sympy, sympy_parser, sympy_core, norm_out
    )
    if parse_err_out is not None or expr_out is None:
        return _unsupported(f"output {parse_err_out}")

    expr_exp, parse_err_exp = _parse_safe_expression(
        sympy, sympy_parser, sympy_core, norm_exp
    )
    if parse_err_exp is not None or expr_exp is None:
        return _unsupported(f"expected {parse_err_exp}")

    try:
        diff = expr_out - expr_exp
        if diff == 0 or sympy.expand(diff) == 0:
            return {
                "result": True,
                "status": "equal",
                "reason": "Expressions are symbolically equivalent.",
            }

        simplified = sympy.simplify(sympy.trigsimp(sympy.cancel(diff)))
        if simplified.has(sympy.zoo, sympy.oo, -sympy.oo, sympy.nan):
            return _unsupported("expression difference is non-finite")
        if simplified == 0 or simplified.is_zero is True:
            return {
                "result": True,
                "status": "equal",
                "reason": "Expressions are symbolically equivalent.",
            }

        eq_zero = simplified.equals(0)
    except (
        ZeroDivisionError,
        ValueError,
        TypeError,
        OverflowError,
        NotImplementedError,
    ):
        return _unsupported(
            "symbolic simplification failed within the supported subset"
        )

    if eq_zero is True:
        return {
            "result": True,
            "status": "equal",
            "reason": "Expressions are symbolically equivalent.",
        }

    if eq_zero is False:
        if _within_numeric_tolerance(
            expr_out, expr_exp, abs_tol=abs_tol, rel_tol=rel_tol
        ):
            return {
                "result": True,
                "status": "equal",
                "reason": "Expressions match within configured numeric tolerance.",
            }
        return {
            "result": False,
            "status": "unequal",
            "reason": f"Expressions are not equivalent: ({expr_out}) != ({expr_exp}).",
        }

    if _within_numeric_tolerance(expr_out, expr_exp, abs_tol=abs_tol, rel_tol=rel_tol):
        return {
            "result": True,
            "status": "equal",
            "reason": "Expressions match within configured numeric tolerance.",
        }

    return _unsupported(
        "symbolic equivalence could not be decided within the supported subset"
    )


def format_unsupported_metadata() -> str:
    """Return canonical JSON metadata string for unsupported evaluator results."""
    return json.dumps({"status": "unsupported"})

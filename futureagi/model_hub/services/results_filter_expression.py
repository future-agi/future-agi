"""The strict ``filter=`` expression on the dataset results read.

The grammar and caps are the public Observe ones
(``tracer.services.public_query.expression``): ``op(field, value)``
comparisons joined by ``and(...)``, plus ``or(...)`` and ``not(...)`` here
(the public Observe read still refuses those two). This module only says
which fields the results selection can answer and how each one reads a row:

* ``run_id`` (eq, in) names the runs the other conditions read;
* ``status`` (eq, in) is a cell's status or its run's status;
* ``eval.<metric id>`` is the cell's score (eq, neq, gt, gte, lt, lte);
* ``eval.<metric id>.passed`` (eq true/false) is the cell's verdicts: true when
  every judged try passed, false when any try failed;
* ``vs_baseline.<metric id>`` (eq, in) is worse, better or unchanged against the
  pinned baseline;
* ``input`` (has_substring) is the row's input and ``output`` (has_substring)
  any try's output of the run, each read as text (JSON for structured values)
  and matched case-insensitively against a needle of at most
  ``MAX_SUBSTRING_CHARS`` characters;
* ``metadata.<key>`` (eq, neq, in) is the dataset row's top-level metadata
  value under ``<key>``, a missing key reading as null. Numbers, text and
  booleans are distinct values.

A row matches when one run in scope satisfies the whole expression, so
``not(eq(status, "error"))`` keeps a row with any run that is not in error. Nothing here
reads beyond the rows the selection already holds.
"""

import json
import math
import operator
import re
from dataclasses import dataclass

try:
    from tracer.services.public_query.expression import (  # noqa: F401
        COMPARISON_OPERATORS,
        Group,
        PublicQueryError,
        parse_filter_expression,
        parse_filter_tree,
    )
except ImportError:
    from model_hub._compat.public_query_expression import (  # noqa: F401
        COMPARISON_OPERATORS,
        Group,
        PublicQueryError,
        parse_filter_expression,
        parse_filter_tree,
    )

# The comparisons this read answers: the public ones and has_substring.
OPERATORS = COMPARISON_OPERATORS | {"has_substring"}
MAX_SUBSTRING_CHARS = 256
TEXT_FIELDS = ("input", "output")
METADATA = "metadata."

SCORE_OPERATORS = {
    "eq": operator.eq,
    "neq": operator.ne,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
}
STATES = {"worse": "regressed", "better": "improved", "unchanged": "unchanged"}
_METRIC = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_FIELDS = (
    "run_id, status, eval.<metric id>, eval.<metric id>.passed, "
    "vs_baseline.<metric id>, input, output, metadata.<key>"
)


@dataclass(frozen=True)
class Condition:
    kind: str  # run, status, score, passed, baseline, input, output, metadata
    op: str
    value: object
    metric: str | None = None
    field: str = ""
    key: str | None = None


def _bad(message):
    return PublicQueryError("invalid_filter", message)


def _finite(value):
    # An integer too large for a float overflows math.isfinite.
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _metric(field, prefix):
    metric = field[len(prefix) :]
    if not _METRIC.fullmatch(metric):
        raise _bad(f"Field {field!r} needs an evaluator id after {prefix!r}.")
    return metric.lower()


def _texts(comparison):
    values = comparison.value if comparison.op == "in" else [comparison.value]
    if not all(isinstance(v, str) for v in values):
        raise _bad(f"{comparison.op}({comparison.field}, ...) takes text values.")
    return values


def _text_condition(field, op, value):
    if op != "has_substring":
        raise _bad(f"{field} supports has_substring, not {op}.")
    if not isinstance(value, str):
        raise _bad(f"has_substring({field}, ...) takes text.")
    if not value:
        raise _bad(f"has_substring({field}, ...) needs non-empty text.")
    if len(value) > MAX_SUBSTRING_CHARS:
        raise _bad(
            f"has_substring({field}, ...) takes at most {MAX_SUBSTRING_CHARS} "
            "characters."
        )
    return Condition(field, op, value.casefold(), field=field)


def _metadata_condition(field, op, value):
    key = field[len(METADATA) :]
    if op not in ("eq", "neq", "in"):
        raise _bad(f"{field} supports eq, neq and in, not {op}.")
    return Condition(
        "metadata", op, value if op == "in" else [value], field=field, key=key
    )


def _condition(comparison):
    field, op, value = comparison.field, comparison.op, comparison.value
    if field in TEXT_FIELDS:
        return _text_condition(field, op, value)
    if field.startswith(METADATA):
        return _metadata_condition(field, op, value)
    if field in ("run_id", "status") or field.startswith("vs_baseline."):
        if op not in ("eq", "in"):
            raise _bad(f"{field} supports eq and in, not {op}.")
        values = _texts(comparison)
        if field == "run_id":
            return Condition("run", "in", [v.lower() for v in values], field=field)
        if field == "status":
            return Condition("status", "in", values, field=field)
        unknown = [v for v in values if v not in STATES]
        if unknown:
            raise _bad(f"{field} takes worse, better or unchanged, not {unknown[0]!r}.")
        return Condition(
            "baseline",
            "in",
            [STATES[v] for v in values],
            metric=_metric(field, "vs_baseline."),
            field=field,
        )
    if field.startswith("eval."):
        if field.endswith(".passed"):
            if op != "eq" or not isinstance(value, bool):
                raise _bad(f"{field} supports eq with true or false.")
            return Condition(
                "passed",
                "eq",
                value,
                metric=_metric(field[: -len(".passed")], "eval."),
                field=field,
            )
        if op not in SCORE_OPERATORS:
            raise _bad(f"{field} supports eq, neq, gt, gte, lt and lte, not {op}.")
        if type(value) not in (int, float) or not _finite(value):
            raise _bad(f"{op}({field}, ...) takes a finite number.")
        return Condition(
            "score", op, value, metric=_metric(field, "eval."), field=field
        )
    raise _bad(f"Unknown field {field!r}. Supported fields: {_FIELDS}.")


def _node(node):
    if isinstance(node, Group):
        return Group(node.op, tuple(_node(child) for child in node.children))
    return _condition(node)


def parse_results_filter(text):
    """A ``filter=`` expression as a tree of Conditions in and/or/not Groups.

    ``[]`` for no filter; PublicQueryError if invalid.
    """
    tree = parse_filter_tree(text, OPERATORS)
    return [] if tree is None else _node(tree)


def leaves(node):
    """Every Condition of a parsed filter, in order."""
    if isinstance(node, Group):
        return [leaf for child in node.children for leaf in leaves(child)]
    return [] if not node else [node]


def as_text(value):
    """A stored value as the case-folded text a substring is looked for in."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return value.casefold()


def same_value(actual, wanted):
    """Literal equality where numbers, text and booleans stay distinct."""
    if isinstance(actual, bool) or isinstance(wanted, bool):
        return type(actual) is type(wanted) and actual == wanted
    if isinstance(actual, (int, float)) and isinstance(wanted, (int, float)):
        return actual == wanted
    return type(actual) is type(wanted) and actual == wanted

"""Typed sources and reducers, separate from the numeric custom-formula language.

B05 validates the wire spec into these descriptors. Values are typed Python
values (``float``, ``bool`` or ``str``) and ``None`` is a missing one, with SQL's
three-valued rules: a missing value never compares equal to false or zero.
Legacy descriptors (without value_type) retain their numeric extraction and
updated_at ordering. Sentence descriptors explicitly declare value_type.
"""

from __future__ import annotations

import math
import operator
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from tracer.services.derived_metrics.formula import ALIAS, FormulaError

TYPES = frozenset({"number", "boolean", "text"})
REDUCERS = {
    "number": frozenset({"first", "latest", "min", "max", "mean", "sum", "count"}),
    "boolean": frozenset({"first", "latest", "any", "all", "count"}),
    "text": frozenset({"first", "latest", "count"}),
}
COMPARISONS: dict[str, Callable[[Any, Any], bool]] = {
    "eq": operator.eq,
    "ne": operator.ne,
    "lt": operator.lt,
    "lte": operator.le,
    "gt": operator.gt,
    "gte": operator.ge,
}
Value = float | bool | str | None
VALUE_COLUMNS = {
    "boolean": "value_bool",
    "number": "value_number",
    "text": "value_text",
}


def value_column(value_type: str) -> str:
    try:
        return VALUE_COLUMNS[value_type]
    except KeyError as exc:
        raise FormulaError("Unsupported field value type.") from exc


def input_type(item: dict) -> str:
    kind: str = item.get("value_type", "number")
    if kind not in TYPES:
        raise FormulaError("Unsupported source value type.")
    return kind


def reduced_type(item: dict) -> str:
    if item["reducer"] == "count":
        return "number"
    return (
        "boolean" if item.get("condition_stage") == "observation" else input_type(item)
    )


def validate_descriptor(item: dict) -> None:
    alias = item.get("alias", "")
    if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
        raise FormulaError("Invalid typed source alias.")
    kind = input_type(item)
    stage = item.get("condition_stage", "after_reduction")
    if stage not in {"after_reduction", "observation"}:
        raise FormulaError("Unsupported condition stage.")
    reducer = item.get("reducer")
    if stage == "observation":
        if reducer not in {"any", "all"} or not isinstance(item.get("condition"), dict):
            raise FormulaError(
                "Observation predicates require an explicit any/all reducer."
            )
        if "right_alias" in item["condition"] or "alias" in item["condition"]:
            raise FormulaError("Cross-source observation predicates are not supported.")
    elif reducer not in REDUCERS[kind]:
        raise FormulaError("Unsupported type/reducer pair.")
    if item.get("ordering", "sentence" if "value_type" in item else "legacy") not in {
        "sentence",
        "legacy",
    }:
        raise FormulaError("Unsupported source ordering.")
    if item.get("source") not in {"span", "eval"}:
        raise FormulaError("Unsupported field source.")


def _sentence(item: dict) -> bool:
    return (
        item.get("ordering", "sentence" if "value_type" in item else "legacy")
        == "sentence"
    )


def span_order(item: dict, span: Any) -> tuple:
    """Where a span stands for ``first``/``latest``; ids make it total."""
    if _sentence(item):
        return (span.start_ns, span.trace_id, span.span_id)
    return (span.version_ns, span.identity)


def comparison(
    kind: str, condition: dict, *, right_type: str | None = None
) -> Callable[[Value, Value], bool | None]:
    """``compare(left, right)`` of a validated condition.

    ``right`` is the other input's value when ``right_type`` is given; otherwise
    it is ignored for the condition's own constant.
    """
    name = condition.get("operator", "eq")
    if name not in COMPARISONS or (kind != "number" and name not in {"eq", "ne"}):
        raise FormulaError("Unsupported typed comparison.")
    apply = COMPARISONS[name]
    if right_type is not None:
        if right_type != kind:
            raise FormulaError("Comparison inputs must have the same type.")
        return lambda left, right: (
            None if left is None or right is None else apply(left, right)
        )
    constant = condition.get("value")
    valid = (
        (kind == "text" and isinstance(constant, str) and len(constant) <= 2048)
        or (kind == "boolean" and type(constant) is bool)
        or (
            kind == "number"
            and type(constant) in (int, float)
            # type(constant) in (int, float) excludes None; mypy cannot see it.
            and abs(constant) <= 1e15  # type: ignore[arg-type]
            and math.isfinite(constant)  # type: ignore[arg-type]
        )
    )
    if not valid:
        raise FormulaError("Comparison constant does not match its source type.")
    return lambda left, right=None: None if left is None else apply(left, constant)


def reduce_values(item: dict, observations: Iterable[tuple[tuple, Value]]) -> Value:
    """Reduce one input's ``(order, value)`` observations of one unit.

    ``first`` and ``latest`` keep a selected missing value. ``any``/``all`` are
    three-valued: a missing value leaves them unknown unless another one decides.
    """
    validate_descriptor(item)
    reducer = item["reducer"]
    rows = list(observations)
    if item.get("condition_stage") == "observation":
        test = comparison(input_type(item), item["condition"])
        rows = [(order, test(value, None)) for order, value in rows]
    if not rows:
        return None
    if reducer in {"first", "latest"}:
        pick = min if reducer == "first" else max
        return pick(rows, key=lambda row: row[0])[1]
    present = [value for _, value in rows if value is not None]
    if reducer == "count":
        return float(len(present)) if present else None
    if reducer in {"any", "all"}:
        decisive = reducer == "any"
        if any(bool(value) is decisive for value in present):
            return decisive
        return None if len(present) < len(rows) else not decisive
    if not present:
        return None
    numbers = [float(value) for value in present]
    if reducer == "min":
        return min(numbers)
    if reducer == "max":
        return max(numbers)
    total = _total(numbers)
    return total / len(numbers) if reducer == "mean" else total


def _total(numbers: list[float]) -> float:
    try:
        return math.fsum(numbers)
    except (OverflowError, ValueError):
        return float(sum(numbers))


def observes(item: dict, value: Value) -> bool:
    """Whether a member span is an observation of a span source.

    A span carries the attribute or it does not, so a sentence (typed) span
    source observes only spans that carry a value: first/latest pick the
    first/latest PRESENT value, count counts present values, and a conversation
    with no present value reduces to No value. Unknowns for any/all therefore
    come only from evaluation rows whose typed output is missing. Legacy custom
    descriptors keep their selected-missing behaviour (latest span, even if it
    has no value).
    """
    return value is not None or "value_type" not in item


ATTRIBUTE_FIELDS = {
    "attribute_number": "number",
    "attribute_bool": "boolean",
    "attribute_text": "text",
}


def span_attribute_key(item: dict) -> str | None:
    """The attribute a span input reads, or ``None`` for a built-in measure."""
    return item["attribute_key"] if item["field"] in ATTRIBUTE_FIELDS else None


def attribute_value(kind: str, value: Any) -> Value:
    """An attribute as ``kind``; one stored with another type is absent."""
    if kind == "boolean":
        return value if isinstance(value, bool) else None
    if kind == "text":
        return value if isinstance(value, str) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def span_value(
    item: dict, measures: Mapping[str, Callable[[Any], float | None]]
) -> Callable[[Any], Value]:
    """Reader of one span input, checked once for a whole relation."""
    validate_descriptor(item)
    field, kind = item["field"], input_type(item)
    if field in measures:
        if kind != "number":
            raise FormulaError("Built-in measures are numeric.")
        return measures[field]
    if field not in ATTRIBUTE_FIELDS:
        raise FormulaError("Unsupported span field.")
    actual = ATTRIBUTE_FIELDS[field]
    legacy_bool = "value_type" not in item and actual == "boolean"
    if actual != kind and not legacy_bool:
        raise FormulaError("Attribute type does not match source type.")
    key = item["attribute_key"]

    def read(span):
        value = attribute_value(actual, span.attributes.get(key))
        return float(value) if legacy_bool and value is not None else value

    return read


def eval_value(item: dict, row: Any) -> Value:
    """The typed output of one evaluation; a legacy input reads its score."""
    validate_descriptor(item)
    if "value_type" not in item:
        return row.score
    return {
        "number": row.output_float,
        "boolean": row.output_bool,
        "text": row.output_str,
    }[input_type(item)]


@dataclass(frozen=True)
class TypedConditions:
    """AND of the conditions as 1.0/0.0, or ``None`` when an input is missing."""

    required: tuple[str, ...]
    tests: tuple[Callable[[Mapping[str, Value]], bool | None], ...]

    def evaluate(self, values: Mapping[str, Value]) -> float | None:
        for name in self.required:
            value = values.get(name)
            if value is None or (
                isinstance(value, float) and not math.isfinite(value)
            ):
                return None
        return float(all(test(values) for test in self.tests))


def compile_conditions(conditions: list[dict], inputs: list[dict]) -> TypedConditions:
    """After independent reductions, AND comparisons as one numeric indicator.

    All referenced reduced values are required complete cases. This is distinct
    from explicit observation any/all, whose unknowns may be decisive.
    """
    if not conditions or len(conditions) > 16:
        raise FormulaError("Use 1–16 field conditions.")
    kinds = {item["alias"]: reduced_type(item) for item in inputs}
    tests, required = [], set()
    for condition in conditions:
        if condition.get("condition_stage", "after_reduction") != "after_reduction":
            raise FormulaError(
                "Observation predicates belong to one source descriptor."
            )
        alias, right_alias = condition.get("alias"), condition.get("right_alias")
        if alias not in kinds or (right_alias is not None and right_alias not in kinds):
            raise FormulaError("Unknown typed condition input.")
        required.add(alias)
        if right_alias:
            required.add(right_alias)
        compare = comparison(
            kinds[alias],
            condition,
            right_type=kinds[right_alias] if right_alias else None,
        )

        def test(values, alias=alias, right=right_alias, compare=compare):
            return compare(values[alias], values[right] if right else None)

        tests.append(test)
    return TypedConditions(tuple(sorted(required)), tuple(tests))

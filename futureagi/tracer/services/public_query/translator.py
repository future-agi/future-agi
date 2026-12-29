"""Translate public comparisons into validated canonical Observe filter items.

The output is exactly the UI filter DSL (``column_id`` + ``filter_config``)
and is run through the same bounded serializers the Observe list endpoints
use, so the public surface can never compile a leaf the UI contract would
reject.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, cast

from rest_framework import serializers

from tracer.services.public_query.expression import (
    Comparison,
    PublicQueryError,
    parse_filter_expression,
)
from tracer.services.public_query.fields import (
    ATTRIBUTE_OPS,
    ATTRIBUTE_PREFIXES,
    FILTER_FIELDS,
    SPAN_ATTRIBUTE,
    THREADS,
    FilterField,
)

OPERATOR_MAP = {
    "eq": "equals",
    "neq": "not_equals",
    "gt": "greater_than",
    "gte": "greater_than_or_equal",
    "lt": "less_than",
    "lte": "less_than_or_equal",
    "in": "in",
    "contains": "contains",
}
_ATTRIBUTE_TYPE_OPS = {
    "text": frozenset({"eq", "neq", "in", "contains"}),
    "number": frozenset({"eq", "neq", "gt", "gte", "lt", "lte"}),
    "boolean": frozenset({"eq", "neq"}),
}


def _bad(message: str, code: str = "invalid_filter") -> PublicQueryError:
    return PublicQueryError(code, message)


def parse_datetime_value(value: Any, *, field: str, param: str = "filter") -> datetime:
    """Parse an ISO-8601 instant; naive values are UTC."""

    if not isinstance(value, str) or not value.strip():
        raise PublicQueryError(
            "invalid_filter" if param == "filter" else "invalid_parameter",
            f"{field} needs an ISO-8601 datetime string.",
            param=param,
        )
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise PublicQueryError(
            "invalid_filter" if param == "filter" else "invalid_parameter",
            f"{field} value {value!r} is not an ISO-8601 datetime.",
            param=param,
        ) from exc


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _leaf(
    column_id: str,
    filter_type: str,
    op: str,
    value: Any,
    col_type: str = "SYSTEM_METRIC",
) -> dict[str, Any]:
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": col_type,
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
        },
    }


def _require_op(comparison: Comparison, allowed: frozenset[str]) -> None:
    if comparison.op not in allowed:
        raise _bad(
            f"Operator {comparison.op}() is not supported for field "
            f"{comparison.field!r}. Supported: {', '.join(sorted(allowed))}."
        )


def _values(comparison: Comparison) -> list[Any]:
    value = comparison.value
    return list(value) if isinstance(value, list) else [value]


def _string_value(comparison: Comparison, value: Any) -> str:
    if not isinstance(value, str):
        raise _bad(f"Field {comparison.field!r} needs a string value.")
    return value


def _number_value(comparison: Comparison, value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _bad(f"Field {comparison.field!r} needs a numeric value.")
    return float(value) if isinstance(value, float) else int(value)


def _text_leaf(comparison: Comparison, spec: FilterField) -> dict[str, Any]:
    if comparison.op == "in":
        values = [_string_value(comparison, v) for v in comparison.value]
        return _leaf(spec.column_id, "text", "in", values)
    value = _string_value(comparison, comparison.value)
    return _leaf(spec.column_id, "text", OPERATOR_MAP[comparison.op], value)


def _uuid_leaf(comparison: Comparison, spec: FilterField) -> dict[str, Any]:
    normalized = []
    for value in _values(comparison):
        try:
            normalized.append(str(uuid.UUID(_string_value(comparison, value))))
        except ValueError as exc:
            raise _bad(f"Field {comparison.field!r} needs a UUID value.") from exc
    if comparison.op == "in":
        return _leaf(spec.column_id, "text", "in", normalized)
    return _leaf(spec.column_id, "text", OPERATOR_MAP[comparison.op], normalized[0])


def _translate_known(comparison: Comparison, spec: FilterField) -> dict[str, Any]:
    _require_op(comparison, spec.ops)
    if spec.kind in {"text", "identity"}:
        return _text_leaf(comparison, spec)
    if spec.kind == "uuid":
        return _uuid_leaf(comparison, spec)
    if spec.kind == "number":
        value = _number_value(comparison, comparison.value)
        return _leaf(spec.column_id, "number", OPERATOR_MAP[comparison.op], value)
    if spec.kind == "datetime":
        dt_value = parse_datetime_value(comparison.value, field=comparison.field)
        # start_time leaves are window bounds (parsed by parse_time_range);
        # end_time is compared in ClickHouse, which binds the UTC literal.
        text = (
            _iso(dt_value)
            if spec.column_id == "start_time"
            else dt_value.strftime("%Y-%m-%d %H:%M:%S.%f")
        )
        return _leaf(spec.column_id, "datetime", OPERATOR_MAP[comparison.op], text)
    if spec.kind == "error":
        if not isinstance(comparison.value, bool):
            raise _bad("Field 'error' needs true or false.")
        positive = comparison.value == (comparison.op == "eq")
        return _leaf(
            spec.column_id,
            "text",
            "equals" if positive else "not_equals",
            "ERROR",
        )
    if spec.kind == "tags":
        tags = [_string_value(comparison, v) for v in _values(comparison)]
        if not tags:
            raise _bad("tags needs at least one tag.")
        return _leaf(spec.column_id, "array", "contains", tags)
    raise AssertionError(f"unknown public filter kind {spec.kind!r}")


def _attribute_type(comparison: Comparison) -> str:
    values = _values(comparison)
    if not values:
        raise _bad(f"Field {comparison.field!r} needs a value.")
    kinds = set()
    for value in values:
        if isinstance(value, bool):
            kinds.add("boolean")
        elif isinstance(value, (int, float)):
            kinds.add("number")
        elif isinstance(value, str):
            kinds.add("text")
        else:
            raise _bad(
                f"Field {comparison.field!r} needs a string, number or boolean value."
            )
    if len(kinds) != 1:
        raise _bad(f"Values for {comparison.field!r} must all have the same type.")
    return kinds.pop()


def _translate_attribute(comparison: Comparison, key: str) -> dict[str, Any]:
    _require_op(comparison, ATTRIBUTE_OPS)
    if not key:
        raise _bad(f"Field {comparison.field!r} needs a key after the prefix.")
    filter_type = _attribute_type(comparison)
    _require_op(comparison, _ATTRIBUTE_TYPE_OPS[filter_type])
    value = comparison.value
    return _leaf(key, filter_type, OPERATOR_MAP[comparison.op], value, SPAN_ATTRIBUTE)


def translate_comparisons(
    resource: str, comparisons: list[Comparison]
) -> list[dict[str, Any]]:
    fields = FILTER_FIELDS[resource]
    prefixes = ATTRIBUTE_PREFIXES[resource]
    items: list[dict[str, Any]] = []
    for comparison in comparisons:
        spec = fields.get(comparison.field)
        if spec is not None:
            items.append(_translate_known(comparison, spec))
            continue
        for prefix, replacement in prefixes.items():
            if comparison.field.startswith(prefix):
                key = comparison.field[len(prefix) :]
                items.append(
                    _translate_attribute(comparison, replacement + key if key else "")
                )
                break
        else:
            known = sorted(fields) + [f"{prefix}<key>" for prefix in prefixes]
            raise PublicQueryError(
                "unknown_field",
                f"Unknown filter field {comparison.field!r} for {resource}. "
                f"Supported: {', '.join(known)}.",
            )
    return items


def _validate_items(resource: str, items: list[dict[str, Any]]) -> list[dict]:
    from tracer.serializers.filters import (
        BoundedFilterListField,
        SessionBoundedFilterListField,
    )

    field = (
        SessionBoundedFilterListField()
        if resource == THREADS
        else BoundedFilterListField()
    )
    try:
        return cast(list[dict[Any, Any]], field.run_validation(items))
    except serializers.ValidationError as exc:
        detail: Any = exc.detail
        while isinstance(detail, (list, dict)) and detail:
            detail = (
                next(iter(detail.values())) if isinstance(detail, dict) else detail[0]
            )
        raise PublicQueryError(
            "invalid_filter", f"The filter is invalid: {detail}"
        ) from exc


def compile_public_comparisons(
    resource: str,
    comparisons: list[Comparison],
    *,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    extra_items: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Translate and validate already-parsed comparisons (+ time range).

    ``extra_items`` are canonical filter items built in code (for example
    :func:`end_user_leaf`); they are validated together with the rest.
    """

    items = translate_comparisons(resource, comparisons)
    items.extend(extra_items or ())
    if start_time is not None:
        items.append(
            _leaf("start_time", "datetime", "greater_than_or_equal", _iso(start_time))
        )
    if end_time is not None:
        items.append(_leaf("start_time", "datetime", "less_than", _iso(end_time)))
    if not items:
        return []
    return _validate_items(resource, items)


def end_user_leaf(external_user_id: str) -> dict[str, Any]:
    """Traces of one end user, by the external (SDK) user id string.

    This is the canonical ``user_id`` system-metric leaf the Observe Users
    filter sends: the compiler resolves it on the curated ``end_users``
    dimension (including remapped ids) and admits a trace when ANY of its
    spans carries that end user, so a user set only on a child span matches.
    """

    return _leaf("user_id", "text", "equals", str(external_user_id))


def environment_leaf(environments: list[str]) -> dict[str, Any]:
    """Traces in any of ``environments`` (the ``environment`` column).

    The same ``environment`` system-metric leaf the Observe environment picker
    sends (``equals`` for one environment, ``in`` for several): in trace mode
    the compiler admits a trace when ANY of its spans is in one of them.
    """

    values = [str(value) for value in environments]
    if len(values) == 1:
        return _leaf("environment", "text", "equals", values[0])
    return _leaf("environment", "text", "in", values)


def compile_public_filter(
    resource: str,
    expression: str | None,
    *,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> list[dict[str, Any]]:
    """Parse, translate and validate one request's filter (+ time range)."""

    return compile_public_comparisons(
        resource,
        parse_filter_expression(expression),
        start_time=start_time,
        end_time=end_time,
    )

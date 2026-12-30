"""Unified, parameterized Observe filter compiler for TrajectDB.

Filter values are never interpolated into SQL.  Map and JSON reads are wrapped
with ``ifNull`` because a missing key is NULL in TrajectDB.  Array tag checks
use ``arrayExists`` so matching remains case-sensitive on v1.14.2.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from .base import _column_id, _filter_config, _operator
from .env_release_sql import ENVIRONMENT_READ_SQL, RELEASE_READ_SQL

_OPERATOR_SQL = {
    "equals": "=", "not_equals": "!=", "greater_than": ">",
    "greater_than_or_equal": ">=", "less_than": "<",
    "less_than_or_equal": "<=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=",
}
_SAFE_NAME = re.compile(r"[^a-zA-Z0-9_]+")


class FilterTranslationError(ValueError):
    """Raised when a frontend filter cannot be represented safely."""


def normalize_filter_op(op: str | None) -> str | None:
    if op is None:
        return None
    return op.strip().lower().replace(" ", "_")


def _safe_name(value: str, fallback: str = "filter") -> str:
    name = _SAFE_NAME.sub("_", value).strip("_") or fallback
    return name.lower()


def _value(config: Mapping[str, Any]) -> Any:
    return config.get("filter_value", config.get("filterValue"))


def _placeholder(name: str, value: Any) -> tuple[str, str]:
    if isinstance(value, bool):
        return f"{{{name}:UInt8}}", "UInt8"
    if isinstance(value, int):
        return f"{{{name}:Int64}}", "Int64"
    if isinstance(value, float):
        return f"{{{name}:Float64}}", "Float64"
    return f"{{{name}:String}}", "String"


def _array_placeholder(name: str, values: Any) -> tuple[str, str]:
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return f"{{{name}:Array(Float64)}}", "Array(Float64)"
    return f"{{{name}:Array(String)}}", "Array(String)"


def _literal_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _attr_expr(key: str, attr_type: str | None = None, alias: str = "s") -> str:
    # Attributes is the native Map. attributes_extra is the optional JSON
    # overflow String used by the FutureAGI extension pack.
    map_expr = f"ifNull({alias}.attributes['{key.replace(chr(39), chr(39)*2)}'], '')"
    if attr_type in {"number", "numeric", "float", "integer"}:
        return f"ifNull(toFloat64OrNull({map_expr}), 0)"
    if attr_type in {"boolean", "bool"}:
        return f"ifNull(toUInt8OrNull({map_expr}), 0)"
    return map_expr


def _native_column(column: str) -> str | None:
    return {
        "id": "s.span_id", "span_id": "s.span_id", "trace_id": "s.trace_id",
        "parent_span_id": "s.parent_span_id", "session_id": "s.session_id",
        "trace_session_id": "s.trace_session_id", "user_id": "s.user_id",
        "end_user_id": "s.user_id", "name": "s.name", "span_name": "s.name",
        "trace_name": "s.trace_name", "status": "s.status", "model": "s.model",
        "provider": "s.provider", "kind": "s.kind", "span_kind": "s.kind",
        "observation_type": "ifNull(s.observation_type, s.kind)", "service_name": "s.service_name",
        "project_version_id": "s.project_version_id", "release": "s.release",
        "environment": "s.environment", "cost": "s.cost_usd", "cost_usd": "s.cost_usd",
        "cost_unknown": "s.cost_unknown", "duration_ms": "s.duration_ms",
        "latency_ms": "s.duration_ms", "ttft_ms": "s.ttft_ms",
        "total_tokens": "s.total_tokens", "input_tokens": "s.input_tokens",
        "prompt_tokens": "s.input_tokens", "output_tokens": "s.output_tokens",
        "completion_tokens": "s.output_tokens", "start_ns": "s.start_ns",
        "created_at": "s.start_ns", "start_time": "s.start_ns", "eval_status": "s.eval_status",
        "input_length": "s.input_length", "output_length": "s.output_length",
        "topic_units": "ifNull(JSONExtractFloat(s.attributes_extra, 'topic_units'), 0)",
        "capture_coverage": "ifNull(JSONExtractFloat(s.attributes_extra, 'capture_coverage'), 0)",
    }.get(column)


class TrajectDbFilterCompiler:
    """Compile an Observe conjunction and sort specification."""

    def __init__(self, *, alias: str = "s", table_alias: str | None = None, project_id: str | None = None, project_ids: Iterable[str] | None = None, query_mode: str | None = None, **_: Any) -> None:
        self.alias = table_alias or alias
        self.params: dict[str, Any] = {}
        self._counter = 0
        self.project_id = project_id
        self.project_ids = tuple(project_ids or ())
        self.query_mode = query_mode

    def _param(self, value: Any, hint: str, *, array: bool = False) -> str:
        self._counter += 1
        name = f"{_safe_name(hint)}_{self._counter}"
        if array:
            values = tuple(value or ())
            placeholder, _ = _array_placeholder(name, values)
            self.params[name] = values
            return placeholder
        placeholder, _ = _placeholder(name, value)
        self.params[name] = value
        return placeholder

    def compile(self, filters: Iterable[dict[str, Any]] | None, *, strict: bool = False) -> tuple[str, dict[str, Any]]:
        parts: list[str] = []
        for item in filters or ():
            if not isinstance(item, dict):
                if strict:
                    raise FilterTranslationError("filter item must be an object")
                continue
            try:
                predicate = self._compile_item(item)
            except (TypeError, ValueError, KeyError) as exc:
                if strict:
                    raise FilterTranslationError(str(exc)) from exc
                predicate = "0 = 1"
            if predicate:
                parts.append(predicate)
        return (" AND ".join(f"({part})" for part in parts) or "1 = 1", self.params)

    def _compile_item(self, item: dict[str, Any]) -> str:
        column = _column_id(item)
        config = _filter_config(item)
        op = normalize_filter_op(_operator(item)) or "equals"
        value = _value(config)
        if column in {"saved_tags", "tags", "trace_tags"}:
            return self._compile_tags(op, value)
        if column in {"environment", "env"}:
            expression = ENVIRONMENT_READ_SQL
            return self._compare(expression, op, value, "environment")
        if column == "release":
            expression = RELEASE_READ_SQL
            return self._compare(expression, op, value, "release")
        if column in {"span_attribute", "span_attributes", "attribute", "attributes"} or str(config.get("col_type") or config.get("colType") or "").upper() == "SPAN_ATTRIBUTE":
            key = config.get("attribute_key", config.get("attributeKey", config.get("key", "")))
            if not key:
                raise ValueError("attribute filter requires attribute_key")
            return self._compile_attribute(str(key), config, op, value)
        if column in {"input_output", "input_output_search", "search"}:
            needle = self._param(str(value or ""), "search")
            return f"(positionCaseInsensitive(ifNull(s.input_text, ''), {needle}) > 0 OR positionCaseInsensitive(ifNull(s.output_text, ''), {needle}) > 0)"
        if column in {"has_eval", "eval_status"}:
            return self._compile_eval(op, value)
        expression = _native_column(column)
        if expression is None:
            # Common frontend system-metric aliases arrive with a source suffix.
            expression = _native_column(column.removesuffix("_value"))
        if expression is None:
            if strict:
                raise ValueError(f"unsupported filter column {column!r}")
            return "0 = 1"
        if column in {"created_at", "start_time"}:
            if op in {"between", "not_between"}:
                values = value if isinstance(value, (tuple, list)) else ()
                if len(values) != 2:
                    raise ValueError("datetime range needs two values")
                left = self._param(_to_ns(values[0]), "start_ns")
                right = self._param(_to_ns(values[1]), "end_ns")
                expression = "s.start_ns"
                return f"{expression} {'NOT ' if op == 'not_between' else ''}BETWEEN {left} AND {right}"
            if value is not None:
                value = _to_ns(value)
        return self._compare(expression, op, value, column)

    def _compile_attribute(self, key: str, config: Mapping[str, Any], op: str, value: Any) -> str:
        expression = _attr_expr(key, str(config.get("attribute_value_type") or config.get("attributeValueType") or ""), self.alias)
        if op in {"exists", "is_not_null"}:
            return f"mapContains({self.alias}.attributes, '{key.replace(chr(39), chr(39)*2)}')"
        if op in {"not_exists", "is_null"}:
            return f"NOT mapContains({self.alias}.attributes, '{key.replace(chr(39), chr(39)*2)}')"
        return self._compare(expression, op, value, _safe_name(key, "attribute"))

    def _compile_tags(self, op: str, value: Any) -> str:
        values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
        values = tuple(str(v) for v in values if v is not None)
        if not values:
            return "0 = 1" if op not in {"not_exists", "is_null"} else "1 = 1"
        placeholder = self._param(values, "tags", array=True)
        membership = f"arrayExists(tag -> has({placeholder}, tag), ifNull(s.tags, []))"
        # ``has`` on an Array(String) parameter is case-insensitive in this
        # release. Compare each element directly to retain exact case.
        membership = f"arrayExists(tag -> arrayExists(wanted -> tag = wanted, {placeholder}), ifNull(s.tags, []))"
        if op in {"not_equals", "not_in", "not_contains"}:
            return f"NOT {membership}"
        return membership

    def _compile_eval(self, op: str, value: Any) -> str:
        expression = "ifNull(s.eval_status, '')"
        return self._compare(expression, op, value, "eval_status")

    def _compare(self, expression: str, op: str, value: Any, hint: str) -> str:
        if op in {"is_null", "null"}:
            return f"isNull({expression})"
        if op in {"is_not_null", "not_null"}:
            return f"isNotNull({expression})"
        if op in {"in", "not_in"}:
            values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
            placeholder = self._param(tuple(values), hint, array=True)
            return f"{expression} {'NOT ' if op == 'not_in' else ''}IN {placeholder}"
        if op in {"contains", "not_contains", "like", "not_like"}:
            placeholder = self._param(str(value or ""), hint)
            predicate = f"positionCaseInsensitive(ifNull(toString({expression}), ''), {placeholder}) > 0"
            return f"NOT ({predicate})" if op in {"not_contains", "not_like"} else predicate
        if op in {"starts_with", "ends_with"}:
            placeholder = self._param(str(value or ""), hint)
            fn = "startsWith" if op == "starts_with" else "endsWith"
            return f"{fn}(ifNull(toString({expression}), ''), {placeholder})"
        if op in {"between", "not_between"}:
            values = value if isinstance(value, (list, tuple)) else ()
            if len(values) != 2:
                raise ValueError("between needs two values")
            left = self._param(values[0], f"{hint}_from")
            right = self._param(values[1], f"{hint}_to")
            predicate = f"{expression} BETWEEN {left} AND {right}"
            return f"NOT ({predicate})" if op == "not_between" else predicate
        sql_op = _OPERATOR_SQL.get(op, "=")
        placeholder = self._param(value, hint)
        return f"ifNull({expression}, {placeholder if value is not None else 'NULL'}) {sql_op} {placeholder}"

    def sort(self, sort_params: Iterable[dict[str, Any]] | None) -> str:
        fields = {"created_at": "s.start_ns", "start_time": "s.start_ns", "latency": "s.duration_ms", "latency_ms": "s.duration_ms", "duration_ms": "s.duration_ms", "cost": "s.cost_usd", "name": "s.name", "status": "s.status", "total_tokens": "s.total_tokens"}
        rendered: list[str] = []
        for item in sort_params or ():
            field = str(item.get("column_id") or item.get("columnId") or item.get("field") or "")
            expression = fields.get(field)
            if expression:
                direction = str(item.get("order") or item.get("direction") or item.get("sort") or "asc").upper()
                rendered.append(f"{expression} {'DESC' if direction.startswith('DESC') else 'ASC'}")
        return ", ".join(rendered) or "s.start_ns DESC, s.span_id DESC"

    def translate(self, filters: Iterable[dict[str, Any]] | None, *, strict: bool = False, **_: Any) -> tuple[str, dict[str, Any]]:
        return self.compile(filters, strict=strict)

    def translate_sort(self, sort_params: Iterable[dict[str, Any]] | None, *args: Any, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        return self.sort(sort_params), dict(self.params)


def compile_filters(filters: Iterable[dict[str, Any]] | None, *, alias: str = "s", strict: bool = False) -> tuple[str, dict[str, Any]]:
    compiler = TrajectDbFilterCompiler(alias=alias)
    return compiler.compile(filters, strict=strict)


FilterCompiler = TrajectDbFilterCompiler
TrajectDbFilterBuilder = TrajectDbFilterCompiler
ClickHouseFilterBuilderV2 = TrajectDbFilterCompiler


def _to_ns(value: Any) -> int:
    from .base import datetime_to_ns
    return datetime_to_ns(value)


__all__ = ["ClickHouseFilterBuilderV2", "FilterCompiler", "FilterTranslationError", "TrajectDbFilterBuilder", "TrajectDbFilterCompiler", "compile_filters", "normalize_filter_op"]

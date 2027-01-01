"""Unified, parameterized Observe filter compiler for TrajectDB.

No value and no attribute name is ever written into a statement: both are
bound. Quoting a name by doubling its quotes is not enough here, because the
server also reads ``\\'`` as a quote (see ``params.text_literal``).

A missing value is NULL and never matches a positive filter. A negative one
(``not_equals``, ``not_in``, ``not_contains``) matches a span without the
column's value, but needs a custom attribute to be there. Text attributes and
the columns in ``_FOLDED`` compare without case.

Filters compare the bare expression with ``=``, ``IN``, ``ILIKE`` or ``NOT
ILIKE``: ``ifNull``, ``lower`` or ``NOT (...)`` around it takes the read off the
columnar path (see ``base``), 0.9 s instead of 0.025 s. Array tag checks use
``arrayExists`` so matching remains case-sensitive on v1.14.2.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from tracer.services.trajectdb.writers.adapter import (
    PAYLOAD_INDEXED,
    ROOT_MARK,
    SEARCH_INDEX_TABLE,
    TAGS_MARK,
)

from .base import _column_id, _filter_config, _operator, datetime_to_ns, read_column
from .env_release_sql import environment_read_sql, release_read_sql
from .merged_ids import ids_of_users_sql, is_no_id_sql
from .why_events import EVAL_LIVE_PREDICATE, EVAL_TABLE

_OPERATOR_SQL = {
    "equals": "=", "greater_than": ">", "greater_than_or_equal": ">=",
    "less_than": "<", "less_than_or_equal": "<=",
    "gt": ">", "gte": ">=", "lt": "<", "lte": "<=",
}
_SAFE_NAME = re.compile(r"[^a-zA-Z0-9_]+")
_NUMBER_TYPES = frozenset({"number", "numeric", "float", "integer"})
_BOOLEAN_TYPES = frozenset({"boolean", "bool"})
_TIME_COLUMNS = frozenset({"created_at", "start_time"})
_ATTRIBUTE_COLUMNS = frozenset({"span_attribute", "span_attributes", "attribute", "attributes"})
_NESTED_TYPES = frozenset({"array", "map", "object", "json"})
# Columns whose text compares without case.
_FOLDED = frozenset({"status", "observation_type", "name", "span_name", "trace_name", "model", "provider"})
_TEXT_OPS = {
    "equals": "equals", "in": "equals", "contains": "contains", "like": "contains",
    "starts_with": "starts_with", "ends_with": "ends_with",
}
_NEGATED_OPS = {
    "not_equals": "equals", "not_in": "in", "not_contains": "contains", "not_like": "like",
}
_TAG_COLUMNS = frozenset({"saved_tags", "tags", "trace_tags"})
# A span's root flag and tags as every writer repeats them among its attributes.
ROOT_MARK_SQL = f"attributes['{ROOT_MARK}']"
TAGS_MARK_SQL = f"attributes['{TAGS_MARK}']"
# Whether the texts of a span are whole in ``span_search_index``.
PAYLOAD_SQL = "attributes['payload_encoding']"
# Filter times are whole microseconds; ``start_ns`` can be finer.
_MICROSECOND_NS = 1_000


class FilterTranslationError(ValueError):
    """Raised when a frontend filter cannot be represented safely."""


class UnknownFilterColumnError(FilterTranslationError):
    """The filter names a column this compiler does not know."""


# The server reads a bound number from here on as an integer, and refuses one
# that no integer type holds.
LARGE_NUMBER = 2.0**63


def is_large_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) >= LARGE_NUMBER


def large_number_sql(value: float, bind: Callable[[float], str]) -> str:
    """A number of a filter as a product, which the server keeps a float.
    ``bind`` returns the placeholder of a ``Float64``."""
    fraction, exponent = math.frexp(float(value))
    # Powers of two keep the number exact. They are written as floats, since
    # whole numbers would be multiplied as such, and not as ``pow``, next to
    # which a text among the values refuses the whole statement.
    steps = [62] * (exponent // 62) + [exponent % 62]
    return f"({' * '.join([bind(fraction), *(f'{2**step}.0' for step in steps)])})"


def normalize_filter_op(op: str | None) -> str | None:
    if op is None:
        return None
    return op.strip().lower().replace(" ", "_")


def _safe_name(value: str, fallback: str = "filter") -> str:
    """A parameter name made from ``value``; never empty, never led by a digit."""
    name = _SAFE_NAME.sub("_", value).strip("_").lower()[:40] or fallback
    return f"_{name}" if name[0].isdigit() else name


def _value(config: Mapping[str, Any]) -> Any:
    return config.get("filter_value", config.get("filterValue"))


def _scalar_type(value: Any) -> str:
    if isinstance(value, bool):
        return "Bool"
    if isinstance(value, int):
        return "Int64"
    if isinstance(value, float):
        return "Float64"
    return "String"


def _array_type(values: Iterable[Any]) -> str:
    numeric = all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in values
    )
    return "Array(Float64)" if numeric else "Array(String)"


def _like_pattern(op: str, value: Any) -> str:
    """The pattern of a literal text: its own ``%`` and ``_`` stay plain."""
    text = str(value)
    for special in ("\\", "%", "_"):
        text = text.replace(special, "\\" + special)
    before = "%" if op in {"contains", "ends_with"} else ""
    return f"{before}{text}{'%' if op in {'contains', 'starts_with'} else ''}"


def unmarked_sql(mark: str, scope: str) -> str:
    """The spans without ``mark``, for an arm whose spans all meet ``scope``.

    Whether there are any is asked first with a single vectorized ``count()``
    over ``scope`` (multi-threaded, granule-pruned, and LWW-fast-agg
    compatible, unlike ``SELECT span_id ... LIMIT 1`` which walks every
    segment single-threaded when none match). When the count is 0, the server
    folds the predicate to false and leaves the arm out."""
    return (
        f"(SELECT count() FROM spans WHERE {scope} AND {mark} IS NULL) > 0 "  # noqa: S608
        f"AND {mark} IS NULL"
    )


def root_arms(scope: str) -> list[str]:
    """The root spans of ``scope`` as arms for ``union_sql``: those with the
    mark, and the older ones without, whose parent is read. One test with an
    ``OR`` reads every span whole: over 9 s for 200,000 spans, where the two
    arms take 20 ms when all have the mark."""
    return [
        f"{ROOT_MARK_SQL} = '1'",
        f"{unmarked_sql(ROOT_MARK_SQL, scope)} AND parent_span_id IS NULL",
    ]


def indexed_arms(scope: str, found: Iterable[str], tests: Iterable[str]) -> list[str]:
    """The spans of ``scope`` whose texts pass, as arms for ``union_sql``.

    ``found`` are the tests over ``span_search_index`` and ``tests`` the same ones
    over ``spans``. A span that says it is indexed has its texts whole there, of
    the version that is stored, so the first arm asks the index alone: 5 ms for a
    rare text among 250,000 spans. Every other span is tested itself, as all were
    before: 11 s for those 250,000. ``scope`` may name ``project_id``,
    ``is_deleted`` and ``start_ns``, which both tables have."""
    hits = f"FROM {SEARCH_INDEX_TABLE} WHERE {' AND '.join([scope, *found])}"
    # Both ids: a span id can be of two traces. One list of pairs would compare
    # every span with every pair.
    listed = f"span_id IN (SELECT span_id {hits}) AND trace_id IN (SELECT trace_id {hits})"
    apart = f"({PAYLOAD_SQL} IS NULL OR {PAYLOAD_SQL} != '{PAYLOAD_INDEXED}')"
    return [
        f"{PAYLOAD_SQL} = '{PAYLOAD_INDEXED}' AND {listed}",
        f"(SELECT count() FROM spans WHERE {scope} AND {apart}) > 0 AND {apart} "  # noqa: S608
        f"AND {' AND '.join(f'({test})' for test in tests)}",
    ]


def union_sql(columns: str, arms: Iterable[str], tail: str = "") -> str:
    """``columns`` of the spans that meet one of ``arms``, predicates no two of
    which one span meets. ``tail``, an order with a limit, is of each arm: the
    caller orders and cuts them all together again."""
    reads = [f"SELECT {columns} FROM spans WHERE {arm}" for arm in arms]  # noqa: S608
    if tail:
        reads = [f"SELECT * FROM ({read} {tail}) AS arm_{n}" for n, read in enumerate(reads)]  # noqa: S608
    return " UNION ALL ".join(reads)


def tag_patterns(tag: str) -> list[str]:
    """``LIKE`` patterns of a ``TAGS_MARK`` text that lists ``tag``: first, or
    after another. A quote inside a tag has a backslash before it, so neither
    matches within one. Go writes U+2028 and U+2029 as escapes, Python does not."""
    text = json.dumps(tag, ensure_ascii=False)
    escaped = text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    patterns = []
    for spelled in dict.fromkeys((text, escaped)):
        plain = _like_pattern("equals", spelled)
        patterns += [f"[{plain}%", f"%,{plain}%"]
    return patterns


def _joined(conditions: list[str], word: str) -> str:
    """A balanced tree: the server refuses a chain of some hundred as nested
    too deeply."""
    if len(conditions) <= 16:
        return f" {word} ".join(conditions)
    half = len(conditions) // 2
    return f"({_joined(conditions[:half], word)}) {word} ({_joined(conditions[half:], word)})"


def _attribute_key(item: Mapping[str, Any], column: str, config: Mapping[str, Any]) -> str | None:
    """The attribute a filter names, ``None`` when it is on a column. The UI
    sends the name as ``column_id``, some callers as ``attribute_key``."""
    source = str(config.get("col_type") or config.get("colType") or "").upper()
    known_as = str(item.get("property_id") or item.get("propertyId") or "")
    if column not in _ATTRIBUTE_COLUMNS and source != "SPAN_ATTRIBUTE" and not known_as.startswith("custom_attribute:"):
        return None
    key = config.get("attribute_key") or config.get("attributeKey") or config.get("key")
    if not key and column not in _ATTRIBUTE_COLUMNS:
        key = column
    if not key:
        raise UnknownFilterColumnError("an attribute filter needs the attribute's name")
    return str(key)


def _typed(value: Any, kind: str) -> Any:
    """``value`` as the attribute type the filter names; lists by their items."""
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_typed(item, kind) for item in value]
    if value is None or kind not in _NUMBER_TYPES | _BOOLEAN_TYPES:
        return value
    if kind in _NUMBER_TYPES:
        return float(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text not in {"true", "false", "1", "0"}:
            raise ValueError("a boolean filter needs true or false")
        return text in {"true", "1"}
    return bool(value)


# Filter column -> column of ``spans``.
_COLUMNS = {
    "id": "span_id", "span_id": "span_id", "trace_id": "trace_id",
    "parent_span_id": "parent_span_id", "session_id": "session_id",
    # The server fills ``session_id`` from either writer's rows. Among the
    # attributes, where an added column is read, only the Python writer's are.
    "trace_session_id": "session_id", "user_id": "user_id",
    "end_user_id": "user_id", "name": "name", "span_name": "name",
    "trace_name": "trace_name", "status": "status", "model": "model",
    "provider": "provider", "kind": "kind", "span_kind": "kind",
    "observation_type": "observation_type",
    "service_name": "service_name", "project_version_id": "project_version_id",
    "cost": "cost_usd", "cost_usd": "cost_usd", "cost_unknown": "cost_unknown",
    "duration_ms": "duration_ms", "latency_ms": "duration_ms",
    "ttft_ms": "ttft_ms", "total_tokens": "total_tokens",
    "input_tokens": "input_tokens", "prompt_tokens": "input_tokens",
    "output_tokens": "output_tokens", "completion_tokens": "output_tokens",
    "start_ns": "start_ns", "created_at": "start_ns", "start_time": "start_ns",
    "input_length": "input_length", "output_length": "output_length",
}
_OVERFLOW_NUMBERS = frozenset({"topic_units", "capture_coverage"})
_SORT_COLUMNS = {
    "created_at": "start_ns", "start_time": "start_ns",
    "latency": "duration_ms", "latency_ms": "duration_ms",
    "duration_ms": "duration_ms", "cost": "cost_usd", "name": "name",
    "status": "status", "total_tokens": "total_tokens",
}


def native_column(column: str, prefix: str = "") -> str | None:
    """The expression over ``spans`` of a filter column, ``None`` if unknown."""
    if column in _OVERFLOW_NUMBERS:
        return f"JSONExtractFloat({read_column('attributes_extra', prefix)}, '{column}')"
    name = _COLUMNS.get(column)
    return read_column(name, prefix) if name else None


class _Phones:
    """What ``simulator_call_sql`` binds its texts with."""

    def __init__(self, compiler: TrajectDbFilterCompiler) -> None:
        self._compiler = compiler

    def __call__(self, value: Any) -> str:
        return self._compiler._param(value, "simulator")

    def many(self, values: Iterable[Any]) -> str:
        return self._compiler._param(list(values), "simulators", array=True)


class TrajectDbFilterCompiler:
    """Compile an Observe conjunction and sort specification.

    ``alias`` is the name the statement gives ``spans``. The builders use none:
    an alias alone takes the read off the columnar path.
    """

    def __init__(self, *, alias: str = "s", table_alias: str | None = None, project_id: str | None = None, project_ids: Iterable[str] | None = None, query_mode: str | None = None, project: str | None = None, eval_config_ids: Iterable[Any] | None = None, **_: Any) -> None:
        """``project`` is the predicate of the caller's projects over ``spans``,
        and ``eval_config_ids`` are all eval configs of theirs. A filter that
        reads another table needs them, and is refused without."""
        self.alias = alias if table_alias is None else table_alias
        self.prefix = f"{self.alias}." if self.alias else ""
        self.params: dict[str, Any] = {}
        self._counter = 0
        self.project_id = project_id
        self.project_ids = tuple(project_ids or ())
        self.query_mode = query_mode
        self.project = project
        self.eval_config_ids = None if eval_config_ids is None else [str(value) for value in eval_config_ids]
        # Whether a tag filter reads ``TAGS_MARK``, which older spans lack.
        self.marked_tags = False

    def _param(self, value: Any, hint: str, *, array: bool = False) -> str:
        if array:
            value = tuple(value or ())
            if any(map(is_large_number, value)) and _array_type(value) == "Array(Float64)":
                return f"[{', '.join(self._param(float(one), hint) for one in value)}]"
        elif is_large_number(value):
            return large_number_sql(value, lambda part: self._param(part, hint))
        self._counter += 1
        name = f"{_safe_name(hint)}_{self._counter}"
        self.params[name] = value
        kind = _array_type(value) if array else _scalar_type(value)
        return f"{{{name}:{kind}}}"

    def compile(self, filters: Iterable[dict[str, Any]] | None, *, strict: bool = False) -> tuple[str, dict[str, Any]]:
        """``(predicate, params)`` of the conjunction.

        A filter on an unknown column raises ``UnknownFilterColumnError``. A
        malformed value raises ``FilterTranslationError`` when ``strict``, and
        otherwise matches nothing."""
        parts: list[str] = []
        for item in filters or ():
            if not isinstance(item, dict):
                if strict:
                    raise FilterTranslationError("filter item must be an object")
                continue
            try:
                predicate = self._compile_item(item)
            except UnknownFilterColumnError:
                raise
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
        if (key := _attribute_key(item, column, config)) is not None:
            return self._compile_attribute(key, config, op, value)
        if column in _TAG_COLUMNS:
            return self._compile_tags(op, value)
        if column in {"environment", "env"}:
            return self._compare(environment_read_sql(self.prefix), op, value, "environment")
        if column == "release":
            return self._compare(release_read_sql(self.prefix), op, value, "release")
        if column in {"input_output", "input_output_search", "search"}:
            needle = self._param(str(value or ""), "search")
            return " OR ".join(
                f"positionCaseInsensitive(ifNull({self.prefix}{text}, ''), {needle}) > 0"
                for text in ("input_text", "output_text")
            )
        if column == "has_eval":
            if op not in {"equals", "not_equals"}:
                raise ValueError("a flag is either true or false")
            if self.eval_config_ids is None:
                # The eval table names no project: this would count anyone's.
                raise UnknownFilterColumnError("has_eval needs the project's eval configs")
            configs = self._param(self.eval_config_ids, "eval_configs", array=True) if self.eval_config_ids else "('')"
            judged = f"SELECT trace_id FROM {EVAL_TABLE} WHERE {EVAL_LIVE_PREDICATE} AND custom_eval_config_id IN {configs} AND trace_id != ''"
            return f"{self.prefix}trace_id {'' if _typed(value, 'bool') == (op == 'equals') else 'NOT '}IN ({judged})"
        if column in {"simulation_marked", "simulator_call"}:
            return self._compile_simulated(column, _typed(value, "bool") == (op != "not_equals"))
        if column == "eval_status":
            return self._compare(read_column("eval_status", self.prefix), op, value, "eval_status")
        if column in {"user", "user_id", "end_user_id"}:
            return self._compile_user(op, value)
        if column in {"user_id_type", "user_id_hash"}:
            return self._compile_user_detail(column, op, value)
        if column == "trace_name":
            return self._compile_trace_name(op, value)
        # Common frontend system-metric aliases arrive with a source suffix.
        expression = native_column(column, self.prefix) or native_column(
            column.removesuffix("_value"), self.prefix
        )
        if expression is None:
            raise UnknownFilterColumnError(f"unsupported filter column {column!r}")
        if column in _TIME_COLUMNS:
            return self._compile_time(expression, op, value)
        return self._compare(expression, op, value, column)

    def _compile_trace_name(self, op: str, value: Any) -> str:
        """The name a list shows for the trace: the span's own when the trace has
        none, which is every span the collector stored. Two plain tests rather
        than one ``if``, which would read every span whole."""
        given, own = f"{self.prefix}trace_name", f"{self.prefix}name"
        unnamed = f"({given} = '' OR {given} IS NULL)"
        named = self._compare(given, op, value, "trace_name")
        return f"({given} != '' AND ({named})) OR ({unnamed} AND ({self._compare(own, op, value, 'trace_name')}))"

    def _compile_simulated(self, column: str, wanted: bool) -> str:
        """Whether the span is of a simulated trace. Only some spans of one carry
        the mark, so the trace decides: by any span that has the mark, or, for a
        voice call, by its call span, which a simulator's number marks too."""
        if self.project is None:
            raise UnknownFilterColumnError(f"{column} needs a project")
        if column == "simulation_marked":
            from tracer.services.simulation_visibility import marked_row_sql

            test = marked_row_sql()
        else:
            from .trace_view_helpers import simulator_call_sql

            test = f"attributes['observation_type'] = 'conversation' AND {simulator_call_sql(_Phones(self))}"
        found = f"SELECT trace_id FROM spans WHERE {self.project} AND is_deleted = 0 AND {test} GROUP BY trace_id"
        return f"{self.prefix}trace_id {'' if wanted else 'NOT '}IN ({found})"

    def _compile_user(self, op: str, value: Any) -> str:
        """A user is named by any of the user's ids or by the name in
        ``curated_end_users``; a span holds one of the ids. Nobody is not a
        user: only ``is_null`` finds a span without one."""
        column = f"{self.prefix}user_id"
        nobody = is_no_id_sql(column)
        if op in {"is_null", "null"}:
            return nobody
        if op in {"is_not_null", "not_null"}:
            return f"NOT ({nobody})"
        negated = op in {"not_equals", "not_in", "not_contains", "not_like"}
        if op in {"equals", "in", "not_equals", "not_in"}:
            values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
            values = [str(v) for v in values if v not in (None, "")]
            asked = ids_of_users_sql(self._param(values, "user_ids", array=True))
        else:
            positive = {"not_contains": "contains", "not_like": "like"}.get(op, op)
            asked = ids_of_users_sql(None, self._compare("user_id", positive, value, "user_name"))
        if negated:
            return f"NOT ({nobody}) AND NOT ({column} IN {asked})"
        return f"{column} IN {asked}"

    def _compile_user_detail(self, detail: str, op: str, value: Any) -> str:
        """The type or the hash of a span's user, kept in ``curated_end_users``.
        As in the trace list: a user always has a type, not always a hash, and a
        negation is of a user the span has."""
        column = f"{self.prefix}user_id"
        somebody = f"NOT ({is_no_id_sql(column)})"
        if op in {"is_null", "null", "is_not_null", "not_null"}:
            wanted = op in {"is_not_null", "not_null"}
            if detail == "user_id_type":
                return somebody if wanted else is_no_id_sql(column)
            present = f"length(ifNull({detail}, '')) > 0"
            has_one = f"{column} IN {ids_of_users_sql(None, present)}"
            return has_one if wanted else f"{somebody} AND NOT ({has_one})"
        positive = _NEGATED_OPS.get(op, op)
        named = f"{column} IN {ids_of_users_sql(None, self._compare(detail, positive, value, detail))}"
        return named if positive == op else f"{somebody} AND NOT ({named})"

    def _compile_time(self, column: str, op: str, value: Any) -> str:
        """A predicate on the start of a span. Ranges are half-open, as the
        request window is, and one instant is one whole microsecond."""
        if op in {"is_null", "null"}:
            return "0 = 1"
        if op in {"is_not_null", "not_null"}:
            return "1 = 1"
        if op in {"between", "not_between"}:
            values = value if isinstance(value, (tuple, list)) else ()
            if len(values) != 2:
                raise ValueError("datetime range needs two values")
            first, end = map(datetime_to_ns, values)
        else:
            first = datetime_to_ns(value)
            end = first + _MICROSECOND_NS
        if op in {"equals", "between"}:
            low, high = self._param(first, "start_ns"), self._param(end, "end_ns")
            return f"{column} >= {low} AND {column} < {high}"
        if op in {"not_equals", "not_between"}:
            low, high = self._param(first, "start_ns"), self._param(end, "end_ns")
            return f"{column} < {low} OR {column} >= {high}"
        if op in {"greater_than", "gt"}:
            return f"{column} >= {self._param(end, 'start_ns')}"
        if op in {"greater_than_or_equal", "gte"}:
            return f"{column} >= {self._param(first, 'start_ns')}"
        if op in {"less_than", "lt"}:
            return f"{column} < {self._param(first, 'end_ns')}"
        if op in {"less_than_or_equal", "lte"}:
            return f"{column} < {self._param(end, 'end_ns')}"
        raise ValueError(f"unsupported datetime operator {op!r}")

    def _compile_attribute(self, key: str, config: Mapping[str, Any], op: str, value: Any) -> str:
        name = self._param(key, "attribute_key")
        attributes = f"{self.prefix}attributes"
        if op in {"exists", "is_not_null", "not_null"}:
            return f"mapContains({attributes}, {name})"
        if op in {"not_exists", "is_null", "null"}:
            return f"NOT mapContains({attributes}, {name})"
        expression = f"{attributes}[{name}]"
        kind = str(config.get("attribute_value_type") or config.get("attributeValueType") or config.get("filter_type") or config.get("filterType") or "").lower()
        if kind in _NESTED_TYPES:
            # Kept as JSON in ``attributes_extra``: this would find nothing.
            raise UnknownFilterColumnError(f"a filter on a {kind} attribute is not supported here")
        types = config.get("attribute_value_types") or config.get("attributeValueTypes")
        if isinstance(value, (list, tuple)) and isinstance(types, (list, tuple)) and len(types) == len(value) and any(types):
            value = [_typed(one, str(one_type or "").lower()) for one, one_type in zip(value, types, strict=True)]
        else:
            value = _typed(value, kind)
        positive = _NEGATED_OPS.get(op, op)
        if positive in _TEXT_OPS:
            return self._compare_text(expression, positive, value, key, negated=op != positive)
        return self._compare(expression, op, value, key)

    def _compile_tags(self, op: str, value: Any) -> str:
        values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
        values = tuple(str(v) for v in values if v is not None)
        if not values:
            return "0 = 1" if op not in {"not_exists", "is_null"} else "1 = 1"
        negated = op in {"not_equals", "not_in", "not_contains"}
        if self.marked_tags:
            mark, word = f"{self.prefix}{TAGS_MARK_SQL}", "NOT LIKE" if negated else "LIKE"
            patterns = [pattern for tag in values for pattern in tag_patterns(tag)]
            return _joined([f"{mark} {word} {self._param(one, 'tag')}" for one in patterns], "AND" if negated else "OR")
        placeholder = self._param(values, "tags", array=True)
        # ``has`` on an Array(String) parameter is case-insensitive in this
        # release. Compare each element directly to retain exact case.
        membership = f"arrayExists(tag -> arrayExists(wanted -> tag = wanted, {placeholder}), ifNull({self.prefix}tags, []))"
        return f"NOT {membership}" if negated else membership

    def _compare_text(self, expression: str, op: str, value: Any, hint: str, *, negated: bool = False) -> str:
        """Whether the value is (contains, ...) one of the texts, whatever their
        case; numbers and booleans compare as such. ``negated``: whether there
        is a value and it is none of them."""
        if value is None:
            raise ValueError("the filter needs a value")
        values = list(value) if isinstance(value, (list, tuple, set, frozenset)) else [value]
        found = []
        for one in values:
            if isinstance(one, str) or _TEXT_OPS[op] != "equals":
                pattern = self._param(_like_pattern(_TEXT_OPS[op], one), hint)
                found.append(f"{expression} {'NOT ' if negated else ''}ILIKE {pattern}")
            else:
                found.append(f"{expression} {'!=' if negated else '='} {self._param(one, hint)}")
        if not found:
            return f"{expression} IS NOT NULL" if negated else "0 = 1"
        return _joined(found, "AND" if negated else "OR")

    def _compare(self, expression: str, op: str, value: Any, hint: str) -> str:
        positive = _NEGATED_OPS.get(op, op)
        if positive in {"contains", "like"} or (hint in _FOLDED and positive in _TEXT_OPS):
            matched = self._compare_text(expression, positive, value, hint, negated=op != positive)
            return matched if op == positive else f"({matched}) OR {expression} IS NULL"
        if op in {"is_null", "null"}:
            return f"{expression} IS NULL"
        if op in {"is_not_null", "not_null"}:
            return f"{expression} IS NOT NULL"
        if op in {"in", "not_in"}:
            values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
            placeholder = self._param(values, hint, array=True)
            if op == "in":
                return f"{expression} IN {placeholder}"
            return f"NOT ({expression} IN {placeholder}) OR {expression} IS NULL"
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
            if op == "between":
                return f"{expression} BETWEEN {left} AND {right}"
            return f"{expression} < {left} OR {expression} > {right}"
        if value is None:
            raise ValueError("the filter needs a value")
        if op == "not_equals":
            return f"{expression} != {self._param(value, hint)} OR {expression} IS NULL"
        if op not in _OPERATOR_SQL:
            raise ValueError(f"unsupported filter operator {op!r}")
        return f"{expression} {_OPERATOR_SQL[op]} {self._param(value, hint)}"

    def sort(self, sort_params: Iterable[dict[str, Any]] | None) -> str:
        """An ``ORDER BY`` that names every row's place, so pages never overlap."""
        rendered: list[str] = []
        for item in sort_params or ():
            field = str(item.get("column_id") or item.get("columnId") or item.get("field") or "")
            column = _SORT_COLUMNS.get(field)
            if column:
                direction = str(item.get("order") or item.get("direction") or item.get("sort") or "asc").upper()
                rendered.append(f"{self.prefix}{column} {'DESC' if direction.startswith('DESC') else 'ASC'}")
        if not any(f"{self.prefix}start_ns " in part for part in rendered):
            rendered.append(f"{self.prefix}start_ns DESC")
        return ", ".join([*rendered, f"{self.prefix}span_id DESC"])

    def translate(self, filters: Iterable[dict[str, Any]] | None, *, strict: bool = False, **_: Any) -> tuple[str, dict[str, Any]]:
        return self.compile(filters, strict=strict)

    def translate_sort(self, sort_params: Iterable[dict[str, Any]] | None, *args: Any, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        return self.sort(sort_params), dict(self.params)


def compile_filters(filters: Iterable[dict[str, Any]] | None, *, alias: str = "s", strict: bool = False) -> tuple[str, dict[str, Any]]:
    compiler = TrajectDbFilterCompiler(alias=alias)
    return compiler.compile(filters, strict=strict)


def _bound_project(params: Mapping[str, Any]) -> str | None:
    if "project_ids" in params:
        return "project_id IN {project_ids:Array(String)}"
    return "project_id = {project_id:String}" if "project_id" in params else None


def span_filters(filters: Iterable[dict[str, Any]] | None, params: dict[str, Any], *, eval_config_ids: Iterable[Any] | None = None) -> str:
    """The filters over an unaliased ``spans``; their values go to ``params``,
    which holds the builder's project already."""
    predicate, values = TrajectDbFilterCompiler(alias="", project=_bound_project(params), eval_config_ids=eval_config_ids).compile(filters)
    params.update(values)
    return predicate


def span_filter_arms(filters: Iterable[dict[str, Any]] | None, params: dict[str, Any], *, scope: str, eval_config_ids: Iterable[Any] | None = None) -> list[str]:
    """``span_filters`` of the spans of ``scope`` as arms for ``union_sql``: two
    with a tag filter, since only the spans without ``TAGS_MARK`` need the slow
    read of ``tags``."""
    filters = list(filters or ())
    compiler = TrajectDbFilterCompiler(alias="", project=_bound_project(params), eval_config_ids=eval_config_ids)
    tagged = any(isinstance(item, dict) and _column_id(item) in _TAG_COLUMNS for item in filters)
    arms = [compiler.compile(filters)[0]]
    if tagged:
        compiler.marked_tags = True
        marked = compiler.compile(filters)[0]
        arms = [f"{TAGS_MARK_SQL} IS NOT NULL AND {marked}", f"{unmarked_sql(TAGS_MARK_SQL, scope)} AND {arms[0]}"]
    params.update(compiler.params)
    return arms


def span_filter_leaves(filters: Iterable[dict[str, Any]] | None, params: dict[str, Any], *, project: str | None = None, eval_config_ids: Iterable[Any] | None = None) -> list[str]:
    """``span_filters`` as one predicate per filter, for a target that meets
    each with any of its spans."""
    compiler = TrajectDbFilterCompiler(alias="", project=project or _bound_project(params), eval_config_ids=eval_config_ids)
    leaves = [compiler.compile([item])[0] for item in filters or ()]
    params.update(compiler.params)
    return leaves


FilterCompiler = TrajectDbFilterCompiler
TrajectDbFilterBuilder = TrajectDbFilterCompiler
ClickHouseFilterBuilderV2 = TrajectDbFilterCompiler


__all__ = ["ROOT_MARK_SQL", "TAGS_MARK_SQL", "ClickHouseFilterBuilderV2", "FilterCompiler", "FilterTranslationError", "TrajectDbFilterBuilder", "TrajectDbFilterCompiler", "UnknownFilterColumnError", "compile_filters", "indexed_arms", "native_column", "normalize_filter_op", "root_arms", "span_filter_arms", "span_filter_leaves", "span_filters", "tag_patterns", "union_sql", "unmarked_sql"]

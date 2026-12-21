"""Latest-state predicates for point-scoped list candidates."""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import chain, product
from typing import Any

from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder
from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
    build_literal_text_predicate,
    canonicalize_native_trace_tag_filter,
    normalize_filter_op,
)
from tracer.utils.attribute_suggestion_contract import (
    ATTRIBUTE_KEY_MAX_UTF8_BYTES,
    validate_exact_attribute_key,
)
from tracer.utils.filter_operators import (
    JSON_ARRAY_FILTER_MAX_MEMBERS,
    JSON_ARRAY_FILTER_MAX_STRING_UTF8_BYTES,
    JSON_ARRAY_FILTER_MAX_TOTAL_STRING_UTF8_BYTES,
    JSON_FILTER_SIGNED_INT_MAX,
    JSON_FILTER_SIGNED_INT_MIN,
    JSON_FILTER_UNSIGNED_INT_MAX,
    normalize_span_attribute_filter_type,
    validate_json_map_filter_value,
)
from tracer.utils.input_output_search import (
    INPUT_OUTPUT_SEARCH_COLUMN,
    validate_input_output_search,
)
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE, reserved_value_key

_MAX_ATTRIBUTE_KEY_UTF8_BYTES = ATTRIBUTE_KEY_MAX_UTF8_BYTES
_MAX_LEGACY_ASCII_BLOOM_VARIANTS = 256

# ClickHouse parses at most ``max_query_size`` bytes of a statement (262144 by
# default) and rejects the whole statement with SYNTAX_ERROR before it runs, so
# a statement that carries its filter text inline has a hard size ceiling.
_CLICKHOUSE_MAX_QUERY_SIZE_BYTES = 262_144

# Every index companion writes the whole value into the statement again, so a
# long filter value multiplies the text past that ceiling and nothing runs at
# all. Companions are pruning hints and never membership truth, so a large
# value simply declines them and keeps the authoritative comparison alone.
_MAX_INDEX_COMPANION_VALUE_UTF8_BYTES = 16 * 1024

# clickhouse-driver renders a string literal by expanding each of these to two
# characters, so every occurrence costs a byte more than the value carries.
# Counting only the backslash and the quote understates a value full of tabs or
# newlines by a third, which is exactly the escaped-text shape a size budget
# near the parser limit has to hold. Pinned against the driver's own table by
# the unit tests.
_ESCAPED_LITERAL_CHARS = "\\'\b\f\r\n\t\0\a\v"

# A seed statement carries a plan's exact comparison once and may carry the raw
# value witness a SECOND time, to discover which primary-key prefixes hold a raw
# match before the latest-state collapse reads them. Two copies parse only
# while their rendered sum leaves the rest of the statement room under the
# ceiling above: this budget admits two copies of the sum and keeps 32 KiB for
# everything around them. Past it the second copy stands down to key presence
# plus whatever index companion the value still carries (none, at this size),
# which is still a necessary condition of the same matches: the exact
# comparison is carried once regardless, and the classifier re-applies it.
# Measured on production, one IN filter with two ~100 KiB values rendered
# 428,335 bytes with both copies and was refused before it ran. The budget is
# per plan, as the companion budget is: a statement conjoining several leaves
# this large is not sized here.
_MAX_TWICE_INLINED_VALUES_RENDERED_BYTES = 112 * 1024


def _rendered_literal_bytes(value: str) -> int:
    """What one string literal costs once clickhouse-driver has escaped it."""

    expanded = sum(value.count(char) for char in _ESCAPED_LITERAL_CHARS)
    return len(value.encode()) + expanded + 2


def _values_fit_index_companion_budget(normalized_values: tuple[object, ...]) -> bool:
    """Whether these values are small enough to inline a second and third time.

    Raw bytes are the right measure here. Escaping can inflate a literal by a
    third, but this budget sits an order of magnitude below the parser limit,
    so it decides selectivity rather than whether a statement can be parsed.
    """

    return (
        sum(
            len(value.encode()) for value in normalized_values if isinstance(value, str)
        )
        <= _MAX_INDEX_COMPANION_VALUE_UTF8_BYTES
    )


def _values_fit_second_inline_budget(normalized_values: tuple[object, ...]) -> bool:
    """Whether a raw value witness over these values may be inlined twice.

    Rendered bytes are the measure here, because this budget sits next to the
    parser limit: the literal a statement carries is the escaped one.
    """

    return (
        sum(
            _rendered_literal_bytes(value)
            for value in normalized_values
            if isinstance(value, str)
        )
        <= _MAX_TWICE_INLINED_VALUES_RENDERED_BYTES
    )


@lru_cache(maxsize=256)
def _kelvin_sign_spellings(value: str) -> tuple[str, ...]:
    """Every spelling of ``value`` with any of its "k"s as U+212A KELVIN SIGN.

    Joining whole "k"-separated segments keeps each spelling one C-level pass
    instead of a Python step per character. One list request still compiles
    its filter plans hundreds to thousands of times over the same values, so
    each value's spellings are built once, not once per compile. The caller
    bounds count and bytes before asking, so an entry holds at most 256
    spellings and 16 KiB of them.
    """

    segments = value.split("k")
    return tuple(
        "".join(chain.from_iterable(zip(segments, (*letters, ""), strict=True)))
        for letters in product(("k", "\N{KELVIN SIGN}"), repeat=len(segments) - 1)
    )


def _legacy_ascii_lower_bloom_predicate(
    *,
    normalized_values: tuple[object, ...],
    params: dict[str, Any],
    index: int,
) -> str | None:
    """Return an exhaustive witness for the deployed ASCII value bloom.

    Production still has ``idx_attrs_str_values`` on ``lower()`` while public
    text equality uses ``lowerUTF8()``. For an ASCII result, Unicode simple
    lowercase has one non-ASCII inverse: U+212A KELVIN SIGN maps to ``k``.
    Enumerating every Kelvin-sign substitution therefore makes the legacy
    expression a necessary condition without changing the authoritative
    Unicode comparison. Non-ASCII values and pathological variant counts or
    sizes decline the optimization and keep the Unicode-only path.
    """

    variants: set[str] = set()
    spelling_bytes = 0
    for raw_value in normalized_values:
        if not isinstance(raw_value, str) or not raw_value.isascii():
            return None
        # Each "k" doubles the spellings, so the cap is decided by the count
        # before any is built.
        kelvin_slots = raw_value.count("k")
        if 1 << kelvin_slots > _MAX_LEGACY_ASCII_BLOOM_VARIANTS:
            return None
        # Every spelling is the whole value again, in the statement and in
        # each compile, so their bytes share the companion budget too: 256
        # spellings of a 16 KiB value were 4 MiB per compile, seconds of
        # Python per request, and a seed past the parser limit. Within it the
        # witness never writes more than one "k"-free max-length value does.
        spelling_bytes += len(raw_value) << kelvin_slots
        if spelling_bytes > _MAX_INDEX_COMPANION_VALUE_UTF8_BYTES:
            return None
        variants.update(_kelvin_sign_spellings(raw_value))
        if len(variants) > _MAX_LEGACY_ASCII_BLOOM_VARIANTS:
            return None

    placeholders: list[str] = []
    for value_index, value in enumerate(sorted(variants)):
        param = f"latest_filter_legacy_index_{index}_{value_index}"
        params[param] = value
        placeholders.append(f"%({param})s")
    if not placeholders:
        return None
    return (
        "hasAny(arrayMap(x -> lower(x), mapValues(span_attr_str)), "
        f"[{', '.join(placeholders)}])"
    )


def _validate_attribute_key(key: str) -> str:
    """Preserve the ingested UTF-8 key; callers bind it as data, not an identifier.

    Skill file-read evidence keys (and the containers that hold them) are never
    matched, grouped or aggregated on: a filter or breakdown over one would
    reveal the evidence values one comparison or label at a time.
    """

    try:
        validated = validate_exact_attribute_key(key)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc
    if reserved_value_key(validated):
        raise UnsupportedFilterShapeError(RESERVED_KEY_MESSAGE)
    return validated


def _strict_bool(value: object) -> int:
    if not isinstance(value, bool):
        raise ValueError("boolean values must be booleans")
    return int(value)


def _strict_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("text values must be strings")
    return value


def _strict_finite_number(value: object) -> float:
    if isinstance(value, bool):
        raise ValueError("number values must be finite numbers")
    try:
        normalized = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("number values must be finite numbers") from exc
    if not math.isfinite(normalized):
        raise ValueError("number values must be finite numbers")
    return normalized


_MAP_BY_TYPE: dict[str, tuple[str, Callable[[object], object]]] = {
    "text": ("span_attr_str", _strict_text),
    "string": ("span_attr_str", _strict_text),
    "number": ("span_attr_num", _strict_finite_number),
    "boolean": ("span_attr_bool", _strict_bool),
}
_JSON_ARRAY_ALLOWED_OPS = frozenset(
    {"contains", "not_contains", "is_null", "is_not_null"}
)
_JSON_MAP_ALLOWED_OPS = frozenset(
    {
        "equals",
        "not_equals",
        "contains",
        "not_contains",
        "is_null",
        "is_not_null",
    }
)
_POSITIVE_RAW_WITNESS_OPS = frozenset(
    {
        "equals",
        "in",
        "contains",
        "starts_with",
        "ends_with",
        "between",
        "greater_than",
        "greater_than_or_equal",
        "less_than",
        "less_than_or_equal",
        "is_not_null",
    }
)
_TRACE_ROOT_COLUMNS = {
    "trace_id": ("trace_id", "text", False),
    "project_id": ("project_id", "text", False),
    "session": ("trace_session_id", "text", True),
    "session_id": ("trace_session_id", "text", True),
    "trace_session_id": ("trace_session_id", "text", True),
    "name": ("name", "text", False),
    "trace_name": ("trace_name", "text", True),
    "latency": ("latency_ms", "number", True),
    "latency_ms": ("latency_ms", "number", True),
    "cost": ("cost", "number", True),
    "total_tokens": ("total_tokens", "number", True),
    "prompt_tokens": ("prompt_tokens", "number", True),
    "completion_tokens": ("completion_tokens", "number", True),
}
_SPAN_COLUMNS = {
    "id": ("id", "text", False),
    "span_id": ("id", "text", False),
    "trace_id": ("trace_id", "text", False),
    "session": ("trace_session_id", "text", True),
    "session_id": ("trace_session_id", "text", True),
    "trace_session_id": ("trace_session_id", "text", True),
    "name": ("name", "text", False),
    "span_name": ("name", "text", False),
    "trace_name": ("trace_name", "text", True),
    "service_name": ("service_name", "text", False),
    "model": ("model", "text", True),
    "provider": ("provider", "text", True),
    "status": ("status", "text", True),
    "observation_type": ("observation_type", "text", False),
    "span_kind": ("observation_type", "text", False),
    "node_type": ("observation_type", "text", False),
    "latency": ("latency_ms", "number", True),
    "latency_ms": ("latency_ms", "number", True),
    "cost": ("cost", "number", True),
    "total_tokens": ("total_tokens", "number", True),
    "prompt_tokens": ("prompt_tokens", "number", True),
    "completion_tokens": ("completion_tokens", "number", True),
}
_TRACE_ANY_SPAN_COLUMNS = {
    key: value
    for key, value in _SPAN_COLUMNS.items()
    if key
    in {
        "span_id",
        "span_name",
        "service_name",
        "model",
        "provider",
        "status",
        "observation_type",
        "span_kind",
        "node_type",
    }
}
_INTERNAL_ROOT_METRIC_TYPE = "INTERNAL_ROOT_METRIC"


class UnsupportedFilterShapeError(ValueError):
    """A bounded list cannot represent the supplied filter without guessing."""


@dataclass(frozen=True)
class LatestFilterPredicate:
    aggregates: tuple[str, ...]
    predicate: str
    seed_predicate: str
    params: dict[str, Any]
    scope: str
    # Optional raw-row predicate that is guaranteed to contain every physical
    # identity whose latest state satisfies ``predicate``.  Callers must still
    # replay those identities and apply ``predicate``; this is only a witness
    # selector, never the source of truth.
    raw_witness_predicate: str | None = None
    # Cheap typed-Map key-presence superset for graph-only candidate probes.
    # Unlike ``raw_witness_predicate`` this deliberately never compares the
    # attribute value; the latest-state classifier still applies the complete
    # value predicate before a row can become a graph point.
    raw_key_witness_predicate: str | None = None
    # Key presence AND the physical value/ngram index companions, with no
    # row-level value comparison. Population discovery only needs a temporal
    # superset, so it may prune granules through the deployed value indexes
    # without decompressing the attribute value stream. Set only where an
    # index companion exists; the latest-state classifier still applies the
    # complete value predicate before a row can become a published match.
    raw_index_witness_predicate: str | None = None
    # Stricter raw key/value witness for the optional exact-graph shortcut.
    # This is populated only when a missing Map key's physical default cannot
    # satisfy the value comparison. That keeps the witness exhaustive even if
    # equal-version rows make the classifier's independent argMax fields pick
    # existence and value from different physical rows.
    raw_graph_value_witness_predicate: str | None = None
    raw_witness_rank: int | None = None
    source_metric: str | None = None
    # ``predicate`` normally identifies one matching latest-live span. Grouped
    # trace/session reducers then require at least one such span. Attribute
    # ``is_null`` is the one inverse shape: its predicate identifies key
    # presence, and the target trace matches only when the group has none.
    exclude_group_matches: bool = False
    # Exact row comparison for ordinary CH25 seeds only AFTER full-key FINAL.
    # This is not a raw-population witness; native/grouped/structured plans
    # deliberately leave it unset. Raw acquisition metadata stays independent.
    post_final_scalar_seed_predicate: str | None = None
    # Native ``status`` equality/IN only (TH-8459): this plan's own
    # ``seed_predicate`` may join an ORDINARY CH25 span seed, where it is
    # evaluated in the post-collapse outer WHERE over the latest-state winner,
    # even though it names no indexed column. The marker only says the shape
    # is admissible; the builder admits it only for a read whose client can
    # resume it, built with ``bounded_resumable_read``. A separate marker
    # rather than ``post_final_scalar_seed_predicate`` so the emitted seed text
    # stays the base ``raw_witness_predicate or seed_predicate`` (status
    # combined with an indexed anchor is byte-identical) and no raw population,
    # discovery or collapse scope ever carries it. See
    # ``_status_post_collapse_seed_admissible``.
    post_collapse_seed_admissible: bool = False
    # What a statement that ALREADY carries this plan's exact comparison may
    # add to discover the raw population it must replay - the primary-key
    # prefixes holding a raw match. Set only where that would be a SECOND copy
    # of a value too large to inline twice under the parser limit: it is then
    # key presence plus any index companion, still a necessary condition of the
    # same matches. ``None`` means ``raw_witness_predicate``; read it through
    # ``population_witness_predicate``.
    raw_population_witness_predicate: str | None = None

    @property
    def population_witness_predicate(self) -> str | None:
        """The raw witness a statement carrying ``seed_predicate`` may add."""

        if self.raw_population_witness_predicate is not None:
            return self.raw_population_witness_predicate
        return self.raw_witness_predicate

    def grouped_match_predicate(self, row_scope: str | None = None) -> str:
        """Compile this latest-span predicate at its enclosing target grain."""

        predicate = self.predicate
        if row_scope:
            predicate = f"{row_scope} AND ({predicate})"
        comparison = "= 0" if self.exclude_group_matches else "> 0"
        return f"countIf({predicate}) {comparison}"


def _parts(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not isinstance(item, dict):
        raise UnsupportedFilterShapeError("filter must be an object")
    raw_key = item.get("column_id") if "column_id" in item else item.get("columnId")
    config = item.get("filter_config") or item.get("filterConfig") or {}
    if not isinstance(raw_key, str) or not raw_key or not isinstance(config, dict):
        raise UnsupportedFilterShapeError("filter key and config are required")
    return raw_key, config


def is_internal_trace_root_filter(item: dict[str, Any]) -> bool:
    """Whether ``item`` is the private canonical-root ``observation_type`` leaf.

    Voice-call lists and eval-task trace selection inject it with an
    unforgeable marker. ``FilterItemField`` rejects that key on requests, so the
    column type alone never turns a public leaf into a root predicate.
    """

    if not isinstance(item, dict) or item.get("_eval_task_trace_root") is not True:
        return False
    key, config = _parts(item)
    col_type = str(config.get("col_type") or config.get("colType") or "").upper()
    return col_type == _INTERNAL_ROOT_METRIC_TYPE and key == "observation_type"


TRACE_SIMULATION_EXCLUSION_FILTER = {
    "column_id": "simulation_marked",
    "filter_config": {
        "col_type": _INTERNAL_ROOT_METRIC_TYPE,
        "filter_type": "boolean",
        "filter_op": "equals",
        "filter_value": False,
    },
    "_eval_task_trace_root": True,
}

TRACE_SIMULATION_ONLY_FILTER = {
    "column_id": "simulation_marked",
    "filter_config": {
        "col_type": _INTERNAL_ROOT_METRIC_TYPE,
        "filter_type": "boolean",
        "filter_op": "equals",
        "filter_value": True,
    },
    "_eval_task_trace_root": True,
}


def is_internal_simulator_call_filter(item: dict[str, Any]) -> bool:
    """Whether ``item`` is the private Voice simulation-call filter leaf."""

    if not isinstance(item, dict) or item.get("_eval_task_trace_root") is not True:
        return False
    key, config = _parts(item)
    col_type = str(config.get("col_type") or config.get("colType") or "").upper()
    return col_type == _INTERNAL_ROOT_METRIC_TYPE and key == "simulator_call"


def is_internal_simulation_marked_filter(item: dict[str, Any]) -> bool:
    """Whether ``item`` is the private trace simulation-mark filter leaf."""

    if not isinstance(item, dict) or item.get("_eval_task_trace_root") is not True:
        return False
    key, config = _parts(item)
    col_type = str(config.get("col_type") or config.get("colType") or "").upper()
    return col_type == _INTERNAL_ROOT_METRIC_TYPE and key == "simulation_marked"


def internal_boolean_filter_value(item: dict[str, Any]) -> bool:
    """Return the boolean target value of an internal simulation filter leaf."""
    _, config = _parts(item)
    raw = config.get("filter_value", config.get("filterValue"))
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in {"true", "1", "yes"}
    return bool(raw)


def simulation_row_sql(*, mode: str) -> str:
    """Row predicate for excluding or isolating canonically marked spans (v1 tokens)."""
    from tracer.services.simulation_visibility import (
        SIMULATION_FILTER_EXCLUDE,
        SIMULATION_FILTER_ONLY,
        marked_row_sql,
        unmarked_row_sql,
    )

    if mode == SIMULATION_FILTER_EXCLUDE:
        return unmarked_row_sql(map_column="span_attr_str")
    if mode == SIMULATION_FILTER_ONLY:
        return marked_row_sql(map_column="span_attr_str")
    raise ValueError(f"Unsupported simulation_row_sql mode: {mode!r}")


def with_simulation_filter(
    where_fragment: str,
    *,
    simulation_filter: str,
    table: str | None = None,
    project_filter_sql: str | None = None,
    child_start_param: str | None = None,
) -> str:
    """Append the canonical trace-level simulation predicate to a legacy ``AND ...`` fragment.

    When ``table`` and ``project_filter_sql`` are supplied, evaluates simulation
    marks across all live spans of each trace so an unmarked root with a marked
    child matches the same trace-level semantics as bounded lists and graphs.
    """
    from tracer.services.simulation_visibility import (
        SIMULATION_FILTER_EXCLUDE,
        SIMULATION_FILTER_ONLY,
        marked_row_sql,
        unmarked_row_sql,
    )

    if simulation_filter not in (SIMULATION_FILTER_EXCLUDE, SIMULATION_FILTER_ONLY):
        return where_fragment
    if table and project_filter_sql:
        marked_sql = marked_row_sql(map_column="span_attr_str")
        time_floor = (
            f" AND start_time >= %({child_start_param})s" if child_start_param else ""
        )
        subquery = (
            f"SELECT DISTINCT trace_id FROM {table} "
            f"WHERE {project_filter_sql} AND is_deleted = 0{time_floor} "
            f"AND {marked_sql}"
        )
        if simulation_filter == SIMULATION_FILTER_EXCLUDE:
            return (
                f"{where_fragment}\n"
                f"          AND {unmarked_row_sql(map_column='span_attr_str')}\n"
                f"          AND trace_id NOT IN ({subquery})"
            )
        return f"{where_fragment}\n          AND trace_id IN ({subquery})"
    return (
        f"{where_fragment}\n          AND {simulation_row_sql(mode=simulation_filter)}"
    )


def simulation_filter_plan(mode: str, *, scope: str) -> LatestFilterPredicate:
    """Latest-state plan excluding or isolating canonically marked traces/spans.

    Never joins the request's public filter list so cursor shape, batch size,
    and seed-lane selection remain purely functions of user filters.
    """
    from tracer.services.simulation_visibility import (
        SIMULATION_FILTER_EXCLUDE,
        SIMULATION_FILTER_ONLY,
        marked_row_sql,
    )

    if mode not in (SIMULATION_FILTER_EXCLUDE, SIMULATION_FILTER_ONLY):
        raise ValueError(f"Unsupported simulation_filter_plan mode: {mode!r}")
    if scope == "any":
        marked_expr = marked_row_sql(map_column="span_attr_str")
        return LatestFilterPredicate(
            aggregates=(
                f"argMax(toUInt8({marked_expr}), _peerdb_version) "
                "AS _latest_sim_marked_value",
            ),
            predicate="_latest_sim_marked_value = 1",
            seed_predicate=marked_expr,
            params={},
            scope="any",
            exclude_group_matches=(mode == SIMULATION_FILTER_EXCLUDE),
        )
    row_expr = simulation_row_sql(mode=mode)
    alias = (
        "_latest_sim_unmarked_value"
        if mode == SIMULATION_FILTER_EXCLUDE
        else "_latest_sim_marked_value"
    )
    return LatestFilterPredicate(
        aggregates=(f"argMax(toUInt8({row_expr}), _peerdb_version) AS {alias}",),
        predicate=f"{alias} = 1",
        seed_predicate=row_expr,
        params={},
        scope=scope,
    )


def simulator_call_root_predicate() -> tuple[str, dict[str, Any]]:
    """Match a CH25 span that is a voice-call root from a simulator.

    Matches both canonical simulation marks (``fi.simulation.origin`` /
    ``fi.simulator.call_execution_id``) and configured simulator phone numbers.
    When no simulator numbers are configured, only the lightweight attribute/
    resource mark predicate is emitted (no ``raw_log`` parse and no empty ``IN ()``).
    """

    from tracer.services.clickhouse.query_builders.voice_call_list import (
        VAPI_PHONE_NUMBERS,
        simulator_call_sql,
    )
    from tracer.services.clickhouse.v2.query_builders.filters import (
        rewrite_v1_sql_to_v2,
    )
    from tracer.services.simulation_visibility import resource_mark_sql
    from tracer.services.simulator_phones import all_simulator_phone_numbers

    phones = all_simulator_phone_numbers(VAPI_PHONE_NUMBERS)
    simulator_call = simulator_call_sql(
        provider="provider",
        raw_log_json="JSONExtractRaw(span_attributes_raw, 'raw_log')",
        raw_log_text="JSONExtractString(span_attributes_raw, 'raw_log')",
        span_attr_str="span_attr_str",
        resource_marked=resource_mark_sql(schema="v1"),
        include_phone_numbers=bool(phones),
    )
    predicate = rewrite_v1_sql_to_v2(
        "(parent_span_id IS NULL OR parent_span_id = '') "
        f"AND observation_type = 'conversation' AND {simulator_call}"
    )
    params = {"simulator_phone_numbers": tuple(phones)} if phones else {}
    return predicate, params


def _normalize_value(
    config: dict[str, Any], coerce: Callable[[object], object]
) -> tuple[str, object | None]:
    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    raw = config.get("filter_value", config.get("filterValue"))
    empty_is_value = coerce is _strict_text and operation in {
        "equals",
        "not_equals",
        "in",
        "not_in",
    }
    if operation in {"is_null", "is_not_null"}:
        return operation, None
    if operation in {"in", "not_in"}:
        if not isinstance(raw, list) or not raw:
            raise UnsupportedFilterShapeError(f"{operation} requires values")
        if any(value is None or (value == "" and not empty_is_value) for value in raw):
            raise UnsupportedFilterShapeError(f"{operation} requires non-empty values")
        return operation, tuple(coerce(value) for value in raw)
    if operation in {"between", "not_between"}:
        if not isinstance(raw, list) or len(raw) != 2:
            raise UnsupportedFilterShapeError(f"{operation} requires two values")
        if any(value is None or value == "" for value in raw):
            raise UnsupportedFilterShapeError(f"{operation} requires non-empty values")
        return operation, tuple(coerce(value) for value in raw)
    if raw is None or (raw == "" and not empty_is_value):
        raise UnsupportedFilterShapeError(f"{operation} requires a value")
    return operation, coerce(raw)


def _missing_typed_map_default_can_match(
    *,
    map_column: str,
    operation: str,
    params: dict[str, Any],
    index: int,
    value_param: str | None = None,
) -> bool:
    """Return whether a missing key's Map lookup default can pass the value test.

    The latest-state classifier aggregates key existence and value separately.
    With conflicting rows tied at the maximum version, those fields can be
    sourced from different physical rows. A graph candidate may therefore add
    the raw value predicate only when the missing-key default itself cannot
    satisfy that predicate. Unknown and text-ordering shapes stay conservative.
    """

    if operation == "is_not_null":
        return False
    if map_column not in {"span_attr_str", "span_attr_num", "span_attr_bool"}:
        return True

    bound_value_param = value_param or f"latest_filter_param_{index}"
    value = params.get(bound_value_param)
    default = {"span_attr_str": "", "span_attr_num": 0.0, "span_attr_bool": False}[
        map_column
    ]
    try:
        if operation == "equals":
            return default == value
        if operation == "in":
            return default in value
        if map_column == "span_attr_str":
            # Empty equality/membership can match a missing lookup's default.
            # Other accepted text needles are non-empty; keep text ordering
            # conservative because ClickHouse decides its collation.
            return operation not in {"contains", "starts_with", "ends_with"}
        if operation == "between":
            low = params[f"{bound_value_param}_low"]
            high = params[f"{bound_value_param}_high"]
            return low <= default <= high
        if operation == "greater_than":
            return default > value
        if operation == "greater_than_or_equal":
            return default >= value
        if operation == "less_than":
            return default < value
        if operation == "less_than_or_equal":
            return default <= value
    except (KeyError, TypeError):
        return True
    return True


def _comparison(
    *,
    alias: str,
    exists_alias: str | None,
    config: dict[str, Any],
    coerce: Callable[[object], object],
    value_type: str,
    index: int,
    case_insensitive: bool = True,
) -> tuple[str, dict[str, Any]]:
    operation, value = _normalize_value(config, coerce)
    if operation == "is_null":
        return (f"NOT {exists_alias}" if exists_alias else f"{alias} IS NULL"), {}
    if operation == "is_not_null":
        return (exists_alias or f"{alias} IS NOT NULL"), {}

    lhs = alias
    if (
        case_insensitive
        and value_type == "text"
        and operation in {"equals", "not_equals", "in", "not_in"}
    ):
        lhs = f"lowerUTF8(toString({alias}))"
        if isinstance(value, tuple):
            value = tuple(str(item).lower() for item in value)
        else:
            value = str(value).lower()

    param = f"latest_filter_param_{index}"
    params: dict[str, Any] = {}
    if operation in {"equals", "not_equals", "in", "not_in"}:
        params[param] = value
        operator = {
            "equals": "=",
            "not_equals": "!=",
            "in": "IN",
            "not_in": "NOT IN",
        }[operation]
        predicate = f"{lhs} {operator} %({param})s"
    elif operation in {"contains", "not_contains", "starts_with", "ends_with"}:
        if value_type != "text":
            raise UnsupportedFilterShapeError("text operation requires text")
        params[param] = str(value)
        predicate = build_literal_text_predicate(
            alias,
            param,
            operation,
            case_insensitive=case_insensitive,
        )
    elif operation in {"between", "not_between"}:
        low_param = f"{param}_low"
        high_param = f"{param}_high"
        if not isinstance(value, tuple) or len(value) != 2:
            raise UnsupportedFilterShapeError("between requires two values")
        params[low_param], params[high_param] = value
        operator = "BETWEEN" if operation == "between" else "NOT BETWEEN"
        predicate = f"{alias} {operator} %({low_param})s AND %({high_param})s"
    else:
        operator = {
            "greater_than": ">",
            "greater_than_or_equal": ">=",
            "less_than": "<",
            "less_than_or_equal": "<=",
        }.get(operation)
        if operator is None:
            raise UnsupportedFilterShapeError(f"unsupported operation {operation!r}")
        params[param] = value
        predicate = f"{alias} {operator} %({param})s"
    if exists_alias:
        predicate = f"{exists_alias} AND {predicate}"
    return predicate, params


def _raw_uuid_seed_predicate(
    *,
    column: str,
    config: dict[str, Any],
    params: dict[str, Any],
    index: int,
) -> str | None:
    """Return an index-usable UUID equality seed without changing semantics.

    UUID-shaped identity columns are exposed to the frontend as text, so their
    latest-state classifier remains the ordinary case-insensitive text
    comparison. For canonical UUID equality/IN values, however, the raw
    identity column is an exact candidate superset and lets ClickHouse apply
    its skip indexes before reading wider columns. Invalid/non-canonical values
    and every negative or substring operation deliberately keep the generic
    text predicate.
    """

    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if operation not in {"equals", "in"}:
        return None
    param = f"latest_filter_param_{index}"
    value = params.get(param)
    values = value if isinstance(value, tuple) else (value,)
    if not values:
        return None
    try:
        canonical = tuple(str(uuid.UUID(str(item))) for item in values)
    except (AttributeError, TypeError, ValueError):
        return None
    if canonical != tuple(str(item) for item in values):
        return None
    operator = "=" if operation == "equals" else "IN"
    return f"{column} {operator} %({param})s"


def _attribute_plan(
    item: dict[str, Any],
    *,
    index: int,
    scope: str,
    group_nulls: bool = False,
    allow_negative_presence_witness: bool = False,
    project_ids: Any = None,
) -> LatestFilterPredicate:
    raw_key, config = _parts(item)
    key = _validate_attribute_key(raw_key)
    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if group_nulls and operation == "is_null":
        # Keep the ordinary row-level null plan for its safe seed/witness
        # metadata, but classify the enclosing trace by absence of the
        # corresponding positive key-presence predicate. Building that
        # predicate through the same compiler keeps scalar and structured
        # attributes on one semantic path.
        row_plan = _attribute_plan(
            item, index=index, scope=scope, project_ids=project_ids
        )
        presence_item = {
            **item,
            "filter_config": {
                **config,
                "filter_op": "is_not_null",
            },
        }
        presence_item.pop("filterConfig", None)
        presence_plan = _attribute_plan(
            presence_item,
            index=index,
            scope=scope,
            project_ids=project_ids,
        )
        if (
            row_plan.aggregates != presence_plan.aggregates
            or row_plan.params != presence_plan.params
        ):
            raise AssertionError(
                "attribute null and presence plans must share latest state"
            )
        return replace(
            row_plan,
            predicate=presence_plan.predicate,
            exclude_group_matches=True,
        )
    raw_filter_value = config.get("filter_value", config.get("filterValue"))
    filter_type = normalize_span_attribute_filter_type(
        str(config.get("filter_type") or config.get("filterType") or ""),
        raw_filter_value,
    )
    attribute_value_types = config.get(
        "attribute_value_types", config.get("attributeValueTypes")
    )
    if attribute_value_types is not None:
        return _mixed_typed_attribute_plan(
            key=key,
            config=config,
            filter_type=filter_type,
            attribute_value_types=attribute_value_types,
            index=index,
            scope=scope,
            allow_negative_presence_witness=allow_negative_presence_witness,
        )
    if filter_type == "array":
        return _json_array_attribute_plan(
            key=key,
            config=config,
            index=index,
            scope=scope,
            project_ids=project_ids,
        )
    if filter_type == "map":
        return _json_map_attribute_plan(
            key=key,
            config=config,
            index=index,
            scope=scope,
            project_ids=project_ids,
        )
    try:
        map_column, coerce = _MAP_BY_TYPE[filter_type]
    except KeyError as exc:
        raise UnsupportedFilterShapeError("unsupported attribute type") from exc
    exists_alias = f"latest_attr_exists_{index}"
    value_alias = f"latest_attr_value_{index}"
    key_param = f"latest_filter_key_{index}"
    bound_key = f"%({key_param})s"
    predicate, params = _comparison(
        alias=value_alias,
        exists_alias=exists_alias,
        config=config,
        coerce=coerce,
        value_type="text" if filter_type in {"text", "string"} else filter_type,
        index=index,
    )

    seed_predicate, seed_params = _comparison(
        alias=f"{map_column}[{bound_key}]",
        exists_alias=f"mapContains({map_column}, {bound_key})",
        config=config,
        coerce=coerce,
        value_type="text" if filter_type in {"text", "string"} else filter_type,
        index=index,
    )
    if seed_params != params:
        raise AssertionError("latest and seed predicates must share bound values")
    # Preserve the semantic raw-row comparison before adding optional physical
    # index companions. Public text equality remains ``lowerUTF8()``. The
    # deployed string-value bloom uses ASCII-only ``lower()``, so it may only
    # join an exhaustive witness through the Unicode-safe variant helper below.
    params[key_param] = key
    index_hint_predicate = None
    if map_column in {"span_attr_str", "span_attr_num"} and operation in {
        "equals",
        "in",
    }:
        bound_value = params[f"latest_filter_param_{index}"]
        normalized_values = (
            bound_value if isinstance(bound_value, tuple) else (bound_value,)
        )
        # Keep the exact key/value comparison as the semantic predicate and add
        # an implied expression solely so ClickHouse can prune value-absent
        # parts on clusters that carry the expression-identical UTF-8 index.
        indexed_values = (
            "arrayMap(x -> lowerUTF8(x), mapValues(span_attr_str))"
            if map_column == "span_attr_str"
            else "mapValues(span_attr_num)"
        )
        if not _values_fit_index_companion_budget(normalized_values):
            index_predicate = None
        elif operation == "equals":
            index_predicate = f"has({indexed_values}, %(latest_filter_param_{index})s)"
        else:
            placeholders = []
            for value_index, item_value in enumerate(normalized_values):
                index_param = f"latest_filter_index_{index}_{value_index}"
                params[index_param] = item_value
                placeholders.append(f"%({index_param})s")
            index_predicate = f"hasAny({indexed_values}, [{', '.join(placeholders)}])"
        if index_predicate is not None and map_column == "span_attr_str":
            legacy_predicate = _legacy_ascii_lower_bloom_predicate(
                normalized_values=normalized_values,
                params=params,
                index=index,
            )
            if legacy_predicate:
                # Keep the UTF-8 predicate as the public semantic contract.
                # The legacy companion is only a redundant exhaustive witness
                # for the deployed ASCII-value bloom.
                index_predicate = f"({index_predicate}) AND ({legacy_predicate})"
        # The complete typed key/value comparison already implies these
        # index companions. Keep them available for safe raw index pruning,
        # but do not re-evaluate/lower every Map value on each surviving row
        # (especially after FINAL, where mutable skip indexes are disabled).
        # indexHint is not membership truth; the exact comparison remains.
        index_hint_predicate = index_predicate
        if index_predicate is not None:
            seed_predicate = f"({seed_predicate}) AND indexHint({index_predicate})"

    key_witness_predicate = (
        f"(indexHint(has(mapKeys({map_column}), {bound_key})) AND "
        f"has({map_column}.keys, {bound_key}))"
    )
    # Scalar value negatives require this typed Map key in _comparison too.
    # Opt in only for ordinary explicit span attributes: grouped absence and
    # native aliases retain their existing acquisition contract. This witness
    # never compares a negative value or prunes versions from latest replay.
    negative_presence_witness = allow_negative_presence_witness and operation in {
        "not_equals",
        "not_in",
        "not_contains",
        "not_between",
    }
    raw_key_witness_predicate = (
        key_witness_predicate
        if operation in _POSITIVE_RAW_WITNESS_OPS or negative_presence_witness
        else None
    )
    raw_witness_predicate = key_witness_predicate if negative_presence_witness else None
    # The companions above are already implied by the complete comparison, so
    # pairing them with key presence alone stays an exhaustive superset while
    # reading only the Map key stream.
    raw_index_witness_predicate = (
        f"({key_witness_predicate}) AND indexHint({index_hint_predicate})"
        if index_hint_predicate is not None and raw_key_witness_predicate
        else None
    )
    raw_graph_value_witness_predicate = None
    raw_population_witness_predicate = None
    if operation in _POSITIVE_RAW_WITNESS_OPS:
        raw_witness_predicate = key_witness_predicate
        if operation in {"equals", "in"}:
            # Positive scalar equality is safe to apply to raw physical rows:
            # every latest-live match necessarily has one physical live row
            # with the same key/value. The latest-state classifier remains the
            # source of truth and removes stale versions and tombstones.
            exhaustive_value_predicate = seed_predicate
            raw_witness_predicate = (
                f"({key_witness_predicate}) AND ({exhaustive_value_predicate})"
            )
            # A seed already carrying that comparison may repeat this witness
            # for prefix discovery only while the value fits twice under the
            # parser limit; past that, discovery keeps key presence and any
            # index companion, and the single exact copy decides the rows.
            bound_value = params[f"latest_filter_param_{index}"]
            if not _values_fit_second_inline_budget(
                bound_value if isinstance(bound_value, tuple) else (bound_value,)
            ):
                raw_population_witness_predicate = (
                    raw_index_witness_predicate or raw_key_witness_predicate
                )
        if not _missing_typed_map_default_can_match(
            map_column=map_column,
            operation=operation,
            params=params,
            index=index,
        ):
            exhaustive_value_predicate = seed_predicate
            raw_graph_value_witness_predicate = (
                f"({key_witness_predicate}) AND ({exhaustive_value_predicate})"
            )
    return LatestFilterPredicate(
        aggregates=(
            f"argMax(mapContains({map_column}, {bound_key}), _peerdb_version) AS {exists_alias}",
            f"argMax({map_column}[{bound_key}], _peerdb_version) AS {value_alias}",
        ),
        predicate=predicate,
        seed_predicate=seed_predicate,
        params=params,
        scope=scope,
        raw_witness_predicate=raw_witness_predicate,
        raw_key_witness_predicate=raw_key_witness_predicate,
        raw_index_witness_predicate=raw_index_witness_predicate,
        raw_graph_value_witness_predicate=raw_graph_value_witness_predicate,
        raw_witness_rank=(
            {"equals": 0, "in": 0}.get(operation, 10)
            if operation in _POSITIVE_RAW_WITNESS_OPS or negative_presence_witness
            else None
        ),
        raw_population_witness_predicate=raw_population_witness_predicate,
    )


def _mixed_typed_attribute_plan(
    *,
    key: str,
    config: dict[str, Any],
    filter_type: str,
    attribute_value_types: object,
    index: int,
    scope: str,
    allow_negative_presence_witness: bool = False,
) -> LatestFilterPredicate:
    """Preserve picker storage provenance in bounded latest-state reads."""

    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    raw_values = config.get("filter_value", config.get("filterValue"))
    if operation not in {"in", "not_in"}:
        raise UnsupportedFilterShapeError(
            "attribute_value_types is only supported for in/not_in filters"
        )
    if (
        not isinstance(raw_values, list)
        or not raw_values
        or not isinstance(attribute_value_types, list)
        or len(attribute_value_types) != len(raw_values)
    ):
        raise UnsupportedFilterShapeError(
            "attribute_value_types must align one-for-one with filter_value"
        )

    fallback_storage_type = {
        "text": "string",
        "string": "string",
        "number": "number",
        "boolean": "boolean",
    }.get(filter_type)
    if fallback_storage_type is None:
        raise UnsupportedFilterShapeError(
            "mixed typed attributes require text, number, or boolean values"
        )

    grouped_values: dict[str, list[object]] = {}
    for raw_value, selected_type in zip(raw_values, attribute_value_types, strict=True):
        storage_type = selected_type or fallback_storage_type
        if storage_type not in {"string", "number", "boolean"}:
            raise UnsupportedFilterShapeError(
                "attribute value type must be string, number, or boolean"
            )
        if raw_value is None or (raw_value == "" and storage_type != "string"):
            raise UnsupportedFilterShapeError(f"{operation} requires non-empty values")
        grouped_values.setdefault(storage_type, []).append(raw_value)

    key_param = f"latest_filter_key_{index}"
    bound_key = f"%({key_param})s"
    params: dict[str, Any] = {key_param: key}
    aggregates: list[str] = []
    latest_exists: list[str] = []
    latest_matches: list[str] = []
    seed_exists: list[str] = []
    seed_matches: list[str] = []
    key_witnesses: list[str] = []
    typed_raw_witnesses: list[str] = []
    typed_index_witnesses: list[str] = []
    typed_graph_witnesses: list[str] = []
    storage_metadata: dict[str, tuple[str, Callable[[object], object], bool]] = {
        "string": ("span_attr_str", _strict_text, True),
        "number": ("span_attr_num", _strict_finite_number, False),
        "boolean": ("span_attr_bool", _strict_bool, False),
    }

    for storage_type in ("string", "number", "boolean"):
        values = grouped_values.get(storage_type)
        if not values:
            continue
        map_column, coerce, case_insensitive = storage_metadata[storage_type]
        try:
            normalized_values = tuple(coerce(value) for value in values)
        except (TypeError, ValueError, OverflowError) as exc:
            raise UnsupportedFilterShapeError(str(exc)) from exc
        if case_insensitive:
            normalized_values = tuple(value.lower() for value in normalized_values)

        suffix = f"{index}_{storage_type}"
        exists_alias = f"latest_attr_exists_{suffix}"
        value_alias = f"latest_attr_value_{suffix}"
        value_param = f"latest_filter_param_{suffix}"
        params[value_param] = normalized_values
        aggregates.extend(
            (
                f"argMax(mapContains({map_column}, {bound_key}), _peerdb_version) AS {exists_alias}",
                f"argMax({map_column}[{bound_key}], _peerdb_version) AS {value_alias}",
            )
        )

        latest_lhs = (
            f"lowerUTF8(toString({value_alias}))" if case_insensitive else value_alias
        )
        seed_value = f"{map_column}[{bound_key}]"
        seed_lhs = (
            f"lowerUTF8(toString({seed_value}))" if case_insensitive else seed_value
        )
        latest_exists.append(exists_alias)
        latest_matches.append(f"({exists_alias} AND {latest_lhs} IN %({value_param})s)")
        map_exists = f"mapContains({map_column}, {bound_key})"
        seed_exists.append(map_exists)
        seed_matches.append(f"({map_exists} AND {seed_lhs} IN %({value_param})s)")
        key_witnesses.append(
            f"(indexHint(has(mapKeys({map_column}), {bound_key})) "
            f"AND has({map_column}.keys, {bound_key}))"
        )
        typed_witness = f"(({key_witnesses[-1]}) AND ({seed_matches[-1]}))"
        index_predicate = None
        if (
            operation == "in"
            and storage_type in {"string", "number"}
            and _values_fit_index_companion_budget(normalized_values)
        ):
            # Picker provenance changes parameter names, not the scalar IN
            # implication. Keep exact membership authoritative; these implied
            # hints only expose existing value indexes to raw acquisition.
            indexed_values = (
                "arrayMap(x -> lowerUTF8(x), mapValues(span_attr_str))"
                if case_insensitive
                else "mapValues(span_attr_num)"
            )
            placeholders = []
            for value_index, value in enumerate(normalized_values):
                index_param = f"latest_filter_index_{suffix}_{value_index}"
                params[index_param] = value
                placeholders.append(f"%({index_param})s")
            index_predicate = f"hasAny({indexed_values}, [{', '.join(placeholders)}])"
            if case_insensitive:
                legacy = _legacy_ascii_lower_bloom_predicate(
                    normalized_values=normalized_values,
                    params=params,
                    index=index,
                )
                if legacy:
                    index_predicate = f"({index_predicate}) AND ({legacy})"
            typed_witness = f"({typed_witness}) AND indexHint({index_predicate})"
        typed_raw_witnesses.append(typed_witness)
        # Population discovery only locates an interval, so each storage
        # branch contributes key presence plus its index companion. A branch
        # with no value index (Boolean, long strings) keeps key presence
        # alone, which is still an exhaustive superset of that branch.
        typed_index_witnesses.append(
            f"({key_witnesses[-1]}) AND indexHint({index_predicate})"
            if index_predicate is not None
            else key_witnesses[-1]
        )
        if operation == "in":
            typed_graph_witnesses.append(
                key_witnesses[-1]
                if _missing_typed_map_default_can_match(
                    map_column=map_column,
                    operation=operation,
                    params=params,
                    index=index,
                    value_param=value_param,
                )
                else typed_raw_witnesses[-1]
            )

    if not latest_matches:
        raise UnsupportedFilterShapeError(
            "mixed typed attribute filter has no selected values"
        )

    latest_positive = " OR ".join(latest_matches)
    seed_positive = " OR ".join(seed_matches)
    if operation == "in":
        predicate = f"({latest_positive})"
        seed_predicate = f"({seed_positive})"
        # Keep the exact typed key/value comparison while also carrying the
        # deployed Map-key bloom witness.  Without this companion, a typed
        # filter with one selected storage type was treated as unindexed and
        # the public span cursor seeded every row (`WHERE 1 = 1`) before
        # classification.  The witness is a redundant positive superset, so it
        # changes only physical pruning and never the filter's Unicode/value
        # semantics.
        raw_witness_predicate = f"({' OR '.join(typed_raw_witnesses)})"
        raw_key_witness_predicate = f"({' OR '.join(key_witnesses)})"
        raw_index_witness_predicate = f"({' OR '.join(typed_index_witnesses)})"
        # The picker adds storage provenance and suffixed parameters, but its
        # positive membership semantics are otherwise identical to scalar IN.
        # Narrow each storage branch by value unless a missing Map key's
        # physical default (empty text, numeric zero or false) could satisfy it.
        # Unsafe branches retain key presence, so a mixed picker stays exhaustive
        # without forcing every safe long-string branch back to key-only.
        raw_graph_value_witness_predicate = f"({' OR '.join(typed_graph_witnesses)})"
        raw_witness_rank = 0
        # Same rule as the scalar plan: the raw value witness may be inlined a
        # second time for prefix discovery only while every selected value
        # fits twice under the parser limit. Past that, discovery keeps each
        # branch's key presence and index companion (already what the
        # population probe carries) and the single exact copy decides.
        raw_population_witness_predicate = (
            None
            if _values_fit_second_inline_budget(
                tuple(
                    value
                    for values in grouped_values.values()
                    for value in values
                    if isinstance(value, str)
                )
            )
            else raw_index_witness_predicate
        )
    else:
        predicate = f"(({' OR '.join(latest_exists)}) AND NOT ({latest_positive}))"
        seed_predicate = f"(({' OR '.join(seed_exists)}) AND NOT ({seed_positive}))"
        # NOT IN requires at least one selected typed domain, then excludes
        # every selected positive on the latest row. Only the union of domain
        # keys is necessary on raw rows; absence/value truth stays in replay.
        raw_key_witness_predicate = (
            f"({' OR '.join(key_witnesses)})"
            if allow_negative_presence_witness
            else None
        )
        raw_witness_predicate = raw_key_witness_predicate
        # The negative witness is already key-only; no companion can be
        # cheaper, and a positive value index cannot witness an exclusion.
        raw_index_witness_predicate = None
        raw_graph_value_witness_predicate = None
        raw_witness_rank = 10 if allow_negative_presence_witness else None
        raw_population_witness_predicate = None

    return LatestFilterPredicate(
        aggregates=tuple(aggregates),
        predicate=predicate,
        seed_predicate=seed_predicate,
        params=params,
        scope=scope,
        raw_witness_predicate=raw_witness_predicate,
        raw_key_witness_predicate=raw_key_witness_predicate,
        raw_index_witness_predicate=raw_index_witness_predicate,
        raw_graph_value_witness_predicate=raw_graph_value_witness_predicate,
        raw_witness_rank=raw_witness_rank,
        raw_population_witness_predicate=raw_population_witness_predicate,
    )


def _normalize_json_array_values(
    config: dict[str, Any],
) -> tuple[str, tuple[tuple[str, object], ...]]:
    """Validate the canonical JSON-array membership shape.

    The public contract represents selected array members as a non-empty list.
    Only JSON scalar members have a stable, type-aware ClickHouse comparison.
    Nested selected objects/arrays are rejected rather than compared by their
    serialization order.
    """

    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if operation not in _JSON_ARRAY_ALLOWED_OPS:
        raise UnsupportedFilterShapeError(
            f"unsupported JSON array operation {operation!r}"
        )
    if operation in {"is_null", "is_not_null"}:
        return operation, ()

    raw_values = config.get("filter_value", config.get("filterValue"))
    if not isinstance(raw_values, list) or not raw_values:
        raise UnsupportedFilterShapeError(
            f"{operation} requires a non-empty list of JSON scalar values"
        )
    if len(raw_values) > JSON_ARRAY_FILTER_MAX_MEMBERS:
        raise UnsupportedFilterShapeError(
            f"JSON array filters support at most {JSON_ARRAY_FILTER_MAX_MEMBERS} values"
        )

    normalized: list[tuple[str, object]] = []
    total_string_bytes = 0
    for value in raw_values:
        if value is None or value == "":
            raise UnsupportedFilterShapeError(
                f"{operation} requires non-empty JSON scalar values"
            )
        if isinstance(value, str):
            value_bytes = len(value.encode("utf-8"))
            if value_bytes > JSON_ARRAY_FILTER_MAX_STRING_UTF8_BYTES:
                raise UnsupportedFilterShapeError(
                    "JSON array string member exceeds the UTF-8 byte limit"
                )
            total_string_bytes += value_bytes
            if total_string_bytes > JSON_ARRAY_FILTER_MAX_TOTAL_STRING_UTF8_BYTES:
                raise UnsupportedFilterShapeError(
                    "JSON array string members exceed the request byte limit"
                )
            normalized.append(("string", value))
        elif isinstance(value, bool):
            normalized.append(("boolean", int(value)))
        elif isinstance(value, int):
            if JSON_FILTER_SIGNED_INT_MIN <= value <= JSON_FILTER_SIGNED_INT_MAX:
                normalized.append(("integer", value))
            elif 0 <= value <= JSON_FILTER_UNSIGNED_INT_MAX:
                normalized.append(("unsigned_integer", value))
            else:
                raise UnsupportedFilterShapeError(
                    "JSON array integers must fit Int64 or UInt64"
                )
            # JavaScript's JSON.parse intentionally has one Number type, so a
            # picker cannot preserve whether the source literal was ``1`` or
            # ``1.0``.  For exactly representable integers, match the CH25
            # Double representation as well.  Large integers remain integer-
            # only so the >2^53 precision guarantee is unchanged.
            if abs(value) <= (1 << 53):
                normalized.append(("number", float(value)))
        elif isinstance(value, float):
            try:
                number = _strict_finite_number(value)
            except ValueError as exc:
                raise UnsupportedFilterShapeError(
                    "JSON array numbers must be finite"
                ) from exc
            normalized.append(("number", number))
        else:
            raise UnsupportedFilterShapeError(
                "nested JSON filter values are not supported"
            )
    return operation, tuple(normalized)


def _json_array_membership_predicate(
    *,
    array_expression: str,
    values: tuple[tuple[str, object], ...],
    operation: str,
    index: int,
) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {}
    grouped_values: dict[str, list[object]] = {
        "string": [],
        "boolean": [],
        "integer": [],
        "unsigned_integer": [],
        "number": [],
    }
    for value_type, value in values:
        if value not in grouped_values[value_type]:
            grouped_values[value_type].append(value)

    item_alias = f"latest_json_item_{index}"
    item_type = f"toString(JSONType({item_alias}))"
    clauses: list[str] = []
    for value_type, members in grouped_values.items():
        if not members:
            continue
        param = f"latest_filter_json_{index}_{value_type}"
        params[param] = tuple(members)
        if value_type == "string":
            comparison = (
                f"{item_type} = 'String' "
                f"AND JSONExtractString({item_alias}) IN %({param})s"
            )
        elif value_type == "boolean":
            comparison = (
                f"{item_type} = 'Bool' AND JSONExtractBool({item_alias}) IN %({param})s"
            )
        elif value_type == "integer":
            comparison = (
                f"{item_type} = 'Int64' AND JSONExtractInt({item_alias}) IN %({param})s"
            )
        elif value_type == "unsigned_integer":
            comparison = (
                f"{item_type} = 'UInt64' "
                f"AND JSONExtractUInt({item_alias}) IN %({param})s"
            )
        elif value_type == "number":
            comparison = (
                f"{item_type} = 'Double' "
                f"AND JSONExtractFloat({item_alias}) IN %({param})s"
            )
        else:  # pragma: no cover - guarded by _normalize_json_array_values
            raise AssertionError(f"unsupported JSON scalar type {value_type!r}")
        clauses.append(f"({comparison})")

    membership = (
        f"arrayExists({item_alias} -> ({' OR '.join(clauses)}), {array_expression})"
    )

    if operation == "contains":
        return membership, params
    if operation == "not_contains":
        return f"NOT ({membership})", params
    raise AssertionError(f"membership predicate received {operation!r}")


def _refuse_promoted_json_attribute(key: str, *, project_ids: Any = None) -> None:
    """A JSON-overflow filter on a promoted content key (or a sentinel) has
    no logical SQL: on items_v1 rows the value lives in trajectory items.

    Refuse while the store is readable and the filter's project scope can
    hold compacted rows, instead of silently missing rows. A scope whose
    projects have no stored items keeps the stored JSON, which is exact
    there. A missing or empty scope is treated as compacted and refuses."""
    from tracer.services.clickhouse.v2.trajectory_sql import (
        refuse_promoted_attribute_sql,
        scope_project_ids,
    )

    refuse_promoted_attribute_sql(
        key,
        surface="json_attribute_filter",
        project_ids=scope_project_ids(project_ids),
    )


def _json_array_attribute_plan(
    *,
    key: str,
    config: dict[str, Any],
    index: int,
    scope: str,
    project_ids: Any = None,
) -> LatestFilterPredicate:
    """Compile a latest-state array membership predicate over JSON overflow."""

    _refuse_promoted_json_attribute(key, project_ids=project_ids)
    operation, values = _normalize_json_array_values(config)
    exists_alias = f"latest_json_array_exists_{index}"
    value_alias = f"latest_json_array_value_{index}"
    key_param = f"latest_filter_key_{index}"
    bound_key = f"%({key_param})s"
    source_exists = (
        f"JSONHas(span_attributes_raw, {bound_key}) "
        f"AND toString(JSONType(span_attributes_raw, {bound_key})) = 'Array'"
    )
    source_value = f"JSONExtractArrayRaw(span_attributes_raw, {bound_key})"
    params: dict[str, Any] = {key_param: key}
    # Structured overflow has no skip index. Keep the ordered seed on the
    # project/date primary key and parse JSON only while replaying its bounded
    # candidate identities against latest state.
    seed_predicate = "1 = 1"

    if operation == "is_null":
        predicate = f"NOT {exists_alias}"
    elif operation == "is_not_null":
        predicate = exists_alias
    else:
        predicate_membership, predicate_params = _json_array_membership_predicate(
            array_expression=value_alias,
            values=values,
            operation=operation,
            index=index,
        )
        params.update(predicate_params)
        predicate = f"{exists_alias} AND {predicate_membership}"

    return LatestFilterPredicate(
        aggregates=(
            f"argMax(({source_exists}), _peerdb_version) AS {exists_alias}",
            f"argMax({source_value}, _peerdb_version) AS {value_alias}",
        ),
        predicate=predicate,
        seed_predicate=seed_predicate,
        params=params,
        scope=scope,
    )


def _json_map_scalar_variants(value: object) -> tuple[tuple[str, object], ...]:
    """Return type-aware ClickHouse JSON comparisons for one scalar."""

    if isinstance(value, str):
        return (("string", value),)
    if isinstance(value, bool):
        return (("boolean", int(value)),)
    if isinstance(value, int):
        if JSON_FILTER_SIGNED_INT_MIN <= value <= JSON_FILTER_SIGNED_INT_MAX:
            variants: list[tuple[str, object]] = [("integer", value)]
        elif 0 <= value <= JSON_FILTER_UNSIGNED_INT_MAX:
            variants = [("unsigned_integer", value)]
        else:  # pragma: no cover - shared validator rejects this first
            raise UnsupportedFilterShapeError(
                "JSON map integers must fit Int64 or UInt64"
            )
        # Browser JSON has a single Number representation.  Match an exactly
        # representable integral Double as well, mirroring array membership.
        if abs(value) <= (1 << 53):
            variants.append(("number", float(value)))
        return tuple(variants)
    if isinstance(value, float):
        return (("number", value),)
    raise UnsupportedFilterShapeError("JSON map members must be JSON scalars")


def _json_map_member_predicate(
    *,
    object_expression: str,
    member_key: str,
    member_value: object,
    index: int,
    member_index: int,
) -> tuple[str, dict[str, Any]]:
    """Compile one bound, type-aware direct member equality predicate."""

    key_param = f"latest_filter_map_key_{index}_{member_index}"
    bound_key = f"%({key_param})s"
    params: dict[str, Any] = {key_param: member_key}
    member_type = f"toString(JSONType({object_expression}, {bound_key}))"
    comparisons: list[str] = []
    for value_type, normalized_value in _json_map_scalar_variants(member_value):
        value_param = f"latest_filter_map_value_{index}_{member_index}_{value_type}"
        params[value_param] = normalized_value
        bound_value = f"%({value_param})s"
        if value_type == "string":
            extraction = f"JSONExtractString({object_expression}, {bound_key})"
            json_type = "String"
        elif value_type == "boolean":
            extraction = f"JSONExtractBool({object_expression}, {bound_key})"
            json_type = "Bool"
        elif value_type == "integer":
            extraction = f"JSONExtractInt({object_expression}, {bound_key})"
            json_type = "Int64"
        elif value_type == "unsigned_integer":
            extraction = f"JSONExtractUInt({object_expression}, {bound_key})"
            json_type = "UInt64"
        elif value_type == "number":
            extraction = f"JSONExtractFloat({object_expression}, {bound_key})"
            json_type = "Double"
        else:  # pragma: no cover - guarded above
            raise AssertionError(f"unsupported JSON scalar type {value_type!r}")
        comparisons.append(
            f"({member_type} = '{json_type}' AND {extraction} = {bound_value})"
        )

    return (
        f"JSONHas({object_expression}, {bound_key}) AND ({' OR '.join(comparisons)})",
        params,
    )


def _normalize_json_map_values(
    config: dict[str, Any],
) -> tuple[str, dict[str, object]]:
    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if operation not in _JSON_MAP_ALLOWED_OPS:
        raise UnsupportedFilterShapeError(
            f"unsupported JSON map operation {operation!r}"
        )
    if operation in {"is_null", "is_not_null"}:
        return operation, {}
    raw_value = config.get("filter_value", config.get("filterValue"))
    try:
        normalized = validate_json_map_filter_value(raw_value)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc
    return operation, normalized


def _json_map_attribute_plan(
    *,
    key: str,
    config: dict[str, Any],
    index: int,
    scope: str,
    project_ids: Any = None,
) -> LatestFilterPredicate:
    """Compile bounded flat-object semantics over the JSON overflow column.

    ``contains`` means that every supplied direct member exists and equals its
    supplied type-aware scalar. ``equals`` additionally requires the stored
    object to have exactly that many direct members.  Negative operations are
    complements within the object-typed domain, matching scalar/array filter
    behaviour where a missing or differently typed attribute is not a match.
    """

    _refuse_promoted_json_attribute(key, project_ids=project_ids)
    operation, members = _normalize_json_map_values(config)
    exists_alias = f"latest_json_map_exists_{index}"
    value_alias = f"latest_json_map_value_{index}"
    key_param = f"latest_filter_key_{index}"
    bound_key = f"%({key_param})s"
    source_exists = (
        f"JSONHas(span_attributes_raw, {bound_key}) "
        f"AND toString(JSONType(span_attributes_raw, {bound_key})) = 'Object'"
    )
    source_value = f"JSONExtractRaw(span_attributes_raw, {bound_key})"
    params: dict[str, Any] = {key_param: key}

    # The JSON overflow has no matching skip index.  Never parse it in the
    # ordered seed scan; parsing is limited to latest-state candidate replay.
    seed_predicate = "1 = 1"
    if operation == "is_null":
        predicate = f"NOT {exists_alias}"
    elif operation == "is_not_null":
        predicate = exists_alias
    else:
        member_predicates: list[str] = []
        for member_index, (member_key, member_value) in enumerate(members.items()):
            member_predicate, member_params = _json_map_member_predicate(
                object_expression=value_alias,
                member_key=member_key,
                member_value=member_value,
                index=index,
                member_index=member_index,
            )
            member_predicates.append(f"({member_predicate})")
            params.update(member_params)
        containment = " AND ".join(member_predicates)
        exact = f"JSONLength({value_alias}) = {len(members)} AND {containment}"
        core = exact if operation in {"equals", "not_equals"} else containment
        if operation in {"not_equals", "not_contains"}:
            core = f"NOT ({core})"
        predicate = f"{exists_alias} AND ({core})"

    return LatestFilterPredicate(
        aggregates=(
            f"argMax(({source_exists}), _peerdb_version) AS {exists_alias}",
            f"argMax({source_value}, _peerdb_version) AS {value_alias}",
        ),
        predicate=predicate,
        seed_predicate=seed_predicate,
        params=params,
        scope=scope,
    )


def compile_span_attribute_row_predicate(
    item: dict[str, Any], *, index: int = 0, project_ids: Any = None
) -> tuple[str, dict[str, Any]]:
    """Compile one canonical span-attribute filter for a physical span row.

    List queries use :class:`LatestFilterPredicate` to replay candidate
    identities through ``argMax``. Dashboard aggregates already operate on a
    finite physical-row input, so they need the same type-aware semantics on
    that row rather than aggregate aliases. Keeping this compiler beside the
    latest-state compiler prevents text/number/bool and overflow JSON filters
    from drifting between the two API surfaces.

    ``project_ids`` is the caller's project scope (one id or several). A JSON
    filter on a promoted content key refuses only when that scope can hold
    compacted rows; without a scope it refuses whenever the store is readable.
    """

    key, config = _parts(item)
    key = _validate_attribute_key(key)
    raw_value = config.get("filter_value", config.get("filterValue"))
    filter_type = normalize_span_attribute_filter_type(
        str(config.get("filter_type") or config.get("filterType") or ""),
        raw_value,
    )

    if filter_type not in {"array", "map"}:
        plan = _attribute_plan(item, index=index, scope="span", project_ids=project_ids)
        return plan.seed_predicate, dict(plan.params)

    _refuse_promoted_json_attribute(key, project_ids=project_ids)
    key_param = f"latest_filter_key_{index}"
    bound_key = f"%({key_param})s"
    source_exists = (
        f"JSONHas(span_attributes_raw, {bound_key}) "
        f"AND toString(JSONType(span_attributes_raw, {bound_key})) = "
        f"'{('Array' if filter_type == 'array' else 'Object')}'"
    )
    params: dict[str, Any] = {key_param: key}

    if filter_type == "array":
        operation, values = _normalize_json_array_values(config)
        if operation == "is_null":
            return f"NOT ({source_exists})", params
        if operation == "is_not_null":
            return source_exists, params
        membership, membership_params = _json_array_membership_predicate(
            array_expression=f"JSONExtractArrayRaw(span_attributes_raw, {bound_key})",
            values=values,
            operation=operation,
            index=index,
        )
        params.update(membership_params)
        return f"({source_exists}) AND ({membership})", params

    operation, members = _normalize_json_map_values(config)
    if operation == "is_null":
        return f"NOT ({source_exists})", params
    if operation == "is_not_null":
        return source_exists, params

    object_expression = f"JSONExtractRaw(span_attributes_raw, {bound_key})"
    member_predicates: list[str] = []
    for member_index, (member_key, member_value) in enumerate(members.items()):
        member_predicate, member_params = _json_map_member_predicate(
            object_expression=object_expression,
            member_key=member_key,
            member_value=member_value,
            index=index,
            member_index=member_index,
        )
        member_predicates.append(f"({member_predicate})")
        params.update(member_params)
    containment = " AND ".join(member_predicates)
    exact = f"JSONLength({object_expression}) = {len(members)} AND {containment}"
    core = exact if operation in {"equals", "not_equals"} else containment
    if operation in {"not_equals", "not_contains"}:
        core = f"NOT ({core})"
    return f"({source_exists}) AND ({core})", params


def filters_compare_empty_text(filters: list[Any] | None) -> bool:
    """True when any filter compares a text value against stored empty text.

    Empty-text operands are newly accepted, so they have no historical statement
    shape to preserve: they always take the latest-winner replay, which keeps a
    superseded empty value from matching. This mirrors the compiler's own
    acceptance rule (``empty_is_value`` in ``_normalize_value``): a text or
    string leaf whose operator is equals, not_equals, in or not_in. Every other
    filter keeps the historical whole-second SQL byte for byte.
    """
    for item in filters or []:
        if not isinstance(item, dict):
            continue
        config = item.get("filter_config", item.get("filterConfig")) or {}
        if not isinstance(config, dict):
            continue
        value = config.get("filter_value", config.get("filterValue"))
        # The compiler's own type normalization ("str", "Text", ...). Column
        # family is not gated: the legacy attribute fallback for other
        # families accepts empty text through the same coercion.
        filter_type = normalize_span_attribute_filter_type(
            str(config.get("filter_type") or config.get("filterType") or ""),
            value,
        )
        if filter_type not in ("", "text", "string"):
            continue
        operation = normalize_filter_op(
            str(config.get("filter_op") or config.get("filterOp") or "")
        )
        if operation not in {"equals", "not_equals", "in", "not_in"}:
            continue
        if value == "" or (isinstance(value, list | tuple) and "" in value):
            return True
    return False


def compile_exact_graph_filter_predicates(
    filters: list[dict[str, Any]],
    *,
    project_id: str,
    observe_type: str,
    annotation_label_ids: list[str] | tuple[str, ...] | None = None,
    exact_trace_membership: bool = False,
    trace_membership_identity_scope: str = "",
) -> tuple[str, dict[str, Any]]:
    """Compile exact graph filters, including overflow JSON arrays/maps.

    ``ClickHouseFilterBuilderV2`` remains the canonical compiler for scalar,
    relational, eval, and annotation filters. Structured SPAN_ATTRIBUTE values
    use :func:`compile_span_attribute_row_predicate`, which preserves JSON type
    domains (missing/null/wrong-type never masquerade as an empty value).

    Span graphs apply each structured predicate to the contributing physical
    row. Trace graphs can wrap each predicate in its own latest-live
    full-window trace-membership selector, matching the scalar any-span
    contract even when separate filters are satisfied by different sibling
    spans. The default ``exact_trace_membership=False`` retains the historical
    direct scalar subquery, so whole-second requests keep dev's statement.
    Callers opt in to the replay only for fractional bounds or an empty-text
    operand (``filters_compare_empty_text``).
    """

    normalized_observe_type = str(observe_type or "trace").strip().lower()
    if normalized_observe_type not in {"trace", "span"}:
        raise UnsupportedFilterShapeError("observe_type must be trace or span")

    # Lazy imports avoid the base-filter <-> v2-filter module cycle.
    from tracer.services.clickhouse.v2.query_builders.filters import (
        ClickHouseFilterBuilderV2,
        ExactGraphTraceFilterBuilderV2,
        rewrite_v1_sql_to_v2,
    )

    ordinary_filters: list[dict[str, Any]] = []
    structured_filters: list[tuple[int, dict[str, Any]]] = []
    trace_root_filters: list[tuple[int, dict[str, Any]]] = []
    simulator_call_modes: list[bool] = []
    simulation_marked_modes: list[bool] = []
    for index, item in enumerate(filters or []):
        if not isinstance(item, dict):
            raise UnsupportedFilterShapeError("filter must be an object")
        config_key = "filter_config" if "filter_config" in item else "filterConfig"
        config = item.get(config_key) or {}
        if not isinstance(config, dict):
            raise UnsupportedFilterShapeError("filter config must be an object")
        if is_internal_trace_root_filter(item):
            trace_root_filters.append((index, item))
            continue
        if is_internal_simulator_call_filter(item):
            simulator_call_modes.append(internal_boolean_filter_value(item))
            continue
        if is_internal_simulation_marked_filter(item):
            simulation_marked_modes.append(internal_boolean_filter_value(item))
            continue
        col_type = config.get("col_type") or config.get("colType")
        raw_value = config.get("filter_value", config.get("filterValue"))
        filter_type = str(config.get("filter_type") or config.get("filterType") or "")
        if col_type == ClickHouseFilterBuilderV2.SPAN_ATTRIBUTE:
            normalized_type = normalize_span_attribute_filter_type(
                filter_type,
                raw_value,
            )
            # Legacy filter_type=json is value-sensitive. Normalize scalar JSON
            # too so it reaches the typed Map compiler as text/number/boolean.
            if normalized_type != filter_type:
                normalized_config = dict(config)
                normalized_config[
                    "filter_type" if "filter_type" in config else "filterType"
                ] = normalized_type
                item = {**item, config_key: normalized_config}
            if normalized_type in {"array", "map"}:
                structured_filters.append((index, item))
                continue
        ordinary_filters.append(item)

    use_exact_trace_membership = (
        normalized_observe_type == "trace" and exact_trace_membership
    )
    builder_cls = (
        ExactGraphTraceFilterBuilderV2
        if use_exact_trace_membership
        else ClickHouseFilterBuilderV2
    )
    builder_kwargs: dict[str, Any] = {
        "table": "spans",
        "project_id": project_id,
        "query_mode": normalized_observe_type,
        "span_date_scope": True,
        "annotation_label_ids": list(annotation_label_ids or ()),
        "annotation_label_set_known": annotation_label_ids is not None,
    }
    if use_exact_trace_membership:
        builder_kwargs["trace_membership_identity_scope"] = (
            trace_membership_identity_scope
        )
    builder = builder_cls(**builder_kwargs)
    ordinary_clause, params = builder.translate(ordinary_filters)
    clauses = [ordinary_clause] if ordinary_clause else []
    params = dict(params)

    for index, item in structured_filters:
        row_clause, row_params = compile_span_attribute_row_predicate(
            item,
            index=index,
            project_ids=project_id,
        )
        row_clause = rewrite_v1_sql_to_v2(row_clause)
        if not row_clause:
            raise UnsupportedFilterShapeError(
                "structured attribute predicate cannot be empty"
            )
        if normalized_observe_type == "trace":
            row_clause = f"""
            trace_id IN (
                SELECT DISTINCT trace_id
                FROM ({latest_span_membership_source_sql(predicate=row_clause)})
                WHERE matched
            )
            """
        clauses.append(row_clause)
        params.update(row_params)

    for index, item in trace_root_filters:
        # The private root invariant (a voice call's conversation root) belongs
        # to the trace, so trace and span graphs alike select every row of a
        # trace whose live root matches - the list's own root-scoped plan.
        root_plan = _column_plan(
            item,
            index=index,
            column="observation_type",
            value_type="text",
            nullable=False,
            scope="root",
        )
        root_clause = (
            "(parent_span_id IS NULL OR parent_span_id = '') "
            f"AND ({root_plan.seed_predicate})"
        )
        clauses.append(
            f"""
            trace_id IN (
                SELECT DISTINCT trace_id
                FROM ({latest_span_membership_source_sql(predicate=root_clause)})
                WHERE matched
            )
            """
        )
        params.update(root_plan.params)

    for want_simulated in simulator_call_modes:
        # The Voice list's simulation filter: exclude (False) or isolate (True)
        # every row of a trace whose live root is a simulator call.
        simulator_root, simulator_params = simulator_call_root_predicate()
        membership_op = "IN" if want_simulated else "NOT IN"
        clauses.append(
            f"""
            trace_id {membership_op} (
                SELECT DISTINCT trace_id
                FROM ({latest_span_membership_source_sql(predicate=simulator_root)})
                WHERE matched
            )
            """
        )
        params.update(simulator_params)

    for want_simulated in simulation_marked_modes:
        from tracer.services.simulation_visibility import marked_row_sql

        marked_span = marked_row_sql(map_column="attrs_string")
        if normalized_observe_type == "span":
            clauses.append(marked_span if want_simulated else f"NOT {marked_span}")
        else:
            membership_op = "IN" if want_simulated else "NOT IN"
            clauses.append(
                f"""
            trace_id {membership_op} (
                SELECT DISTINCT trace_id
                FROM ({latest_span_membership_source_sql(predicate=marked_span)})
                WHERE matched
            )
            """
            )

    return " AND ".join(f"({clause})" for clause in clauses), params


def latest_span_membership_source_sql(
    *, predicate: str = "1", identity_scope: str = "", adjacent_days: bool = False
) -> str:
    """Stream live, in-window physical winners for internal graph membership.

    Only immutable identity predicates may enter ``identity_scope``. Complete
    boundary hours preserve all six-key replacements. The singleton ARRAY JOIN
    keeps mutable time, deletion and the compiled match together after FINAL;
    a plain FINAL/WHERE or optimizer setting alone can revive an older part.
    This buffers one tuple per row, not the complete window in groupArray.
    """
    if not adjacent_days:
        # Keep the annotation membership statement byte-identical to the
        # historical source. The exact bound renderer replaces only the two
        # snapshot placeholders when a caller supplies fractional datetimes.
        return f"""
        SELECT winner.1 AS trace_id, winner.2 AS id, winner.5 AS matched
        FROM (
            SELECT tuple(trace_id, id, start_time, is_deleted,
                         toUInt8({predicate})) AS membership_state
            FROM spans FINAL
            PREWHERE project_id = toUUID(%(project_id)s)
              AND toStartOfHour(start_time) >=
                  toStartOfHour(toDateTime64(%(snapshot_start_date)s, 6, 'UTC'))
              AND toStartOfHour(start_time) <
                  toDateTime64(%(snapshot_end_date)s, 6, 'UTC')
              {identity_scope}
        )
        ARRAY JOIN [membership_state] AS winner
        WHERE winner.3 >= %(snapshot_start_date)s
          AND winner.3 < %(snapshot_end_date)s AND winner.4 = 0
    """

    start = "%(snapshot_start_date)s"
    end = "%(snapshot_end_date)s"
    replay_start = f"toDateTime64({start}, 6, 'UTC')"
    replay_end = f"toDateTime64({end}, 6, 'UTC')"
    # Ordinary scalar trace filters historically allow a sibling witness one
    # day on either side. Widen the replay and the winner check alike.
    start = replay_start = f"{replay_start} - INTERVAL 1 DAY"
    end = replay_end = f"{replay_end} + INTERVAL 1 DAY"
    return f"""
        SELECT winner.1 AS trace_id, winner.2 AS id, winner.5 AS matched
        FROM (
            SELECT tuple(trace_id, id, start_time, is_deleted,
                         toUInt8({predicate})) AS membership_state
            FROM spans FINAL
            PREWHERE project_id = toUUID(%(project_id)s)
              AND toStartOfHour(start_time) >= toStartOfHour({replay_start})
              AND toStartOfHour(start_time) < {replay_end}
              {identity_scope}
        )
        ARRAY JOIN [membership_state] AS winner
        WHERE winner.3 >= {start}
          AND winner.3 < {end} AND winner.4 = 0
    """


def _column_plan(
    item: dict[str, Any],
    *,
    index: int,
    column: str,
    value_type: str,
    nullable: bool,
    scope: str,
) -> LatestFilterPredicate:
    _, config = _parts(item)
    filter_type = str(
        config.get("filter_type") or config.get("filterType") or ""
    ).lower()
    if value_type == "text" and filter_type not in {"text", "string", "categorical"}:
        raise UnsupportedFilterShapeError("text column requires a text filter")
    if value_type == "number" and filter_type != "number":
        raise UnsupportedFilterShapeError("numeric column requires a number filter")
    if value_type == "datetime" and filter_type not in {"date", "datetime"}:
        raise UnsupportedFilterShapeError("datetime column requires a datetime filter")
    alias = f"latest_column_value_{index}"
    aggregate_value = f"tuple({column})" if nullable else column
    suffix = ".1" if nullable else ""
    predicate, params = _comparison(
        alias=alias,
        exists_alias=None,
        config=config,
        coerce=str if value_type in {"text", "datetime"} else float,
        value_type=value_type,
        index=index,
    )
    seed_predicate, seed_params = _comparison(
        alias=column,
        exists_alias=None,
        config=config,
        coerce=str if value_type in {"text", "datetime"} else float,
        value_type=value_type,
        index=index,
    )
    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if (
        value_type == "text"
        and column not in ClickHouseFilterBuilder._UUID_COLUMNS
        and operation in {"is_null", "is_not_null"}
    ):
        # The public direct-column text contract treats the empty-string
        # sentinel as null (see ClickHouseFilterBuilder._build_column_condition).
        # CH25 stores hot text columns such as ``model`` as non-Nullable String,
        # so a bare ``IS NULL`` can never match them. UUID columns (nullable or
        # not) must keep their native null predicate: comparing UUID to ``''``
        # is a ClickHouse type error. Keep the bounded latest-state compiler
        # semantically identical to the direct compiler for both the ordered
        # seed and replay predicates.
        if operation == "is_null":
            predicate = f"({alias} IS NULL OR {alias} = '')"
            seed_predicate = f"({column} IS NULL OR {column} = '')"
        else:
            predicate = f"({alias} IS NOT NULL AND {alias} != '')"
            seed_predicate = f"({column} IS NOT NULL AND {column} != '')"
    if column == "trace_session_id" or (column == "trace_id" and scope == "root"):
        seed_predicate = (
            _raw_uuid_seed_predicate(
                column=column,
                config=config,
                params=seed_params,
                index=index,
            )
            or seed_predicate
        )
    if seed_params != params:
        raise AssertionError("latest and seed predicates must share bound values")
    return LatestFilterPredicate(
        aggregates=(f"argMax({aggregate_value}, _peerdb_version){suffix} AS {alias}",),
        predicate=predicate,
        seed_predicate=seed_predicate,
        params=params,
        scope=scope,
        raw_witness_predicate=(
            seed_predicate if operation in _POSITIVE_RAW_WITNESS_OPS else None
        ),
        raw_witness_rank=(
            {"equals": 0, "in": 0}.get(operation, 10)
            if operation in _POSITIVE_RAW_WITNESS_OPS
            else None
        ),
    )


def _expression_plan(
    item: dict[str, Any],
    *,
    index: int,
    expression: str,
    value_type: str,
    nullable: bool,
    scope: str,
) -> LatestFilterPredicate:
    """Compile a latest-state predicate for a derived scalar expression."""

    _, config = _parts(item)
    filter_type = str(
        config.get("filter_type") or config.get("filterType") or ""
    ).lower()
    if value_type == "text" and filter_type not in {"text", "string", "categorical"}:
        raise UnsupportedFilterShapeError("text expression requires a text filter")
    if value_type == "number" and filter_type != "number":
        raise UnsupportedFilterShapeError("numeric expression requires a number filter")
    alias = f"latest_expression_value_{index}"
    predicate, params = _comparison(
        alias=alias,
        exists_alias=None,
        config=config,
        coerce=str if value_type == "text" else float,
        value_type=value_type,
        index=index,
    )
    seed_predicate, seed_params = _comparison(
        alias=expression,
        exists_alias=None,
        config=config,
        coerce=str if value_type == "text" else float,
        value_type=value_type,
        index=index,
    )
    if seed_params != params:
        raise AssertionError("latest and seed predicates must share bound values")
    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    aggregate_value = f"tuple({expression})" if nullable else expression
    suffix = ".1" if nullable else ""
    return LatestFilterPredicate(
        aggregates=(f"argMax({aggregate_value}, _peerdb_version){suffix} AS {alias}",),
        predicate=predicate,
        seed_predicate=seed_predicate,
        params=params,
        scope=scope,
        raw_witness_predicate=(
            seed_predicate if operation in _POSITIVE_RAW_WITNESS_OPS else None
        ),
        raw_witness_rank=(
            {"equals": 0, "in": 0}.get(operation, 10)
            if operation in _POSITIVE_RAW_WITNESS_OPS
            else None
        ),
    )


# Environment and release are planned in the latest-state election with the
# v2 filter builder's read expressions: the stored column when it holds a
# value, else the OTEL attributes (rows stored with the 028 constants keep
# matching after 039).
_ENVIRONMENT_RELEASE_SYSTEM_METRICS = frozenset({"environment", "release"})


def _reads_v2_spans(
    filter_builder_cls: type[ClickHouseFilterBuilder], *, trace_mode: bool
) -> bool:
    """Whether the plan's SQL runs against the v2 spans table.

    Span plans are consumed only by v2 readers (the Observe span list always
    builds SpanListQueryBuilderV2; exact graph reads rewrite to v2). Trace
    plans carry the caller's filter builder, so a legacy (v1) trace reader
    keeps the legacy single-key fallback rather than a v2 column it does not
    have.
    """
    if not trace_mode:
        return True
    from tracer.services.clickhouse.v2.query_builders.filters import (
        ClickHouseFilterBuilderV2,
    )

    return issubclass(filter_builder_cls, ClickHouseFilterBuilderV2)


def _environment_release_column_plan(
    item: dict[str, Any],
    *,
    index: int,
    column: str,
    trace_mode: bool,
) -> LatestFilterPredicate:
    from tracer.services.clickhouse.v2.query_builders.filters import (
        ENVIRONMENT_READ_SQL,
        RELEASE_READ_SQL,
    )

    expression = ENVIRONMENT_READ_SQL if column == "environment" else RELEASE_READ_SQL
    _, config = _parts(item)
    filter_type = str(
        config.get("filter_type") or config.get("filterType") or ""
    ).lower()
    if filter_type not in {"text", "string", "categorical"}:
        raise UnsupportedFilterShapeError("text column requires a text filter")
    alias = f"latest_column_value_{index}"
    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if operation == "is_null":
        # As in the filter builder, an unset value is "" (and "default" for
        # environment); a comparison still sees "default" as a value.
        if column == "environment":
            predicate = f"({alias} = '' OR {alias} = 'default')"
            seed_predicate = f"({expression} = '' OR {expression} = 'default')"
        else:
            predicate = f"({alias} = '')"
            seed_predicate = f"({expression} = '')"
        params: dict[str, Any] = {}
    elif operation == "is_not_null":
        if column == "environment":
            predicate = f"({alias} != '' AND {alias} != 'default')"
            seed_predicate = f"({expression} != '' AND {expression} != 'default')"
        else:
            predicate = f"({alias} != '')"
            seed_predicate = f"({expression} != '')"
        params = {}
    else:
        predicate, params = _comparison(
            alias=alias,
            exists_alias=None,
            config=config,
            coerce=str,
            value_type="text",
            index=index,
            case_insensitive=False,
        )
        seed_predicate, seed_params = _comparison(
            alias=expression,
            exists_alias=None,
            config=config,
            coerce=str,
            value_type="text",
            index=index,
            case_insensitive=False,
        )
        if seed_params != params:
            raise AssertionError("latest and seed predicates must share bound values")
    return LatestFilterPredicate(
        aggregates=(f"argMax({expression}, _peerdb_version) AS {alias}",),
        predicate=predicate,
        seed_predicate=seed_predicate,
        params=params,
        scope="any" if trace_mode else "span",
        raw_witness_predicate=(
            seed_predicate if operation in _POSITIVE_RAW_WITNESS_OPS else None
        ),
        raw_witness_rank=(
            {"equals": 0, "in": 0}.get(operation, 10)
            if operation in _POSITIVE_RAW_WITNESS_OPS
            else None
        ),
        source_metric=column,
    )


# Input and output are the span's stored content columns, not typed-map
# attributes. Either may hold a plain string (lighthouse-birch) or a
# JSON-encoded string scalar ("lighthouse-birch"); a comparison sees the
# unwrapped string, and an empty JSON string ("") counts as empty, exactly as
# in the filter builder's input/output branch and the list projection.
_CONTENT_SYSTEM_METRICS = frozenset({"input", "output"})


def _content_value_sql(value: str) -> str:
    return (
        f"if(startsWith({value}, '\"') AND endsWith({value}, '\"') "
        f"AND JSONType({value}) = 'String', JSONExtractString({value}), {value})"
    )


def _refuse_content_comparison(project_ids: Any) -> None:
    """A comparison over the stored content column matches a preview on a
    compacted (trajectory store) side. Refuse it, as the filter builder does,
    while the store is readable and the scope can hold compacted rows.
    NOT_READY reads no state; emptiness predicates never get here."""
    from tracer.services.clickhouse.v2 import trajectory_sql

    state = trajectory_sql.trajectory_read_state()
    if state is trajectory_sql.TrajectoryReadState.NOT_READY:
        return
    if trajectory_sql.require_logical_reads_for(
        trajectory_sql.scope_project_ids(project_ids), state
    ):
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        raise TrajectoryHydrationUnavailable(
            "logical_system_metric_content_unsupported"
        )


def _content_column_plan(
    item: dict[str, Any],
    *,
    index: int,
    column: str,
    trace_mode: bool,
    project_ids: Any = None,
) -> LatestFilterPredicate:
    """Latest-state plan for the input/output SYSTEM_METRIC filter.

    The comparison is case-sensitive, like the filter builder's: Output
    "equals" means the exact stored text. A trace matches when any of its
    latest live spans matches, as the filter builder's trace_id wrap does.
    """

    _, config = _parts(item)
    filter_type = str(
        config.get("filter_type") or config.get("filterType") or ""
    ).lower()
    if filter_type not in {"text", "string", "categorical"}:
        raise UnsupportedFilterShapeError("content metric requires a text filter")
    alias = f"latest_content_value_{index}"
    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    params: dict[str, Any]
    if operation == "is_null":
        predicate = f"({alias} IS NULL OR {alias} = '' OR {alias} = '\"\"')"
        seed_predicate = f"({column} IS NULL OR {column} = '' OR {column} = '\"\"')"
        params = {}
    elif operation == "is_not_null":
        predicate = f"({alias} IS NOT NULL AND {alias} != '' AND {alias} != '\"\"')"
        seed_predicate = (
            f"({column} IS NOT NULL AND {column} != '' AND {column} != '\"\"')"
        )
        params = {}
    else:
        _refuse_content_comparison(project_ids)
        predicate, params = _comparison(
            alias=_content_value_sql(alias),
            exists_alias=None,
            config=config,
            coerce=str,
            value_type="text",
            index=index,
            case_insensitive=False,
        )
        seed_predicate, seed_params = _comparison(
            alias=_content_value_sql(column),
            exists_alias=None,
            config=config,
            coerce=str,
            value_type="text",
            index=index,
            case_insensitive=False,
        )
        if seed_params != params:
            raise AssertionError("latest and seed predicates must share bound values")
    return LatestFilterPredicate(
        aggregates=(f"argMax({column}, _peerdb_version) AS {alias}",),
        predicate=predicate,
        seed_predicate=seed_predicate,
        params=params,
        scope="any" if trace_mode else "span",
        raw_witness_predicate=(
            seed_predicate if operation in _POSITIVE_RAW_WITNESS_OPS else None
        ),
        raw_witness_rank=(
            {"equals": 0, "in": 0}.get(operation, 10)
            if operation in _POSITIVE_RAW_WITNESS_OPS
            else None
        ),
    )


def _input_output_search_plan(
    item: dict[str, Any],
    *,
    index: int,
    trace_mode: bool,
    project_ids: Any = None,
) -> LatestFilterPredicate:
    """Latest-state plan for the Observe toolbar input/output search leaf.

    A span matches when its latest input OR its latest output contains the
    literal text, case-insensitively, over the same JSON-string-unwrapped
    value the input/output filters compare; a trace matches when any of its
    latest live spans does, as the filter builder's trace_id wrap does. The
    two sides are separate aggregates and never joined, so text split across
    input and output cannot match.
    """

    _, config = _parts(item)
    try:
        needle = validate_input_output_search(
            str(config.get("filter_type") or config.get("filterType") or "").lower(),
            normalize_filter_op(
                str(config.get("filter_op") or config.get("filterOp") or "")
            ),
            config.get("filter_value", config.get("filterValue")),
        )
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc
    _refuse_content_comparison(project_ids)
    param = f"latest_filter_input_output_{index}"
    columns = ("input", "output")
    aliases = tuple(f"latest_{column}_search_{index}" for column in columns)

    def either(values: tuple[str, ...]) -> str:
        return (
            "("
            + " OR ".join(
                build_literal_text_predicate(
                    _content_value_sql(value), param, "contains", case_insensitive=True
                )
                for value in values
            )
            + ")"
        )

    seed_predicate = either(columns)
    return LatestFilterPredicate(
        aggregates=tuple(
            f"argMax({column}, _peerdb_version) AS {alias}"
            for column, alias in zip(columns, aliases, strict=True)
        ),
        predicate=either(aliases),
        seed_predicate=seed_predicate,
        params={param: needle},
        scope="any" if trace_mode else "span",
        raw_witness_predicate=seed_predicate,
        raw_witness_rank=10,
    )


_NUMERIC_SYSTEM_COLUMNS = {
    "latency_ms",
    "cost",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
}
_DATETIME_SYSTEM_COLUMNS = {"start_time", "end_time", "created_at"}


def _system_metric_plan(
    item: dict[str, Any],
    *,
    index: int,
    trace_mode: bool,
    filter_builder_cls: type[ClickHouseFilterBuilder] = ClickHouseFilterBuilder,
    project_ids: Any = None,
) -> LatestFilterPredicate:
    """Preserve legacy SYSTEM_METRIC aliases with latest-version semantics.

    The old filter compiler accepts denormalised aliases and, for unknown
    metrics, falls back to the typed span maps.  Represent those forms here so
    they remain candidate-scoped instead of forcing the list back to a broad
    window scan.  End-user display strings still require their dimension
    lookup and are intentionally handled by the residual candidate compiler.
    """

    key, config = _parts(item)
    if key in filter_builder_cls._ENDUSER_STRING_COLUMNS:
        raise UnsupportedFilterShapeError(
            "end-user string metric needs residual lookup"
        )
    if key in _ENVIRONMENT_RELEASE_SYSTEM_METRICS and _reads_v2_spans(
        filter_builder_cls, trace_mode=trace_mode
    ):
        return _environment_release_column_plan(
            item, index=index, column=key, trace_mode=trace_mode
        )
    if key == INPUT_OUTPUT_SEARCH_COLUMN:
        return _input_output_search_plan(
            item, index=index, trace_mode=trace_mode, project_ids=project_ids
        )
    if key in _CONTENT_SYSTEM_METRICS:
        # The stored content columns, not typed-map keys: the fallback below
        # would compare span_attr_str['output'] instead of spans.output.
        return _content_column_plan(
            item,
            index=index,
            column=key,
            trace_mode=trace_mode,
            project_ids=project_ids,
        )

    filter_type = str(
        config.get("filter_type") or config.get("filterType") or ""
    ).lower()
    if key in filter_builder_cls.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS:
        value_type = "number" if key == "cost_cents" else "text"
        if filter_type != value_type:
            raise UnsupportedFilterShapeError(
                f"normalized voice metric requires {value_type}"
            )
        return replace(
            _expression_plan(
                item,
                index=index,
                expression=filter_builder_cls.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS[key],
                value_type=value_type,
                nullable=True,
                scope="root" if trace_mode else "span",
            ),
            source_metric=key,
        )

    if key in filter_builder_cls.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS:
        if filter_type != "number":
            raise UnsupportedFilterShapeError(
                "public voice root metric requires number"
            )
        return replace(
            _expression_plan(
                item,
                index=index,
                expression=filter_builder_cls.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS[
                    key
                ],
                value_type="number",
                nullable=True,
                scope="root" if trace_mode else "span",
            ),
            source_metric=key,
        )

    if key in filter_builder_cls.VOICE_SYSTEM_METRIC_STR_MAP:
        mapped = dict(item)
        mapped["column_id"] = filter_builder_cls.VOICE_SYSTEM_METRIC_STR_MAP[key]
        return _attribute_plan(
            mapped,
            index=index,
            scope="any" if trace_mode else "span",
            project_ids=project_ids,
        )

    if key in filter_builder_cls.VOICE_SYSTEM_METRIC_EXPRS:
        return _expression_plan(
            item,
            index=index,
            expression=filter_builder_cls.VOICE_SYSTEM_METRIC_EXPRS[key],
            value_type="number",
            nullable=True,
            scope="any" if trace_mode else "span",
        )
    if key in filter_builder_cls.VOICE_SYSTEM_METRIC_STR_EXPRS:
        return _expression_plan(
            item,
            index=index,
            expression=filter_builder_cls.VOICE_SYSTEM_METRIC_STR_EXPRS[key],
            value_type="text",
            nullable=True,
            scope="any" if trace_mode else "span",
        )

    column = filter_builder_cls.SYSTEM_METRIC_MAP.get(key)
    if column is None:
        # This is the legacy compiler's documented fallback.  Keep the real
        # customer key bound as data and classify its latest typed-map value.
        return _attribute_plan(
            item,
            index=index,
            scope="any" if trace_mode else "span",
            project_ids=project_ids,
        )

    if column in _NUMERIC_SYSTEM_COLUMNS:
        value_type = "number"
    elif column in _DATETIME_SYSTEM_COLUMNS:
        value_type = "datetime"
    else:
        value_type = "text"
    if value_type == "number" and filter_type != "number":
        raise UnsupportedFilterShapeError("numeric system metric requires number")

    mapped_root_only = key in filter_builder_cls.ROOT_ONLY_SYSTEM_METRICS or (
        key != "span_name" and column in filter_builder_cls.ROOT_ONLY_SYSTEM_METRICS
    )
    scope = (
        "root" if trace_mode and mapped_root_only else ("any" if trace_mode else "span")
    )
    nullable = column not in {
        "id",
        "trace_id",
        "project_id",
        "name",
        "observation_type",
    }
    return _column_plan(
        item,
        index=index,
        column=column,
        value_type=value_type,
        nullable=nullable,
        scope=scope,
    )


def compile_trace_filter_plans(
    filters: list[dict[str, Any]],
    *,
    filter_builder_cls: type[ClickHouseFilterBuilder] = ClickHouseFilterBuilder,
    project_ids: Any = None,
    use_display_trace_name: bool = False,
) -> list[LatestFilterPredicate]:
    """Compile trace-list leaves into latest-state predicates.

    ``project_ids`` is the caller's project scope (one id or several); it
    decides whether a JSON filter on a promoted content key refuses (see
    :func:`compile_span_attribute_row_predicate`)."""
    plans: list[LatestFilterPredicate] = []
    for item in filters:
        key, config = _parts(item)
        if BaseQueryBuilder.is_datetime_filter(item):
            continue
        col_type = str(config.get("col_type") or config.get("colType") or "").upper()
        index = len(plans)
        if col_type == "SPAN_ATTRIBUTE":
            # Explicit source family precedes every native-name alias. Each
            # trace leaf may still be witnessed by a different latest child.
            plans.append(
                _attribute_plan(
                    item,
                    index=index,
                    scope="any",
                    group_nulls=True,
                    project_ids=project_ids,
                )
            )
        elif is_internal_trace_root_filter(item):
            plans.append(
                _column_plan(
                    item,
                    index=index,
                    column="observation_type",
                    value_type="text",
                    nullable=False,
                    scope="root",
                )
            )
        elif key in _TRACE_ROOT_COLUMNS:
            column, value_type, nullable = _TRACE_ROOT_COLUMNS[key]
            if key == "trace_name" and use_display_trace_name:
                column = "coalesce(nullIf(trace_name, ''), name, '')"
                nullable = False
            plans.append(
                _column_plan(
                    item,
                    index=index,
                    column=column,
                    value_type=value_type,
                    nullable=nullable,
                    scope="root",
                )
            )
        elif key in _TRACE_ANY_SPAN_COLUMNS:
            column, value_type, nullable = _TRACE_ANY_SPAN_COLUMNS[key]
            plans.append(
                _column_plan(
                    item,
                    index=index,
                    column=column,
                    value_type=value_type,
                    nullable=nullable,
                    scope="any",
                )
            )
        elif key in {
            *filter_builder_cls.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS,
            *filter_builder_cls.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS,
        } and col_type in {"", "NORMAL"}:
            plans.append(
                _system_metric_plan(
                    item,
                    index=index,
                    trace_mode=True,
                    filter_builder_cls=filter_builder_cls,
                    project_ids=project_ids,
                )
            )
        elif col_type in {"SYSTEM_METRIC", "TRACE_END_USER"}:
            plans.append(
                _system_metric_plan(
                    item,
                    index=index,
                    trace_mode=True,
                    filter_builder_cls=filter_builder_cls,
                    project_ids=project_ids,
                )
            )
        else:
            raise UnsupportedFilterShapeError(f"unsupported trace filter {key!r}")
    return plans


def compile_span_filter_plans(
    filters: list[dict[str, Any]],
    *,
    group_attribute_nulls: bool = False,
    project_ids: Any = None,
) -> list[LatestFilterPredicate]:
    """Compile span-list leaves into latest-state predicates.

    ``project_ids`` is the caller's project scope (one id or several); it
    decides whether a JSON filter on a promoted content key refuses (see
    :func:`compile_span_attribute_row_predicate`)."""
    plans: list[LatestFilterPredicate] = []
    for item in filters:
        key, config = _parts(item)
        if BaseQueryBuilder.is_datetime_filter(item):
            continue
        col_type = str(config.get("col_type") or config.get("colType") or "").upper()
        index = len(plans)
        if col_type == "SPAN_ATTRIBUTE":
            plan = _attribute_plan(
                item,
                index=index,
                scope="span",
                group_nulls=group_attribute_nulls,
                allow_negative_presence_witness=not group_attribute_nulls,
                project_ids=project_ids,
            )
            if (
                not group_attribute_nulls
                and not plan.exclude_group_matches
                and plan.raw_key_witness_predicate
                and plan.raw_witness_predicate == plan.raw_key_witness_predicate
            ):
                # Only key-only scalar acquisition changes. Equality/IN value
                # witnesses retain their existing route, and JSON/native map
                # aliases cannot opt in merely by resembling an attribute plan.
                plan = replace(
                    plan, post_final_scalar_seed_predicate=plan.seed_predicate
                )
            plans.append(plan)
        elif key in _SPAN_COLUMNS:
            column, value_type, nullable = _SPAN_COLUMNS[key]
            plan = _column_plan(
                item,
                index=index,
                column=column,
                value_type=value_type,
                nullable=nullable,
                scope="span",
            )
            if not group_attribute_nulls and _status_post_collapse_seed_admissible(
                item, plan, column=column, index=index
            ):
                plan = replace(plan, post_collapse_seed_admissible=True)
            plans.append(plan)
        elif key in {
            *ClickHouseFilterBuilder.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS,
            *ClickHouseFilterBuilder.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS,
        } and col_type in {"", "NORMAL"}:
            plans.append(
                _system_metric_plan(
                    item, index=index, trace_mode=False, project_ids=project_ids
                )
            )
        elif col_type in {"SYSTEM_METRIC", "TRACE_END_USER"}:
            plans.append(
                _system_metric_plan(
                    item, index=index, trace_mode=False, project_ids=project_ids
                )
            )
        else:
            raise UnsupportedFilterShapeError(f"unsupported span filter {key!r}")
    return plans


# The only native span columns and operations whose exact latest-state
# comparison an ordinary CH25 span seed may evaluate after its collapse
# (TH-8459). Every other operation - ``not_equals``, ``not_in``, ``is_null``,
# ``is_not_null``, substring and range forms - stays out of the seed, as do
# every other native column (``observation_type``/``service_name`` are collapse
# key columns; ``model``/``provider`` and the numeric columns were never
# measured on this lane).
POST_COLLAPSE_SEED_COLUMNS = frozenset({"status"})
POST_COLLAPSE_SEED_OPS = frozenset({"equals", "in"})


def _status_post_collapse_seed_admissible(
    item: dict[str, Any],
    plan: LatestFilterPredicate,
    *,
    column: str,
    index: int,
) -> bool:
    """Whether a native ``status`` plan may join the post-collapse span seed.

    The seed applies ``plan.seed_predicate`` to the winner of the same
    ``argMax(tuple(...), _version)`` election the classifier replays, so the
    comparison is the classifier's own (``lowerUTF8(toString(...))`` on the
    latest value) and a stale version can neither add nor hide a span, as
    long as both statements elect the same row. Rows that tie on
    ``_version`` (two inserts stamped in the same nanosecond) can make the
    two statements elect different rows, so the seed may then omit a span the
    classifier would publish; the post-collapse ``is_deleted`` filter already
    has the same exposure.

    ``status`` maps nullable (``argMax(tuple(status), ...).1`` in the
    classifier) and the CH25 column is ``DEFAULT ''``. Equality/IN can never
    reach either sentinel: ``_normalize_value`` refuses a ``None`` or ``''``
    operand for ``equals`` and every ``in`` member, and a NULL or empty status
    fails the comparison identically in the seed and in the classifier. This
    re-checks that defensively and also declines a blank (whitespace-only)
    operand, so any value that could be read as empty/null keeps today's
    unadmitted seed instead of relying on that argument.

    The predicate must be exactly the case-folded comparison the compiler
    emits for these operations; any other shape is declined.
    """

    if column not in POST_COLLAPSE_SEED_COLUMNS:
        return False
    _, config = _parts(item)
    operation = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if operation not in POST_COLLAPSE_SEED_OPS:
        return False
    if plan.raw_key_witness_predicate is not None:
        return False
    if plan.post_final_scalar_seed_predicate is not None:
        return False
    param = f"latest_filter_param_{index}"
    if set(plan.params) != {param}:
        return False
    bound = plan.params[param]
    values: tuple[object, ...] = bound if isinstance(bound, tuple) else (bound,)
    if not values or not all(
        isinstance(value, str) and value.strip() for value in values
    ):
        return False
    operator = "=" if operation == "equals" else "IN"
    expected = f"lowerUTF8(toString({column})) {operator} %({param})s"
    return bool(
        plan.seed_predicate == expected and plan.raw_witness_predicate == expected
    )


_CANDIDATE_RESIDUAL_KEYS = {
    "annotator",
    "end_user_id",
    "has_annotation",
    "has_eval",
    "my_annotations",
    *ClickHouseFilterBuilder._ENDUSER_STRING_COLUMNS,
}
_CANDIDATE_RESIDUAL_TYPES = {"ANNOTATION", "EVAL_METRIC", "SKILL"}


def _is_candidate_residual_filter(item: dict[str, Any]) -> bool:
    key, config = _parts(item)
    col_type = str(config.get("col_type") or config.get("colType") or "").upper()
    if col_type == "SPAN_ATTRIBUTE":
        return False
    if key == "tags" and col_type in {"", "NORMAL", "SYSTEM_METRIC"}:
        # Native tags are a mutable trace dimension, not a per-span aggregate.
        # The relational compiler replays the candidate trace records exactly.
        return True
    return key in _CANDIDATE_RESIDUAL_KEYS or col_type in _CANDIDATE_RESIDUAL_TYPES


def partition_trace_filter_plans(
    filters: list[dict[str, Any]],
    *,
    filter_builder_cls: type[ClickHouseFilterBuilder] = ClickHouseFilterBuilder,
    project_ids: Any = None,
    use_display_trace_name: bool = False,
) -> tuple[list[LatestFilterPredicate], list[dict[str, Any]]]:
    """Split scalar latest predicates from candidate-scoped relational ones.

    ``project_ids`` is the caller's project scope, passed to every compile."""

    from tracer.services.clickhouse.query_builders.filters import (
        is_skill_filter,
        validate_skill_filter_groups,
    )

    if any(
        is_skill_filter(item) and item.get("column_id") == "skill.in_scope"
        for item in filters
    ):
        raise UnsupportedFilterShapeError("skill.in_scope is span-grain only")

    try:
        validate_skill_filter_groups(filters)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc
    # The panel's scalar native ``tag`` leaf shares the ``tags`` residual.
    filters = [canonicalize_native_trace_tag_filter(item) for item in filters]
    supported: list[dict[str, Any]] = []
    residual: list[dict[str, Any]] = []
    for item in filters:
        key, _ = _parts(item)
        if BaseQueryBuilder.is_datetime_filter(item):
            supported.append(item)
        elif _is_candidate_residual_filter(item):
            residual.append(item)
        else:
            # Validate each leaf before combining it so malformed payloads do
            # not get mislabeled as a relational residual.
            compile_trace_filter_plans(
                [item],
                filter_builder_cls=filter_builder_cls,
                project_ids=project_ids,
                use_display_trace_name=use_display_trace_name,
            )
            supported.append(item)
    return (
        compile_trace_filter_plans(
            supported,
            filter_builder_cls=filter_builder_cls,
            project_ids=project_ids,
            use_display_trace_name=use_display_trace_name,
        ),
        residual,
    )


def partition_span_filter_plans(
    filters: list[dict[str, Any]],
    *,
    group_attribute_nulls: bool = False,
    project_ids: Any = None,
) -> tuple[list[LatestFilterPredicate], list[dict[str, Any]]]:
    """Span equivalent of :func:`partition_trace_filter_plans`."""

    from tracer.services.clickhouse.query_builders.filters import (
        validate_skill_filter_groups,
    )

    try:
        validate_skill_filter_groups(filters)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc
    # The panel's scalar native ``tag`` leaf shares the ``tags`` residual.
    filters = [canonicalize_native_trace_tag_filter(item) for item in filters]
    supported: list[dict[str, Any]] = []
    residual: list[dict[str, Any]] = []
    for item in filters:
        key, _ = _parts(item)
        if BaseQueryBuilder.is_datetime_filter(item):
            supported.append(item)
        elif _is_candidate_residual_filter(item):
            residual.append(item)
        else:
            compile_span_filter_plans(
                [item],
                group_attribute_nulls=group_attribute_nulls,
                project_ids=project_ids,
            )
            supported.append(item)
    return (
        compile_span_filter_plans(
            supported,
            group_attribute_nulls=group_attribute_nulls,
            project_ids=project_ids,
        ),
        residual,
    )


def supports_trace_filters(
    filters: list[dict[str, Any]], *, project_ids: Any = None
) -> bool:
    try:
        partition_trace_filter_plans(filters, project_ids=project_ids)
    except (TypeError, ValueError):
        return False
    return True


def supports_span_filters(
    filters: list[dict[str, Any]], *, project_ids: Any = None
) -> bool:
    try:
        partition_span_filter_plans(filters, project_ids=project_ids)
    except (TypeError, ValueError):
        return False
    return True


def targets_trace_filter_domain(filters: list[dict[str, Any]]) -> bool:
    """Whether a request is intended for the bounded trace filter compiler."""

    for item in filters:
        try:
            key, config = _parts(item)
        except (TypeError, ValueError):
            continue
        if BaseQueryBuilder.is_datetime_filter(item):
            continue
        col_type = str(config.get("col_type") or config.get("colType") or "").upper()
        if (
            key
            in {
                *ClickHouseFilterBuilder.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS,
                *ClickHouseFilterBuilder.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS,
            }
            or key in _TRACE_ROOT_COLUMNS
            or key in _TRACE_ANY_SPAN_COLUMNS
            or col_type
            in {
                "ANNOTATION",
                "EVAL_METRIC",
                "SKILL",
                "SPAN_ATTRIBUTE",
                "SYSTEM_METRIC",
                "TRACE_END_USER",
            }
            or key in _CANDIDATE_RESIDUAL_KEYS
        ):
            return True
    return False


def targets_span_filter_domain(filters: list[dict[str, Any]]) -> bool:
    """Whether a request is intended for the bounded span filter compiler."""

    for item in filters:
        try:
            key, config = _parts(item)
        except (TypeError, ValueError):
            continue
        if BaseQueryBuilder.is_datetime_filter(item):
            continue
        col_type = str(config.get("col_type") or config.get("colType") or "").upper()
        if (
            key
            in {
                *ClickHouseFilterBuilder.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS,
                *ClickHouseFilterBuilder.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS,
            }
            or key in _SPAN_COLUMNS
            or col_type
            in {
                "ANNOTATION",
                "EVAL_METRIC",
                "SKILL",
                "SPAN_ATTRIBUTE",
                "SYSTEM_METRIC",
                "TRACE_END_USER",
            }
            or key in _CANDIDATE_RESIDUAL_KEYS
        ):
            return True
    return False


__all__ = [
    "LatestFilterPredicate",
    "TRACE_SIMULATION_EXCLUSION_FILTER",
    "TRACE_SIMULATION_ONLY_FILTER",
    "UnsupportedFilterShapeError",
    "compile_exact_graph_filter_predicates",
    "compile_span_attribute_row_predicate",
    "compile_span_filter_plans",
    "compile_trace_filter_plans",
    "internal_boolean_filter_value",
    "is_internal_simulation_marked_filter",
    "is_internal_simulator_call_filter",
    "is_internal_trace_root_filter",
    "partition_span_filter_plans",
    "partition_trace_filter_plans",
    "simulation_filter_plan",
    "simulation_row_sql",
    "simulator_call_root_predicate",
    "supports_span_filters",
    "supports_trace_filters",
    "targets_span_filter_domain",
    "targets_trace_filter_domain",
    "with_simulation_filter",
]

"""
ch_span_reader — read API the eval runner can call to load spans directly from CH.

Drop-in for the existing Django ORM access in tracer/utils/eval.py:

    PG path (today):
        observation_span = ObservationSpan.objects.get(id=span_id)
        spans = ObservationSpan.objects.filter(trace=trace, deleted=False)

    CH path (target post-cutover):
        reader = CHSpanReader(host=..., port=...)
        observation_span = reader.get(span_id)
        spans = reader.list_by_trace(trace_id)

The shapes match the Django model fields the eval runner actually touches
(see grep -n "observation_span[.]" tracer/utils/eval.py for the surface).

Design goals:
  • SAME FIELD NAMES as the Django model, so eval code can be swapped over
    with a one-line `.objects.get(id=...)` → `reader.get(...)` change.
  • Frozen dataclasses so callers cannot accidentally mutate (CH is the
    authoritative store; the read path is meant to be pure).
  • Single small query per call (no N+1 joins). The CH schema denormalizes
    trace_session_id / org_id / project_version_id onto each span row, so
    most eval reads need exactly one row from `spans`.

CRITICAL non-goal: write back. Eval results (EvalLogger rows) still go to
PG until that's also migrated to CH (separate task). This reader is
read-only.
"""

from __future__ import annotations

import functools
import json
import logging
import uuid
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from tracer.services.clickhouse.v2 import trajectory_sql
from tracer.services.clickhouse.v2.id_remap_sql import (
    NIL_UUID,
    remap_left_join,
    resolved_id_expr,
)
from tracer.services.clickhouse.v2.query_settings import (
    application_read_settings,
    current_settings,
)
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
from tracer.services.clickhouse.v2.saved_tags_guard import read_saved_tags_tolerant
from tracer.services.clickhouse.v2.saved_tags_overlay import (
    build_saved_tags_query,
    saved_tags_from_rows,
    tag_names,
)
from tracer.services.clickhouse.v2.saved_tags_writer import ENTITY_SPAN, tags_to_text
from tracer.services.clickhouse.v2.trajectory_hydration import (
    _SENTINEL_MARKER,
    CONTENT_INLINE,
    CONTENT_STATE_KEY,
    CONTENT_UNAVAILABLE_KEY,
    ENCODING_INLINE,
    ENCODING_ITEMS_V1,
    TRAJECTORY_HYDRATION_COLUMNS,
    TRAJECTORY_SPAN_COLUMNS,
    TrajectoryContentUnavailable,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    content_unavailable_sides,
    hydrate_chspans,
    hydrate_span_dicts,
    items_query_settings,
    pinned_read_state,
    restore_promoted_attributes,
    restore_promoted_in_attributes_extra,
    trajectory_read_state,
)
from tracer.utils.skill_files_read import (
    nonspan_attributes,
    stored_events,
    stored_file_attributes,
)

if TYPE_CHECKING:
    from tracer.services.clickhouse.read_budget import ReadDeadline

logger = logging.getLogger(__name__)


# Field list that the eval runner actually reads off of an ObservationSpan.
# Mirrored from the grep:
#   tracer/utils/eval.py:725, 1108, 1493, 1578, 1711  → .get(id=...)
#   tracer/utils/eval.py:210, 219, 271, 289, 306, 2218 → .filter(...) aggregates
# Adding a field here is cheap; removing one is a breaking change for callers.
@dataclass(frozen=True)
class CHSpan:
    id: str
    project_id: str
    trace_id: str
    parent_span_id: str
    name: str
    observation_type: str
    operation_name: str

    start_time: datetime
    end_time: datetime | None
    latency_ms: int

    model: str
    provider: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost: float | None  # unknown qualified native prices are not verified zero

    status: str
    status_message: str

    org_id: str | None
    project_version_id: str | None
    end_user_id: str | None
    trace_session_id: str | None
    prompt_version_id: str | None
    prompt_label_id: str | None
    custom_eval_config_id: str | None

    # Inputs / outputs come back as raw JSON-strings from CH; the eval runner
    # currently calls json.loads on them where needed. Keep the shape identical
    # so no downstream `.input` callsite changes.
    input: str
    output: str
    tags: str
    span_events: str
    metadata: str  # JSON string from CH typed JSON column
    resource_attrs: str  # JSON string
    attributes_extra: str  # JSON string

    # Typed Map columns. Maps to Python dicts.
    attrs_string: dict[str, str] = field(default_factory=dict)
    attrs_number: dict[str, float] = field(default_factory=dict)
    attrs_bool: dict[str, int] = field(default_factory=dict)

    # Derived hot columns (materialized in the CH schema)
    llm_request_model: str = ""
    llm_response_model: str = ""
    embedding_model: str = ""
    streaming: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None

    eval_status: str = ""
    semconv_source: str = ""
    is_deleted: int = 0

    # Denormalized onto every span row so a caller gets trace context (e.g. the
    # cluster-RCA agent) without a separate PG read.
    trace_name: str = ""
    # Ingestion/arrival time used by retention, not the displayed event time.
    created_at: datetime | None = None

    # Phase 1 Trajectory Store (040_trajectory_items.sql) pointer fields.
    # Defaults preserve compatibility with pre-040 fixtures and inline rows.
    input_item_hashes: tuple[str, ...] = ()
    output_item_hashes: tuple[str, ...] = ()
    tool_def_hashes: tuple[str, ...] = ()
    item_scope_id: str = ""
    payload_encoding: str = ENCODING_INLINE
    payload_envelope: str = ""
    # (input, output), each inline | hydrated | missing. Set by hydration; a
    # missing side holds the stored preview, never the full content.
    content_state: tuple[str, str] = (CONTENT_INLINE, CONTENT_INLINE)

    @property
    def pk(self):
        """Django-model parity so callers reading ``.pk`` work on a CHSpan."""
        return self.id


@dataclass(frozen=True)
class SpanScope:
    """Minimal span fields for org/project/trace scope checks — read WITHOUT the
    wide JSON columns. See ``CHSpanReader.scope_by_ids``."""

    project_id: str | None
    trace_id: str | None


@dataclass(frozen=True)
class SpanScalarMetrics:
    """A span's scalar metrics and metadata only, read WITHOUT any content or
    trajectory pointer column. See ``CHSpanReader.scalar_metrics_by_trace_ids``.
    """

    id: str
    trace_id: str
    parent_span_id: str
    latency_ms: int
    cost: float | None
    total_tokens: int
    name: str = ""
    observation_type: str = ""
    status: str = ""
    status_message: str = ""
    model: str = ""
    start_time: datetime | None = None
    end_time: datetime | None = None


# The columns ``scalar_metrics_by_trace_ids`` reads, in ``SpanScalarMetrics``
# order. No input/output and no trajectory pointer: the read never hydrates
# and never asks for the trajectory read state, so neither a hydration delay
# nor a failed read-state probe can fail it. ``cost`` is NULL where the
# CHSpan decode would make it None (an unknown price is not a zero).
_SCALAR_METRIC_COLUMNS: tuple[str, ...] = (
    "id",
    "trace_id",
    "parent_span_id",
    "latency_ms",
    "if(attrs_string['fi.cost.kind'] = 'unknown', NULL, cost) AS cost",
    "total_tokens",
    "name",
    "observation_type",
    "status",
    "status_message",
    "model",
    "start_time",
    "end_time",
)


@dataclass(frozen=True)
class BoundedSpanList:
    """A capped span read (``CHSpanReader.list_by_session_bounded``).

    ``spans`` holds at most the cap; ``total`` is how many rows the uncapped
    read would have returned, so a caller can say "N of M"."""

    spans: list[CHSpan]
    total: int

    @property
    def truncated(self) -> bool:
        return self.total > len(self.spans)

    def __len__(self) -> int:
        return len(self.spans)


# Stable column ordering for the CH query. JSON columns wrapped in toJSONString
# so clickhouse-connect can decode them (it cannot yet handle the typed JSON
# column type in result rows — see DECISIONS #015, #018 of the migration).
#
# The toString() id columns are aliased with a ``_str`` suffix, NOT their bare
# column name. A ``toString(project_id) AS project_id`` alias SHADOWS the real
# key column, so a ``WHERE project_id = %(pid)s`` in the same query resolves to
# the alias (a function of the key) and the primary-key index can no longer prune —
# turning every project/org-scoped read into a full-table scan. Decoding is
# positional (``_row_to_chspan`` zips _DATA_KEYS), so the alias name is free to
# differ from the CHSpan field name.
_READ_COLUMNS: tuple[str, ...] = (
    "id",
    "toString(project_id) AS project_id_str",
    "trace_id",
    "parent_span_id",
    "name",
    "observation_type",
    "operation_name",
    "start_time",
    "end_time",
    "latency_ms",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "status",
    "status_message",
    "toString(org_id) AS org_id_str",
    "toString(project_version_id) AS project_version_id_str",
    "toString(end_user_id) AS end_user_id_str",
    "toString(trace_session_id) AS trace_session_id_str",
    "toString(prompt_version_id) AS prompt_version_id_str",
    "toString(prompt_label_id) AS prompt_label_id_str",
    "toString(custom_eval_config_id) AS custom_eval_config_id_str",
    "input",
    "output",
    "tags",
    "span_events",
    "toJSONString(metadata) AS metadata",
    "toJSONString(resource_attrs) AS resource_attrs",
    # attributes_extra is a plain String column (schema 013); no toJSONString wrapper.
    "attributes_extra",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
    "llm_request_model",
    "llm_response_model",
    "embedding_model",
    "streaming",
    "temperature",
    "top_p",
    "max_tokens",
    "eval_status",
    "semconv_source",
    "is_deleted",
    "trace_name",
    "created_at",
)

_TRAJECTORY_READ_COLUMNS: tuple[str, ...] = _READ_COLUMNS + TRAJECTORY_SPAN_COLUMNS

_SELECT_SQL = ", ".join(_READ_COLUMNS)
_TRAJECTORY_SELECT_SQL = ", ".join(_TRAJECTORY_READ_COLUMNS)

# Same positional shape with the heavy JSON columns stubbed to '' — decoding
# attributes_extra/span_events/resource_attrs dominates wide reads (a voice
# conversation root carries its whole raw_log there). _row_to_chspan works
# unchanged; the stubbed fields just come back empty.
_HEAVY_COLUMNS = {
    "span_events",
    "toJSONString(resource_attrs) AS resource_attrs",
    "attributes_extra",
}
_LEAN_SELECT_SQL = ", ".join(
    "''" if col in _HEAVY_COLUMNS else col for col in _READ_COLUMNS
)
_TRAJECTORY_LEAN_SELECT_SQL = ", ".join(
    "''" if col in _HEAVY_COLUMNS else col for col in _TRAJECTORY_READ_COLUMNS
)


def _projects_pointers() -> bool:
    """Whether this call's read state projects the 040 pointer columns.

    The state is the one pinned for the call (``read_state_snapshot``), else
    the cached probe result: READY latches, so SQL built under one state is
    never decoded or hydrated under an earlier one.
    """
    return trajectory_read_state().projects_pointers


def _active_read_columns() -> tuple[str, ...]:
    return _TRAJECTORY_READ_COLUMNS if _projects_pointers() else _READ_COLUMNS


def _active_select_sql(
    include_heavy: bool,
    *,
    include_simulation_mark: bool = False,
) -> str:
    # One read-state decision per call (_projects_pointers), so the SQL and
    # its decoding/hydration agree on whether the 040 pointer columns exist.
    if include_heavy:
        return _TRAJECTORY_SELECT_SQL if _projects_pointers() else _SELECT_SQL
    if not include_simulation_mark:
        return _TRAJECTORY_LEAN_SELECT_SQL if _projects_pointers() else _LEAN_SELECT_SQL
    from tracer.services.simulation_visibility import (
        RESOURCE_MARK_KEY,
        SIMULATION_ORIGIN_VALUE,
        resource_mark_sql,
    )

    sim_resource_expr = (
        f"if({resource_mark_sql(schema='v2')}, "
        f"'{{\"{RESOURCE_MARK_KEY}\":\"{SIMULATION_ORIGIN_VALUE}\"}}', '') "
        "AS resource_attrs"
    )
    cols = _active_read_columns()
    return ", ".join(
        sim_resource_expr
        if col == "toJSONString(resource_attrs) AS resource_attrs"
        else ("''" if col in _HEAVY_COLUMNS else col)
        for col in cols
    )


# ClickHouse 25.3 turns skip indexes OFF under FINAL by default. A trace-id-keyed
# read of this table has no usable primary-key prefilter (trace_id is below the PK),
# so the ``idx_trace_id`` (and roots' ``parent_span_id``) bloom skip indexes are the
# only thing that prunes it — without them FINAL does a full in-order merge across
# every part and the per-part granule buffers blow the memory limit. Re-enable them.
#
# Correctness under non-exact FINAL (25.3 has no exact_mode): a skip index is only
# safe here if it filters a column that is STABLE across a row's ReplacingMergeTree
# versions — otherwise it could prune the granule holding the latest version and
# resurrect an older one. ``trace_id`` / ``parent_span_id`` are sorting-key / stable
# columns, so their bloom indexes are safe. The one hazard is the minmax index on
# ``is_deleted`` (which DOES change across versions): the caller must therefore NOT
# pass an ``is_deleted = 0`` predicate alongside this setting — the two-arg
# ReplacingMergeTree(_version, is_deleted) engine already drops deleted rows under
# FINAL, so the predicate is redundant and only arms the resurrection bug.
_FINAL_SKIP_INDEX_SETTINGS = {"use_skip_indexes_if_final": 1}


def _utc_text(value: datetime) -> str:
    """UTC text with microseconds for ``toDateTime64(..., 6, 'UTC')``."""
    if value.tzinfo is None:
        raise ValueError("naive datetime")
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


# ``root_trace_ids_matching``: the root rows of one chunk of traces in one
# project, every live version (no FINAL). Both scopes are registered with the
# logical SQL's fragment allowlist.
_ROOT_SEARCH_CTE = "WITH rs_traces AS (SELECT arrayJoin(%(tids)s) AS rs_trace_id) "
_ROOT_SEARCH_ROWS = "rs_rows"
_ROOT_SEARCH_PROJECT = "project_id = %(pid)s"
_ROOT_SEARCH_SCOPE = trajectory_sql.scope_fragment(
    "trace_id IN (SELECT rs_trace_id FROM rs_traces) "
    "AND (parent_span_id IS NULL OR empty(parent_span_id))"
)
_ROOT_SEARCH_ROW_SCOPE = trajectory_sql.scope_fragment(
    f"{_ROOT_SEARCH_ROWS}.project_id = %(pid)s "  # noqa: S608 - fixed SQL
    f"AND {_ROOT_SEARCH_ROWS}.trace_id IN (SELECT rs_trace_id FROM rs_traces) "
    f"AND ({_ROOT_SEARCH_ROWS}.parent_span_id IS NULL "
    f"OR empty({_ROOT_SEARCH_ROWS}.parent_span_id))"
)
# The fallback's pass-through: every compacted root is a candidate.
_ROOT_SEARCH_COMPACTED = f"payload_encoding = '{ENCODING_ITEMS_V1}'"


def _root_search_attrs_sql(alias: str = "") -> str:
    """The attribute sources of a feed row's input: ``input.value`` or any
    transcript message's content, matched on ``%(q)s``."""
    a = f"{alias}." if alias else ""
    return (
        f"positionCaseInsensitiveUTF8({a}attrs_string['input.value'], %(q)s) > 0 "
        "OR arrayExists((rs_k, rs_v) -> "
        "startsWith(rs_k, 'conversation.transcript.') "
        "AND endsWith(rs_k, '.message.content') "
        "AND positionCaseInsensitiveUTF8(rs_v, %(q)s) > 0, "
        f"mapKeys({a}attrs_string), mapValues({a}attrs_string))"
    )


def _root_search_column_sql(*, compacted_pass_through: bool) -> str:
    """The search over the stored ``input`` column; with
    ``compacted_pass_through`` every compacted root matches too."""
    pass_through = f" OR {_ROOT_SEARCH_COMPACTED}" if compacted_pass_through else ""
    return (
        f"{_ROOT_SEARCH_CTE}SELECT DISTINCT trace_id FROM spans "  # noqa: S608 - fixed SQL
        f"PREWHERE {_ROOT_SEARCH_PROJECT} AND {_ROOT_SEARCH_SCOPE} "
        f"WHERE is_deleted = 0 AND ({_root_search_attrs_sql()} "
        f"OR positionCaseInsensitiveUTF8(input, %(q)s) > 0{pass_through})"
    )


def _root_search_logical_sql() -> str:
    """The search over the logical input text (``logical_text_join_sql``): the
    column on an inline root, the rebuilt text on a compacted one."""
    join, text = trajectory_sql.logical_text_join_sql(
        trajectory_sql.INPUT_SIDE,
        project_sql=_ROOT_SEARCH_PROJECT,
        alias=_ROOT_SEARCH_ROWS,
        join_alias="lc_in",
        span_scope_sql=_ROOT_SEARCH_SCOPE,
        row_scope_sql=_ROOT_SEARCH_ROW_SCOPE,
    )
    return (
        f"{_ROOT_SEARCH_CTE}SELECT DISTINCT {_ROOT_SEARCH_ROWS}.trace_id FROM "  # noqa: S608 - fixed SQL
        "(SELECT trace_id, project_id, parent_span_id, attrs_string, input, "
        "payload_encoding, payload_envelope FROM spans "
        f"PREWHERE {_ROOT_SEARCH_PROJECT} AND {_ROOT_SEARCH_SCOPE} "
        f"WHERE is_deleted = 0) AS {_ROOT_SEARCH_ROWS} {join} "
        f"WHERE ({_root_search_attrs_sql(_ROOT_SEARCH_ROWS)} "
        f"OR positionCaseInsensitiveUTF8({text}, %(q)s) > 0)"
    )


# A read "as of" a cutoff keeps a row only when its latest version was written by
# then: a row rewritten later has no eligible version. Both predicates must run
# after the FINAL merge, or an earlier version comes back. So nothing may move to
# PREWHERE, and the minmax index on ``created_at`` may not prune. The parameter is
# UTC text with microseconds: a bound datetime loses them.
_CUTOFF_WHERE = (
    "created_at <= toDateTime64(%(cutoff)s, 6, 'UTC') "
    "AND updated_at <= toDateTime64(%(cutoff)s, 6, 'UTC')"
)
_CUTOFF_SETTINGS = {
    **_FINAL_SKIP_INDEX_SETTINGS,
    "optimize_move_to_prewhere_if_final": 0,
    "ignore_data_skipping_indices": "auto_minmax_index_created_at",
}
# The sorting key of ``spans``: every version of a row shares it, so a FINAL read
# narrowed to whole keys still merges every version of each row it keeps.
_ROW_KEY_SQL = (
    "project_id, observation_type, service_name, "
    "toStartOfHour(start_time), trace_id, id"
)
# For a FINAL read filtered by session: a later version may move a span to another
# session or delete it, so neither a skip index nor PREWHERE may test that first.
_SESSION_MEMBER_SETTINGS = {
    "use_skip_indexes_if_final": 0,
    "optimize_move_to_prewhere_if_final": 0,
}
_FEED_TRACE_BATCH_SIZE = 1000
# Past this many trace ids one read of the projects' spans costs less than the
# batches. The trace_id bloom index passes a granule at 0.1% per id asked, so a
# 1,000-id batch already reads most granules, and every further batch reads them
# again.
_FEED_TRACE_SINGLE_READ_MIN = 5000
# About 20 MB of statement text, under the max_query_size below.
_FEED_TRACE_SINGLE_READ_MAX = 500_000
# One statement for the whole id list: it says how long it may be, how long it
# may run and how much it may hold before it spills. The bloom index prunes next
# to nothing for this many ids, so it is not evaluated.
_FEED_TRACE_SINGLE_READ_SETTINGS = {
    "max_query_size": 32 * 1024 * 1024,
    "max_execution_time": 60,
    "max_bytes_before_external_group_by": 2 * 1024 * 1024 * 1024,
    "use_skip_indexes": 0,
}
_SESSION_TRACE_IDS_BATCH_SIZE = 1000
# trace_units runs on the shared tables when someone opens Run Epoch on an issue: it
# may not run long or take much memory, whatever the project's size.
_TRACE_UNIT_SETTINGS = {
    "max_execution_time": 30,
    "max_memory_usage": 2_000_000_000,
    "max_threads": 2,
}
# Ids bound into one statement of a remap-aware read. Parameters are inlined
# (about 40 bytes a UUID) and ClickHouse parses at most max_query_size (256
# KiB) of a statement; the bounded survivor map binds its list twice.
_REMAP_ID_BATCH = 2500
# Span ids bound into one saved-tags lookup (same statement-size bound).
_SAVED_TAGS_ID_BATCH = 2500
_LIST_BY_IDS_HEAVY_BATCH_SIZE = 200
_LIST_BY_IDS_LIGHT_BATCH_SIZE = 1000

# FINAL merges every part covering the queried key range, so its cost tracks the
# project's span volume, not the number of ids asked for. On dev: a 500-id heavy
# read is 2,358ms / 3.4GiB peak under FINAL vs 123ms / 67MiB here, same rows
# (TH-7226). Opt-in per caller — this reader also backs feed / dataset / evals.
#
# This MUST equal the live table's ORDER BY — a shorter key over-collapses, a
# different one under-collapses, and either is silent. `test_sorting_key_matches
# _the_live_spans_table` pins it against system.tables so drift fails a test
# rather than a production read.
_SORTING_KEY_PARTS: tuple[str, ...] = (
    "project_id",
    "observation_type",
    "service_name",
    "toStartOfHour(start_time)",
    "trace_id",
    "id",
)
_SORTING_KEY = ", ".join(_SORTING_KEY_PARTS)

# Two key columns are unavailable under their own names inside the dedup
# subquery: project_id is exposed to callers as project_id_str, and service_name
# is not in the read set at all. Both are re-selected under private aliases, and
# the LIMIT 1 BY clause is DERIVED from the key above rather than restated, so
# the two cannot drift apart.
_DEDUP_KEY_ALIASES = {
    "project_id": "_dedup_project",
    "service_name": "_dedup_service",
}
_DEDUP_KEY = ", ".join(
    _DEDUP_KEY_ALIASES.get(part, part) for part in _SORTING_KEY_PARTS
)


def _output_name(column: str) -> str:
    """The name a ``_READ_COLUMNS`` entry exposes to an enclosing query."""
    return column.rsplit(" AS ", 1)[-1].strip() if " AS " in column else column.strip()


def _named_select(include_heavy: bool, read: tuple[str, ...] | None = None) -> str:
    """``_SELECT_SQL`` / ``_LEAN_SELECT_SQL`` with the stubs named, so an
    enclosing query can project them (``'' AS span_events``, not a bare ``''``)."""
    cols = _active_read_columns() if read is None else read
    return ", ".join(
        f"'' AS {_output_name(col)}"
        if not include_heavy and col in _HEAVY_COLUMNS
        else col
        for col in cols
    )


def _dedup_sql(
    where: str,
    order_by: str,
    *,
    include_heavy: bool,
    read: tuple[str, ...] | None = None,
    latest_where: str = "",
    extra_inner: tuple[str, ...] = (),
) -> str:
    """ReplacingMergeTree resolved without ``FINAL``. Same column shape/order as
    the FINAL read, so ``_row_to_chspan`` decodes it unchanged.

    ``is_deleted = 0`` MUST stay on the outer query: filtered inside the dedup,
    a row whose newest version is deleted resurrects as its older live version.
    For the same reason ``where`` may only filter columns every version of a
    row shares; ``latest_where`` filters the newest version, after the dedup.

    ``read`` narrows only the OUTER projection: the dedup key spans columns no
    caller asks for (``service_name``, ``observation_type``), so the subquery
    keeps reading the full set.
    """
    active_read = _active_read_columns()
    outer_read = active_read if read is None else read
    projection = ", ".join(_output_name(col) for col in outer_read)
    latest = f" AND {latest_where}" if latest_where else ""
    aliases = ", ".join(
        [
            *(f"{col} AS {alias}" for col, alias in _DEDUP_KEY_ALIASES.items()),
            *extra_inner,
        ]
    )
    return (
        f"SELECT {projection} FROM ("
        f" SELECT {_named_select(include_heavy, active_read)}, {aliases}"
        f" FROM spans WHERE {where}"
        f" ORDER BY _version DESC"
        f" LIMIT 1 BY {_DEDUP_KEY}"
        f") WHERE is_deleted = 0{latest} {order_by}"
    )


# Order in which result_rows columns arrive — bare names (no `AS` aliases) for the
# row→dataclass mapping below.
_DATA_KEYS: tuple[str, ...] = (
    "id",
    "project_id",
    "trace_id",
    "parent_span_id",
    "name",
    "observation_type",
    "operation_name",
    "start_time",
    "end_time",
    "latency_ms",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "status",
    "status_message",
    "org_id",
    "project_version_id",
    "end_user_id",
    "trace_session_id",
    "prompt_version_id",
    "prompt_label_id",
    "custom_eval_config_id",
    "input",
    "output",
    "tags",
    "span_events",
    "metadata",
    "resource_attrs",
    "attributes_extra",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
    "llm_request_model",
    "llm_response_model",
    "embedding_model",
    "streaming",
    "temperature",
    "top_p",
    "max_tokens",
    "eval_status",
    "semconv_source",
    "is_deleted",
    "trace_name",
    "created_at",
)

_TRAJECTORY_DATA_KEYS: tuple[str, ...] = _DATA_KEYS + TRAJECTORY_SPAN_COLUMNS

# Allowlist for the ``columns`` projection arg: logical name (the CHSpan field)
# → the ``_TRAJECTORY_READ_COLUMNS`` entry that produces it. Caller strings are
# resolved through this map, never interpolated. ``strict`` pins the two tuples
# together — a column added to one and not the other shifts the positional decode.
_PROJECTION_SQL: dict[str, str] = dict(
    zip(_TRAJECTORY_DATA_KEYS, _TRAJECTORY_READ_COLUMNS, strict=True)
)


def _projection_columns(columns: list[str]) -> tuple[str, ...]:
    """The ``_READ_COLUMNS`` entries a caller's ``columns`` list selects.

    The ``_str`` aliases are kept as-is: decoding is positional, and re-aliasing
    an expression to its bare column name would shadow the key column and defeat
    primary-key pruning (see ``_READ_COLUMNS``).
    """
    if not columns:
        raise ValueError("columns must name at least one span column")
    unknown = [c for c in columns if c not in _PROJECTION_SQL]
    if not _projects_pointers():
        # Before 040 is applied these columns do not exist in ClickHouse.
        unknown.extend(c for c in columns if c in TRAJECTORY_SPAN_COLUMNS)
    if unknown:
        raise ValueError(f"unknown span column(s): {', '.join(unknown)}")
    return tuple(_PROJECTION_SQL[c] for c in columns)


_EXPORT_COLUMN_SQL: dict[str, str] = {
    "project_id": "toString(project_id)",
    "trace_id": "trace_id",
    "trace_session_id": "toString(trace_session_id)",
    "parent_span_id": "parent_span_id",
    "name": "name",
    "observation_type": "observation_type",
    "operation_name": "operation_name",
    "start_time": "start_time",
    "end_time": "end_time",
    "latency_ms": "latency_ms",
    "model": "model",
    "provider": "provider",
    "prompt_tokens": "prompt_tokens",
    "completion_tokens": "completion_tokens",
    "total_tokens": "total_tokens",
    "cost": "cost",
    "status": "status",
    "status_message": "status_message",
    "tags": "tags",
    "metadata": "toJSONString(metadata)",
    "span_events": "span_events",
    "resource_attrs": "toJSONString(resource_attrs)",
    "input": "input",
    "output": "output",
    "attrs_string": "attrs_string",
    "attrs_number": "attrs_number",
    "attrs_bool": "attrs_bool",
    "attributes_extra": "attributes_extra",
    "eval_status": "eval_status",
    "semconv_source": "semconv_source",
    "input_item_hashes": "input_item_hashes",
    "output_item_hashes": "output_item_hashes",
    "tool_def_hashes": "tool_def_hashes",
    "item_scope_id": "item_scope_id",
    "payload_encoding": "payload_encoding",
    "payload_envelope": "payload_envelope",
    # Read with the pointers only: tells replica lag from lost items.
    "created_at": "created_at",
    # Read only when saved tags overlay an export: the project each span was
    # read from scopes its saved-tags lookup.
    "saved_tags_project": "toString(project_id)",
}

_EXPORT_FIELD_COLUMNS: dict[str, set[str]] = {
    "project": {"project_id"},
    "project_id": {"project_id"},
    "trace": {"trace_id"},
    "trace_id": {"trace_id"},
    "session_id": {"trace_session_id"},
    "trace_session_id": {"trace_session_id"},
    "parent_span_id": {"parent_span_id"},
    "id": set(),
    "name": {"name"},
    "observation_type": {"observation_type"},
    "operation_name": {"operation_name"},
    "start_time": {"start_time"},
    "end_time": {"end_time"},
    "latency_ms": {"latency_ms"},
    "model": {"model"},
    "provider": {"provider"},
    "prompt_tokens": {"prompt_tokens"},
    "completion_tokens": {"completion_tokens"},
    "total_tokens": {"total_tokens"},
    "cost": {"cost"},
    "status": {"status"},
    "status_message": {"status_message"},
    "tags": {"tags"},
    "metadata": {"metadata"},
    "span_events": {"span_events"},
    "resource_attributes": {"resource_attrs"},
    "resource_attrs": {"resource_attrs"},
    "input": {"input"},
    "output": {"output"},
    "span_attributes": {
        "attrs_string",
        "attrs_number",
        "attrs_bool",
        "attributes_extra",
    },
    "model_parameters": {"attributes_extra"},
    "input_images": {"attributes_extra"},
    "eval_input": {"attributes_extra"},
    "eval_attributes": {"attributes_extra"},
    "eval_status": {"eval_status"},
    "semconv_source": {"semconv_source"},
}


_EXPORT_HYDRATION_ONLY_COLUMNS = frozenset({"created_at"})
# Added by the saved-tags overlay itself, never selected because a caller
# named it.
_EXPORT_OVERLAY_ONLY_COLUMNS = frozenset({"saved_tags_project"})


def _export_columns_for_fields(field_names: set[str]) -> set[str]:
    columns: set[str] = set()
    for field_name in field_names:
        columns.update(_EXPORT_FIELD_COLUMNS.get(field_name, {field_name}))
    # The trajectory pointer columns (and created_at, read beside them) are
    # internal: added by the hydration path itself, never selected because a
    # caller named them.
    return {
        column
        for column in columns
        if column in _EXPORT_COLUMN_SQL
        and column not in TRAJECTORY_SPAN_COLUMNS
        and column not in _EXPORT_HYDRATION_ONLY_COLUMNS
        and column not in _EXPORT_OVERLAY_ONLY_COLUMNS
    }


def _export_select_sql(
    columns: Iterable[str], where: list[str], *, packed: bool
) -> tuple[str, list[str]]:
    """An export read's SQL and the row keys of its result columns.

    Unpacked (no pointer columns projected), each column is its own
    ``argMax(col, _version)``: exactly the dev SQL. Packed, every column
    comes from ONE ``argMax`` over a tuple, so two physical rows of a span
    with an equal ``_version`` (an items_v1 row and its inline copy) never
    mix into a preview labelled inline; the tuple is unpacked in an outer
    SELECT, so the result columns stay ``id, *columns`` in order.
    """
    ordered = sorted(columns)
    packed = packed and bool(ordered)
    # Never alias an aggregate to the bare key column name (`project_id`),
    # or ClickHouse 25.3's analyzer rejects `PREWHERE project_id = ...`
    # with Code 184 ILLEGAL_AGGREGATION.
    sql_aliases = [
        f"{column}_str" if column in ("project_id", "trace_session_id") else column
        for column in ordered
    ]
    grouped = (
        "FROM spans "
        f"PREWHERE {' AND '.join(where)} "
        "GROUP BY id "
        "HAVING argMax(is_deleted, _version) = 0"
    )
    if not packed:
        select = ", ".join(
            [
                "id",
                *(
                    f"argMax({_EXPORT_COLUMN_SQL[column]}, _version) AS {alias}"
                    for column, alias in zip(ordered, sql_aliases, strict=True)
                ),
            ]
        )
        return f"SELECT {select} {grouped}", ["id", *ordered]
    tuple_sql = ", ".join(_EXPORT_COLUMN_SQL[column] for column in ordered)
    unpacked = ", ".join(
        f"tupleElement(latest_export_row, {i}) AS {alias}"
        for i, alias in enumerate(sql_aliases, start=1)
    )
    sql = (
        f"SELECT id, {unpacked} FROM ("
        f"SELECT id, argMax(tuple({tuple_sql}), _version) AS latest_export_row "
        f"{grouped}"
        ") AS latest_export_spans"
    )
    return sql, ["id", *ordered]


# CH returns the toString() forms with literal 'NULL' for missing UUIDs in some
# 25.x patch versions; normalize either case to None.
_NULLABLE_ID_KEYS: tuple[str, ...] = (
    "org_id",
    "project_version_id",
    "end_user_id",
    "trace_session_id",
    "prompt_version_id",
    "prompt_label_id",
    "custom_eval_config_id",
)


def _row_to_dict(keys: tuple[str, ...] | list[str], row: tuple) -> dict[str, Any]:
    d = dict(zip(keys, row, strict=False))
    for k in _NULLABLE_ID_KEYS:
        if k in d:
            v = d[k]
            d[k] = (
                None
                if v in (None, "", "NULL", "00000000-0000-0000-0000-000000000000")
                else v
            )
    return d


def _row_to_chspan(row: tuple, keys: tuple[str, ...] | None = None) -> CHSpan:
    row_keys = (
        keys
        if keys is not None
        else (
            _TRAJECTORY_DATA_KEYS
            if len(row) == len(_TRAJECTORY_DATA_KEYS)
            else _DATA_KEYS
        )
    )
    data = _row_to_dict(row_keys, row)
    if (data.get("attrs_string") or {}).get("fi.cost.kind") == "unknown":
        data["cost"] = None
    for hash_key in ("input_item_hashes", "output_item_hashes", "tool_def_hashes"):
        if hash_key in data:
            raw_val = data[hash_key]
            data[hash_key] = tuple(str(x) for x in raw_val) if raw_val else ()
    if "payload_encoding" in data and not data["payload_encoding"]:
        data["payload_encoding"] = ENCODING_INLINE
    return CHSpan(**data)


def _clip_span_io_fields(span: CHSpan, max_chars: int) -> CHSpan:
    """``span`` with string ``input`` / ``output`` cut to ``max_chars``
    characters, the Python twin of ``substringUTF8(col, 1, max_chars)``."""
    updates: dict[str, Any] = {}
    for name in ("input", "output"):
        value = getattr(span, name, None)
        if isinstance(value, str) and len(value) > max_chars:
            updates[name] = value[:max_chars]
    return replace(span, **updates) if updates else span


# A numeric zero remains in the legacy Float64 column for unpriced native
# usage. A mixed sum without its coverage marker is not a complete price.
# A NULL cost, where the column is nullable, is no more known than a marked one.
# Non-additive parent summaries and tokenless activity spans
# do not introduce an unknown charge by themselves.
_UNKNOWN_COST = (
    "(attrs_string['fi.cost.kind'] = 'unknown' OR cost IS NULL) "
    "AND attrs_string['fi.usage.contribution'] != 'none' "
    "AND (total_tokens > 0 OR prompt_tokens > 0 OR completion_tokens > 0 "
    "OR observation_type = 'llm' "
    "OR attrs_string['fi.usage.scope'] = 'turn')"
)
_COMPLETE_COST_SUM = f"if(countIf({_UNKNOWN_COST}) > 0, NULL, sum(cost))"


def _known_cost(value: float | None) -> float | None:
    return float(value) if value is not None else None


def _as_uuid(value: object) -> str | None:
    """``value`` as ClickHouse's ``toString`` writes a UUID, or None if it
    isn't one."""
    try:
        return str(uuid.UUID(str(value).strip()))
    except ValueError:
        return None


def _uuid_text(value: object) -> str:
    """``value`` as ClickHouse's ``toString`` writes it, when it is a UUID."""
    return _as_uuid(value) or str(value).strip()


def _whole_session_batches(aliases: dict[str, str]) -> Iterator[dict[str, str]]:
    """``{raw id -> survivor}`` in batches of ``_SESSION_TRACE_IDS_BATCH_SIZE``
    ids, one session's ids always in one batch: a count of its distinct traces
    can't be added up from two."""
    sessions: dict[str, list[str]] = {}
    for raw, survivor in aliases.items():
        sessions.setdefault(survivor, []).append(raw)
    batch: dict[str, str] = {}
    for survivor, raw_ids in sessions.items():
        if batch and len(batch) + len(raw_ids) > _SESSION_TRACE_IDS_BATCH_SIZE:
            yield batch
            batch = {}
        batch.update(dict.fromkeys(raw_ids, survivor))
    if batch:
        yield batch


@dataclass(frozen=True)
class TraceUnit:
    """A trace's root as an evidence import reads it: its type, its session (the
    survivor, when the session was consolidated) and its start."""

    observation_type: str
    session_id: str | None
    start_time: datetime


@dataclass(frozen=True)
class SessionRootId:
    """A trace's earliest root in a session, as ids: the session id asked for,
    the trace, the root span and its start."""

    trace_session_id: str
    trace_id: str
    id: str
    start_time: datetime


@dataclass(frozen=True)
class SpanUsage:
    """What a session or a trace used, over every live span of it as Observe's
    lists count them: the cost (None when a billable span's price is unknown),
    the tokens, and how many of its traces hold a failed span."""

    cost: float | None
    tokens: int
    failed_traces: int


def _span_usage_sql(*, key: str, spans: str) -> str:
    """One row for each ``key`` of ``spans`` (project-scoped, as ``rs``): its
    usage by the reducer the Sessions and Trace lists share
    (``usage_aggregate_sql``), so a summary that repeats its model calls counts
    once and an unknown price is never a zero."""
    from tracer.services.clickhouse.query_builders.trace_usage import (
        deterministic_sum_sql,
        usage_aggregate_sql,
    )

    usage = usage_aggregate_sql(
        prefix="rs.", coverage="rs.usage_coverage", materialized=True
    )
    return (
        "SELECT toString(usage_key), "
        "if(countIf(isNull(usage_cost)) > 0, CAST(NULL, 'Nullable(Float64)'), "
        f"{deterministic_sum_sql('usage_cost')}), "
        "sum(usage_tokens), sum(trace_failed) "
        "FROM (SELECT usage_key, trace_failed, usage_metrics.2 AS usage_cost, "
        "usage_metrics.3 AS usage_tokens "
        f"FROM (SELECT {key} AS usage_key, rs.trace_id AS usage_trace, "
        f"max(rs.span_failed) AS trace_failed, {usage} "
        f"FROM {spans} GROUP BY usage_key, usage_trace"
        ") AS trace_usage ARRAY JOIN trace_usage_metrics AS usage_metrics"
        ") GROUP BY usage_key"
    )


def _usage_span_columns() -> str:
    """What ``_span_usage_sql`` reads of a span."""
    from tracer.services.clickhouse.query_builders.trace_usage import (
        usage_coverage_sql,
    )

    coverage = usage_coverage_sql(
        attrs="spans.attrs_string", prefix="spans.", include_summary=True
    )
    return (
        "trace_session_id, trace_id, id, parent_span_id, name, observation_type, "
        "cost, total_tokens, prompt_tokens, completion_tokens, "
        "toUInt8(upper(status) = 'ERROR') AS span_failed, "
        f"{coverage} AS usage_coverage"
    )


def _usage_days(since: datetime | None) -> tuple[str, dict[str, str]]:
    """The predicate that leaves out the spans of the days before ``since``, and
    its parameter; nothing without one. By whole days, as the table is
    partitioned: every version of a row starts in the same hour, so a FINAL read
    keeps all of them or none."""
    if since is None:
        return "", {}
    day = since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC)
    return (
        " AND toDate(start_time) >= toDate(%(since_day)s)",
        {"since_day": day.date().isoformat()},
    )


def _span_usage(row) -> SpanUsage:
    _, cost, tokens, failed = row
    return SpanUsage(
        cost=None if cost is None else float(cost),
        tokens=int(tokens or 0),
        failed_traces=int(failed or 0),
    )


def _deadline_settings(deadline: ReadDeadline | None) -> dict[str, Any]:
    """``_TRACE_UNIT_SETTINGS``, stopping the statement at what is left of
    ``deadline`` (``ReadDeadlineExceeded`` when too little is left to send it)."""
    settings: dict[str, Any] = dict(_TRACE_UNIT_SETTINGS)
    if deadline is not None:
        cap_ms = deadline.remaining_ms(settings["max_execution_time"] * 1000)
        settings["max_execution_time"] = max(1, (cap_ms + 999) // 1000)
    return settings


def _wall_only_settings(
    base: dict[str, Any], deadline: ReadDeadline | None
) -> dict[str, Any]:
    """Keep ``base`` and add only ``max_execution_time`` from ``deadline``."""
    if deadline is None:
        return base
    return {
        **base,
        "max_execution_time": _deadline_settings(deadline)["max_execution_time"],
    }


def _norm(v: Any) -> str | None:
    return (
        None
        if v in (None, "", "NULL", "00000000-0000-0000-0000-000000000000")
        else str(v)
    )


class UnscopedSpanReadError(ValueError):
    """A span read that can return span content was called without a tenant
    scope (``project_id``, ``project_ids`` or ``org_id``).

    A trace, session, parent or span id is not unique across tenants: a
    replay, re-import or shared provider account writes the same id into
    several projects and organizations. A read keyed only by such an id
    returns whichever tenant's copy ClickHouse finds, so these reads refuse to
    run without the scope the caller has already verified."""


class ConflictingSpanOwnerError(ValueError):
    """A read for a verified organization found a span whose latest version is
    tagged with a different organization.

    A NULL tag is a collector row that never carried one. Any other value names
    another owner, so the read refuses instead of returning that span."""


def _scope_project_ids(project_ids: Iterable[str] | None) -> tuple[str, ...] | None:
    """``project_ids`` as the de-duplicated tuple the SQL binds, or None."""
    if project_ids is None:
        return None
    return tuple(dict.fromkeys(str(pid) for pid in project_ids))


def _require_scope(
    method: str,
    *,
    project_id: str | None = None,
    project_ids: tuple[str, ...] | None = None,
    org_id: str | None = None,
) -> None:
    """Raise ``UnscopedSpanReadError`` unless the read carries a tenant scope.

    The test is the one each method uses to add its predicate (a truthy
    ``project_id`` / ``org_id``), so an empty string or None is no scope. A
    ``project_ids`` tuple, even an empty one, is a scope: an empty tuple
    reads nothing."""
    if project_id or org_id or project_ids is not None:
        return
    raise UnscopedSpanReadError(
        f"CHSpanReader.{method} needs project_id, project_ids or org_id: "
        "the same trace, session or span id can exist in more than one project"
    )


@dataclass(frozen=True)
class _ReadScope:
    """The tenant scope a read's SQL applied, used to check each row before
    it is hydrated from ``trajectory_items``. ``project_ids`` None means the
    read did not pin projects (an org-only read); ``org_id`` None likewise."""

    project_ids: frozenset[str] | None = None
    org_id: str | None = None

    @classmethod
    def of(
        cls,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        org_id: str | None = None,
    ) -> _ReadScope:
        allowed: frozenset[str] | None = None
        if project_id:
            allowed = frozenset({_uuid_text(project_id)})
        if project_ids is not None:
            listed = frozenset(_uuid_text(pid) for pid in project_ids)
            # The SQL ANDs both predicates when both are given.
            allowed = listed if allowed is None else allowed & listed
        return cls(
            project_ids=allowed,
            org_id=_uuid_text(org_id) if org_id else None,
        )

    def allows(self, project_id: object, org_id: object = None) -> bool:
        if self.project_ids is not None and (
            not project_id or _uuid_text(project_id) not in self.project_ids
        ):
            return False
        if self.org_id is not None and org_id is not None:
            return _uuid_text(org_id) == self.org_id
        return True


class CHSpanReader:
    """Read-only span fetcher over the ClickHouse `spans` ReplacingMergeTree
    (resolved via FINAL or, per read, the non-FINAL `_dedup_sql` LIMIT 1 BY).

    Thread-safe. Holds a clickhouse-connect HTTP client; safe to share between
    threads but each `query` call holds the connection briefly. For concurrent
    high-fanout reads (parallel eval runners) instantiate one reader per worker.
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 19001,
        username: str = "default",
        password: str = "",
        database: str = "default",
        timeout_sec: float = 9.5,
        server_enforced_readonly: bool = False,
        native_port: int | None = None,
    ):
        if server_enforced_readonly:
            if native_port is None:
                raise ValueError(
                    "native_port is required for a server-enforced read-only reader"
                )
            from tracer.services.clickhouse.server_readonly import (
                ServerEnforcedReadOnlyNativeClient,
            )

            self._client = ServerEnforcedReadOnlyNativeClient(
                host=host,
                port=native_port,
                username=username,
                password=password,
                database=database,
                application_read=True,
            )
        else:
            from tracer.services.clickhouse.application_read_transport import (
                create_application_read_http_client,
            )

            self._client = create_application_read_http_client(
                host=host,
                port=port,
                username=username,
                password=password,
                database=database,
                send_receive_timeout=timeout_sec,  # Finite initialization only.
                settings=current_settings() or None,
            )

    # The schema probe behind the read state runs on the configured CH25
    # endpoint unless a caller (or a test on a private database) sets
    # ``_read_state_probe`` to a ``ReadStateProbe`` for this reader's client.
    _read_state_probe = None

    @property
    def trajectory_read_probe(self):
        return self._read_state_probe

    def _traj_state(self) -> TrajectoryReadState:
        """This call's read state: the pinned snapshot, else probed."""
        return trajectory_read_state(self)

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ─── id-remap helper (P3b step1.5) ───────────────────────────────────────
    def _resolve_session_ids_to_canonical(
        self, session_ids: list[str]
    ) -> dict[str, str]:
        """Map ``{input trace_session_id -> survivor (canonical old) id}``.

        Resolve each caller id to its consolidation group's survivor, the one the
        span side resolves to, so the input side can't disagree: a new id, a
        non-survivor old, and the survivor all map to the survivor; an unmapped id
        (1:1 / net-new) maps to itself. Pre-flip a no-op (gate B). Only the touched
        groups are read. See ``remap_groups``.
        """
        ids = {str(s) for s in session_ids if s}
        groups = self.remap_groups("trace_session_id_remap", ids)
        return {i: groups.get(i, i) for i in ids}

    def remap_groups(self, remap_table: str, ids: Iterable[str]) -> dict[str, str]:
        """``{raw id -> survivor}`` for every id in a ``remap_table`` group that
        ``ids`` touch: the group's new id and each old id it consolidates. An
        id no group holds is left out; it is its own survivor.

        Only the touched groups are expanded (``bounded_survivor_map_subquery``):
        the global survivor map is a window over the whole remap table, which
        on production can pass the read memory ceiling by itself.
        """
        from tracer.services.clickhouse.v2.id_remap_sql import (
            bounded_survivor_map_subquery,
        )

        # Only a UUID can be in a remap table; anything else is its own survivor.
        ids = sorted({u for u in map(_as_uuid, ids) if u})
        bounded = bounded_survivor_map_subquery(remap_table, candidate_param="ids")
        groups: dict[str, str] = {}
        for start in range(0, len(ids), _REMAP_ID_BATCH):
            rows = self._client.query(
                f"SELECT toString(any_id), toString(survivor_id) FROM ({bounded})",
                parameters={"ids": tuple(ids[start : start + _REMAP_ID_BATCH])},
            ).result_rows
            groups.update((str(a), str(s)) for a, s in rows)
        return groups

    def resolve_ids(
        self, remap_table: str, ids: Iterable[str]
    ) -> tuple[dict[str, list[str]], dict[str, str]]:
        """For the ids asked, through ``remap_table``: ``{survivor -> the
        ids asked that resolve to it}`` (each as given), and ``{raw id ->
        survivor}`` for every raw id whose spans belong to one of those
        survivors: the ids a read must look for."""
        callers = list(dict.fromkeys(str(i) for i in ids if i))
        canonical = {caller: _uuid_text(caller) for caller in callers}
        groups = self.remap_groups(remap_table, canonical.values())
        askers: dict[str, list[str]] = {}
        for caller in callers:
            survivor = groups.get(canonical[caller], canonical[caller])
            askers.setdefault(survivor, []).append(caller)
        aliases = {raw: s for raw, s in groups.items() if s in askers}
        for survivor in askers:
            aliases.setdefault(survivor, survivor)
        return askers, aliases

    def _roots_resolved(
        self,
        *,
        column: str,
        remap_table: str,
        ids: list[str],
        project_id: str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[CHSpan]:
        """Lean root spans whose ``column`` resolves through ``remap_table`` to
        the survivor of an id in ``ids``, ordered by that id, then oldest first.
        The ids sort as text: the FINAL statements this replaced sorted them
        in ClickHouse's UUID order, which differs across ids (callers group
        by id, so only the order between ids changed). A root deleted in its
        latest version is left out, as FINAL on this ReplacingMergeTree(
        _version, is_deleted) table left it out.
        Each root comes back under every id asked for that resolves to its
        survivor: a straddler's or a consolidated group's roots read under the
        id asked for, and two ids of one group each get them. ``since`` and
        ``until`` bound a root's start time.

        No index can serve the resolved id, and a predicate on the raw id is
        unsafe before versions are merged: it can drop a root's latest version
        and keep an older one. So the read is narrowed to the traces holding a
        root with a raw id that resolves to a survivor asked for, found among
        all versions (a root whose id changed in a later version is still a
        candidate). ``trace_id`` and ``parent_span_id`` are the same in every
        version, so those traces' roots are reduced to their latest versions
        with ``LIMIT 1 BY`` rather than FINAL (on 1,000 sessions, the same rows
        at a fifth of FINAL's peak memory), and each root's latest raw id then
        decides membership. Inside the dedup the time bounds apply by hour,
        which every version of a row shares; exactly, to the latest version.
        """
        askers, aliases = self.resolve_ids(remap_table, ids)
        if not askers:
            return []
        raw_ids = sorted(aliases)
        params: dict[str, Any] = {"pid": str(project_id)}
        exact, hourly = [], []
        for op, name, bound in ((">=", "since", since), ("<=", "until", until)):
            if bound is None:
                continue
            params[name] = bound.astimezone(UTC).replace(tzinfo=None)
            params[f"{name}_hour"] = params[name].replace(
                minute=0, second=0, microsecond=0
            )
            exact.append(f"start_time {op} %({name})s")
            hourly.append(f"toStartOfHour(start_time) {op} %({name}_hour)s")
        root = "(parent_span_id IS NULL OR parent_span_id = '')"
        candidates = " AND ".join(
            ["project_id = %(pid)s", f"{column} IN %(raw)s", root, *exact]
        )
        sql = _dedup_sql(
            " AND ".join(
                [
                    "project_id = %(pid)s",
                    root,
                    *hourly,
                    f"trace_id IN (SELECT trace_id FROM spans WHERE {candidates})",
                ]
            ),
            "",
            include_heavy=False,
            latest_where=" AND ".join(exact),
        )
        out: list[CHSpan] = []
        for start in range(0, len(raw_ids), _REMAP_ID_BATCH):
            batch = raw_ids[start : start + _REMAP_ID_BATCH]
            rows = self._client.query(
                sql, parameters={**params, "raw": tuple(batch)}, settings={}
            ).result_rows
            # A root counts in the batch holding its latest id, so one whose id
            # moved between two batches' ids is read once.
            in_batch = set(batch)
            for row in rows:
                span = _row_to_chspan(row)
                raw = getattr(span, column)
                if raw in in_batch:
                    out.extend(
                        self._with_remapped_id(span, column, caller)
                        for caller in askers[aliases[raw]]
                    )
        out.sort(key=lambda s: (getattr(s, column), s.start_time, s.id))
        return self._hydrate_chspans(out, scope=_ReadScope.of(project_id=project_id))

    @staticmethod
    def _with_remapped_id(span: CHSpan, column: str, value: str) -> CHSpan:
        if column == "trace_session_id":
            return replace(span, trace_session_id=value)
        if column == "end_user_id":
            return replace(span, end_user_id=value)
        raise ValueError(f"Unsupported remapped span column: {column!r}")

    def _resolve_other(
        self, spans: list[CHSpan], column: str, remap_table: str
    ) -> list[CHSpan]:
        """The same spans with ``column`` (the id the read didn't select by)
        resolved to its survivor, so one session or user isn't read as two."""
        groups = self.remap_groups(remap_table, (getattr(s, column) for s in spans))
        return [
            self._with_remapped_id(s, column, groups[v])
            if (v := getattr(s, column)) in groups
            else s
            for s in spans
        ]

    def _session_alias_ids(self, survivor_id: str) -> list[str]:
        """Every raw ``trace_session_id`` that resolves to ``survivor_id``: the
        survivor itself and each id the remap consolidates onto it."""
        from tracer.services.clickhouse.v2.id_remap_sql import (
            bounded_survivor_map_subquery,
        )

        # Only the group the survivor belongs to is expanded: the whole-table
        # window map (survivor_map_subquery) can pass the read memory ceiling
        # on production, which is why remap_groups avoids it too.
        remap = bounded_survivor_map_subquery(
            "trace_session_id_remap", candidate_param="alias_candidates"
        )
        rows = self._client.query(
            "SELECT DISTINCT toString(any_id) "
            f"FROM ({remap}) "
            "WHERE survivor_id = toUUID(%(s)s)",
            parameters={"s": str(survivor_id), "alias_candidates": (str(survivor_id),)},
        ).result_rows
        return sorted({str(survivor_id), *(str(r[0]) for r in rows)})

    @staticmethod
    def _session_filter_remap() -> tuple[str, str]:
        """Return ``(join_clause, resolved_predicate)`` for a single-session
        equality filter on the bare ``spans FINAL`` scan.

        P3b step1.5 (DESIGN §3 / id_remap_sql): a flat (no per-session GROUP BY)
        ``spans`` aggregation filtered by ONE OLD curated ``trace_session_id``
        must also count a cross-cutover straddler's NEW-id spans. The caller adds
        ``join_clause`` after ``FROM spans FINAL`` and the ``resolved_predicate``
        (``<resolved> = %(sid)s``) to its WHERE list, binding ``%(sid)s`` to the
        OLD id. Pre-flip NO span matches a ``new_id`` → resolved id == own id →
        byte-identical no-op (gate B). The remap table only carries
        ``old_id``/``new_id``, so the unqualified span columns the surrounding
        query selects stay unambiguous under the join.
        """
        join = remap_left_join(
            "spans.trace_session_id", "trace_session_id_remap", "ts_remap"
        )
        predicate = (
            f"{resolved_id_expr('spans.trace_session_id', 'ts_remap')} = %(sid)s"
        )
        return join, predicate

    # ─── Single-row by id ────────────────────────────────────────────────────
    @staticmethod
    def _log_scope_violation(
        scope: _ReadScope, project_id: object, span_id: object
    ) -> None:
        logger.error(
            "trajectory_hydration_scope_violation span_id=%s project_id=%s "
            "allowed_project_ids=%s org_id=%s",
            span_id,
            project_id,
            sorted(scope.project_ids) if scope.project_ids is not None else None,
            scope.org_id,
        )

    def saved_span_tags(
        self, ids_by_project: Mapping[str, Iterable[str]]
    ) -> dict[tuple[str, str], list[str | dict[str, str]]]:
        """Saved tags of spans, ``{(project_id, span_id): tags}``, from one
        batched lookup per project. A span with no live saved row (or a row
        that cannot be read) is absent; a span whose saved list was cleared
        maps to ``[]``. Items keep their stored shape (a tag name or a
        ``{"name", "color"}`` object). Every lookup is scoped to the project
        its ids were read from.

        A missing ``saved_tags`` table (UNKNOWN_TABLE) reads as no saved
        tags; any other error is raised."""
        saved: dict[tuple[str, str], list[str | dict[str, str]]] = {}
        for project_id, span_ids in ids_by_project.items():
            unique = list(dict.fromkeys(str(i) for i in span_ids if i))
            for start in range(0, len(unique), _SAVED_TAGS_ID_BATCH):
                sql, params = build_saved_tags_query(
                    project_id=project_id,
                    entity_type=ENTITY_SPAN,
                    entity_ids=unique[start : start + _SAVED_TAGS_ID_BATCH],
                )
                rows: list[Any] = read_saved_tags_tolerant(
                    functools.partial(self._saved_tags_rows, sql, params),
                    default=[],
                )
                for span_id, tags in saved_tags_from_rows(rows).items():
                    saved[(_uuid_text(project_id), span_id)] = tags
        return saved

    def _saved_tags_rows(self, sql: str, params: dict[str, Any]) -> list[Any]:
        """The rows of one saved-tags lookup."""
        return list(self._client.query(sql, parameters=params).result_rows)

    def _overlay_saved_tags(
        self, spans: list[CHSpan], *, scope: _ReadScope
    ) -> list[CHSpan]:
        """``spans`` with the tags of each span that has a saved row replaced
        by the saved tags (an explicit empty list included). Order and length
        are preserved; spans outside ``scope`` are left as read."""
        ids_by_project: dict[str, list[str]] = {}
        for span in spans:
            if span.project_id and scope.allows(span.project_id, span.org_id):
                ids_by_project.setdefault(_uuid_text(span.project_id), []).append(
                    span.id
                )
        saved = self.saved_span_tags(ids_by_project) if ids_by_project else {}
        if not saved:
            return spans
        out: list[CHSpan] = []
        for span in spans:
            tags = saved.get((_uuid_text(span.project_id or ""), span.id))
            if tags is not None:
                span = replace(span, tags=tags_to_text(tags))
            out.append(span)
        return out

    def _overlay_saved_tags_dicts(
        self,
        rows: list[dict[str, Any]],
        *,
        project_key: str,
        scope: _ReadScope,
        project_id_fallback: str | None = None,
        names_only: bool = False,
    ) -> None:
        """Replace ``tags`` in place on each dict row that has a saved row. A
        row's project is its ``project_key`` value, or ``project_id_fallback``
        when it carries none; rows outside ``scope`` are left as read.

        ``names_only`` writes each tag as its name (a string item as is, an
        object item's ``name``), for the dataset export rows, so an export
        never carries a tag object."""
        ids_by_project: dict[str, list[str]] = {}
        for row in rows:
            pid = row.get(project_key) or project_id_fallback
            if pid and scope.allows(pid, row.get("org_id")):
                ids_by_project.setdefault(_uuid_text(pid), []).append(str(row["id"]))
        saved = self.saved_span_tags(ids_by_project) if ids_by_project else {}
        for row in rows:
            pid = row.get(project_key) or project_id_fallback
            tags = saved.get((_uuid_text(pid or ""), str(row["id"])))
            if tags is not None:
                row["tags"] = tags_to_text(tag_names(tags) if names_only else tags)

    def _hydrate_chspans(
        self, spans: list[CHSpan], *, scope: _ReadScope
    ) -> list[CHSpan]:
        """With ``FI_SAVED_TAGS_ENABLED`` on, replace each span's tags with its
        saved tags (one batched lookup per project). Then batch-hydrate Phase 1
        ``items_v1`` spans from ``trajectory_items``.

        The trajectory step issues ZERO queries when all spans use
        ``payload_encoding == 'inline'``.

        Only rows inside ``scope`` (the tenant scope the read's SQL applied)
        are hydrated. A row outside it cannot come back from a scoped read;
        if one does, it is logged as ``trajectory_hydration_scope_violation``
        and never filled from another tenant's items: its extracted sides
        are marked missing (as under the kill switch, with no fetch), so the
        preview is never labelled inline. Order and length are preserved.
        """
        if not spans:
            return spans
        if saved_tags_enabled():
            spans = self._overlay_saved_tags(spans, scope=scope)
        state = self._traj_state()
        if not state.projects_pointers:
            return spans
        allowed = [
            i
            for i, span in enumerate(spans)
            if scope.allows(span.project_id, span.org_id)
        ]
        if len(allowed) != len(spans):
            kept = set(allowed)
            for i, span in enumerate(spans):
                if i not in kept:
                    self._log_scope_violation(scope, span.project_id, span.id)

        def _query(sql: str, params: dict[str, Any]):
            return self._client.query(
                sql, parameters=params, settings=items_query_settings(params)
            ).result_rows

        if len(allowed) == len(spans):
            return hydrate_chspans(spans, _query, state=state)
        hydrated = (
            hydrate_chspans([spans[i] for i in allowed], _query, state=state)
            if allowed
            else []
        )
        kept = set(allowed)
        outside = [i for i in range(len(spans)) if i not in kept]
        unfetched = hydrate_chspans(
            [spans[i] for i in outside], _query, state=TrajectoryReadState.KILLED
        )
        out = list(spans)
        for i, span in zip(allowed, hydrated, strict=True):
            out[i] = span
        for i, span in zip(outside, unfetched, strict=True):
            out[i] = span
        return out

    def _hydrate_dict_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        scope: _ReadScope,
        project_id_fallback: str | None = None,
        attr_key: str = "attributes_extra",
    ) -> list[dict[str, Any]]:
        """Hydrate dict span rows in place; same scope rule as
        ``_hydrate_chspans``. A row's project is its ``project_id`` key, or
        ``project_id_fallback`` when the row does not carry one."""
        if not rows:
            return rows
        state = self._traj_state()
        if not state.projects_pointers:
            return rows
        in_scope = []
        outside = []
        for row in rows:
            row_pid = row.get("project_id") or project_id_fallback
            if scope.allows(row_pid, row.get("org_id")):
                in_scope.append(row)
            else:
                self._log_scope_violation(scope, row_pid, row.get("id", ""))
                outside.append(row)
        if outside:
            # Never filled from another tenant's items, and never labelled
            # inline: extracted sides are marked missing, nothing is fetched.
            hydrate_span_dicts(
                outside,
                lambda _sql, _params: [],
                project_id_fallback=project_id_fallback,
                attr_key=attr_key,
                state=TrajectoryReadState.KILLED,
                surface="span_reader_scope_violation",
            )
        if not in_scope:
            return rows

        def _query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            res = self._client.query(
                sql, parameters=params, settings=items_query_settings(params)
            ).result_rows
            return [
                {"scope_id": r[0], "item_hash": r[1], "content": r[2]}
                for r in res
                if len(r) >= 3
            ]

        hydrate_span_dicts(
            in_scope,
            _query,
            project_id_fallback=project_id_fallback,
            attr_key=attr_key,
            state=state,
            surface="span_reader",
        )
        return rows

    def get(
        self,
        span_id: str,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> CHSpan | None:
        """Equivalent to ObservationSpan.objects.get(id=span_id), returns None
        if absent (matches the pattern most callers wrap with try/except).

        ``project_id`` scopes to one tenant. ``project_ids`` restricts the
        read to a caller's projects. One of them is required
        (``UnscopedSpanReadError`` otherwise): a replay, re-import or shared
        provider account writes the same span id into several projects. The
        most recently written live copy wins, the rule the trace-detail read
        (``read_span_detail``) applies. One project can hold two copies as
        well: a span stored under two sort keys (another hour, type or
        service) is not one row to the engine.

        Non-FINAL: a FINAL point-read merge-reads every active part covering
        the project's key range, so its cost tracks the partition's part count,
        not the one target row — ~90 unmerged parts turned this lookup into a
        multi-GiB code-241 OOM. ``_dedup_sql`` resolves the ReplacingMergeTree
        via ``LIMIT 1 BY`` instead; without FINAL the ``idx_id`` bloom skip
        index prunes unaided."""
        pids = _scope_project_ids(project_ids)
        _require_scope("get", project_id=project_id, project_ids=pids)
        where = ["id = %(span_id)s"]
        params: dict[str, Any] = {"span_id": span_id}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            params["pids"] = pids
            if not params["pids"]:
                return None
            where.append("project_id IN %(pids)s")
        rows = self._client.query(
            _dedup_sql(
                " AND ".join(where),
                "ORDER BY _dedup_version DESC, project_id_str DESC,"
                " trace_id DESC, start_time DESC LIMIT 1",
                include_heavy=True,
                extra_inner=("_version AS _dedup_version",),
            ),
            parameters=params,
        ).result_rows
        if not rows:
            return None
        scope = _ReadScope.of(project_id=project_id, project_ids=pids)
        return self._hydrate_chspans([_row_to_chspan(rows[0])], scope=scope)[0]

    def newest_trace_project(
        self, trace_id: str, project_ids: Iterable[str]
    ) -> str | None:
        """The project holding the most recently written live copy of a trace.

        The rule ``read_trace_detail`` applies when one trace id is written into
        several of the caller's projects: newest live span version wins, ties
        broken by project id. ``None`` when no project in ``project_ids`` holds
        a live span of the trace.
        """
        return self.newest_trace_projects([trace_id], project_ids).get(str(trace_id))

    def newest_trace_projects(
        self, trace_ids: Iterable[str], project_ids: Iterable[str]
    ) -> dict[str, str]:
        """``{trace_id: project_id}``: :meth:`newest_trace_project` for many
        traces in one read. A trace no project in ``project_ids`` holds live
        is absent."""
        tids = tuple(dict.fromkeys(str(tid) for tid in trace_ids))
        pids = tuple(dict.fromkeys(str(pid) for pid in project_ids))
        if not tids or not pids:
            return {}
        rows = self._client.query(
            "SELECT toString(trace_id), toString(project_id) FROM ("
            " SELECT project_id, trace_id,"
            " argMax(is_deleted, _version) AS latest_is_deleted,"
            " max(_version) AS latest_version"
            " FROM spans"
            " PREWHERE project_id IN %(pids)s AND trace_id IN %(tids)s"
            " GROUP BY project_id, trace_id, id, start_time"
            ") WHERE latest_is_deleted = 0"
            " ORDER BY trace_id, latest_version DESC, toString(project_id) DESC"
            " LIMIT 1 BY trace_id",
            parameters={"pids": pids, "tids": tids},
        ).result_rows
        return {str(tid): str(pid) for tid, pid in rows}

    def newest_span_projects(
        self, span_ids: Iterable[str], project_ids: Iterable[str]
    ) -> dict[str, str]:
        """``{span_id: project_id}``: the project whose copy
        ``get(span_id, project_ids=project_ids)`` returns, for many spans in one
        read — the newest live version wins, ties broken as ``get`` breaks
        them. Reads only the key columns, so a fat span cannot blow the memory
        limit. A span no project in ``project_ids`` holds live is absent."""
        ids = tuple(dict.fromkeys(str(sid) for sid in span_ids))
        pids = tuple(dict.fromkeys(str(pid) for pid in project_ids))
        if not ids or not pids:
            return {}
        rows = self._client.query(
            "SELECT id, toString(project_id) FROM ("
            " SELECT project_id, trace_id, id, start_time,"
            " argMax(is_deleted, _version) AS latest_is_deleted,"
            " max(_version) AS latest_version"
            " FROM spans"
            " PREWHERE project_id IN %(pids)s AND id IN %(ids)s"
            " GROUP BY project_id, trace_id, id, start_time"
            ") WHERE latest_is_deleted = 0"
            " ORDER BY id, latest_version DESC, toString(project_id) DESC,"
            " trace_id DESC, start_time DESC"
            " LIMIT 1 BY id",
            parameters={"pids": pids, "ids": ids},
        ).result_rows
        return {str(sid): str(pid) for sid, pid in rows}

    # ─── One trace's curated fields (the `traces` store the list endpoints read)
    def get_trace_row(self, trace_id: str, *, project_id: str) -> dict | None:
        """Read one trace's curated fields from the CH ``traces`` table by
        (project, id).

        ``project_id`` is required: a trace id can be held by several projects
        and organizations, so an id-only read could return another tenant's
        row. A missing (``None`` / empty) project reads nothing and returns
        ``None``."""
        if not project_id:
            return None
        where = ["id = %(tid)s", "is_deleted = 0", "project_id = %(pid)s"]
        params: dict[str, Any] = {"tid": str(trace_id), "pid": str(project_id)}
        keys = (
            "id",
            "project_id",
            "project_version_id",
            "name",
            "session_id",
            "external_id",
            "tags",
            "metadata",
            "input",
            "output",
            "error",
            "error_analysis_status",
            "created_at",
        )
        cols = (
            "toString(id)",
            "toString(project_id)",
            "toString(project_version_id)",
            "name",
            "toString(session_id)",
            "external_id",
            "tags",
            "metadata",
            "input",
            "output",
            "error",
            "error_analysis_status",
            "created_at",
        )
        rows = self._client.query(
            f"SELECT {', '.join(cols)} FROM traces FINAL "
            f"WHERE {' AND '.join(where)} LIMIT 1",
            parameters=params,
        ).result_rows
        if not rows:
            return None
        return dict(zip(keys, rows[0], strict=False))

    # ─── All spans in a trace ────────────────────────────────────────────────
    def list_by_trace(
        self,
        trace_id: str,
        *,
        include_heavy: bool = True,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> list[CHSpan]:
        """Equivalent to ObservationSpan.objects.filter(trace=trace, deleted=False).

        Returned in start_time, id order so the eval runner's trace-walking
        logic sees spans in a deterministic chronological order. ``project_id``
        (one tenant) or ``project_ids`` (the caller's projects) is required:
        a trace id can be held by several projects and organizations
        (``UnscopedSpanReadError`` otherwise).

        With ``include_heavy=False`` the fat JSON columns (attributes_extra /
        span_events / resource_attrs) come back as '' — opt out when only
        scalar columns are needed (e.g. the lean-first eval path).

        ``trace_id`` sits below the primary-key prefix, so this prunes only via
        the ``idx_trace_id`` bloom — off under FINAL on CH 25.3 by default,
        leaving a full merge that OOMs on a fat (voice) trace's spans. Re-enable
        skip indexes (``trace_id`` is a stable sorting-key column, so safe).

        Each span is returned once per project (``_newest_copies``).
        """
        pids = _scope_project_ids(project_ids)
        _require_scope("list_by_trace", project_id=project_id, project_ids=pids)
        if pids is not None and not pids:
            return []
        select = _active_select_sql(include_heavy)
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = ["trace_id = %(trace_id)s"]
        params: dict[str, Any] = {"trace_id": trace_id}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        rows = self._client.query(
            f"SELECT {select} FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY start_time, id",
            parameters=params,
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        return self._hydrate_chspans(
            self._newest_copies(
                [_row_to_chspan(r) for r in rows],
                where,
                params,
                include_heavy=include_heavy,
            ),
            scope=_ReadScope.of(project_id=project_id, project_ids=pids),
        )

    def _newest_copies(
        self,
        spans: list[CHSpan],
        where: list[str],
        params: dict[str, Any],
        *,
        include_heavy: bool,
    ) -> list[CHSpan]:
        """``spans`` with each span id once per project, its newest live copy.

        ``FINAL`` keeps one row per sort key, so a span stored under two keys
        (another hour, type or service) comes back twice. Only then are the
        repeated ids read again, by version, within the caller's own ``where``
        and in the batches ``list_by_ids`` uses: a trace written under two
        services repeats every id, and the ids are inlined into the statement.
        A read with no repeated id sends nothing more.
        """
        seen: set[tuple[str, str]] = set()
        repeated: set[tuple[str, str]] = set()
        for span in spans:
            key = (span.project_id, span.id)
            (repeated if key in seen else seen).add(key)
        if not repeated:
            return spans
        sql = _dedup_sql(
            " AND ".join([*where, "id IN %(repeated_ids)s"]),
            "ORDER BY _dedup_version DESC, start_time DESC"
            " LIMIT 1 BY project_id_str, id",
            include_heavy=include_heavy,
            extra_inner=("_version AS _dedup_version",),
        )
        repeated_ids = sorted({span_id for _, span_id in repeated})
        batch_size = (
            _LIST_BY_IDS_HEAVY_BATCH_SIZE
            if include_heavy
            else _LIST_BY_IDS_LIGHT_BATCH_SIZE
        )
        newest: list[CHSpan] = []
        for start in range(0, len(repeated_ids), batch_size):
            rows = self._client.query(
                sql,
                parameters={
                    **params,
                    "repeated_ids": tuple(repeated_ids[start : start + batch_size]),
                },
            ).result_rows
            newest.extend(_row_to_chspan(r) for r in rows)
        return sorted(
            [
                *(s for s in spans if (s.project_id, s.id) not in repeated),
                *(s for s in newest if (s.project_id, s.id) in repeated),
            ],
            key=lambda span: (span.start_time, span.id),
        )

    def recent_tool_spans(
        self, trace_id: str, *, project_id: str, limit: int
    ) -> list[CHSpan]:
        """Latest tool spans for a bounded trace eval, in chronological order."""
        rows = self._client.query(
            f"SELECT {_SELECT_SQL} FROM spans FINAL "
            "WHERE trace_id = %(trace_id)s AND project_id = %(pid)s "
            "AND lower(observation_type) = 'tool' "
            "ORDER BY start_time DESC, id DESC LIMIT %(limit)s",
            parameters={
                "trace_id": str(trace_id),
                "pid": str(project_id),
                "limit": limit,
            },
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        return [_row_to_chspan(r) for r in reversed(rows)]

    def first_span_by_type(
        self,
        trace_id: str,
        observation_type: str,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> CHSpan | None:
        """First span of a given type in a trace, ordered by start_time.

        Single-row CH read — replaces listing every span in a trace just to
        find the first LLM/TOOL/etc. span.

        A trace id can be held by several projects (replays, re-imports), so
        ``project_id`` or ``project_ids`` is required
        (``UnscopedSpanReadError`` otherwise): it keeps another tenant's copy
        out of the answer, and ``project_id`` prunes by the primary-key
        prefix.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope("first_span_by_type", project_id=project_id, project_ids=pids)
        if pids is not None and not pids:
            return None
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS. Prunes via
        # the ``idx_trace_id`` bloom (off under FINAL without the setting).
        where = ["trace_id = %(trace_id)s", "lower(observation_type) = %(otype)s"]
        params: dict[str, Any] = {
            "trace_id": trace_id,
            "otype": observation_type.lower(),
        }
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        rows = self._client.query(
            f"SELECT {_active_select_sql(False)} FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY start_time, id LIMIT 1",
            parameters=params,
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        if not rows:
            return None
        return self._hydrate_chspans(
            [_row_to_chspan(rows[0])],
            scope=_ReadScope.of(project_id=project_id, project_ids=pids),
        )[0]

    # ─── All spans in a session ──────────────────────────────────────────────
    def list_by_session(
        self,
        session_id: str,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> list[CHSpan]:
        """For session-level evals (`EvalLogger.target_type='session'`).

        P3b step1.5 (DESIGN §3 / id_remap_sql): ``session_id`` is the OLD curated
        ``TraceSession.id`` (still the primary key). A cross-cutover straddler's
        NEW (deterministic-id) spans carry ``trace_session_id = new_id``; resolve
        each span's ``trace_session_id`` new→old through ``trace_session_id_remap``
        and match the OLD id on the RESOLVED value, so a session-level eval sees
        old + new spans as ONE session. The returned ``trace_session_id`` column
        stays the span's RAW id (these are real span rows). Pre-flip NO span
        matches a ``new_id``, so the resolved id == the span's own id and this is
        a byte-identical no-op (gate B).

        ``project_id`` or ``project_ids`` is required
        (``UnscopedSpanReadError`` otherwise): the primary-key prefix prunes
        the read and duplicate ids cannot mix spans across projects.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope("list_by_session", project_id=project_id, project_ids=pids)
        if pids is not None and not pids:
            return []
        remap_join = remap_left_join(
            "spans.trace_session_id", "trace_session_id_remap", "ts_remap"
        )
        resolved_ts = resolved_id_expr("spans.trace_session_id", "ts_remap")
        where = [f"{resolved_ts} = %(session_id)s", "is_deleted = 0"]
        params: dict[str, Any] = {"session_id": session_id}
        if project_id:
            where.append("spans.project_id = %(project_id)s")
            params["project_id"] = str(project_id)
        if pids is not None:
            where.append("spans.project_id IN %(pids)s")
            params["pids"] = pids
        rows = self._client.query(
            f"SELECT {_active_select_sql(True)} FROM spans FINAL "
            f"{remap_join} "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY start_time, id",
            parameters=params,
        ).result_rows
        return self._hydrate_chspans(
            [_row_to_chspan(r) for r in rows],
            scope=_ReadScope.of(project_id=project_id, project_ids=pids),
        )

    # Rank of a span for a capped session read, the eval context digest's own
    # priority: tool spans, then failed spans, then other non-LLM spans
    # (agent, chain, retriever, ...), then LLM / embedding spans.
    _EVIDENCE_RANK_SQL = (
        "multiIf(lower(observation_type) = 'tool', 0,"
        " upper(status) = 'ERROR', 1,"
        " lower(observation_type) IN ('llm', 'embedding'), 3, 2)"
    )
    # String columns no eval context or digest reads from a capped session
    # read (session totals, cost, per-trace listing and the digest use ids,
    # names, types, status, times, tokens, cost, attrs_string and
    # input/output). Stubbed to '' like the heavy JSON columns; the CHSpan
    # fields are strings, so the row shape is unchanged.
    _SESSION_BOUNDED_UNUSED_COLUMNS = frozenset(
        {
            "tags",
            "toJSONString(metadata) AS metadata",
            "llm_request_model",
            "llm_response_model",
            "embedding_model",
        }
    )

    def list_by_session_bounded(
        self,
        session_id: str,
        *,
        limit: int,
        io_max_chars: int | None = None,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> BoundedSpanList:
        """``list_by_session`` capped at ``limit`` rows, for eval contexts.

        Same rows and tenant scope as ``list_by_session`` (session id matched
        after the new→old remap, ``is_deleted = 0``), with four differences:

        * lean: the heavy JSON columns (attributes_extra / span_events /
          resource_attrs) and the string columns no eval context uses
          (``_SESSION_BOUNDED_UNUSED_COLUMNS``) come back as '';
        * ``io_max_chars`` cuts ``input`` / ``output`` to that many characters
          in ClickHouse (``substringUTF8``). Rows stored as trajectory items
          are filled by hydration (which fetches their items in full) and then
          cut to the same bound;
        * when the session has more than ``limit`` spans, the ones kept are
          tool spans first, then ERROR spans, then other non-LLM spans, then
          LLM / embedding spans, newest first within each group;
        * ``total`` is the uncapped row count. It costs a second statement,
          run only when the cap was reached.

        ``limit`` bounds the rows returned (and so the worker's memory), not
        the rows ClickHouse scans: FINAL with this ORDER BY still reads every
        row of the session, and the count reads them again.

        Spans come back in ``start_time, id`` order, like ``list_by_session``.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope(
            "list_by_session_bounded", project_id=project_id, project_ids=pids
        )
        limit = max(int(limit), 0)
        if pids is not None and not pids:
            return BoundedSpanList(spans=[], total=0)
        remap_join = remap_left_join(
            "spans.trace_session_id", "trace_session_id_remap", "ts_remap"
        )
        resolved_ts = resolved_id_expr("spans.trace_session_id", "ts_remap")
        where = [f"{resolved_ts} = %(session_id)s", "is_deleted = 0"]
        params: dict[str, Any] = {"session_id": session_id}
        if project_id:
            where.append("spans.project_id = %(project_id)s")
            params["project_id"] = str(project_id)
        if pids is not None:
            where.append("spans.project_id IN %(pids)s")
            params["pids"] = pids
        where_sql = " AND ".join(where)

        select_sql, read_params = self._bounded_select(
            params, limit, io_max_chars, self._SESSION_BOUNDED_UNUSED_COLUMNS
        )
        # Fixed column names and SQL fragments; every value is a parameter.
        rows = self._client.query(
            f"SELECT {select_sql} FROM spans FINAL "  # noqa: S608 - fixed SQL
            f"{remap_join} "
            f"WHERE {where_sql} "
            f"ORDER BY {self._EVIDENCE_RANK_SQL}, start_time DESC, id "
            "LIMIT %(limit)s",
            parameters=read_params,
        ).result_rows
        total = len(rows)
        if len(rows) >= limit:
            counted = self._client.query(
                "SELECT count() FROM spans FINAL "  # noqa: S608 - fixed SQL
                f"{remap_join} WHERE {where_sql}",
                parameters=params,
            ).result_rows
            if counted:
                total = max(int(counted[0][0]), len(rows))
        return self._bounded_result(
            rows,
            total,
            scope=_ReadScope.of(project_id=project_id, project_ids=pids),
            io_chars=read_params.get("io_chars"),
        )

    @staticmethod
    def _bounded_select(
        params: dict[str, Any],
        limit: int,
        io_max_chars: int | None,
        unused: frozenset[str],
    ) -> tuple[str, dict[str, Any]]:
        """The projection and parameters of a capped eval-context read: the
        heavy JSON columns and ``unused`` stubbed to '', input/output cut to
        ``io_max_chars`` in ClickHouse (``substringUTF8``)."""
        columns = []
        for col in _active_read_columns():
            if col in _HEAVY_COLUMNS or col in unused:
                columns.append("''")
            elif io_max_chars is not None and col in ("input", "output"):
                columns.append(f"substringUTF8({col}, 1, %(io_chars)s)")
            else:
                columns.append(col)
        read_params = {**params, "limit": limit}
        if io_max_chars is not None:
            read_params["io_chars"] = max(int(io_max_chars), 1)
        return ", ".join(columns), read_params

    def _bounded_result(
        self, rows, total: int, *, scope: _ReadScope, io_chars: int | None
    ) -> BoundedSpanList:
        """Hydrate a capped read's rows, cut them to ``io_chars`` and return
        them in ``start_time, id`` order."""
        spans = list(
            self._hydrate_chspans([_row_to_chspan(r) for r in rows], scope=scope)
        )
        if io_chars is not None:
            # Hydration refills trajectory-stored rows in full; cut them to
            # the same bound so no caller holds more than the read asked for.
            spans = [_clip_span_io_fields(s, io_chars) for s in spans]
        undated = datetime.min.replace(tzinfo=UTC)
        spans.sort(
            key=lambda s: (
                s.start_time is None,
                s.start_time or undated,
                str(s.id),
            )
        )
        return BoundedSpanList(spans=spans, total=total)

    def list_by_trace_bounded(
        self,
        trace_id: str,
        *,
        limit: int,
        io_max_chars: int | None = None,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> BoundedSpanList:
        """``list_by_trace`` capped at ``limit`` rows, for eval contexts.

        Same tenant scope and FINAL settings as ``list_by_trace``, and the same
        rows except that a span stored under two sort keys comes back twice,
        with the differences of ``list_by_session_bounded``: the heavy JSON columns
        come back as ''; ``io_max_chars`` cuts ``input`` / ``output`` in
        ClickHouse (and trajectory-stored rows after hydration); past
        ``limit`` the spans kept are tool spans first, then ERROR spans, then
        other non-LLM spans, then LLM / embedding spans, newest first within
        each group; ``total`` is the uncapped row count, counted only when the
        cap was reached. Spans come back in ``start_time, id`` order.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope("list_by_trace_bounded", project_id=project_id, project_ids=pids)
        limit = max(int(limit), 0)
        if pids is not None and not pids:
            return BoundedSpanList(spans=[], total=0)
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = ["trace_id = %(trace_id)s"]
        params: dict[str, Any] = {"trace_id": trace_id}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        where_sql = " AND ".join(where)
        select_sql, read_params = self._bounded_select(
            params, limit, io_max_chars, frozenset()
        )
        # Fixed column names and SQL fragments; every value is a parameter.
        rows = self._client.query(
            f"SELECT {select_sql} FROM spans FINAL "  # noqa: S608 - fixed SQL
            f"WHERE {where_sql} "
            f"ORDER BY {self._EVIDENCE_RANK_SQL}, start_time DESC, id "
            "LIMIT %(limit)s",
            parameters=read_params,
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        total = len(rows)
        if len(rows) >= limit:
            counted = self._client.query(
                "SELECT count() FROM spans FINAL "  # noqa: S608 - fixed SQL
                f"WHERE {where_sql}",
                parameters=params,
                settings=_FINAL_SKIP_INDEX_SETTINGS,
            ).result_rows
            if counted:
                total = max(int(counted[0][0]), len(rows))
        return self._bounded_result(
            rows,
            total,
            scope=_ReadScope.of(project_id=project_id, project_ids=pids),
            io_chars=read_params.get("io_chars"),
        )

    # ─── Bulk fetch by trace ids ──────────────────────────────────────────────
    def list_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        include_heavy: bool = True,
        include_simulation_mark: bool = False,
        limit: int | None = None,
        child_types: Iterable[str] | None = None,
        limit_per_trace: int | None = None,
    ) -> list[CHSpan]:
        """Equivalent to ObservationSpan.objects.filter(trace_id__in=trace_ids).

        Returns spans across multiple traces in (trace_id, start_time, id) order.
        Empty input returns empty list.

        ``project_id`` (one tenant) or ``project_ids`` (the caller's projects)
        is required (``UnscopedSpanReadError`` otherwise): a trace id can be
        held by several projects and organizations. ``trace_id`` sits below
        ``project_id`` in the sorting key and is absent from the primary key,
        so pass ``project_id`` whenever the traces belong to a single project
        so the primary-key prefix prunes the scan.

        ``include_heavy`` defaults to True here (unlike ``roots_by_trace_ids``,
        which defaults to lean) because most callers consume span_events /
        resource_attrs / attributes_extra and must stay byte-identical. Pass False
        to stub those three fat columns: under FINAL's in-order read the per-part
        granule buffers for attributes_extra dominate memory, so a caller that only
        needs input/output/metadata/attrs_string should read lean.

        ``limit`` (optional) returns at most that many spans, the earliest in that order.
        ``limit_per_trace`` (optional) returns at most that many of each trace, so a
        large trace leaves the others their share. ``child_types`` (optional) keeps
        only child spans (never a root) of these types, given in lower case, before
        either limit is applied.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope("list_by_trace_ids", project_id=project_id, project_ids=pids)
        if not trace_ids or (pids is not None and not pids):
            return []
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = ["trace_id IN %(trace_ids)s"]
        params: dict[str, Any] = {"trace_ids": tuple(trace_ids)}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        if child_types is not None:
            # A span's parent and type are the same in all its versions.
            where.append("parent_span_id != ''")
            where.append("lower(observation_type) IN %(child_types)s")
            params["child_types"] = tuple(child_types)
        limits = ""
        if limit_per_trace is not None:
            limits += " LIMIT %(limit_per_trace)s BY trace_id"
            params["limit_per_trace"] = int(limit_per_trace)
        if limit is not None:
            limits += " LIMIT %(limit)s"
            params["limit"] = int(limit)
        select = _active_select_sql(
            include_heavy,
            include_simulation_mark=include_simulation_mark,
        )
        rows = self._client.query(
            f"SELECT {select} FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY trace_id, start_time, id{limits}",
            parameters=params,
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        return self._hydrate_chspans(
            [_row_to_chspan(r) for r in rows],
            scope=_ReadScope.of(project_id=project_id, project_ids=pids),
        )

    def scalar_metrics_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> list[SpanScalarMetrics]:
        """Latency, cost and tokens of every span of ``trace_ids``, with the
        span, trace and parent ids and the span's name, type, status, model
        and times, in (trace_id, start_time, id) order.

        For a caller that needs no span content (run metrics, the eval
        playground's trace summary when no mapped value reads a span's input
        or output). The statement
        is the same with and without the trajectory store: it projects no
        content and no pointer column, issues no items query and does not
        consult the trajectory read state, so an items_v1 span reads exactly
        like an inline one and a hydration delay cannot fail the read.

        ``project_id`` or ``project_ids`` is required, as for
        ``list_by_trace_ids``.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope(
            "scalar_metrics_by_trace_ids", project_id=project_id, project_ids=pids
        )
        if not trace_ids or (pids is not None and not pids):
            return []
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = ["trace_id IN %(trace_ids)s"]
        params: dict[str, Any] = {"trace_ids": tuple(trace_ids)}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        rows = self._client.query(
            f"SELECT {', '.join(_SCALAR_METRIC_COLUMNS)} FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY trace_id, start_time, id",
            parameters=params,
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        return [SpanScalarMetrics(*row) for row in rows]

    # ─── Root spans only (parentless) across many traces ─────────────────────
    def roots_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        include_heavy: bool = False,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        org_id: str | None = None,
        dedup_via_limit_by: bool = False,
        cutoff: datetime | None = None,
    ) -> list[CHSpan]:
        """Parentless spans for the given traces, same shape/order as
        list_by_trace_ids. Fetches one row per root instead of every span.

        Unless ``include_heavy``, attributes_extra / span_events /
        resource_attrs come back as '' — decoding them dominates the read
        (a voice conversation root carries its whole raw_log in
        attributes_extra). input/output/attrs_string stay real. ``project_id``,
        ``project_ids`` or ``org_id`` is required (``UnscopedSpanReadError``
        otherwise): a trace id can be held by several projects and
        organizations.
        ``cutoff`` (optional) drops a root whose latest version was written
        after that time; see ``_CUTOFF_WHERE``.

        NOTE: structural root (parentless span), NOT the cluster-RCA agent's
        argMin "representative trace" — deliberately different reads.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope(
            "roots_by_trace_ids", project_id=project_id, project_ids=pids, org_id=org_id
        )
        if not trace_ids or (pids is not None and not pids):
            return []
        select = _active_select_sql(include_heavy)
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = [
            "trace_id IN %(trace_ids)s",
            "(parent_span_id IS NULL OR parent_span_id = '')",
        ]
        params: dict[str, Any] = {"trace_ids": tuple(trace_ids)}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        if org_id:
            where.append("org_id = %(oid)s")
            params["oid"] = str(org_id)
        if cutoff is not None:
            if dedup_via_limit_by:
                # LIMIT BY would pick the newest version at or before the cutoff.
                raise ValueError("a cutoff read needs the FINAL merge")
            where.append(_CUTOFF_WHERE)
            params["cutoff"] = cutoff.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
        order_by = "ORDER BY trace_id, start_time, id"
        if dedup_via_limit_by:
            sql = _dedup_sql(" AND ".join(where), order_by, include_heavy=include_heavy)
            # Skip indexes need no coaxing without FINAL, and the is_deleted
            # minmax hazard that setting guards against does not arise.
            settings: dict[str, Any] = {}
        else:
            sql = f"SELECT {select} FROM spans FINAL WHERE {' AND '.join(where)} {order_by}"
            settings = (
                _FINAL_SKIP_INDEX_SETTINGS if cutoff is None else _CUTOFF_SETTINGS
            )
        rows = self._client.query(sql, parameters=params, settings=settings).result_rows
        return self._hydrate_chspans(
            [_row_to_chspan(r) for r in rows],
            scope=_ReadScope.of(project_id=project_id, project_ids=pids, org_id=org_id),
        )

    def root_trace_ids_matching(
        self, trace_ids: list[str], needle: str, *, project_id: str | None = None
    ) -> list[str]:
        """The traces of ``trace_ids`` in one project whose root span may show
        ``needle`` (case-insensitive) as a feed row's input: in
        ``attrs_string['input.value']``, a transcript message's content or the
        ``input`` column. Ids only, in no order.

        A superset for the caller to confirm: any live version of a root
        counts (no FINAL). In a project with compacted rows the ``input``
        side is matched on its logical text (``logical_text_join_sql``).
        Under the kill switch, or where a compacted root's content cannot be
        read (a logical-content marker fails the statement), the column is
        matched and every compacted root is a candidate. ``needle`` reaches
        the statement only as ``%(q)s``. ``project_id`` is required
        (``UnscopedSpanReadError``).
        """
        _require_scope("root_trace_ids_matching", project_id=project_id)
        if not trace_ids or not needle:
            return []
        pid = str(project_id)
        params: dict[str, Any] = {
            "tids": [str(t) for t in trace_ids],
            "pid": pid,
            "q": needle,
        }
        fallback = _root_search_column_sql(compacted_pass_through=True)
        try:
            logical = trajectory_sql.require_logical_reads_for(pid)
        except TrajectoryHydrationUnavailable:
            return self._root_trace_ids(fallback, params)
        if not logical:
            return self._root_trace_ids(
                _root_search_column_sql(compacted_pass_through=False), params
            )
        try:
            return self._root_trace_ids(_root_search_logical_sql(), params)
        except Exception as exc:
            typed = trajectory_sql.logical_content_error(exc)
            if typed is None:
                raise
            trajectory_sql.report_logical_content_failure(
                typed, {"project_id": pid}, surface="feed_trace_search"
            )
        return self._root_trace_ids(fallback, params)

    def _root_trace_ids(self, sql: str, params: dict[str, Any]) -> list[str]:
        rows = self._client.query(sql, parameters=params).result_rows
        return [str(row[0]) for row in rows]

    def roots_by_session_ids(
        self, session_ids: list[str], *, project_id: str
    ) -> list[CHSpan]:
        """Lean root spans of every trace in the given sessions, oldest first:
        one read for N session transcripts (Insights, Instant eval).
        Project-pinned, since the spans table is multi-tenant.

        Remap-aware: a straddler's old- and new-id roots and a consolidated
        group's roots all come back under the session id asked for, and each
        root's user is resolved to its survivor."""
        roots = self._roots_resolved(
            column="trace_session_id",
            remap_table="trace_session_id_remap",
            ids=session_ids,
            project_id=project_id,
        )
        return self._resolve_other(roots, "end_user_id", "end_user_id_remap")

    def root_ids_by_session_ids(
        self,
        session_ids: list[str],
        *,
        project_id: str,
        limit: int,
        deadline: ReadDeadline | None = None,
        every: bool = False,
    ) -> list[SessionRootId]:
        """The earliest live root of each trace in the given sessions of one
        project, as ids only (no span content), ordered by the id asked for,
        then oldest first. ``every``: all live roots of each trace, the very
        ones ``roots_by_session_ids`` reads; ``limit`` then counts roots.

        Remap-aware like ``roots_by_session_ids``: a root comes back under
        every id asked for that resolves to its session's survivor, and its
        latest raw session id decides membership. At most ``limit`` distinct
        traces are read, so a caller that passes its row ceiling plus one can
        refuse a larger selection without reading it. Each statement stops at
        what is left of ``deadline``.
        """
        askers, aliases = self.resolve_ids("trace_session_id_remap", session_ids)
        if not askers or limit <= 0:
            return []
        # A span's trace and parent are the same in every version, so the
        # roots are found first and then reduced to their latest versions.
        sql = (
            "SELECT toString(trace_id), toString(id), toString(root_session),"
            " root_start FROM ("
            " SELECT trace_id, id,"
            # A tuple keeps a latest NULL: argMax skips NULL values themselves.
            " argMax(tuple(trace_session_id), _version).1 AS root_session,"
            " argMax(start_time, _version) AS root_start,"
            " argMax(is_deleted, _version) AS root_deleted"
            " FROM spans"
            " WHERE project_id = %(pid)s"
            " AND (parent_span_id IS NULL OR parent_span_id = '')"
            " AND trace_id IN (SELECT trace_id FROM spans"
            " WHERE project_id = %(pid)s AND trace_session_id IN %(raw)s"
            " AND (parent_span_id IS NULL OR parent_span_id = ''))"
            " GROUP BY trace_id, id"
            ") WHERE root_deleted = 0 AND root_session IN %(raw)s"
            " ORDER BY trace_id, root_start, id"
            f"{'' if every else ' LIMIT 1 BY trace_id'}"
            " LIMIT %(limit)s"
        )
        raw_ids = sorted(aliases)
        out: list[SessionRootId] = []
        # What was read: a trace or, of ``every`` root, that root.
        seen: set[tuple[str, ...]] = set()
        for start in range(0, len(raw_ids), _REMAP_ID_BATCH):
            rows = self._client.query(
                sql,
                parameters={
                    "pid": str(project_id),
                    "raw": tuple(raw_ids[start : start + _REMAP_ID_BATCH]),
                    "limit": int(limit),
                },
                settings=_deadline_settings(deadline),
            ).result_rows
            for trace_id, span_id, session, started in rows:
                survivor = aliases.get(str(session))
                key = (str(trace_id), str(span_id)) if every else (str(trace_id),)
                if survivor is None or key in seen:
                    continue
                seen.add(key)
                out.extend(
                    SessionRootId(
                        trace_session_id=caller,
                        trace_id=str(trace_id),
                        id=str(span_id),
                        start_time=started,
                    )
                    for caller in askers[survivor]
                )
            if len(seen) >= limit:
                break
        out.sort(key=lambda r: (r.trace_session_id, r.start_time, r.id))
        return out

    def earliest_start(
        self,
        *,
        project_id: str,
        trace_ids: Iterable[str] = (),
        session_ids: Iterable[str] = (),
        deadline: ReadDeadline | None = None,
    ) -> datetime | None:
        """When the first span of the given traces, and of the traces of the
        given sessions, began: from when on a list has to look to hold them.

        In any version and deleted ones too, so it may be earlier than the
        first live span but never later. Remap-aware for sessions."""
        found: list[datetime] = []
        sessions: Iterable[str] = list(session_ids)
        if sessions:
            _, sessions = self.resolve_ids("trace_session_id_remap", sessions)
        for column, wanted in (("trace_id", trace_ids), ("trace_session_id", sessions)):
            ids = sorted({str(one) for one in wanted if one})
            for start in range(0, len(ids), _REMAP_ID_BATCH):
                [(began,)] = self._client.query(
                    "SELECT minOrNull(start_time) FROM spans"
                    f" WHERE project_id = %(pid)s AND {column} IN %(ids)s",
                    parameters={
                        "pid": str(project_id),
                        "ids": tuple(ids[start : start + _REMAP_ID_BATCH]),
                    },
                    settings=_deadline_settings(deadline),
                ).result_rows
                if began is not None:
                    found.append(began if began.tzinfo else began.replace(tzinfo=UTC))
        return min(found, default=None)

    def first_hour(
        self, *, project_id: str, deadline: ReadDeadline | None = None
    ) -> datetime | None:
        """The hour in which the first span of a project began, deleted ones
        too. Grouped by the keys of the hourly projection, which answers it from
        a row per hour instead of one per span."""
        [(began,)] = self._client.query(
            "SELECT minOrNull(hour) FROM ("
            "SELECT toStartOfHour(start_time) AS hour FROM spans"
            " WHERE project_id = %(pid)s GROUP BY project_id, hour)",
            parameters={"pid": str(project_id)},
            settings=_deadline_settings(deadline),
        ).result_rows
        hour: datetime | None = began
        if hour is None or hour.tzinfo:
            return hour
        return hour.replace(tzinfo=UTC)

    def span_ids_in_several_traces(
        self,
        span_ids: list[str],
        *,
        project_id: str,
        deadline: ReadDeadline | None = None,
    ) -> set[str]:
        """The given span ids that more than one trace of the project holds,
        in any version. A read keyed by such an id does not name one span."""
        ids = sorted({str(span_id) for span_id in span_ids if span_id})
        found: set[str] = set()
        for start in range(0, len(ids), _REMAP_ID_BATCH):
            rows = self._client.query(
                "SELECT id FROM spans"
                " PREWHERE project_id = %(pid)s AND id IN %(ids)s"
                " GROUP BY id HAVING uniqExact(trace_id) > 1",
                parameters={
                    "pid": str(project_id),
                    "ids": tuple(ids[start : start + _REMAP_ID_BATCH]),
                },
                settings=_deadline_settings(deadline),
            ).result_rows
            found.update(str(row[0]) for row in rows)
        return found

    def roots_by_end_user_ids(
        self,
        end_user_ids: list[str],
        *,
        project_id: str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[CHSpan]:
        """Lean root spans of the given end users in one project, oldest
        first, optionally bounded in time (Insights and Instant eval at the
        user level).

        Remap-aware: every root that resolves to a user asked for comes back
        under that user's id, and each root's session is resolved to its
        survivor, so a user's straddler session reads as one."""
        roots = self._roots_resolved(
            column="end_user_id",
            remap_table="end_user_id_remap",
            ids=end_user_ids,
            project_id=project_id,
            since=since,
            until=until,
        )
        return self._resolve_other(roots, "trace_session_id", "trace_session_id_remap")

    def source_arrivals_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str,
        version_cutoff: int | None = None,
    ) -> dict[str, datetime]:
        """Earliest logical source arrival, including children, in bounded batches.

        Resolve versions before taking the minimum. A snapshot cutoff includes
        later tombstones, just like the evidence reader: deletion wins over an
        old snapshot, while later live writes cannot replace its provenance.
        """
        result = {}
        ids = list(dict.fromkeys(str(value) for value in trace_ids))
        cutoff = ""
        params = {"pid": str(project_id)}
        if version_cutoff is not None:
            params["cutoff"] = int(version_cutoff)
            cutoff = " AND (_version <= %(cutoff)s OR is_deleted = 1)"
        sql = (
            "SELECT trace_id, min(arrival) FROM ("
            " SELECT trace_id, argMax(created_at, _version) AS arrival,"
            " argMax(is_deleted, _version) AS latest_deleted FROM spans"
            " WHERE project_id = %(pid)s AND trace_id IN %(ids)s"
            f"{cutoff} GROUP BY {_SORTING_KEY}"
            ") WHERE latest_deleted = 0 GROUP BY trace_id"
        )
        for start in range(0, len(ids), self._ACTIVITY_BATCH):
            rows = self._client.query(
                sql,
                parameters={
                    **params,
                    "ids": tuple(ids[start : start + self._ACTIVITY_BATCH]),
                },
                settings={},
            ).result_rows
            result.update((str(trace_id), arrival) for trace_id, arrival in rows)
        return result

    # ─── What sessions and traces used, model spans included (Insights) ──────
    def usage_by_session_ids(
        self,
        session_ids: list[str],
        *,
        project_id: str,
        since: datetime | None = None,
        deadline: ReadDeadline | None = None,
    ) -> dict[str, SpanUsage]:
        """Each session's usage in one project, as Observe's Sessions list
        counts it: every live span whose latest version names the session, or
        an id that resolves to it, whether it is a root or a model call below
        one. Keyed by each id asked for; one that is no UUID, or whose session
        holds no span, is absent. Only the days from ``since`` on are read
        (``_usage_days``). One statement for up to
        ``_SESSION_TRACE_IDS_BATCH_SIZE`` ids, stopped at what is left of
        ``deadline``."""
        from tracer.services.clickhouse.v2.id_remap_sql import (
            literal_survivor_map_subquery,
        )

        askers, aliases = self.resolve_ids(
            "trace_session_id_remap", [i for i in session_ids if _as_uuid(i)]
        )
        remap = literal_survivor_map_subquery(
            any_ids_param="remap_ids", survivor_ids_param="remap_survivors"
        )
        days, bound = _usage_days(since)
        # A version that moved a span to another session, or deleted it, still
        # takes part before membership is asked (``_SESSION_MEMBER_SETTINGS``).
        sql = _span_usage_sql(
            key="ts_remap.survivor_id",
            spans=(
                f"(SELECT {_usage_span_columns()} FROM spans FINAL "
                f"WHERE project_id = %(pid)s AND is_deleted = 0{days} "
                f"AND ({_ROW_KEY_SQL}) IN (SELECT {_ROW_KEY_SQL} FROM spans "
                f"WHERE project_id = %(pid)s{days} AND trace_session_id IN %(aliases)s)"
                f") AS rs INNER JOIN ({remap}) AS ts_remap "
                "ON rs.trace_session_id = ts_remap.any_id"
            ),
        )
        found: dict[str, SpanUsage] = {}
        for batch in _whole_session_batches(aliases):
            rows = self._client.query(
                sql,
                parameters={
                    "pid": str(project_id),
                    "aliases": tuple(batch),
                    "remap_ids": list(batch),
                    "remap_survivors": list(batch.values()),
                    **bound,
                },
                settings={**_deadline_settings(deadline), **_SESSION_MEMBER_SETTINGS},
            ).result_rows
            for row in rows:
                usage = _span_usage(row)
                found.update(dict.fromkeys(askers.get(str(row[0]), ()), usage))
        return found

    def usage_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str,
        since: datetime | None = None,
        deadline: ReadDeadline | None = None,
    ) -> dict[str, SpanUsage]:
        """Each trace's usage in one project, as Observe's Trace list counts
        it: every live span of the trace. A trace with no span is absent. Only
        the days from ``since`` on are read (``_usage_days``). One statement
        for up to ``_ACTIVITY_BATCH`` ids, stopped at what is left of
        ``deadline``."""
        days, bound = _usage_days(since)
        # A span's trace is the same in every version of it, so the trace index
        # is safe under FINAL; no is_deleted predicate goes with that setting
        # (``_FINAL_SKIP_INDEX_SETTINGS``).
        sql = _span_usage_sql(
            key="rs.trace_id",
            spans=(
                f"(SELECT {_usage_span_columns()} FROM spans FINAL "
                f"WHERE project_id = %(pid)s{days} AND trace_id IN %(ids)s) AS rs"
            ),
        )
        ids = list(dict.fromkeys(str(i) for i in trace_ids if i))
        found: dict[str, SpanUsage] = {}
        for start in range(0, len(ids), self._ACTIVITY_BATCH):
            rows = self._client.query(
                sql,
                parameters={
                    "pid": str(project_id),
                    "ids": tuple(ids[start : start + self._ACTIVITY_BATCH]),
                    **bound,
                },
                settings={**_deadline_settings(deadline), **_FINAL_SKIP_INDEX_SETTINGS},
            ).result_rows
            found.update((str(row[0]), _span_usage(row)) for row in rows)
        return found

    def models_by_trace_ids(
        self, trace_ids: list[str], *, project_id: str
    ) -> dict[str, str]:
        """The model each trace ran on in one project: a model call reports it
        on its own span as often as on the root. Of several, the one that took
        the most tokens, then the most calls. A trace that names none is
        absent."""
        # See ``usage_by_trace_ids`` for the setting and the missing is_deleted
        # predicate: the rows of a deleted span are dropped by FINAL.
        sql = (
            "SELECT trace_id, model FROM ("
            " SELECT trace_id, model, sum(total_tokens) AS used, count() AS calls"
            " FROM spans FINAL"
            " WHERE project_id = %(pid)s AND trace_id IN %(ids)s"
            " GROUP BY trace_id, model"
            ") WHERE model != ''"
            " ORDER BY trace_id, used DESC, calls DESC, model LIMIT 1 BY trace_id"
        )
        ids = list(dict.fromkeys(str(i) for i in trace_ids if i))
        found: dict[str, str] = {}
        for start in range(0, len(ids), self._ACTIVITY_BATCH):
            rows = self._client.query(
                sql,
                parameters={
                    "pid": str(project_id),
                    "ids": tuple(ids[start : start + self._ACTIVITY_BATCH]),
                },
                settings=_FINAL_SKIP_INDEX_SETTINGS,
            ).result_rows
            found.update((str(trace_id), str(model)) for trace_id, model in rows)
        return found

    # ─── What a trace did between its input and output (Insights) ────────────
    _ACTIVITY_KEYS: tuple[str, ...] = (
        "trace_id",
        "id",
        "name",
        "observation_type",
        "start_time",
        "status",
        "status_message",
        "input",
        "output",
        "input_chars",
        "output_chars",
        "images",
        "audio",
        "in_trace",
        "created_at",
    )
    # Trace ids bound into one statement (about 40 bytes each, inlined).
    _ACTIVITY_BATCH = 1000

    def activity_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str,
        media_patterns: tuple[str, str],
        field_chars: int = 1000,
        per_trace: int = 100,
        error_chars: int = 300,
        count_media: bool = True,
    ) -> list[dict[str, Any]]:
        """The non-root spans of the given traces a transcript shows: tool
        calls, failed steps, and steps whose input holds an image or audio
        part (``media_patterns``: an image and an audio regex, counted in each
        input as ``images`` and ``audio``). ``count_media=False`` is for a
        caller whose patterns match nothing: no compacted step is read for
        its media, so one comes back only as a tool call or a failed step,
        with no images or audio. Input and output come back cut to
        ``field_chars`` characters, with their full lengths, and the status
        message to ``error_chars``. At most
        ``per_trace`` spans of a trace come back, failed ones first;
        ``in_trace`` says how many tool calls and failed steps it holds.
        Ordered by trace, then start.

        Latest versions by ``LIMIT 1 BY`` the sorting key rather than FINAL,
        with the cut taken inside the dedup, so no step's whole prompt is
        held while versions are merged. ``status`` can change between
        versions, so it is filtered after the dedup."""
        if not trace_ids:
            return []

        aliases = ", ".join(
            f"{col} AS {alias}" for col, alias in _DEDUP_KEY_ALIASES.items()
        )
        shown = "(observation_type = 'tool' OR upper(status) = 'ERROR')"
        image, audio = media_patterns
        params = {
            "pid": str(project_id),
            "chars": int(field_chars),
            "err": int(error_chars),
            "image": image,
            "audio": audio,
            "per": int(per_trace),
        }
        include_traj = self._traj_state().projects_pointers
        if not include_traj:
            sql = (
                "SELECT trace_id, id, name, observation_type, start_time, status,"
                " status_head, input_head, output_head, input_chars, output_chars,"
                f" images, audio, countIf({shown}) OVER (PARTITION BY trace_id)"
                " AS in_trace, created_at FROM ("
                " SELECT trace_id, id, name, observation_type, start_time, created_at, status,"
                " substringUTF8(status_message, 1, %(err)s) AS status_head,"
                " substringUTF8(input, 1, %(chars)s) AS input_head,"
                " substringUTF8(output, 1, %(chars)s) AS output_head,"
                " lengthUTF8(input) AS input_chars,"
                " lengthUTF8(output) AS output_chars,"
                " countMatches(input, %(image)s) AS images,"
                " countMatches(input, %(audio)s) AS audio,"
                f" is_deleted, {aliases}"
                " FROM spans"
                " WHERE project_id = %(pid)s AND trace_id IN %(tids)s"
                " AND parent_span_id IS NOT NULL AND parent_span_id != ''"
                " ORDER BY _version DESC"
                f" LIMIT 1 BY {_DEDUP_KEY}"
                ") WHERE is_deleted = 0"
                f" AND ({shown} OR images > 0 OR audio > 0)"
                " ORDER BY trace_id, upper(status) = 'ERROR' DESC, start_time, id"
                " LIMIT %(per)s BY trace_id"
            )
            out: list[dict[str, Any]] = []
            ids = [str(t) for t in trace_ids]
            for start in range(0, len(ids), self._ACTIVITY_BATCH):
                batch = tuple(ids[start : start + self._ACTIVITY_BATCH])
                rows = self._client.query(
                    sql, parameters={**params, "tids": batch}, settings={}
                ).result_rows
                out.extend(
                    dict(zip(self._ACTIVITY_KEYS, row, strict=True)) for row in rows
                )
            out.sort(key=lambda s: (s["trace_id"], s["start_time"], s["id"]))
            return out

        return self._activity_with_pointers(
            trace_ids,
            project_id=str(project_id),
            params=params,
            aliases=aliases,
            shown=shown,
            field_chars=int(field_chars),
            per_trace=int(per_trace),
            count_media=count_media,
        )

    def _activity_with_pointers(
        self,
        trace_ids: list[str],
        *,
        project_id: str,
        params: dict[str, Any],
        aliases: str,
        shown: str,
        field_chars: int,
        per_trace: int,
        count_media: bool = True,
    ) -> list[dict[str, Any]]:
        """``activity_by_trace_ids`` while the store is readable.

        The same selection as the inline read, row for row: every live
        non-root span that is shown or has media, failed steps first, then
        by start and id, ``per_trace`` per trace, with ``in_trace`` counting
        the trace's shown steps. The statement still caps per trace every
        row whose inclusion it can decide; only compacted steps that are
        neither tool calls nor failed come back uncapped, as their media
        decides them. A compacted span's media counts are not in
        its preview, so they are summed from per-item ``countMatches`` over
        ``trajectory_items`` (each item counted once per slot that names it)
        plus the envelope's literal gaps, and the cut and limit are applied
        once they are known. A media pattern cannot straddle a slot boundary:
        slots are whole JSON values, and both patterns match inside one
        object member. ``input_chars`` / ``output_chars`` are the logical
        lengths, and the heads are hydrated prefixes of ``field_chars`` code
        points (``hydrate_ref_prefixes``), so no step's whole conversation is
        rebuilt. A step whose items are missing makes the read fail
        (``TrajectoryContentUnavailable``; not yet visible:
        ``TrajectoryHydrationUnavailable``), which the callers report as
        activity that could not be read.

        With ``count_media=False`` (patterns that match nothing) no media is
        counted: a compacted step comes back only when shown, every row is
        capped per trace in the statement, and no item is read but the
        selected steps' heads, so a missing item on a step that is not shown
        cannot fail the read.
        """
        from tracer.services.clickhouse.v2 import trajectory_refs, trajectory_sql

        if count_media:
            wanted = f"{shown} OR images > 0 OR audio > 0 OR in_compact = 1"
            # A row whose inclusion is already known (inline, or shown) is
            # capped per trace as the inline read caps it; a compacted step
            # that is neither waits for its media count, so each is its own
            # group. The exact cap is applied once the counts are known.
            cap_by = f"trace_id, if(in_compact = 1 AND NOT {shown}, id, '')"
        else:
            # A compacted step's preview never decides it: it is kept only
            # when shown, so every row's inclusion is known here.
            wanted = f"{shown} OR (in_compact = 0 AND (images > 0 OR audio > 0))"
            cap_by = "trace_id"
        inline_in = trajectory_sql.side_is_inline_sql(trajectory_sql.INPUT_SIDE)
        inline_out = trajectory_sql.side_is_inline_sql(trajectory_sql.OUTPUT_SIDE)
        in_ref = trajectory_refs.content_ref_sql("input", text_sql="''")
        out_ref = trajectory_refs.content_ref_sql("output", text_sql="''")
        gap_count = (
            "arraySum(arrayMap(lc_gap -> countMatches(lc_gap, %({p})s), "
            "JSONExtract(payload_envelope, 'in', 'g', 'Array(String)')))"
        )
        sql = (
            "SELECT trace_id, id, name, observation_type, start_time, status,"
            " status_head, input_head, output_head, input_chars, output_chars,"
            " images, audio, created_at, in_compact, out_compact, in_ref, out_ref,"
            f" gap_images, gap_audio, countIf({shown}) OVER (PARTITION BY trace_id)"
            " AS in_trace FROM ("
            " SELECT trace_id, id, name, observation_type, start_time, created_at, status,"
            " substringUTF8(status_message, 1, %(err)s) AS status_head,"
            " substringUTF8(input, 1, %(chars)s) AS input_head,"
            " substringUTF8(output, 1, %(chars)s) AS output_head,"
            f" {trajectory_sql.logical_length_sql(trajectory_sql.INPUT_SIDE)}"
            " AS input_chars,"
            f" {trajectory_sql.logical_length_sql(trajectory_sql.OUTPUT_SIDE)}"
            " AS output_chars,"
            " countMatches(input, %(image)s) AS images,"
            " countMatches(input, %(audio)s) AS audio,"
            f" toUInt8(NOT {inline_in}) AS in_compact,"
            f" toUInt8(NOT {inline_out}) AS out_compact,"
            f" {in_ref} AS in_ref, {out_ref} AS out_ref,"
            f" if(in_compact = 1, {gap_count.format(p='image')}, 0) AS gap_images,"
            f" if(in_compact = 1, {gap_count.format(p='audio')}, 0) AS gap_audio,"
            f" is_deleted, {aliases}"
            " FROM spans"
            " WHERE project_id = %(pid)s AND trace_id IN %(tids)s"
            " AND parent_span_id IS NOT NULL AND parent_span_id != ''"
            " ORDER BY _version DESC"
            f" LIMIT 1 BY {_DEDUP_KEY}"
            ") WHERE is_deleted = 0"
            f" AND ({wanted})"
            " ORDER BY trace_id, upper(status) = 'ERROR' DESC, start_time, id"
            f" LIMIT %(per)s BY {cap_by}"
        )
        keys = (
            "trace_id",
            "id",
            "name",
            "observation_type",
            "start_time",
            "status",
            "status_message",
            "input",
            "output",
            "input_chars",
            "output_chars",
            "images",
            "audio",
            "created_at",
            "in_compact",
            "out_compact",
            "in_ref",
            "out_ref",
            "gap_images",
            "gap_audio",
            "in_trace",
        )
        rows: list[dict[str, Any]] = []
        ids = [str(t) for t in trace_ids]
        for start in range(0, len(ids), self._ACTIVITY_BATCH):
            batch = tuple(ids[start : start + self._ACTIVITY_BATCH])
            result = self._client.query(
                sql, parameters={**params, "tids": batch}, settings={}
            ).result_rows
            rows.extend(dict(zip(keys, row, strict=True)) for row in result)

        def _is_shown(r: dict[str, Any]) -> bool:
            return (
                r.get("observation_type") == "tool"
                or str(r.get("status") or "").upper() == "ERROR"
            )

        if not count_media:
            # As the statement selects them: a compacted step that is not
            # shown is neither checked nor read.
            rows = [r for r in rows if not r["in_compact"] or _is_shown(r)]

        state = self._traj_state()
        if not state.fetches_items and any(
            r["in_compact"] or r["out_compact"] for r in rows
        ):
            # The kill switch serves no item: a compacted step's media and
            # head cannot be known, and a preview is never shown as a step.
            raise TrajectoryContentUnavailable(
                "trajectory content unavailable under the kill switch",
                surface="span_activity",
            )
        compacted = [r for r in rows if r["in_compact"]]
        if not count_media:
            # Not counted, and the preview's count is not the content's.
            for r in compacted:
                r["images"] = r["audio"] = 0
        elif compacted:
            counts = self._item_media_counts(
                [r["in_ref"] for r in compacted],
                project_id=project_id,
                image=params["image"],
                audio=params["audio"],
            )
            for r, (images, audio) in zip(compacted, counts, strict=True):
                r["images"] = images + int(r["gap_images"] or 0)
                r["audio"] = audio + int(r["gap_audio"] or 0)

        by_trace: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            if _is_shown(r) or int(r["images"] or 0) > 0 or int(r["audio"] or 0) > 0:
                by_trace.setdefault(str(r["trace_id"]), []).append(r)
        selected: list[dict[str, Any]] = []
        for t_rows in by_trace.values():
            t_rows.sort(
                key=lambda r: (
                    0 if str(r.get("status") or "").upper() == "ERROR" else 1,
                    r["start_time"],
                    str(r["id"]),
                )
            )
            selected.extend(t_rows[:per_trace])

        query_fn = self._items_dict_query()
        for column, flag in (("input", "in_compact"), ("output", "out_compact")):
            heads = [r for r in selected if r[flag]]
            if not heads:
                continue
            prefixes = trajectory_refs.hydrate_ref_prefixes(
                [r["in_ref" if column == "input" else "out_ref"] for r in heads],
                column=column,
                limit=field_chars,
                unit=trajectory_refs.UNIT_CHARS,
                query_fn=query_fn,
                state=state,
                surface="span_activity",
                project_id=project_id,
            )
            if any(p.missing for p in prefixes):
                raise TrajectoryContentUnavailable(
                    "trajectory content unavailable for activity steps",
                    span_ids=tuple(
                        str(r["id"])
                        for r, p in zip(heads, prefixes, strict=True)
                        if p.missing
                    ),
                    surface="span_activity",
                )
            for r, p in zip(heads, prefixes, strict=True):
                r["input" if column == "input" else "output"] = p.text

        out = [{key: r[key] for key in self._ACTIVITY_KEYS} for r in selected]
        out.sort(key=lambda s: (s["trace_id"], s["start_time"], s["id"]))
        return out

    def _items_dict_query(self):
        """An items query callback returning dict rows, on this reader's
        client with ``items_query_settings``."""

        def _query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            res = self._client.query(
                sql, parameters=params, settings=items_query_settings(params)
            ).result_rows
            return [
                {"scope_id": r[0], "item_hash": r[1], "content": r[2]}
                for r in res
                if len(r) >= 3
            ]

        return _query

    def _item_media_counts(
        self,
        refs: list[Any],
        *,
        project_id: str,
        image: str,
        audio: str,
    ) -> list[tuple[int, int]]:
        """Per compacted input side, its items' ``(images, audio)`` match
        counts, each item counted once per slot that names it. Counted in
        ClickHouse with the inline read's patterns; no content is read
        back. Raises when an item is missing (see ``_activity_with_pointers``).
        """
        from tracer.services.clickhouse.v2 import trajectory_hydration as th

        slots: list[list[tuple[str, str, str]] | None] = []
        wanted: list[tuple[str, str, str]] = []
        for ref in refs:
            env = th._parse_envelope(ref[3])
            shape = env.get("in") if env else None
            slot_refs = th._side_slot_refs(shape, ref[5], ref[6]) if shape else None
            if slot_refs is None:
                slots.append(None)
                continue
            keys = []
            for prefixed in slot_refs:
                scope, raw = th._resolve_scope_and_hash(prefixed, str(ref[4] or ""))
                keys.append((str(ref[1] or project_id), scope, raw))
            slots.append(keys)
            wanted.extend(keys)
        found: dict[tuple[str, str, str], tuple[int, int]] = {}
        for chunk_project, _scopes, pairs in th._chunk_project_refs(wanted):
            inner, item_params = th.build_trajectory_items_query(
                project_id=chunk_project, pairs=pairs
            )
            if not inner:
                continue
            sql = (
                "SELECT scope_id, item_hash, "
                "countMatches(content, %(traj_image)s) AS images, "
                "countMatches(content, %(traj_audio)s) AS audio "
                f"FROM ({inner})"
            )
            bound = {**item_params, "traj_image": image, "traj_audio": audio}
            try:
                rows = self._client.query(
                    sql, parameters=bound, settings=items_query_settings(bound)
                ).result_rows
            except Exception as exc:
                logger.error(
                    "trajectory_item_media_counts_failed project_id=%s pairs=%s "
                    "error=%s",
                    chunk_project,
                    len(pairs),
                    type(exc).__name__,
                )
                raise th.TrajectoryHydrationUnavailable("items_query_failed") from exc
            wanted_pairs = set(pairs)
            if len(rows) > len(wanted_pairs):
                raise th.TrajectoryHydrationUnavailable("items_query_row_cap")
            for scope, item_hash, images, n_audio in rows:
                key = (str(scope), th._normalize_hash(item_hash))
                if key not in wanted_pairs:
                    raise th.TrajectoryHydrationUnavailable(
                        "items_query_unrequested_row"
                    )
                found[(chunk_project, *key)] = (int(images), int(n_audio))
        now = datetime.now(UTC)
        counts: list[tuple[int, int]] = []
        gone: list[str] = []
        for ref, slot_keys in zip(refs, slots, strict=True):
            if slot_keys is None or any(k not in found for k in slot_keys):
                if slot_keys is not None and th._is_fresh(ref[7], now):
                    raise th.TrajectoryHydrationUnavailable("items_not_yet_visible")
                gone.append(str(ref[1] or ""))
                counts.append((0, 0))
                continue
            counts.append(
                (
                    sum(found[k][0] for k in slot_keys),
                    sum(found[k][1] for k in slot_keys),
                )
            )
        if gone:
            logger.warning(
                "trajectory_activity_media_unavailable spans=%s project_id=%s",
                len(gone),
                gone[0],
            )
            raise TrajectoryContentUnavailable(
                "trajectory content unavailable for activity media counts",
                surface="span_activity",
            )
        return counts

    # ─── Per-trace rollups (latency / tokens) ─────────────────────────────────
    def totals_by_trace_ids(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, tuple[int | None, int | None, int | None]]:
        """{trace_id: (latency_ms, prompt_tokens, completion_tokens)} computed
        in CH — replaces materializing every span just to read three ints.

        Latency comes from the trace's root span, deduplicated by taking the
        newest version of each root candidate (``argMax`` by ``_version``) and
        skipping roots whose newest version is deleted or has a parent,
        matching the trace list query. Prompt and completion tokens are summed
        over the same span identity: each span counts once, by its newest
        version, and a span whose newest version is deleted is left out.

        ``project_ids`` (optional) scopes the read to known tenants so the
        primary-key prefix prunes the scan — pass whenever the caller knows the
        traces' project(s); omit for prior (cross-project) behavior."""
        if not trace_ids:
            return {}
        unique_ids = list(dict.fromkeys(trace_ids))
        where = ["trace_id IN %(trace_ids)s"]
        base_params: dict[str, Any] = {}
        if project_ids:
            where.append("project_id IN %(project_ids)s")
            base_params["project_ids"] = tuple(project_ids)
        scope = " AND ".join(where)
        sql = (
            "SELECT t.trace_id, r.lat, t.pt, t.ct FROM ("
            " SELECT trace_id, sum(newest.1) AS pt, sum(newest.2) AS ct FROM ("
            "  SELECT trace_id, argMax(tuple("
            "prompt_tokens, completion_tokens, is_deleted), _version) AS newest "
            # No is_deleted predicate: it would hide a deletion's newest version.
            f"  FROM spans WHERE {scope} "
            "  GROUP BY project_id, trace_id, id"
            " ) WHERE newest.3 = 0 GROUP BY trace_id"
            ") AS t LEFT JOIN ("
            " SELECT trace_id, max(latest_lat) AS lat FROM ("
            "  SELECT project_id, trace_id, id, "
            "  argMax(latency_ms, _version) AS latest_lat, "
            "  argMax(parent_span_id, _version) AS latest_parent, "
            "  argMax(is_deleted, _version) AS latest_is_deleted "
            f"  FROM spans WHERE {scope} AND id IN ("
            f"   SELECT id FROM spans WHERE {scope} AND parent_span_id = ''"
            "  ) "
            "  GROUP BY project_id, trace_id, id "
            "  HAVING latest_is_deleted = 0 AND latest_parent = ''"
            " ) GROUP BY trace_id"
            ") AS r ON r.trace_id = t.trace_id"
        )
        result: dict[str, tuple[int | None, int | None, int | None]] = {}
        for start in range(0, len(unique_ids), _FEED_TRACE_BATCH_SIZE):
            batch = unique_ids[start : start + _FEED_TRACE_BATCH_SIZE]
            rows = self._client.query(
                sql,
                parameters={**base_params, "trace_ids": tuple(batch)},
            ).result_rows
            for tid, lat, pt, ct in rows:
                result[str(tid)] = (
                    int(lat) if lat else None,
                    int(pt) if pt else None,
                    int(ct) if ct else None,
                )
        return result

    def cost_by_trace_ids(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, float | None]:
        """{trace_id: summed span cost}; None where a priced span's cost is unknown.

        Each span counts once, by its newest version, as in
        ``totals_by_trace_ids``; that version also decides whether its cost is
        known, and a span whose newest version is deleted is left out."""
        if not trace_ids:
            return {}
        # No is_deleted predicate: it would hide a deletion's newest version.
        # The tuple keeps a NULL cost, which a bare argMax would skip for an
        # older version's price.
        where = ["trace_id IN %(trace_ids)s"]
        params: dict[str, Any] = {"trace_ids": tuple(trace_ids)}
        if project_ids:
            where.append("project_id IN %(project_ids)s")
            params["project_ids"] = tuple(project_ids)
        rows = self._client.query(
            "SELECT trace_id, "
            "if(countIf(newest.2) > 0, NULL, sum(newest.1)) AS trace_cost FROM ("
            f"SELECT trace_id, argMax(tuple(cost, ({_UNKNOWN_COST}), is_deleted), "
            "_version) AS newest "
            f"FROM spans WHERE {' AND '.join(where)} "
            "GROUP BY project_id, trace_id, id"
            ") WHERE newest.3 = 0 GROUP BY trace_id",
            parameters=params,
        ).result_rows
        return {str(tid): _known_cost(c) for tid, c in rows}

    # ─── Children of a parent span ────────────────────────────────────────────
    def list_by_parent(
        self,
        parent_span_id: str,
        *,
        limit: int | None = None,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> list[CHSpan]:
        """Equivalent to ObservationSpan.objects.filter(parent_span_id=, deleted=False)
        ordered by start_time, id. `limit` caps the result for display-list paths
        (e.g. `[:20]` slices that the AI-tools `get_span` does).

        ``project_id`` or ``project_ids`` is required
        (``UnscopedSpanReadError`` otherwise): a span id can be held by
        several projects and organizations."""
        pids = _scope_project_ids(project_ids)
        _require_scope("list_by_parent", project_id=project_id, project_ids=pids)
        if pids is not None and not pids:
            return []
        lim_clause = f" LIMIT {int(limit)}" if limit else ""
        where = ["parent_span_id = %(parent)s"]
        params: dict[str, Any] = {"parent": parent_span_id}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS. Prunes via
        # the ``idx_parent_span_id`` bloom (off under FINAL without the setting);
        # parent_span_id is stable across versions, so the bloom is safe.
        rows = self._client.query(
            f"SELECT {_active_select_sql(True)} FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY start_time, id{lim_clause}",
            parameters=params,
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        return self._hydrate_chspans(
            [_row_to_chspan(r) for r in rows],
            scope=_ReadScope.of(project_id=project_id, project_ids=pids),
        )

    # ─── Spans by id batch ────────────────────────────────────────────────────
    def list_by_ids(
        self,
        span_ids: list[str],
        *,
        include_heavy: bool = True,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        org_id: str | None = None,
        dedup_via_limit_by: bool = False,
        columns: list[str] | None = None,
        trace_ids: list[str] | None = None,
        start_window: tuple[datetime, datetime] | None = None,
    ) -> list[CHSpan] | list[dict]:
        """Equivalent to ObservationSpan.objects.filter(id__in=span_ids).

        Result order is NOT preserved relative to the input list (CH orders
        by id for determinism). Callers that need a specific order should
        sort the result themselves.

        With ``include_heavy=False`` the fat JSON columns (attributes_extra /
        span_events / resource_attrs) come back as '' — opt out when only
        id/scalar columns are needed.

        ``columns`` (CHSpan field names) switches the result to plain dicts
        holding exactly those keys, instead of ``CHSpan``. It controls only the
        SELECT projection — that is where a FINAL read's memory goes; the
        WHERE/ORDER BY columns are read by CH regardless, so a caller never has
        to request a column just to filter or sort on it. ``include_heavy``
        still stubs the three fat columns.

        ``project_id``, ``project_ids`` or ``org_id`` is required
        (``UnscopedSpanReadError`` otherwise): a span id can be held by
        several projects and organizations.

        ``trace_ids`` and ``start_window`` narrow that scoped read further.
        ``start_window`` takes two aware datetimes and selects the hour buckets
        overlapping the window. It filters on the sorting-key expression
        ``toStartOfHour(start_time)`` and the partition key ``toDate(start_time)``,
        never on raw ``start_time``: every version of a row that FINAL collapses
        shares both, so the filter can only drop whole rows, never an inner
        version (which would resurrect an older one).
        """
        pids = _scope_project_ids(project_ids)
        _require_scope(
            "list_by_ids", project_id=project_id, project_ids=pids, org_id=org_id
        )
        if not span_ids or (pids is not None and not pids):
            return []
        include_traj = self._traj_state().projects_pointers
        effective_columns = list(columns) if columns is not None else None
        needs_hydration = False
        if effective_columns is not None:
            col_set = set(effective_columns)
            if include_traj and (col_set & {"input", "output", "attributes_extra"}):
                needs_hydration = True
                extras = ["project_id", *TRAJECTORY_HYDRATION_COLUMNS]
                if "attributes_extra" in col_set:
                    extras.extend(["input", "output"])
                for col in extras:
                    if col not in col_set:
                        effective_columns.append(col)
                        col_set.add(col)
        read = (
            _projection_columns(effective_columns)
            if effective_columns is not None
            else None
        )
        select = (
            _named_select(include_heavy, read)
            if read
            else _active_select_sql(include_heavy)
        )
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS. Prunes via
        # the ``idx_id`` bloom (off under FINAL without the setting); a fat
        # (voice) span in the batch otherwise OOMs the full in-order merge.
        where = ["id IN %(ids)s"]
        params: dict[str, Any] = {"ids": tuple(span_ids)}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        if org_id:
            where.append("org_id = %(oid)s")
            params["oid"] = str(org_id)
        if trace_ids is not None:
            where.append("trace_id IN %(tids)s")
            params["tids"] = tuple(str(trace_id) for trace_id in trace_ids)
        if start_window is not None:
            low, high = start_window
            where.append(
                "toDate(start_time) BETWEEN toDate(toDateTime64(%(start_lo)s, 6, 'UTC'))"
                " AND toDate(toDateTime64(%(start_hi)s, 6, 'UTC'))"
                " AND toStartOfHour(start_time)"
                " BETWEEN toStartOfHour(toDateTime64(%(start_lo)s, 6, 'UTC'))"
                " AND toStartOfHour(toDateTime64(%(start_hi)s, 6, 'UTC'))"
            )
            params["start_lo"] = _utc_text(low)
            params["start_hi"] = _utc_text(high)
        if dedup_via_limit_by:
            sql = _dedup_sql(
                " AND ".join(where),
                "ORDER BY id",
                include_heavy=include_heavy,
                read=read,
            )
            settings: dict[str, Any] = {}
        else:
            sql = (
                f"SELECT {select} FROM spans FINAL "
                f"WHERE {' AND '.join(where)} ORDER BY id"
            )
            settings = _FINAL_SKIP_INDEX_SETTINGS
        unique_ids = list(dict.fromkeys(span_ids))
        reads_heavy = include_heavy and (
            read is None or any(col in _HEAVY_COLUMNS for col in read)
        )
        should_chunk = dedup_via_limit_by or reads_heavy
        batch_size = (
            _LIST_BY_IDS_HEAVY_BATCH_SIZE
            if reads_heavy
            else _LIST_BY_IDS_LIGHT_BATCH_SIZE
        )
        if should_chunk and len(unique_ids) > batch_size:
            rows = []
            for start in range(0, len(unique_ids), batch_size):
                batch_params = {
                    **params,
                    "ids": tuple(unique_ids[start : start + batch_size]),
                }
                rows.extend(
                    self._client.query(
                        sql, parameters=batch_params, settings=settings
                    ).result_rows
                )
            chunked = True
        else:
            rows = self._client.query(
                sql,
                parameters={**params, "ids": tuple(unique_ids)},
                settings=settings,
            ).result_rows
            chunked = False
        if effective_columns is not None and columns is not None:
            dicts = [_row_to_dict(effective_columns, r) for r in rows]
            if chunked and "id" in effective_columns:
                dicts.sort(key=lambda d: str(d.get("id") or ""))
            if needs_hydration and dicts:
                self._hydrate_dict_rows(
                    dicts,
                    scope=_ReadScope.of(
                        project_id=project_id, project_ids=pids, org_id=org_id
                    ),
                    project_id_fallback=str(project_id) if project_id else None,
                    attr_key="attributes_extra",
                )
            allowed = set(columns)
            return [
                {
                    **{k: d[k] for k in columns if k in allowed},
                    **_unavailable_marker(d, columns=allowed),
                }
                for d in dicts
            ]
        spans = [_row_to_chspan(r) for r in rows]
        if chunked:
            spans.sort(key=lambda s: s.id)
        return self._hydrate_chspans(
            spans,
            scope=_ReadScope.of(project_id=project_id, project_ids=pids, org_id=org_id),
        )

    def export_fields_by_ids(
        self,
        span_ids: list[str],
        field_names: set[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        org_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch only the span columns needed for dataset export cells.

        Dataset export can map a handful of fields across hundreds of spans.
        Using ``list_by_ids`` here hydrates every CHSpan column, including fat
        payload columns like ``attributes_extra`` and ``span_events``. This
        method keeps the read on canonical CH25 ``spans`` while avoiding
        ``FINAL`` and selecting only the columns implied by the requested
        mapping.

        ``project_id``, ``project_ids`` or ``org_id`` is required
        (``UnscopedSpanReadError`` otherwise): a span id can be held by
        several projects and organizations. With ``project_id`` too, a row
        with no ``org_id`` (the collector writes NULL when the resource has
        none) belongs to that project and is read; another org's row is not.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope(
            "export_fields_by_ids",
            project_id=project_id,
            project_ids=pids,
            org_id=org_id,
        )
        if not span_ids or (pids is not None and not pids):
            return {}
        org_predicate = (
            "(org_id = %(oid)s OR org_id IS NULL)" if project_id else "org_id = %(oid)s"
        )

        columns = _export_columns_for_fields(field_names)
        include_traj = self._traj_state().projects_pointers
        overlay_saved = "tags" in columns and saved_tags_enabled()
        wants_io = bool(columns & {"input", "output"})
        needs_hydration = include_traj and wants_io
        query_columns = set(columns)
        if needs_hydration:
            query_columns.add("project_id")
            query_columns.update(TRAJECTORY_SPAN_COLUMNS)
            query_columns.add("created_at")
        if overlay_saved:
            # The project each span was read from scopes its saved-tags lookup.
            query_columns.add("saved_tags_project")

        where = ["id IN %(ids)s"]
        params: dict[str, Any] = {"ids": tuple(str(span_id) for span_id in span_ids)}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids
        if org_id:
            where.append(org_predicate)
            params["oid"] = str(org_id)

        # With the pointers projected, content, pointers and attributes come
        # from ONE row version (see ``_export_select_sql``).
        sql, aliases = _export_select_sql(query_columns, where, packed=include_traj)
        rows = self._client.query(
            sql,
            parameters=params,
            settings={
                "max_threads": 1,
                "max_bytes_before_external_group_by": 256 * 1024 * 1024,
            },
        ).result_rows

        dicts = [_row_to_dict(aliases, row) for row in rows]
        export_scope = _ReadScope.of(
            project_id=project_id, project_ids=pids, org_id=org_id
        )
        if overlay_saved and dicts:
            self._overlay_saved_tags_dicts(
                dicts,
                project_key="saved_tags_project",
                scope=export_scope,
                names_only=True,
            )
        if needs_hydration and dicts:
            self._hydrate_dict_rows(
                dicts,
                scope=export_scope,
                project_id_fallback=str(project_id) if project_id else None,
                attr_key="attributes_extra",
            )
        elif include_traj and "attributes_extra" in columns and dicts:
            # Avoid scanning full input/output on span_attributes-only exports
            # unless a returned row actually carries a Phase 0 promotion sentinel.
            sentinel_rows = [
                d
                for d in dicts
                if isinstance(d.get("attributes_extra"), str)
                and _SENTINEL_MARKER in d["attributes_extra"]
            ]
            if sentinel_rows:
                sentinel_ids = tuple(str(d["id"]) for d in sentinel_rows)
                # The sentinels are re-read with the content and pointers, in
                # one packed argMax, so the attributes a row is restored from
                # and the sides that restore them are the same row version.
                io_cols = {
                    "input",
                    "output",
                    "attributes_extra",
                    "project_id",
                    *TRAJECTORY_SPAN_COLUMNS,
                    "created_at",
                }
                io_where = ["id IN %(ids)s"]
                io_params: dict[str, Any] = {"ids": sentinel_ids}
                if project_id:
                    io_where.append("project_id = %(pid)s")
                    io_params["pid"] = str(project_id)
                if pids is not None:
                    io_where.append("project_id IN %(pids)s")
                    io_params["pids"] = pids
                if org_id:
                    io_where.append(org_predicate)
                    io_params["oid"] = str(org_id)
                io_sql, io_aliases = _export_select_sql(io_cols, io_where, packed=True)
                io_rows = self._client.query(
                    io_sql,
                    parameters=io_params,
                    settings={
                        "max_threads": 1,
                        "max_bytes_before_external_group_by": 256 * 1024 * 1024,
                    },
                ).result_rows
                io_by_id = {
                    str(r[0]): dict(zip(io_aliases, r, strict=False)) for r in io_rows
                }
                to_hydrate: list[dict[str, Any]] = []
                for d in sentinel_rows:
                    io_data = io_by_id.get(str(d["id"]))
                    if io_data is None:
                        # The row changed or was deleted between the two
                        # reads: its sentinels cannot be resolved, and handing
                        # it out raw would export them as its attributes with
                        # no content state. The export is retried whole.
                        raise TrajectoryHydrationUnavailable(
                            "export_sentinel_row_not_visible"
                        )
                    for k, v in io_data.items():
                        if k != "id":
                            d[k] = v
                    to_hydrate.append(d)
                if to_hydrate:
                    self._hydrate_dict_rows(
                        to_hydrate,
                        scope=export_scope,
                        project_id_fallback=str(project_id) if project_id else None,
                        attr_key="attributes_extra",
                    )
        # The per-side content state stays on hydrated rows so the dataset
        # task can refuse a row whose full content is unavailable.
        allowed = {"id", CONTENT_STATE_KEY} | columns
        return {
            str(d["id"]): {k: v for k, v in d.items() if k in allowed} for d in dicts
        }

    # ─── Batch helpers for dataset child-tree export ─────────────────────────

    def trace_ids_for_span_ids(
        self,
        span_ids: list[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> dict[str, str]:
        """Return {span_id: trace_id} for the given span IDs.

        Lightweight query: selects only (id, trace_id), avoids FINAL by using
        argMax dedup. Used to batch-resolve trace membership before fetching
        full trace trees.

        ``project_ids`` (optional) restricts the lookup to those projects (an
        empty set reads nothing): a span id can exist in another tenant, whose
        copy would otherwise name that tenant's trace.
        """
        pids = _scope_project_ids(project_ids)
        if not span_ids or (pids is not None and not pids):
            return {}
        where = ["id IN %(ids)s"]
        params: dict[str, Any] = {"ids": tuple(span_ids)}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids

        rows = self._client.query(
            "SELECT id, argMax(trace_id, _version) AS trace_id "
            "FROM spans "
            f"PREWHERE {' AND '.join(where)} "
            "GROUP BY id "
            "HAVING argMax(is_deleted, _version) = 0",
            parameters=params,
            settings={"max_threads": 2},
        ).result_rows
        return {str(r[0]): str(r[1]) for r in rows}

    def sole_live_trace_ids_for_span_ids(
        self, span_ids: list[str], *, project_id: str
    ) -> dict[str, str]:
        """``{span_id: trace_id}`` for each given span id that exactly one live
        trace of ``project_id`` holds; an id held by several traces, or by
        none, is left out.

        A span id can be written under more than one trace of a project, so
        the id alone does not name its trace. A trace holds the id when the
        latest version of its copy is not deleted. Every copy in the project
        counts, whatever its organization tag. Pinned to the project and the
        ids before anything is read, within the trace-unit caps."""
        _require_scope("sole_live_trace_ids_for_span_ids", project_id=project_id)
        ids = tuple(dict.fromkeys(str(span_id) for span_id in span_ids))
        if not ids:
            return {}
        rows = self._client.query(
            "SELECT id, any(trace_id) AS sole_trace_id FROM ("
            " SELECT id, trace_id,"
            " argMax(is_deleted, _version) AS latest_is_deleted"
            " FROM spans"
            " PREWHERE project_id = %(pid)s AND id IN %(ids)s"
            " GROUP BY id, trace_id"
            ") WHERE latest_is_deleted = 0"
            " GROUP BY id"
            " HAVING count() = 1",
            parameters={"pid": str(project_id), "ids": ids},
            settings=_TRACE_UNIT_SETTINGS,
        ).result_rows
        return {str(span_id): str(trace_id) for span_id, trace_id in rows}

    def trace_units(
        self, trace_ids: list[str], *, project_id: str
    ) -> dict[str, TraceUnit]:
        """``{trace_id: TraceUnit}`` for the given traces of one project, from each
        root's latest version; a trace whose root is deleted is left out. Four
        columns, pinned to the project and the traces before anything is read,
        within a time and memory cap (_TRACE_UNIT_SETTINGS)."""
        tids = tuple(dict.fromkeys(str(tid) for tid in trace_ids))
        if not tids:
            return {}
        rows = self._client.query(
            "SELECT toString(trace_id), observation_type, toString(trace_session_id),"
            " start_time FROM ("
            " SELECT trace_id, id,"
            " argMax(observation_type, _version) AS observation_type,"
            # A tuple keeps a latest NULL: argMax skips NULL values themselves.
            " argMax(tuple(trace_session_id), _version).1 AS trace_session_id,"
            " argMax(start_time, _version) AS start_time,"
            " argMax(is_deleted, _version) AS latest_is_deleted"
            " FROM spans"
            " PREWHERE project_id = %(pid)s AND trace_id IN %(tids)s"
            # A span's parent is the same in every version, so roots are found first.
            " WHERE parent_span_id IS NULL OR parent_span_id = ''"
            " GROUP BY trace_id, id"
            ") WHERE latest_is_deleted = 0"
            " ORDER BY trace_id, start_time, id"
            " LIMIT 1 BY trace_id",
            parameters={"pid": str(project_id), "tids": tids},
            settings=_TRACE_UNIT_SETTINGS,
        ).result_rows
        # The nil id is no session, as this file's other reads treat it.
        roots = [
            (trace_id, kind, None if session in (None, "", NIL_UUID) else session, at)
            for trace_id, kind, session, at in rows
        ]
        survivors = self.remap_groups(
            "trace_session_id_remap", (root[2] for root in roots if root[2])
        )
        return {
            str(trace_id): TraceUnit(
                observation_type=str(kind or ""),
                session_id=survivors.get(session, session) if session else None,
                start_time=started,
            )
            for trace_id, kind, session, started in roots
        }

    _CHILD_TREE_COLUMNS: tuple[tuple[str, str], ...] = (
        ("parent_span_id", "parent_span_id"),
        ("name", "name"),
        ("observation_type", "observation_type"),
        ("operation_name", "operation_name"),
        ("status", "status"),
        ("status_message", "status_message"),
        ("model", "model"),
        ("provider", "provider"),
        ("input", "input"),
        ("output", "output"),
        ("toJSONString(metadata)", "metadata"),
        ("attrs_string", "attrs_string"),
        ("attrs_number", "attrs_number"),
        ("attrs_bool", "attrs_bool"),
        ("attributes_extra", "attributes_extra"),
        ("prompt_tokens", "prompt_tokens"),
        ("completion_tokens", "completion_tokens"),
        ("total_tokens", "total_tokens"),
        ("latency_ms", "latency_ms"),
        ("cost", "cost"),
        ("tags", "tags"),
        ("span_events", "span_events"),
        ("start_time", "start_time"),
    )

    _CHILD_TREE_TRAJ_COLUMNS: tuple[tuple[str, str], ...] = (
        ("toString(project_id)", "project_id_str"),
        ("input_item_hashes", "input_item_hashes"),
        ("output_item_hashes", "output_item_hashes"),
        ("tool_def_hashes", "tool_def_hashes"),
        ("item_scope_id", "item_scope_id"),
        ("payload_encoding", "payload_encoding"),
        ("payload_envelope", "payload_envelope"),
        # A missing item on a freshly written span is replica lag (retried).
        ("created_at", "created_at"),
    )

    _CHILD_TREE_ALIASES: tuple[str, ...] = (
        "id",
        "trace_id",
        "parent_span_id",
        "name",
        "observation_type",
        "operation_name",
        "status",
        "status_message",
        "model",
        "provider",
        "input",
        "output",
        "metadata",
        "attrs_string",
        "attrs_number",
        "attrs_bool",
        "attributes_extra",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "latency_ms",
        "cost",
        "tags",
        "span_events",
        "start_time",
    )

    _CHILD_TREE_TRAJ_ALIASES: tuple[str, ...] = (
        *_CHILD_TREE_ALIASES,
        "project_id",
        "input_item_hashes",
        "output_item_hashes",
        "tool_def_hashes",
        "item_scope_id",
        "payload_encoding",
        "payload_envelope",
        "created_at",
    )

    def child_tree_spans_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        owner_org_id: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch all spans for the given traces, returning only columns needed
        for child-tree serialization (excludes resource_attrs).

        Uses argMax dedup (no FINAL) with external GROUP BY spill to avoid OOM.
        Returns {trace_id: [row_dict, ...]} ordered by start_time DESC within
        each trace (matching legacy ObservationSpan.Meta.ordering).

        ``project_id`` or ``project_ids`` is required
        (``UnscopedSpanReadError`` otherwise): a trace id can be held by
        several projects and organizations.

        ``owner_org_id`` is the verified organization of those projects. When
        it is given, a span whose latest organization tag is neither NULL nor
        that organization raises ``ConflictingSpanOwnerError``.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope(
            "child_tree_spans_by_trace_ids", project_id=project_id, project_ids=pids
        )
        if not trace_ids or (pids is not None and not pids):
            return {}

        include_traj = self._traj_state().projects_pointers
        cols = (
            self._CHILD_TREE_COLUMNS + self._CHILD_TREE_TRAJ_COLUMNS
            if include_traj
            else self._CHILD_TREE_COLUMNS
        )
        aliases = (
            self._CHILD_TREE_TRAJ_ALIASES if include_traj else self._CHILD_TREE_ALIASES
        )
        select_exprs = ["id", "trace_id"]
        for expr, alias in cols:
            select_exprs.append(f"argMax({expr}, _version) AS {alias}")
        overlay_saved = saved_tags_enabled()
        if overlay_saved:
            # The project each span was read from scopes its saved-tags lookup.
            select_exprs.append(
                "argMax(toString(project_id), _version) AS saved_tags_project"
            )
            aliases = (*aliases, "saved_tags_project")
        if owner_org_id:
            # A tuple keeps a latest NULL: argMax skips NULL values themselves.
            select_exprs.append("argMax(tuple(org_id), _version).1 AS latest_org_id")
            aliases = (*aliases, "latest_org_id")

        where = ["trace_id IN %(tids)s"]
        params: dict[str, Any] = {"tids": tuple(trace_ids)}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("project_id IN %(pids)s")
            params["pids"] = pids

        if include_traj:
            # Every column comes from ONE argMax over a tuple, so two physical
            # rows with an equal _version (an items_v1 row and its inline
            # copy) never mix into a preview labelled inline. The tuple is
            # unpacked in an outer SELECT, so the output columns stay
            # ``id, trace_id, *cols`` in order. With the saved-tags overlay the
            # span's project rides next, and with ``owner_org_id`` the
            # organization tag rides last in the same tuple (a tuple keeps a
            # latest NULL), matching the aliases added above in that order.
            packed_cols = cols
            if overlay_saved:
                packed_cols = (
                    *packed_cols,
                    ("toString(project_id)", "saved_tags_project"),
                )
            if owner_org_id:
                packed_cols = (*packed_cols, ("org_id", "latest_org_id"))
            packed = ", ".join(expr for expr, _alias in packed_cols)
            unpacked = ", ".join(
                f"tupleElement(latest_child_row, {i}) AS {alias}"
                for i, (_expr, alias) in enumerate(packed_cols, start=1)
            )
            sql = (
                f"SELECT child_id AS id, child_trace_id AS trace_id, {unpacked} "
                "FROM ("
                "SELECT id AS child_id, trace_id AS child_trace_id, "
                f"argMax(tuple({packed}), _version) AS latest_child_row "
                "FROM spans "
                f"PREWHERE {' AND '.join(where)} "
                "GROUP BY id, trace_id "
                "HAVING argMax(is_deleted, _version) = 0"
                ") AS latest_child_spans"
            )
        else:
            sql = (
                f"SELECT {', '.join(select_exprs)} "
                "FROM spans "
                f"PREWHERE {' AND '.join(where)} "
                "GROUP BY id, trace_id "
                "HAVING argMax(is_deleted, _version) = 0"
            )

        rows = self._client.query(
            sql,
            parameters=params,
            settings={
                "max_threads": 2,
                "max_bytes_before_external_group_by": 512 * 1024 * 1024,
            },
        ).result_rows

        all_dicts = [dict(zip(aliases, row, strict=False)) for row in rows]
        if owner_org_id:
            owner = _uuid_text(owner_org_id)
            for d in all_dicts:
                tag = d.pop("latest_org_id", None)
                if tag not in (None, "") and _uuid_text(tag) != owner:
                    raise ConflictingSpanOwnerError(
                        "CHSpanReader.child_tree_spans_by_trace_ids: a span of "
                        "the read is tagged with another organization"
                    )
        if all_dicts:
            if overlay_saved:
                self._overlay_saved_tags_dicts(
                    all_dicts,
                    project_key="saved_tags_project",
                    scope=_ReadScope.of(project_id=project_id, project_ids=pids),
                    names_only=True,
                )
            if include_traj:
                self._hydrate_dict_rows(
                    all_dicts,
                    scope=_ReadScope.of(project_id=project_id, project_ids=pids),
                    project_id_fallback=str(project_id) if project_id else None,
                    attr_key="attributes_extra",
                )
            else:
                for d in all_dicts:
                    if (
                        isinstance(d.get("attributes_extra"), str)
                        and _SENTINEL_MARKER in d["attributes_extra"]
                    ):
                        d["attributes_extra"] = restore_promoted_in_attributes_extra(
                            d["attributes_extra"],
                            span_input=d.get("input"),
                            span_output=d.get("output"),
                        )

        result: dict[str, list[dict[str, Any]]] = {}
        for d in all_dicts:
            d.pop("saved_tags_project", None)
            if include_traj:
                for col in TRAJECTORY_SPAN_COLUMNS:
                    d.pop(col, None)
                d.pop("project_id", None)
                d.pop("created_at", None)
            tid = str(d["trace_id"])
            result.setdefault(tid, []).append(d)

        # Sort each trace's spans by start_time DESC (matching legacy ordering)
        for spans in result.values():
            spans.sort(key=lambda s: s.get("start_time") or "", reverse=True)

        return result

    def root_ids_by_project(
        self,
        project_id: str,
        *,
        org_id: str | None = None,
        exclude_trace_ids: list[str] | None = None,
        limit: int | None = None,
    ) -> list[str]:
        """Live root span ids of a project, ids only. ``limit`` bounds how many
        a caller holds, as in ``ids_by_project``."""
        if not project_id:
            return []
        if limit is not None and limit <= 0:
            return []
        where = [
            "project_id = %(pid)s",
            "is_deleted = 0",
            "(parent_span_id IS NULL OR parent_span_id = '')",
        ]
        params: dict[str, Any] = {"pid": str(project_id)}
        if org_id:
            where.append("org_id = %(oid)s")
            params["oid"] = str(org_id)
        if exclude_trace_ids:
            where.append("trace_id NOT IN %(exclude_trace_ids)s")
            params["exclude_trace_ids"] = tuple(exclude_trace_ids)
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT %(lim)s"
            params["lim"] = int(limit)
        rows = self._client.query(
            "SELECT id FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY trace_id, start_time, id{limit_sql}",
            parameters=params,
        ).result_rows
        return [str(row[0]) for row in rows]

    def ids_by_project(
        self,
        project_id: str,
        *,
        org_id: str | None = None,
        exclude_ids: list[str] | None = None,
        observation_type: str | None = None,
        project_version_id: str | None = None,
        limit: int | None = None,
    ) -> list[str]:
        """Live span ids of a project in (start_time, id) order, each once
        (a span stored under two sort keys is two rows to ``FINAL``). Reads no
        content, so nothing is hydrated. ``observation_type`` and
        ``project_version_id`` narrow it as ``list_by_project`` does.
        ``limit`` returns at most that many ids, so a request-path caller can
        bound how many ids it holds (read ``cap + 1`` to detect overflow)."""
        if not project_id:
            return []
        if limit is not None and limit <= 0:
            return []
        where = ["project_id = %(pid)s", "is_deleted = 0"]
        params: dict[str, Any] = {"pid": str(project_id)}
        if org_id:
            where.append("org_id = %(oid)s")
            params["oid"] = str(org_id)
        if observation_type:
            where.append("observation_type = %(otype)s")
            params["otype"] = observation_type
        if project_version_id:
            where.append("project_version_id = %(pvid)s")
            params["pvid"] = project_version_id
        if exclude_ids:
            where.append("id NOT IN %(exclude_ids)s")
            params["exclude_ids"] = tuple(exclude_ids)
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT %(lim)s"
            params["lim"] = int(limit)
        sql = (
            "SELECT id FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY start_time, id"
        )
        rows = self._client.query(f"{sql}{limit_sql}", parameters=params).result_rows
        ids = list(dict.fromkeys(str(row[0]) for row in rows))
        if limit is not None and len(ids) < len(rows) and len(rows) >= int(limit):
            # A second copy took a place under the limit, so ids past it may
            # be missing and an overflow would go unseen. LIMIT 1 BY sorts
            # every matching row, so only this case sends it.
            rows = self._client.query(
                f"{sql} LIMIT 1 BY id{limit_sql}", parameters=params
            ).result_rows
            ids = [str(row[0]) for row in rows]
        return ids

    def recent_root_trace_ids_by_project(
        self,
        project_id: str,
        *,
        limit: int,
        exclude_trace_ids: list[str] | None = None,
    ) -> list[str]:
        """Distinct trace_ids for a project, newest first, capped at ``limit`` —
        one row per trace (root span). Replaces the PG
        ``Trace.objects.filter(project=…).order_by('-created_at')[:limit]`` walk
        used to pick recent traces to analyze. ``exclude_trace_ids`` drops
        already-handled traces CH-side."""
        if not project_id or limit <= 0:
            return []
        where = ["project_id = %(pid)s", "is_deleted = 0", "parent_span_id = ''"]
        params: dict[str, Any] = {"pid": str(project_id), "lim": int(limit)}
        if exclude_trace_ids:
            where.append("trace_id NOT IN %(exclude)s")
            params["exclude"] = tuple(exclude_trace_ids)
        rows = self._client.query(
            "SELECT toString(trace_id) AS tid, max(start_time) AS st "
            "FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            "GROUP BY tid ORDER BY st DESC LIMIT %(lim)s",
            parameters=params,
        ).result_rows
        return [str(r[0]) for r in rows]

    def scope_by_ids(
        self, span_ids: list[str], *, project_ids: Iterable[str] | None = None
    ) -> dict[str, SpanScope]:
        """Map ``span_id -> SpanScope(project_id, trace_id)``, reading ONLY those
        two columns instead of the full span row.

        The full-row reads (``get`` / ``list_by_ids``) pull the wide JSON
        columns — ``attributes_extra`` / ``input`` / ``output`` / ``metadata`` /
        ``attrs_string`` — which on a fat span (a voice root carrying its whole
        raw log) blow the shared ClickHouse memory limit (code 241). The
        annotation ``for-source`` scope checks only need each span's project
        (and, for the scores panel, its trace), so read just those: a single
        panel-open must not OOM the shared cluster. ``FINAL`` is kept —
        project/trace are stable across versions and a two-column ``FINAL`` read
        stays well under the limit.

        ``project_ids`` (optional) restricts the read to those projects. A span
        id can exist in several projects, and unscoped the map keeps one
        arbitrary copy per id.
        """
        if not span_ids:
            return {}
        # Filter on stable keys only: idx_id can prune under FINAL, while the
        # engine (not a skip index on is_deleted) removes tombstoned rows.
        where = "id IN %(ids)s"
        params: dict[str, Any] = {"ids": tuple(span_ids)}
        if project_ids is not None:
            params["pids"] = tuple(dict.fromkeys(str(pid) for pid in project_ids))
            if not params["pids"]:
                return {}
            where += " AND project_id IN %(pids)s"
        rows = self._client.query(
            "SELECT id, toString(project_id), toString(trace_id) FROM spans FINAL "
            f"WHERE {where}",
            parameters=params,
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows

        def _norm(v: Any) -> str | None:
            return (
                None
                if v in (None, "", "NULL", "00000000-0000-0000-0000-000000000000")
                else str(v)
            )

        return {
            str(sid): SpanScope(project_id=_norm(pid), trace_id=_norm(tid))
            for sid, pid, tid in rows
        }

    def _root_id_rows(
        self,
        trace_ids: list[str],
        *,
        project_ids: list[str] | None = None,
        org_id: str | None = None,
        deadline: ReadDeadline | None = None,
    ) -> list[tuple[str, str, str | None]]:
        if not trace_ids:
            return []
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = [
            "trace_id IN %(trace_ids)s",
            "(parent_span_id IS NULL OR parent_span_id = '')",
        ]
        params: dict[str, Any] = {"trace_ids": tuple(trace_ids)}
        if project_ids:
            where.append("project_id IN %(project_ids)s")
            params["project_ids"] = tuple(project_ids)
        if org_id:
            where.append("org_id = %(oid)s")
            params["oid"] = str(org_id)
        rows = self._client.query(
            "SELECT id, toString(trace_id) AS trace_id_str, "
            "toString(project_id) AS project_id_str FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY trace_id, start_time, id",
            parameters=params,
            settings=_wall_only_settings(_FINAL_SKIP_INDEX_SETTINGS, deadline),
        ).result_rows
        return [(str(sid), str(tid), _norm(pid)) for sid, tid, pid in rows]

    def root_ids_by_trace_ids(
        self,
        trace_ids: list[str],
        project_ids: list[str] | None = None,
        *,
        deadline: ReadDeadline | None = None,
    ) -> dict[str, tuple[str, str | None]]:
        """``{trace_id: (root_span_id, project_id)}`` reading only id/trace_id/
        project_id — leaner than ``roots_by_trace_ids`` (whose lean select still
        reads input/output), to dodge the CH OOM (code 241) on fat voice roots.
        ``project_ids`` (optional) prunes the scan via the sort-key prefix.
        Ordered so the first parentless span per trace wins."""
        rows = self._root_id_rows(trace_ids, project_ids=project_ids, deadline=deadline)
        result: dict[str, tuple[str, str | None]] = {}
        for sid, tid, pid in rows:
            if tid not in result:  # first root per trace wins
                result[tid] = (sid, pid)
        return result

    def all_root_ids_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        org_id: str | None = None,
        deadline: ReadDeadline | None = None,
    ) -> list[tuple[str, str | None]]:
        """Every parentless span's ``(span_id, project_id)`` for ``trace_ids``,
        reading only id/trace_id/project_id in ``(trace_id, start_time, id)``
        order without collapsing multi-root traces."""
        _require_scope(
            "all_root_ids_by_trace_ids", project_id=project_id, org_id=org_id
        )
        rows = self._root_id_rows(
            trace_ids,
            project_ids=[str(project_id)] if project_id else None,
            org_id=org_id,
            deadline=deadline,
        )
        return [(sid, pid) for sid, _tid, pid in rows]

    def _reads_ids_at_once(
        self, trace_ids: list[str], project_ids: list[str] | None
    ) -> bool:
        """Whether a Feed read sends all of ``trace_ids`` in one statement (see
        ``_FEED_TRACE_SINGLE_READ_MIN``). A server-locked client takes no
        statement settings, so its reads stay in batches that fit the server's
        default max_query_size."""
        return (
            bool(project_ids)
            and len(trace_ids) > _FEED_TRACE_SINGLE_READ_MIN
            and not getattr(self._client, "server_enforced_readonly", False)
        )

    def trace_session_ids_by_trace_ids(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, str | None]:
        """``{trace_id: trace_session_id}`` read from each trace's root span,
        ids only — the reverse of ``session_trace_ids``. Lets callers count
        distinct sessions across trace members without the dropped PG
        ``Trace.session`` FK. The session id is resolved new→old (remap) so a
        cross-cutover straddler's turns collapse to one session downstream."""
        if not trace_ids:
            return {}
        join = remap_left_join(
            "spans.trace_session_id", "trace_session_id_remap", "ts_remap"
        )
        resolved_ts = resolved_id_expr("spans.trace_session_id", "ts_remap")
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = [
            "trace_id IN %(trace_ids)s",
            "(parent_span_id IS NULL OR parent_span_id = '')",
        ]
        params: dict[str, Any] = {}
        if project_ids:
            where.append("project_id IN %(project_ids)s")
            params["project_ids"] = tuple(project_ids)

        def _norm(v: Any) -> str | None:
            return (
                None
                if v in (None, "", "NULL", "00000000-0000-0000-0000-000000000000")
                else str(v)
            )

        result: dict[str, str | None] = {}
        # The driver expands trace_ids into SQL text. Keep each root lookup
        # below ClickHouse's default max_query_size for large Feed clusters.
        batch_size = _FEED_TRACE_BATCH_SIZE
        settings: dict[str, Any] = _FINAL_SKIP_INDEX_SETTINGS
        source = f"spans FINAL {join} WHERE {' AND '.join(where)}"
        if self._reads_ids_at_once(trace_ids, project_ids):
            batch_size = _FEED_TRACE_SINGLE_READ_MAX
            settings = _FEED_TRACE_SINGLE_READ_SETTINGS
            # The newest version of each root, without FINAL's merge of every
            # part: grouping by the sorting key is what FINAL collapses.
            source = (
                "(SELECT trace_id, id, newest.1 AS trace_session_id, "
                "newest.2 AS start_time FROM ("
                "SELECT trace_id, id, argMax("
                "tuple(trace_session_id, start_time, is_deleted), _version) AS newest "
                f"FROM spans WHERE {' AND '.join(where)} "
                f"GROUP BY {_SORTING_KEY}"
                f") WHERE newest.3 = 0) AS spans {join}"
            )
        for start in range(0, len(trace_ids), batch_size):
            rows = self._client.query(
                f"SELECT toString(trace_id) AS trace_id_str, toString({resolved_ts}) AS tsid "
                f"FROM {source} "
                "ORDER BY trace_id, start_time, id",
                parameters={
                    **params,
                    "trace_ids": tuple(trace_ids[start : start + batch_size]),
                },
                settings=settings,
            ).result_rows
            for tid, tsid in rows:
                tid = str(tid)
                if tid not in result:  # first root per trace wins
                    result[tid] = _norm(tsid)
        return result

    # ─── Aggregations across many traces ──────────────────────────────────────
    def aggregate_by_trace_ids(self, trace_ids: list[str]) -> dict[str, Any]:
        """Sum(tokens, cost) + count across multiple traces in one query.

        Used by AI tools that compute trace-list totals (e.g. get_trace_timeline
        bucketing spans by time). Returns a single aggregate row across all
        input trace_ids; for per-trace aggregates use trace_aggregate() in a
        loop or extend this method later if a real call site needs it.
        """
        if not trace_ids:
            return {
                "span_count": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost": 0.0,
            }
        rows = self._client.query(
            "SELECT count() AS n, "
            "sum(prompt_tokens) AS pt, sum(completion_tokens) AS ct, "
            f"sum(total_tokens) AS tt, {_COMPLETE_COST_SUM} AS cost "
            "FROM spans FINAL "
            "WHERE trace_id IN %(trace_ids)s AND is_deleted = 0",
            parameters={"trace_ids": tuple(trace_ids)},
        ).result_rows
        if not rows:
            return {
                "span_count": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost": 0.0,
            }
        n, pt, ct, tt, c = rows[0]
        return {
            "span_count": int(n or 0),
            "prompt_tokens": int(pt or 0),
            "completion_tokens": int(ct or 0),
            "total_tokens": int(tt or 0),
            "cost": _known_cost(c),
        }

    # ─── Session-level aggregation ────────────────────────────────────────────
    def session_aggregate(self, session_id: str) -> dict[str, Any]:
        """Same shape as trace_aggregate but scoped by trace_session_id. Used by
        get_session_analytics + the session detail view. Includes the start/end
        bracket so callers can compute session duration.

        P3b step1.5 (DESIGN §3 / id_remap_sql): ``session_id`` is the OLD curated
        ``TraceSession.id`` (still primary). A cross-cutover straddler's NEW
        (deterministic-id) spans carry ``trace_session_id = new_id``; resolve each
        span's ``trace_session_id`` new→old through ``trace_session_id_remap`` and
        match the OLD id on the RESOLVED value so old + new spans aggregate as ONE
        session. ``resolved_id_expr`` is the zero-uuid-guarded map (NOT a COALESCE
        — an unmatched LEFT JOIN fills ``old_id`` with the zero-uuid, not NULL).
        Pre-flip NO span matches a ``new_id`` → resolved id == the span's own id →
        byte-identical no-op (gate B).
        """
        remap_join = remap_left_join(
            "spans.trace_session_id", "trace_session_id_remap", "ts_remap"
        )
        resolved_ts = resolved_id_expr("spans.trace_session_id", "ts_remap")
        rows = self._client.query(
            "SELECT count() AS n, "
            "sum(prompt_tokens) AS pt, sum(completion_tokens) AS ct, "
            f"sum(total_tokens) AS tt, {_COMPLETE_COST_SUM} AS cost, "
            "min(start_time) AS start_time, max(end_time) AS end_time "
            "FROM spans FINAL "
            f"{remap_join} "
            f"WHERE {resolved_ts} = %(sid)s AND is_deleted = 0",
            parameters={"sid": session_id},
        ).result_rows
        if not rows:
            return {}
        n, pt, ct, tt, c, st, et = rows[0]
        return {
            "span_count": int(n or 0),
            "prompt_tokens": int(pt or 0),
            "completion_tokens": int(ct or 0),
            "total_tokens": int(tt or 0),
            "cost": _known_cost(c),
            "start_time": st,
            "end_time": et,
        }

    # ─── Project-scoped fetches ───────────────────────────────────────────────
    def list_by_project(
        self,
        project_id: str,
        *,
        observation_type: str | None = None,
        project_version_id: str | None = None,
        limit: int | None = None,
    ) -> list[CHSpan]:
        """Equivalent to ObservationSpan.objects.filter(project_id=, ...).

        Keyword filters compose as ANDs. Used by views that scope spans to a
        single project (delete cascades, project_version queries, etc.).
        `limit` caps the result for paginated paths.
        """
        where = ["is_deleted = 0", "project_id = %(pid)s"]
        params: dict[str, Any] = {"pid": project_id}
        if observation_type:
            where.append("observation_type = %(otype)s")
            params["otype"] = observation_type
        if project_version_id:
            where.append("project_version_id = %(pvid)s")
            params["pvid"] = project_version_id
        lim_clause = f" LIMIT {int(limit)}" if limit else ""
        rows = self._client.query(
            f"SELECT {_active_select_sql(True)} FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY start_time, id{lim_clause}",
            parameters=params,
        ).result_rows
        return self._hydrate_chspans(
            [_row_to_chspan(r) for r in rows],
            scope=_ReadScope.of(project_id=project_id),
        )

    def count_by_project(
        self,
        project_id: str,
        *,
        observation_type: str | None = None,
        project_version_id: str | None = None,
    ) -> int:
        """Count of spans matching the project + optional filters. Equivalent
        to ObservationSpan.objects.filter(project_id=, ...).count()."""
        where = ["is_deleted = 0", "project_id = %(pid)s"]
        params: dict[str, Any] = {"pid": project_id}
        if observation_type:
            where.append("observation_type = %(otype)s")
            params["otype"] = observation_type
        if project_version_id:
            where.append("project_version_id = %(pvid)s")
            params["pvid"] = project_version_id
        rows = self._client.query(
            f"SELECT count() FROM spans FINAL WHERE {' AND '.join(where)}",
            parameters=params,
        ).result_rows
        return int(rows[0][0]) if rows else 0

    def count_by_trace(self, trace_id: str) -> int:
        """Equivalent to ObservationSpan.objects.filter(trace_id=).count()."""
        rows = self._client.query(
            "SELECT count() FROM spans FINAL "
            "WHERE trace_id = %(trace_id)s AND is_deleted = 0",
            parameters={"trace_id": trace_id},
        ).result_rows
        return int(rows[0][0]) if rows else 0

    def exists_for_trace(self, trace_id: str) -> bool:
        """Equivalent to ObservationSpan.objects.filter(trace_id=).exists()."""
        return self.count_by_trace(trace_id) > 0

    # ─── Per-trace aggregates (replaces feed.py / project_version.py rollups) ─
    def per_trace_aggregate(self, trace_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Equivalent to:
            ObservationSpan.objects.filter(trace_id__in=trace_ids)
                .values("trace_id")
                .annotate(span_count=Count("id"), prompt_tokens=Sum(...),
                          completion_tokens=Sum(...), total_tokens=Sum(...),
                          cost=Sum(...), start_time=Min(...), end_time=Max(...),
                          latency_ms=Sum(...))

        Returns a dict keyed by trace_id (str). Missing trace_ids return an
        empty entry (use .get(tid, {}) for safety). Empty input returns {}.
        """
        if not trace_ids:
            return {}
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        rows = self._client.query(
            "SELECT toString(trace_id) AS tid, "
            "count() AS n, "
            "sum(prompt_tokens) AS pt, sum(completion_tokens) AS ct, "
            f"sum(total_tokens) AS tt, {_COMPLETE_COST_SUM} AS cost, "
            "min(start_time) AS st, max(end_time) AS et, "
            "sum(latency_ms) AS lat "
            "FROM spans FINAL "
            "WHERE trace_id IN %(tids)s "
            "GROUP BY toString(trace_id)",
            parameters={"tids": tuple(trace_ids)},
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        return {
            tid: {
                "span_count": int(n or 0),
                "prompt_tokens": int(pt or 0),
                "completion_tokens": int(ct or 0),
                "total_tokens": int(tt or 0),
                "cost": _known_cost(c),
                "start_time": st,
                "end_time": et,
                "latency_ms": int(lat or 0),
            }
            for (tid, n, pt, ct, tt, c, st, et, lat) in rows
        }

    # ─── Root-span start_time per trace (replay_session ordering helper) ─────
    def per_trace_root_span_start_times(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, datetime | None]:
        """Equivalent to:
            Subquery(ObservationSpan.objects.filter(trace_id=OuterRef("id"),
                                                     parent_span_id__isnull=True)
                                              .values("start_time")[:1])

        Returns a dict trace_id → start_time of the trace's root span (or
        None if no root span exists in CH yet). Used to order trace lists
        by their first activity time without joining cross-store.

        CH stores parent_span_id as non-nullable String (schema 001); root
        spans have an empty string. We pick min(start_time) for ties.

        ``project_ids`` (optional) scopes the read to known tenants so the
        primary-key prefix prunes too — pass whenever the caller knows the
        traces' project(s); omit for prior (cross-project) behavior.
        """
        if not trace_ids:
            return {}
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = ["trace_id IN %(tids)s", "parent_span_id = ''"]
        params: dict[str, Any] = {}
        if project_ids:
            where.append("project_id IN %(pids)s")
            params["pids"] = tuple(project_ids)
        sql = (
            "SELECT toString(trace_id) AS tid, min(start_time) AS st "
            "FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            "GROUP BY toString(trace_id)"
        )
        result: dict[str, datetime | None] = dict.fromkeys(trace_ids)
        for start in range(0, len(trace_ids), _FEED_TRACE_BATCH_SIZE):
            batch = trace_ids[start : start + _FEED_TRACE_BATCH_SIZE]
            rows = self._client.query(
                sql,
                parameters={**params, "tids": tuple(batch)},
                settings=_FINAL_SKIP_INDEX_SETTINGS,
            ).result_rows
            result.update(rows)
        return result

    # ─── Scan-sweep: completed-trace candidates since a watermark ────────────
    def ch_now(self) -> datetime:
        """ClickHouse server clock as tz-aware UTC — the sweep bounds its window
        off this so the watermark is a real CH timestamp (clock-skew-proof).
        tz-aware so it compares against Django's tz-aware ``last_swept_at``."""
        dt = self._client.query("SELECT now64(6, 'UTC')").result_rows[0][0]
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)

    # created_at is unindexed, but spans is PARTITION BY toDate(start_time) /
    # PK toStartOfHour(start_time). A trace's start_time precedes its created_at,
    # so flooring start_time at (lower - this) prunes old partitions while still
    # catching exports up to this late. No start_time UPPER bound: created_at is
    # server-set and skew-proof, start_time is producer-set and may run ahead, so
    # an upper bound would silently drop valid in-window traces.
    _CANDIDATE_START_FLOOR = timedelta(days=7)

    def root_trace_candidates(
        self, project_id: str, lower: datetime, upper: datetime
    ) -> list[tuple[str, datetime]]:
        """``(trace_id, created_at)`` for distinct roots (``parent_span_id = ''``)
        with ``lower <= created_at <= upper`` — the scan sweep's candidates.

        Cursor is ``created_at`` (CH ingest time), not ``start_time``, so long-
        running / late-exported traces can't slip behind the watermark. The
        lower bound is INCLUSIVE: the caller parks its watermark on the oldest
        still-unscanned created_at and must re-see that trace next tick. No
        ``FINAL``: dedup via ``GROUP BY`` (min created_at per trace), and the
        caller's anti-join makes a redundant dispatch a no-op.
        """
        if lower > upper:
            return []
        from tracer.services.simulation_visibility import (
            marked_row_sql,
            unmarked_row_sql,
        )

        start_floor = lower - self._CANDIDATE_START_FLOOR
        unmarked_sql = unmarked_row_sql(map_column="attrs_string")
        marked_sql = marked_row_sql(map_column="attrs_string")
        rows = self._client.query(
            "SELECT toString(trace_id) AS tid, min(created_at) AS ca FROM spans "
            "WHERE project_id = %(p)s AND parent_span_id = '' "
            "  AND is_deleted = 0 "
            f"  AND {unmarked_sql} "
            "  AND start_time >= %(start_floor)s "
            "  AND created_at >= %(lower)s AND created_at <= %(upper)s "
            "  AND trace_id NOT IN ("
            "      SELECT DISTINCT trace_id FROM spans "
            "      WHERE project_id = %(p)s "
            "        AND is_deleted = 0 "
            "        AND start_time >= %(start_floor)s "
            f"        AND {marked_sql}"
            "  ) "
            "GROUP BY tid",
            parameters={
                "p": str(project_id),
                "lower": lower,
                "upper": upper,
                "start_floor": start_floor,
            },
        ).result_rows
        # CH hands back created_at tz-naive even for a DateTime64(_, 'UTC')
        # column; force UTC (as ch_now does) so the caller can compare it
        # against the tz-aware watermark without a naive/aware TypeError.
        return [(r[0], r[1] if r[1].tzinfo else r[1].replace(tzinfo=UTC)) for r in rows]

    # ─── Distinct end_users per trace (feed user-count rollup) ────────────────
    def distinct_end_users_by_trace_ids(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, set[str]]:
        """Equivalent to:
            ObservationSpan.objects.filter(trace_id__in=trace_ids,
                                            end_user__isnull=False)
                .values("trace_id", "end_user_id").distinct()
            grouped into {trace_id: {end_user_id, ...}}

        Pushes DISTINCT into CH so we don't materialize all spans Python-
        side just to count distinct users. Empty trace_ids returns {}.

        ``project_ids`` (optional) scopes the read to known tenants so the
        primary-key prefix prunes too — pass whenever the caller knows the
        traces' project(s); omit for prior (cross-project) behavior.
        """
        if not trace_ids:
            return {}
        # P3b step1.5 (DESIGN §3 / id_remap_sql): resolve each span's end_user_id
        # new→old through end_user_id_remap BEFORE the per-trace DISTINCT, so a
        # straddler's old + new spans collapse to ONE (the OLD curated) id per
        # trace. Pre-flip NO span matches a `new_id`, so the resolved id == the
        # span's own id and the distinct set is unchanged (gate B).
        remap_join = remap_left_join("rs.end_user_id", "end_user_id_remap")
        resolved_eu = resolved_id_expr("rs.end_user_id")
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        inner_where = ["trace_id IN %(tids)s", "end_user_id IS NOT NULL"]
        params: dict[str, Any] = {}
        if project_ids:
            inner_where.append("project_id IN %(pids)s")
            params["pids"] = tuple(project_ids)
        out: dict[str, set[str]] = {tid: set() for tid in trace_ids}
        # clickhouse-connect renders tuple parameters into the SQL text. A
        # large issue can have enough trace IDs to exceed CH's 256 KiB default
        # max_query_size, even when the Feed page contains only one cluster.
        batch_size = _FEED_TRACE_BATCH_SIZE
        settings: dict[str, Any] = _FINAL_SKIP_INDEX_SETTINGS
        live_spans = (
            "SELECT trace_id, end_user_id FROM spans FINAL "
            f"WHERE {' AND '.join(inner_where)}"
        )
        if self._reads_ids_at_once(trace_ids, project_ids):
            batch_size = _FEED_TRACE_SINGLE_READ_MAX
            settings = _FEED_TRACE_SINGLE_READ_SETTINGS
            # The newest version of each span, without FINAL's merge of every
            # part. The user is filtered after it: an update can clear one.
            live_spans = (
                "SELECT trace_id, newest.1 AS end_user_id FROM ("
                "SELECT trace_id, "
                "argMax(tuple(end_user_id, is_deleted), _version) AS newest "
                "FROM spans "
                "WHERE trace_id IN %(tids)s AND project_id IN %(pids)s "
                f"GROUP BY {_SORTING_KEY}"
                ") WHERE newest.2 = 0 AND newest.1 IS NOT NULL"
            )
        for start in range(0, len(trace_ids), batch_size):
            rows = self._client.query(
                "SELECT toString(trace_id) AS tid, "
                f"toString({resolved_eu}) AS uid "
                f"FROM ({live_spans}) AS rs "
                f"{remap_join} "
                f"GROUP BY toString(trace_id), toString({resolved_eu})",
                parameters={
                    **params,
                    "tids": tuple(trace_ids[start : start + batch_size]),
                },
                settings=settings,
            ).result_rows
            for tid, uid in rows:
                if uid and uid != "00000000-0000-0000-0000-000000000000":
                    out[tid].add(uid)
        return out

    # ─── End-user metrics (tasks/session.py user rollups) ─────────────────────
    def aggregate_by_end_user(
        self,
        end_user_id: str,
        *,
        project_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        """User-scoped roll-up used by session.py background tasks. Equivalent to:
            ObservationSpan.objects.filter(end_user=user[, optional ...])
                .aggregate(Sum(total_tokens), Sum(cost), Count("id"),
                           Min(start_time), Max(end_time))

        Plus distinct trace_count via COUNT(DISTINCT trace_id) in one CH pass.
        Returns zeros + None timestamps if no spans match (rather than {}).

        P3b step1.5 (DESIGN §3 / id_remap_sql): ``end_user_id`` here is the OLD
        curated id (callers pass ``str(EndUser.id)`` from PG). A cross-cutover
        straddler's NEW (deterministic-id) spans carry ``end_user_id = new_id``,
        so we resolve each span new→old through ``end_user_id_remap`` and match
        the OLD id on the RESOLVED value — old + new spans roll up as ONE user.
        Pre-flip NO span matches a ``new_id`` (every span is old-id), so the
        resolved id == the span's own id and this is a no-op (gate B). The non-
        user predicates (project / time / soft-delete) stay on the inner scan;
        only the identity match moves to the resolved layer.
        """
        inner_where = ["is_deleted = 0", "isNotNull(end_user_id)"]
        params: dict[str, Any] = {"uid": end_user_id}
        if project_id:
            inner_where.append("project_id = %(pid)s")
            params["pid"] = project_id
        if since:
            inner_where.append("start_time >= %(since)s")
            params["since"] = since
        if until:
            inner_where.append("start_time <  %(until)s")
            params["until"] = until
        # P3b step1.5 — DUAL remap (DESIGN §3 / id_remap_sql): this read both
        # filters by the OLD curated end_user_id AND reports `uniqExact(
        # trace_session_id)`. A cross-cutover straddler would split on BOTH axes,
        # so resolve BOTH columns new→old. The two joins hang off the SAME inner
        # scan `rs` and so MUST carry DISTINCT aliases (the default `id_remap`
        # would collide) — `eu_remap` for end_user, `ts_remap` for session. The
        # session resolution makes `uniqExact` count the UNIFIED (old) session id,
        # so a straddler's old+new spans count as ONE session, not two. Pre-flip
        # NO span matches either `new_id`, so both resolved ids == own id and this
        # is a byte-identical no-op (gate B).
        eu_join = remap_left_join("rs.end_user_id", "end_user_id_remap", "eu_remap")
        ts_join = remap_left_join(
            "rs.trace_session_id", "trace_session_id_remap", "ts_remap"
        )
        resolved_eu = resolved_id_expr("rs.end_user_id", "eu_remap")
        resolved_ts = resolved_id_expr("rs.trace_session_id", "ts_remap")
        rows = self._client.query(
            "SELECT count() AS n, "
            "uniqExact(trace_id) AS traces, "
            "uniqExact(trace_session_id) AS sessions, "
            "sum(prompt_tokens) AS pt, sum(completion_tokens) AS ct, "
            "sum(total_tokens) AS tt, sum(cost) AS cost, "
            "min(start_time) AS first_seen, max(end_time) AS last_seen "
            "FROM ("
            "  SELECT "
            f"    {resolved_eu} AS end_user_id, "
            f"    {resolved_ts} AS trace_session_id, "
            "    rs.trace_id AS trace_id, "
            "    rs.prompt_tokens AS prompt_tokens, "
            "    rs.completion_tokens AS completion_tokens, "
            "    rs.total_tokens AS total_tokens, rs.cost AS cost, "
            "    rs.start_time AS start_time, rs.end_time AS end_time "
            "  FROM ("
            "    SELECT end_user_id, trace_id, trace_session_id, prompt_tokens, "
            "           completion_tokens, total_tokens, cost, start_time, end_time "
            f"    FROM spans FINAL WHERE {' AND '.join(inner_where)}"
            "  ) AS rs "
            f"  {eu_join}"
            f"  {ts_join}"
            ") WHERE end_user_id = %(uid)s",
            parameters=params,
        ).result_rows
        if not rows:
            return {
                "span_count": 0,
                "trace_count": 0,
                "session_count": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost": 0.0,
                "first_seen": None,
                "last_seen": None,
            }
        n, traces, sessions, pt, ct, tt, c, fs, ls = rows[0]
        return {
            "span_count": int(n or 0),
            "trace_count": int(traces or 0),
            "session_count": int(sessions or 0),
            "prompt_tokens": int(pt or 0),
            "completion_tokens": int(ct or 0),
            "total_tokens": int(tt or 0),
            "cost": float(c or 0.0),
            "first_seen": fs,
            "last_seen": ls,
        }

    # ─── Time-bucketed aggregates (graphs.py / monitor.py) ───────────────────
    def time_bucket_aggregate(
        self,
        project_id: str,
        *,
        interval: str = "hour",
        since: datetime,
        until: datetime,
        observation_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Equivalent to:
            ObservationSpan.objects.filter(project_id=, start_time__range=...)
                .annotate(bucket=TruncHour/Day/Month("start_time"))
                .values("bucket")
                .annotate(span_count=Count, tokens=Sum, cost=Sum, latency=Avg)
                .order_by("bucket")

        `interval` ∈ {"hour", "day", "week", "month"}; mapped to the CH
        toStartOfX function. Returns one row per non-empty bucket.
        """
        # Codex wave-2 P2: align weekly bucket with the shared CH builder
        # convention (tracer/services/clickhouse/query_builders/base.py:139
        # uses `toMonday`). `toStartOfWeek` defaults to Sunday in CH 25.x;
        # inconsistent with the rest of the codebase.
        bucket_fn = {
            "hour": "toStartOfHour",
            "day": "toStartOfDay",
            "week": "toMonday",
            "month": "toStartOfMonth",
        }.get(interval)
        if bucket_fn is None:
            raise ValueError(
                f"interval={interval!r} not in {{'hour','day','week','month'}}"
            )
        where = [
            "is_deleted = 0",
            "project_id = %(pid)s",
            "start_time >= %(since)s",
            "start_time <  %(until)s",
        ]
        params: dict[str, Any] = {"pid": project_id, "since": since, "until": until}
        if observation_type:
            where.append("observation_type = %(otype)s")
            params["otype"] = observation_type
        rows = self._client.query(
            f"SELECT {bucket_fn}(start_time) AS bucket, "
            "count() AS span_count, sum(total_tokens) AS tokens, "
            "sum(cost) AS cost, avg(latency_ms) AS latency_ms "
            f"FROM spans FINAL WHERE {' AND '.join(where)} "
            f"GROUP BY {bucket_fn}(start_time) "
            f"ORDER BY {bucket_fn}(start_time)",
            parameters=params,
        ).result_rows
        return [
            {
                "bucket": bucket,
                "span_count": int(n or 0),
                "tokens": int(toks or 0),
                "cost": float(c or 0.0),
                "latency_ms": float(lat or 0.0),
            }
            for (bucket, n, toks, c, lat) in rows
        ]

    # ─── Generic filtered count (eval_task.py Q-object replacement) ──────────
    def count_with_filters(
        self,
        *,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: list[str] | str | None = None,
        session_id: str | list[str] | None = None,
        created_at_gte: datetime | None = None,
        created_at_range: tuple[datetime, datetime] | None = None,
        created_at_half_open_range: tuple[datetime, datetime] | None = None,
        start_time_gte: datetime | None = None,
        start_time_range: tuple[datetime, datetime] | None = None,
        roots_only: bool = False,
    ) -> int:
        """Replaces ObservationSpan.objects.filter(<Q-object>).count() for
        the specific filter set produced by parsing_evaltask_filters().

        Equivalent to building a Q with those kwargs and counting. NOT
        a general-purpose Q→CH translator; intentionally narrow to the
        eval-task filter shape so behavior is testable in isolation.

        ``roots_only`` counts one row per trace (root span = empty parent),
        turning this into a trace count — used where the PG path counted
        ``Trace`` rows in a window rather than spans.

        ``start_time_*`` is the event-time contract for normal CH25 product
        windows and enables partition/primary-key pruning. ``created_at_*`` is
        retained only for callers that deliberately require ingestion-time
        parity (legacy/arrival reconciliation); the two meanings are never
        silently remapped.

        Codex wave-2 fixes (2026-05-26):
          • P1: created_at_* predicates target the CH `created_at` column
            (schema 002 has it — earlier impl wrongly mapped to start_time
            which broke eval-task rerun sampling parity with the PG path).
          • P2: trace_ids=[] now correctly returns 0 (an empty IN-list is
            "match nothing" per the Django Q semantic; the previous code
            silently dropped the filter, overcounting).
        """
        where = ["is_deleted = 0"]
        params: dict[str, Any] = {}
        settings: dict[str, Any] | None = None
        if roots_only:
            where.append("parent_span_id = ''")
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = project_id
        if trace_ids is not None:
            # Explicit empty-list = match nothing (matches Django
            # .filter(trace_id__in=[]).count() == 0).
            if len(trace_ids) == 0:
                return 0
            where.append("trace_id IN %(tids)s")
            params["tids"] = tuple(trace_ids)
        if observation_type:
            if isinstance(observation_type, list | tuple | set):
                if len(observation_type) == 0:
                    return 0
                where.append("observation_type IN %(otypes)s")
                params["otypes"] = tuple(observation_type)
            else:
                where.append("observation_type = %(otype)s")
                params["otype"] = observation_type
        if session_id:
            # P3b step1.5 (id_remap_sql): match every raw id of the session, so a
            # straddler's new-id spans are counted under the OLD id (gate B no-op
            # pre-flip). Accept a scalar id OR the UI list shape — match via IN so
            # a list is never bound to a scalar `=` (CH TYPE_MISMATCH).
            sids = (
                list(session_id)
                if isinstance(session_id, list | tuple | set)
                else [session_id]
            )
            sids = [str(s) for s in sids if s]
            if not sids:
                return 0
            _, aliases = self.resolve_ids("trace_session_id_remap", sids)
            # The session index finds the rows any of whose versions named the
            # session; without them FINAL reads the whole project.
            scope = "project_id = %(pid)s AND " if project_id else ""
            where.append(
                f"({_ROW_KEY_SQL}) IN (SELECT {_ROW_KEY_SQL} FROM spans "
                f"WHERE {scope}trace_session_id IN %(aliases)s)"
            )
            where.append("trace_session_id IN %(aliases)s")
            params["aliases"] = tuple(aliases)
            settings = _SESSION_MEMBER_SETTINGS
        if created_at_gte:
            # CH v2 spans table has a real `created_at` column (schema
            # 002_spans_v2.sql); use it directly for parity with the PG
            # Q-object path.
            where.append("created_at >= %(cag)s")
            params["cag"] = created_at_gte
        if created_at_range:
            where.append("created_at BETWEEN %(cr_s)s AND %(cr_e)s")
            params["cr_s"], params["cr_e"] = created_at_range
        if created_at_half_open_range:
            where.append("created_at >= %(chr_s)s")
            where.append("created_at < %(chr_e)s")
            params["chr_s"], params["chr_e"] = created_at_half_open_range
        # Normal CH25 product windows use event time: ``start_time`` is the
        # partition/primary-key time column. Keep the created_at arguments
        # above only for the retired/continuous arrival-parity callers that
        # deliberately mean ingestion time.
        if start_time_gte:
            where.append("start_time >= %(stg)s")
            params["stg"] = start_time_gte
        if start_time_range:
            where.append("start_time >= %(str_s)s")
            where.append("start_time < %(str_e)s")
            params["str_s"], params["str_e"] = start_time_range
        # roots_only counts distinct traces, not root rows — a trace with more
        # than one parentless span must count once (mirrors the GROUP BY tid /
        # first-root-per-trace dedupe elsewhere in this reader).
        select = "count(DISTINCT trace_id)" if roots_only else "count()"
        rows = self._client.query(
            f"SELECT {select} FROM spans FINAL WHERE {' AND '.join(where)}",
            parameters=params,
            settings=settings,
        ).result_rows
        return int(rows[0][0]) if rows else 0

    def recent_ids_with_filters(
        self,
        *,
        project_id: str,
        limit: int,
        observation_type: list[str] | str | None = None,
        created_at_gte: datetime | None = None,
        created_at_range: tuple[datetime, datetime] | None = None,
    ) -> list[str]:
        """Ids of up to ``limit`` of a project's newest spans, narrowed by the
        same eval-task filter subset ``count_with_filters`` takes.

        A small sample read for a synchronous request: no FINAL, and a short
        execution cap. Without FINAL a just-deleted or just-updated span can
        still be listed; callers re-read the ids with ``list_by_ids``, which
        reads the current row.
        """
        if not project_id or limit <= 0:
            return []
        where = ["is_deleted = 0", "project_id = %(pid)s"]
        params: dict[str, Any] = {"pid": str(project_id), "lim": int(limit)}
        if observation_type:
            if isinstance(observation_type, list | tuple | set):
                where.append("observation_type IN %(otypes)s")
                params["otypes"] = tuple(observation_type)
            else:
                where.append("observation_type = %(otype)s")
                params["otype"] = observation_type
        if created_at_gte:
            where.append("created_at >= %(cag)s")
            params["cag"] = created_at_gte
        if created_at_range:
            where.append("created_at BETWEEN %(cr_s)s AND %(cr_e)s")
            params["cr_s"], params["cr_e"] = created_at_range
        rows = self._client.query(
            "SELECT DISTINCT id, start_time FROM spans "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY start_time DESC, id LIMIT %(lim)s",
            parameters=params,
            settings={"max_execution_time": 5},
        ).result_rows
        return [str(row[0]) for row in rows]

    # ─── Candidate session ids for a session-level eval (P3b step2, Slice C) ──
    def distinct_session_ids_with_filters(
        self,
        *,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: list[str] | str | None = None,
        session_id: str | list[str] | None = None,
        created_at_gte: datetime | None = None,
        created_at_range: tuple[datetime, datetime] | None = None,
    ) -> list[str]:
        """Distinct ``trace_session_id`` of the sessions whose spans match the
        eval-task filters — the CH re-derivation of ``process_eval_task``'s
        SESSIONS candidate set (Slice C, DESIGN §5 / PG_ORM_READ_MIGRATION).

        Replaces ``Trace.objects.filter(span matches).exclude(session=None)
        .values('session_id').distinct()`` — the ``Trace.session`` FK is ``None``
        post-flip (only spans carry ``trace_session_id``), so the PG derivation
        silently omits every net-new session. Same filter kwargs as
        ``count_with_filters`` (the eval-task filter shape, produced by
        ``parsing_evaltask_filters_for_ch``); selects off raw ``spans`` (NOT
        ``spans_per_session``, which carries no ``observation_type``/attribute
        columns to scope a filtered task on).

        Remap-aware (``id_remap_sql``): each span's ``trace_session_id`` is
        resolved new→old BEFORE the DISTINCT, so a cross-cutover straddler's old
        AND new id spans collapse to ONE survivor id (it appears once, and the
        id handed to the per-session dispatch is the canonical/old one). A
        net-new session's deterministic id has no remap row → resolves to itself
        → included. Pre-flip every span is old-id → no ``new_id`` match → the
        resolve is a no-op (gate B). ``project_id`` SHOULD be pinned (the spans
        table is multi-tenant) so the candidate set can't leak another tenant's
        sessions — mirrors ``trace_session_dict_reader.session_exists``.

        Limit (same as the CH filter translator): ``span_attributes_filters``
        are NOT handled here — the caller must fall back to the v2 FilterEngine
        path for that subset (or confirm the task carries none).
        """
        # The remap join is ALWAYS present (the SELECT resolves new→old); a
        # session_id filter, if any, reuses the SAME ``ts_remap`` alias rather
        # than adding a second join.
        session_join, _ = self._session_filter_remap()
        resolved_ts = resolved_id_expr("spans.trace_session_id", "ts_remap")
        # A session candidate must carry a session id (mirrors the
        # spans_per_session MV's ``WHERE trace_session_id IS NOT NULL``).
        where = ["is_deleted = 0", "trace_session_id IS NOT NULL"]
        params: dict[str, Any] = {}
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = project_id
        if trace_ids is not None:
            # Explicit empty-list = match nothing (Django .filter(trace_id__in=[])).
            if len(trace_ids) == 0:
                return []
            where.append("trace_id IN %(tids)s")
            params["tids"] = tuple(trace_ids)
        if observation_type:
            if isinstance(observation_type, list | tuple | set):
                if len(observation_type) == 0:
                    return []
                where.append("observation_type IN %(otypes)s")
                params["otypes"] = tuple(observation_type)
            else:
                where.append("observation_type = %(otype)s")
                params["otype"] = observation_type
        if session_id:
            # Accept BOTH a scalar id AND the UI list shape (task forms send
            # `session_id` as a list, e.g. ["<uuid>"]). Resolve straddler new-id
            # spans (reuses the unconditional ts_remap join) and match via IN, so
            # a list never gets bound to a scalar `=` (which CH rejects:
            # "Cannot convert '['<uuid>']' to UUID", TYPE_MISMATCH).
            sids = (
                list(session_id)
                if isinstance(session_id, list | tuple | set)
                else [session_id]
            )
            sids = [str(s) for s in sids if s]
            if not sids:
                return []
            where.append(f"{resolved_ts} IN %(sids)s")
            params["sids"] = tuple(sids)
        if created_at_gte:
            where.append("created_at >= %(cag)s")
            params["cag"] = created_at_gte
        if created_at_range:
            where.append("created_at BETWEEN %(cr_s)s AND %(cr_e)s")
            params["cr_s"], params["cr_e"] = created_at_range
        rows = self._client.query(
            f"SELECT DISTINCT {resolved_ts} AS sid "
            f"FROM spans FINAL {session_join} "
            f"WHERE {' AND '.join(where)}",
            parameters=params,
        ).result_rows
        return [str(r[0]) for r in rows]

    # ─── Distinct trace ids of ONE session (the session→trace_ids fix) ────────
    def session_trace_ids_map(
        self, project_id: str, session_ids: Iterable[str]
    ) -> dict[str, list[str]]:
        """Return trace ids for many sessions in bounded, project-scoped FINAL reads.

        The remap lookup is bounded to the requested ids.  The span candidate
        subquery uses all raw aliases before FINAL, while the resolved predicate
        keeps latest-version and tombstone semantics.  Results are copied back
        to every requested alias in a consolidation group.
        """
        from tracer.services.clickhouse.v2.id_remap_sql import (
            literal_survivor_map_subquery,
        )

        if not project_id:
            return {}
        askers, aliases = self.resolve_ids("trace_session_id_remap", session_ids)
        resolved = resolved_id_expr("spans.trace_session_id", "ts_remap")
        remap = literal_survivor_map_subquery(
            any_ids_param="remap_ids", survivor_ids_param="remap_survivors"
        )
        # Four UUID lists share the server's 256 KiB statement budget. Split
        # after expansion: a single requested ID may have thousands of aliases.
        raw_ids = list(aliases)
        by_survivor: dict[str, set[str]] = {}
        for start in range(0, len(raw_ids), _SESSION_TRACE_IDS_BATCH_SIZE):
            raw = raw_ids[start : start + _SESSION_TRACE_IDS_BATCH_SIZE]
            survivors = [aliases[r] for r in raw]
            rows = self._client.query(
                f"SELECT DISTINCT toString({resolved}) AS sid, toString(spans.trace_id) AS tid "
                f"FROM spans FINAL LEFT JOIN ({remap}) AS ts_remap "
                "ON spans.trace_session_id = ts_remap.any_id "
                "WHERE spans.project_id = %(p)s "
                "AND spans.trace_id IN (SELECT trace_id FROM spans "
                "WHERE project_id = %(p)s AND trace_session_id IN %(aliases)s) "
                f"AND {resolved} IN %(survivors)s",
                parameters={
                    "p": str(project_id),
                    "survivors": tuple(set(survivors)),
                    "aliases": tuple(raw),
                    "remap_ids": raw,
                    "remap_survivors": survivors,
                },
                settings=_FINAL_SKIP_INDEX_SETTINGS,
            ).result_rows
            for survivor, trace_id in rows:
                by_survivor.setdefault(str(survivor), set()).add(str(trace_id))
        return {
            caller: list(by_survivor.get(survivor, ()))
            for survivor, callers in askers.items()
            for caller in callers
        }

    def session_trace_ids(self, project_id: str, session_id: str) -> list[str]:
        """Distinct ``trace_id`` of every (live) span belonging to ``session_id``
        — the CH re-derivation of the dead ``Trace.session`` reverse-FK walk
        (Slice D, DESIGN §5 / PG_ORM_READ_MIGRATION).

        Replaces ``Trace.objects.filter(session=session)`` /
        ``trace_session.traces.annotate(...)`` — post-flip the ``Trace.session``
        FK is ``None`` for EVERY trace (only spans carry ``trace_session_id``),
        so the PG walk returns EMPTY for ALL sessions (net-new AND historical).
        This reads the span fact directly: a span's ``trace_session_id`` is the
        single source of session membership.

        Remap-aware on BOTH sides (``id_remap_sql``): ``resolve_ids`` expands
        only the input's consolidation group and resolves its old and new aliases
        to one survivor. The span-side join uses those same finite pairs, not a
        window over the whole remap table. A straddler queried by either id reads
        its old- and new-id spans as one complete trace set; an unmapped id reads
        only itself.

        ``project_id`` is REQUIRED and pinned: the spans table is multi-tenant, so
        an unscoped read could surface another tenant's traces if a session id
        ever collided — mirrors ``session_exists`` /
        ``distinct_session_ids_with_filters``. Returns ``[]`` when either argument
        is falsy or the session has no live spans (the caller treats an empty set
        the same as the old empty queryset).

        The returned ids are the spans' RAW ``trace_id`` strings (a trace is never
        re-keyed by the id-remap — only the session surrogate is), suitable for a
        downstream ``Trace.objects.filter(id__in=…)``.
        """
        return self.session_trace_ids_map(project_id, [session_id]).get(
            str(session_id), []
        )

    # ─── Group-by name with aggregates (error_analysis tool patterns) ────────
    def per_project_group_by_name(
        self,
        project_id: str,
        *,
        observation_type: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        status_filter: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Equivalent to:
            ObservationSpan.objects.filter(project_id=[, observation_type=]
                                            [, start_time__gte=since])
                .values("name").annotate(usage_count=Count("id"),
                                          error_count=Count("id", filter=Q(status="error")),
                                          avg_latency=Avg("latency_ms"),
                                          total_cost=Sum("cost"))
                .order_by("-usage_count")[:limit]

        Used by AI-tool patterns (tool-usage analysis, retrieval patterns).
        `status_filter` ANDs into the WHERE (e.g. include only error rows).
        """
        where = ["is_deleted = 0", "project_id = %(pid)s"]
        params: dict[str, Any] = {"pid": project_id}
        if observation_type:
            where.append("observation_type = %(otype)s")
            params["otype"] = observation_type
        if since:
            where.append("start_time >= %(since)s")
            params["since"] = since
        if until:
            where.append("start_time <  %(until)s")
            params["until"] = until
        if status_filter:
            where.append("status = %(stat)s")
            params["stat"] = status_filter
        rows = self._client.query(
            "SELECT name, count() AS usage_count, "
            "countIf(lower(status) = 'error') AS error_count, "
            "avg(latency_ms) AS avg_latency, sum(cost) AS total_cost "
            f"FROM spans FINAL WHERE {' AND '.join(where)} "
            "GROUP BY name "
            "ORDER BY count() DESC "
            f"LIMIT {int(limit)}",
            parameters=params,
        ).result_rows
        return [
            {
                "name": name,
                "usage_count": int(usage or 0),
                "error_count": int(errs or 0),
                "avg_latency": float(lat or 0.0),
                "total_cost": float(cost or 0.0),
            }
            for (name, usage, errs, lat, cost) in rows
        ]

    # ─── Parsing eval-task filters for CH (companion to PG Q-object) ─────────
    @staticmethod
    def parsing_evaltask_filters_for_ch(filters: dict) -> dict[str, Any]:
        """Companion to tracer/utils/eval_tasks.py::parsing_evaltask_filters.
        Same input shape — produces kwargs for count_with_filters() instead
        of a Django Q object.

        Returns a dict of kwargs ready for `**` into count_with_filters
        (or any other CH method that accepts the same subset).

        Limits: span_attributes_filters are NOT translated here (they need
        the FilterEngine v2 path). Caller should fall back to the v2 query
        builder for that subset.
        """
        out: dict[str, Any] = {}
        if not filters:
            return out
        if otype := filters.get("observation_type"):
            out["observation_type"] = otype
        if sid := filters.get("session_id"):
            # `session_id` may be a scalar OR the UI list shape (["<uuid>"]).
            # Preserve the list — do NOT str() it (str(["<uuid>"]) yields the
            # repr "['<uuid>']", which then fails the CH UUID bind). The
            # consumers (distinct_session_ids_with_filters / count_with_filters)
            # accept both shapes and match via IN.
            out["session_id"] = (
                [str(s) for s in sid]
                if isinstance(sid, list | tuple | set)
                else str(sid)
            )
        if dr := filters.get("date_range"):
            if isinstance(dr, list | tuple) and len(dr) == 2:
                out["created_at_range"] = (dr[0], dr[1])
        if cag := filters.get("created_at"):
            out["created_at_gte"] = cag
        if pid := filters.get("project_id"):
            out["project_id"] = str(pid)
        # `trace_ids` derived from `session_id` (Trace lookup) is the
        # caller's responsibility; this helper stays narrow.
        return out

    def stream_query(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        batch_size: int = 10_000,
        settings: dict[str, Any] | None = None,
    ) -> Iterator[list[str]]:
        """Stream a query's first column as strings, re-chunked to ``batch_size``
        so neither the client nor the caller holds the full result in memory — a
        large historical scan can be consumed in waves."""
        batch: list[str] = []
        query_settings = application_read_settings(
            {**current_settings(), **(settings or {})}
        )
        with self._client.query_row_block_stream(
            sql,
            parameters=params or {},
            settings=query_settings,
        ) as stream:
            for block in stream:
                for row in block:
                    batch.append(str(row[0]))
                    if len(batch) >= batch_size:
                        yield batch
                        batch = []
        if batch:
            yield batch

    # ─── Wave-3 reader extensions (commit 2f7d55e14 follow-up) ────────────────

    def time_bucket_aggregate_with_filters(
        self,
        *,
        interval: str,
        since: datetime,
        until: datetime,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: list[str] | str | None = None,
        session_id: str | None = None,
        status_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        """Bucketed aggregation with the full eval-task filter shape PLUS
        error_count. Equivalent to:
            .filter(<filters>, start_time__range=(since, until))
                .annotate(bucket=TruncHour/Day/Week/Month("start_time"))
                .values("bucket")
                .annotate(span_count=Count, error_count=Count(filter=Q(status="error")),
                          tokens=Sum, cost=Sum, latency_ms=Avg)
                .order_by("bucket")

        Used by monitor.py / monitor_graphs.py time-window metrics where
        a stratified status filter is needed (ERROR_FREE_SESSION_RATES,
        per-provider error rates).
        """
        bucket_fn = {
            "hour": "toStartOfHour",
            "day": "toStartOfDay",
            "week": "toMonday",
            "month": "toStartOfMonth",
        }.get(interval)
        if bucket_fn is None:
            raise ValueError(
                f"interval={interval!r} not in {{'hour','day','week','month'}}"
            )
        where = ["is_deleted = 0", "start_time >= %(since)s", "start_time <  %(until)s"]
        params: dict[str, Any] = {"since": since, "until": until}
        session_join = ""
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = project_id
        if trace_ids is not None:
            if len(trace_ids) == 0:
                return []
            where.append("trace_id IN %(tids)s")
            params["tids"] = tuple(trace_ids)
        if observation_type is not None:
            if isinstance(observation_type, list | tuple | set):
                # Codex wave-3 P2: empty list = match nothing (matches
                # the Django .filter(observation_type__in=[]) semantic).
                if len(observation_type) == 0:
                    return []
                where.append("observation_type IN %(otypes)s")
                params["otypes"] = tuple(observation_type)
            else:
                where.append("observation_type = %(otype)s")
                params["otype"] = observation_type
        if session_id:
            # P3b step1.5 (id_remap_sql): resolve `trace_session_id` new→old so a
            # straddler's new-id spans roll into this monitor window under the OLD
            # id (gate B no-op pre-flip). The bucketing is by time, not session.
            session_join, session_pred = self._session_filter_remap()
            where.append(session_pred)
            params["sid"] = session_id
        if status_filter:
            where.append("status = %(stat)s")
            params["stat"] = status_filter
        rows = self._client.query(
            f"SELECT {bucket_fn}(start_time) AS bucket, "
            "count() AS span_count, "
            "countIf(lower(status) = 'error') AS error_count, "
            "sum(total_tokens) AS tokens, sum(cost) AS cost, "
            "avg(latency_ms) AS latency_ms "
            f"FROM spans FINAL {session_join} "
            f"WHERE {' AND '.join(where)} "
            f"GROUP BY {bucket_fn}(start_time) "
            f"ORDER BY {bucket_fn}(start_time)",
            parameters=params,
        ).result_rows
        return [
            {
                "bucket": bucket,
                "span_count": int(n or 0),
                "error_count": int(errs or 0),
                "tokens": int(toks or 0),
                "cost": float(c or 0.0),
                "latency_ms": float(lat or 0.0),
            }
            for (bucket, n, errs, toks, c, lat) in rows
        ]

    def aggregate_window_with_filters(
        self,
        *,
        since: datetime,
        until: datetime,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: list[str] | str | None = None,
        session_id: str | None = None,
        status_filter: str | None = None,
    ) -> dict[str, Any]:
        """Single-bucket variant of time_bucket_aggregate_with_filters. Used
        by monitor._get_metric_value paths that want one window-wide number.
        """
        where = ["is_deleted = 0", "start_time >= %(since)s", "start_time <  %(until)s"]
        params: dict[str, Any] = {"since": since, "until": until}
        session_join = ""
        if project_id:
            where.append("project_id = %(pid)s")
            params["pid"] = project_id
        if trace_ids is not None:
            if len(trace_ids) == 0:
                return {
                    "span_count": 0,
                    "error_count": 0,
                    "tokens": 0,
                    "cost": 0.0,
                    "latency_ms": 0.0,
                }
            where.append("trace_id IN %(tids)s")
            params["tids"] = tuple(trace_ids)
        if observation_type is not None:
            if isinstance(observation_type, list | tuple | set):
                # Codex wave-3 P2: empty list = match nothing.
                if len(observation_type) == 0:
                    return {
                        "span_count": 0,
                        "error_count": 0,
                        "tokens": 0,
                        "cost": 0.0,
                        "latency_ms": 0.0,
                    }
                where.append("observation_type IN %(otypes)s")
                params["otypes"] = tuple(observation_type)
            else:
                where.append("observation_type = %(otype)s")
                params["otype"] = observation_type
        if session_id:
            # P3b step1.5 (id_remap_sql): resolve `trace_session_id` new→old so a
            # straddler's new-id spans roll into this single-window number under
            # the OLD id (gate B no-op pre-flip).
            session_join, session_pred = self._session_filter_remap()
            where.append(session_pred)
            params["sid"] = session_id
        if status_filter:
            where.append("status = %(stat)s")
            params["stat"] = status_filter
        rows = self._client.query(
            "SELECT count() AS n, countIf(lower(status) = 'error') AS errs, "
            "sum(total_tokens) AS toks, sum(cost) AS cost, "
            "avg(latency_ms) AS lat "
            f"FROM spans FINAL {session_join} "
            f"WHERE {' AND '.join(where)}",
            parameters=params,
        ).result_rows
        n, errs, toks, c, lat = rows[0] if rows else (0, 0, 0, 0.0, 0.0)
        return {
            "span_count": int(n or 0),
            "error_count": int(errs or 0),
            "tokens": int(toks or 0),
            "cost": float(c or 0.0),
            "latency_ms": float(lat or 0.0),
        }

    def list_root_spans_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        include_heavy: bool = True,
        observation_type: str | None = None,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        columns: list[str] | None = None,
    ) -> dict[str, CHSpan] | dict[str, dict]:
        """For each trace_id, return the root span (parent_span_id = '').
        With ``columns`` the rows are dict projections that carry the ingested
        tags; without it the spans are hydrated and carry saved tags.
        Picks the earliest by (start_time, id) on ties. Returns a dict so
        callers can do O(1) trace_id → root_span lookups without zipping
        result orders to input orders.

        Replaces patterns like:
            ObservationSpan.objects.filter(trace_id__in=, parent_span_id="",
                                            deleted=False)
                .order_by("trace_id", "start_time").distinct("trace_id")

        With ``include_heavy=False`` the fat JSON columns (attributes_extra /
        span_events / resource_attrs) come back as '' — opt out when only
        id/scalar columns are needed. Pass ``project_id`` to prune the scan to
        one project (avoids a full-table scan across every project's spans).

        ``columns`` (CHSpan field names, ``trace_id`` among them since it keys
        the result) switches the values to plain dicts holding exactly those
        keys, instead of ``CHSpan``. It controls only the SELECT projection —
        that is where this FINAL read's memory goes; the WHERE/ORDER BY columns
        are read by CH regardless, so a caller never has to request a column
        just to filter or sort on it. ``include_heavy`` still stubs the three
        fat columns.

        ``project_id`` or ``project_ids`` is required
        (``UnscopedSpanReadError`` otherwise): a trace id can be held by
        several projects and organizations.
        """
        pids = _scope_project_ids(project_ids)
        _require_scope(
            "list_root_spans_by_trace_ids", project_id=project_id, project_ids=pids
        )
        if not trace_ids or (pids is not None and not pids):
            return {}
        if columns is not None and "trace_id" not in columns:
            raise ValueError("columns must include 'trace_id' — it keys the result")
        include_traj = self._traj_state().projects_pointers
        effective_columns = list(columns) if columns is not None else None
        needs_hydration = False
        if effective_columns is not None:
            col_set = set(effective_columns)
            if include_traj and (col_set & {"input", "output", "attributes_extra"}):
                needs_hydration = True
                extras = ["project_id", *TRAJECTORY_HYDRATION_COLUMNS]
                if "attributes_extra" in col_set:
                    extras.extend(["input", "output"])
                for col in extras:
                    if col not in col_set:
                        effective_columns.append(col)
                        col_set.add(col)
        read = (
            _projection_columns(effective_columns)
            if effective_columns is not None
            else None
        )
        select = (
            _named_select(include_heavy, read)
            if read
            else _active_select_sql(include_heavy)
        )
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        where = [
            "trace_id IN %(tids)s",
            "parent_span_id = ''",
        ]
        params: dict[str, Any] = {"tids": tuple(trace_ids)}
        if project_id:
            # Qualify with the table name: the SELECT aliases
            # ``toString(project_id) AS project_id``, which otherwise shadows the
            # sort-key column here and defeats primary-key partition pruning.
            where.append("spans.project_id = %(pid)s")
            params["pid"] = str(project_id)
        if pids is not None:
            where.append("spans.project_id IN %(pids)s")
            params["pids"] = pids
        if observation_type:
            where.append("observation_type = %(otype)s")
            params["otype"] = observation_type
        rows = self._client.query(
            f"SELECT {select} FROM spans FINAL "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY trace_id, start_time, id "
            "LIMIT 1 BY trace_id",
            parameters=params,
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
        if effective_columns is not None and columns is not None:
            dicts = [_row_to_dict(effective_columns, r) for r in rows]
            if needs_hydration and dicts:
                self._hydrate_dict_rows(
                    dicts,
                    scope=_ReadScope.of(project_id=project_id, project_ids=pids),
                    project_id_fallback=str(project_id) if project_id else None,
                    attr_key="attributes_extra",
                )
            return {
                d["trace_id"]: {
                    **{k: d[k] for k in columns},
                    **_unavailable_marker(d, columns=set(columns)),
                }
                for d in dicts
            }
        hydrated = self._hydrate_chspans(
            [_row_to_chspan(r) for r in rows],
            scope=_ReadScope.of(project_id=project_id, project_ids=pids),
        )
        return {span.trace_id: span for span in hydrated}

    @staticmethod
    def trace_spans_query(
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        columns: list[str],
        per_trace_limit: int,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """The statement that reads every span of the given traces, ``columns``
        only, for a caller that runs it on its own executor under its own read
        deadline and settings (the span list's recording gate), or on this
        reader (``trace_spans``).

        ``columns`` (CHSpan field names, ``trace_id`` among them) are resolved
        through the projection allowlist as ``list_root_spans_by_trace_ids``
        resolves them, and each row comes back under the output names of
        ``_READ_COLUMNS`` (the field names, but ``project_id_str`` and the
        other ``_str`` ids). At most ``per_trace_limit`` spans of each trace
        are read, the earliest by (start_time, id), so a caller can tell a
        trace over its bound. The rows are not hydrated from
        ``trajectory_items``.

        Returns ``(sql, params, settings)``: ``settings`` are the ones this
        FINAL read needs, to merge over the caller's, its own result row
        limit among them (``max_result_rows``: ``per_trace_limit`` rows for
        each trace id given), so a caller's smaller limit on the rows of one
        result never cuts this read short. ``project_id`` is required
        (``UnscopedSpanReadError`` otherwise): a trace id can be held by
        several projects and organizations.
        """
        _require_scope("trace_spans_query", project_id=project_id)
        if not trace_ids:
            raise ValueError("trace_ids must name at least one trace")
        if "trace_id" not in columns:
            raise ValueError("columns must include 'trace_id' — it keys the result")
        select = _named_select(True, _projection_columns(list(columns)))
        # No is_deleted predicate — see _FINAL_SKIP_INDEX_SETTINGS.
        sql = (
            f"SELECT {select} FROM spans FINAL "
            "WHERE trace_id IN %(tids)s AND spans.project_id = %(pid)s "
            "ORDER BY trace_id, start_time, id "
            f"LIMIT {int(per_trace_limit)} BY trace_id"
        )
        params = {"tids": tuple(trace_ids), "pid": str(project_id)}
        settings = {
            **_FINAL_SKIP_INDEX_SETTINGS,
            "max_result_rows": len(trace_ids) * int(per_trace_limit),
        }
        return sql, params, settings

    def trace_spans(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        columns: list[str],
        per_trace_limit: int,
    ) -> list[dict[str, Any]]:
        """``trace_spans_query`` run on this reader: each span read as a dict
        of ``columns``, in the order read, not hydrated from
        ``trajectory_items``. A ``tags`` column holds the ingested tags."""
        sql, params, settings = self.trace_spans_query(
            trace_ids,
            project_id=project_id,
            columns=columns,
            per_trace_limit=per_trace_limit,
        )
        rows = self._client.query(sql, parameters=params, settings=settings)
        return [_row_to_dict(list(columns), row) for row in rows.result_rows]

    def aggregate_by_session_ids(
        self,
        session_ids: list[str],
        *,
        project_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Per-session rollup across many sessions, a bounded batch per CH query.

        Replaces .filter(trace__session_id__in=session_ids)
                  .values("trace__session_id")
                  .annotate(Count, Sum(tokens), Sum(cost), distinct trace_count,
                            Min(start_time), Max(end_time))

        P3b step1.5 (DESIGN §3 / id_remap_sql): a session's spans carry its OLD
        curated id or, after the cutover, its NEW deterministic one. Every raw id
        of the sessions asked is mapped to its survivor, and the spans are grouped
        by it, so old + new spans roll up under ONE session. The result is keyed
        by each caller input id, old or new. A session with no spans is absent.
        """
        from tracer.services.clickhouse.v2.id_remap_sql import (
            literal_survivor_map_subquery,
        )

        askers, aliases = self.resolve_ids("trace_session_id_remap", session_ids)
        remap = literal_survivor_map_subquery(
            any_ids_param="remap_ids", survivor_ids_param="remap_survivors"
        )
        scope = "project_id = %(pid)s AND " if project_id else ""
        # The session index finds the rows any of whose versions named a session;
        # without them FINAL reads the whole project. The join then keeps the rows
        # whose latest version still does.
        sql = (
            "SELECT toString(ts_remap.survivor_id), count(), "
            "uniqExact(rs.trace_id), sum(rs.total_tokens), sum(rs.cost), "
            "min(rs.start_time), max(rs.end_time) "
            "FROM ("
            "SELECT trace_session_id, trace_id, total_tokens, cost, "
            "start_time, end_time "
            f"FROM spans FINAL WHERE {scope}is_deleted = 0 "
            f"AND ({_ROW_KEY_SQL}) IN (SELECT {_ROW_KEY_SQL} FROM spans "
            f"WHERE {scope}trace_session_id IN %(aliases)s)"
            ") AS rs "
            f"INNER JOIN ({remap}) AS ts_remap "
            "ON rs.trace_session_id = ts_remap.any_id "
            "GROUP BY ts_remap.survivor_id"
        )
        by_survivor: dict[str, dict[str, Any]] = {}
        for batch in _whole_session_batches(aliases):
            params: dict[str, Any] = {
                "aliases": tuple(batch),
                "remap_ids": list(batch),
                "remap_survivors": list(batch.values()),
            }
            if project_id:
                params["pid"] = project_id
            rows = self._client.query(
                sql, parameters=params, settings=_SESSION_MEMBER_SETTINGS
            ).result_rows
            for survivor, spans, traces, tokens, cost, start, end in rows:
                by_survivor[str(survivor)] = {
                    "span_count": int(spans or 0),
                    "traces_count": int(traces or 0),
                    "tokens": int(tokens or 0),
                    "cost": float(cost or 0.0),
                    "start_time": start,
                    "end_time": end,
                }
        return {
            caller: by_survivor[survivor]
            for survivor, callers in askers.items()
            if survivor in by_survivor
            for caller in callers
        }

    def has_root_spans_of_type(self, project_id: str, observation_type: str) -> bool:
        """Equivalent to:
            ObservationSpan.objects.filter(project_id=, observation_type=,
                                            parent_span_id__isnull=True,
                                            deleted=False).exists()

        Used for has_voice_traces / has_<type>_traces gate checks.
        """
        rows = self._client.query(
            "SELECT 1 FROM spans FINAL "
            "WHERE is_deleted = 0 AND project_id = %(pid)s "
            "  AND observation_type = %(otype)s "
            "  AND parent_span_id = '' "
            "LIMIT 1",
            parameters={"pid": project_id, "otype": observation_type},
        ).result_rows
        return bool(rows)

    def per_project_version_metric_aggregate(
        self,
        project_version_ids: list[str],
        *,
        observation_type: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Per-project-version rollups across many versions in one query.

        Replaces patterns in tracer/views/project_version.py that do:
            .filter(project_version_id__in=).values("project_version_id")
            .annotate(avg_latency_root=Avg(...), avg_cost=Avg(...),
                      total_tokens=Sum(...), span_count=Count(...))

        For root-only metrics (e.g. average root-span latency), pass
        observation_type=None and the caller filters parent_span_id='';
        we expose both `avg_latency_root` (parent_span_id='') and overall
        `avg_latency` so callers pick which they need.
        """
        if not project_version_ids:
            return {}
        where = ["is_deleted = 0", "project_version_id IN %(pvids)s"]
        params: dict[str, Any] = {"pvids": tuple(project_version_ids)}
        if observation_type:
            where.append("observation_type = %(otype)s")
            params["otype"] = observation_type
        rows = self._client.query(
            "SELECT toString(project_version_id) AS pvid, "
            "count() AS span_count, "
            "uniqExact(trace_id) AS trace_count, "
            "avgIf(latency_ms, parent_span_id = '') AS avg_latency_root, "
            "avg(latency_ms) AS avg_latency, "
            "avg(cost) AS avg_cost, "
            "sum(total_tokens) AS total_tokens, "
            "sum(cost) AS total_cost "
            f"FROM spans FINAL WHERE {' AND '.join(where)} "
            "GROUP BY toString(project_version_id)",
            parameters=params,
        ).result_rows
        return {
            pvid: {
                "span_count": int(sc or 0),
                "trace_count": int(tc or 0),
                "avg_latency_root": float(alr) if alr is not None else None,
                "avg_latency": float(al) if al is not None else None,
                "avg_cost": float(ac) if ac is not None else None,
                "total_tokens": int(tt or 0),
                "total_cost": float(tc2 or 0.0),
            }
            for (pvid, sc, tc, alr, al, ac, tt, tc2) in rows
        }

    def trace_aggregate_with_stddev(
        self,
        trace_ids: list[str],
        *,
        parent_only: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Per-trace aggregate including stddev(latency_ms), used by
        project_version.py outlier-detection paths. `parent_only` restricts
        to root spans (matches the legacy ORM call's
        parent_span_id__isnull=True scoping).

        Equivalent to:
            .filter(trace_id__in=[, parent_span_id__isnull=parent_only]).values("trace_id")
            .annotate(latency=Avg, latency_stddev=StdDev, cost=Sum, count=Count)

        Codex wave-3 P1 (2026-05-26): Django's bare `StdDev()` is
        STDDEV_POP (population), not sample. Use CH `stddevPop()` so
        consumer z-scores match the legacy PG path. Callers computing
        outliers from this method's `stddev_latency_ms` see the same
        bands they did before.
        """
        if not trace_ids:
            return {}
        where = ["is_deleted = 0", "trace_id IN %(tids)s"]
        params: dict[str, Any] = {"tids": tuple(trace_ids)}
        if parent_only:
            where.append("parent_span_id = ''")
        rows = self._client.query(
            "SELECT toString(trace_id) AS tid, "
            "count() AS span_count, "
            "avg(latency_ms) AS avg_latency_ms, "
            "stddevPop(latency_ms) AS stddev_latency_ms, "
            "sum(cost) AS cost, sum(total_tokens) AS tokens "
            f"FROM spans FINAL WHERE {' AND '.join(where)} "
            "GROUP BY toString(trace_id)",
            parameters=params,
        ).result_rows
        return {
            tid: {
                "span_count": int(sc or 0),
                "avg_latency_ms": float(al) if al is not None else None,
                "stddev_latency_ms": float(sd) if sd is not None else None,
                "cost": float(c or 0.0),
                "tokens": int(t or 0),
            }
            for (tid, sc, al, sd, c, t) in rows
        }

    def prev_next_span_by_start_time(
        self,
        *,
        project_id: str,
        span_id: str,
        project_version_id: str | None = None,
        observation_type: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Return (prev_span_id, next_span_id) by start_time ordering within
        the project (and optionally project_version + observation_type) scope.
        None for boundary cases.

        Replaces the row-walking pattern in
        tracer/views/observation_span.py::get_trace_id_by_index_spans_as_*.
        """
        # Codex wave-3 P2 (2026-05-26): scope the anchor lookup itself to
        # the same project / version / type as the prev-next walk. An
        # unscoped anchor leaked one tenant's start_time into another
        # tenant's walk window (silent cross-org via foreign timestamp).
        anchor_where = ["id = %(sid)s", "is_deleted = 0", "project_id = %(pid)s"]
        anchor_params: dict[str, Any] = {"sid": span_id, "pid": project_id}
        if project_version_id:
            anchor_where.append("project_version_id = %(pvid)s")
            anchor_params["pvid"] = project_version_id
        if observation_type:
            anchor_where.append("observation_type = %(otype)s")
            anchor_params["otype"] = observation_type
        anchor_rows = self._client.query(
            f"SELECT start_time, id FROM spans FINAL "
            f"WHERE {' AND '.join(anchor_where)} LIMIT 1",
            parameters=anchor_params,
        ).result_rows
        if not anchor_rows:
            return (None, None)
        anchor_st, anchor_id = anchor_rows[0]
        where_base = ["is_deleted = 0", "project_id = %(pid)s"]
        params: dict[str, Any] = {
            "pid": project_id,
            "anchor_st": anchor_st,
            "anchor_id": anchor_id,
        }
        if project_version_id:
            where_base.append("project_version_id = %(pvid)s")
            params["pvid"] = project_version_id
        if observation_type:
            where_base.append("observation_type = %(otype)s")
            params["otype"] = observation_type
        base = " AND ".join(where_base)
        prev = self._client.query(
            f"SELECT id FROM spans FINAL WHERE {base} "
            "  AND (start_time, id) < (%(anchor_st)s, %(anchor_id)s) "
            "ORDER BY start_time DESC, id DESC LIMIT 1",
            parameters=params,
        ).result_rows
        nxt = self._client.query(
            f"SELECT id FROM spans FINAL WHERE {base} "
            "  AND (start_time, id) > (%(anchor_st)s, %(anchor_id)s) "
            "ORDER BY start_time ASC, id ASC LIMIT 1",
            parameters=params,
        ).result_rows
        return (
            prev[0][0] if prev else None,
            nxt[0][0] if nxt else None,
        )

    def prev_next_trace_by_start_time(
        self,
        *,
        project_id: str,
        trace_id: str,
        project_version_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Return (prev_trace_id, next_trace_id) ordered by the trace's
        root-span start_time. Mirrors prev_next_span_by_start_time but at
        the trace level. Used by experiment-mode trace navigation.
        """
        # Codex wave-3 P2 (2026-05-26): scope the anchor lookup to the
        # same project (and optionally version) as the walk; an unscoped
        # anchor leaks foreign trace timestamps into the walk window.
        anchor_where = [
            "trace_id = %(tid)s",
            "is_deleted = 0",
            "parent_span_id = ''",
            "project_id = %(pid)s",
        ]
        anchor_params: dict[str, Any] = {"tid": trace_id, "pid": project_id}
        if project_version_id:
            anchor_where.append("project_version_id = %(pvid)s")
            anchor_params["pvid"] = project_version_id
        anchor_rows = self._client.query(
            "SELECT min(start_time) AS st FROM spans FINAL "
            f"WHERE {' AND '.join(anchor_where)}",
            parameters=anchor_params,
        ).result_rows
        if not anchor_rows or anchor_rows[0][0] is None:
            return (None, None)
        anchor_st = anchor_rows[0][0]
        where_base = [
            "is_deleted = 0",
            "project_id = %(pid)s",
            "parent_span_id = ''",
        ]
        params: dict[str, Any] = {
            "pid": project_id,
            "anchor_st": anchor_st,
            "anchor_tid": trace_id,
        }
        if project_version_id:
            where_base.append("project_version_id = %(pvid)s")
            params["pvid"] = project_version_id
        base = " AND ".join(where_base)
        # Codex wave-3 P1 (2026-05-26): `trace_id` is declared as String in
        # schema 002 (not UUID), so wrapping the param in toUUID() yielded
        # a type mismatch in the tuple compare. Compare String-to-String.
        prev = self._client.query(
            f"SELECT toString(trace_id) FROM spans FINAL WHERE {base} "
            "  AND (start_time, toString(trace_id)) < (%(anchor_st)s, %(anchor_tid)s) "
            "ORDER BY start_time DESC, toString(trace_id) DESC LIMIT 1",
            parameters=params,
        ).result_rows
        nxt = self._client.query(
            f"SELECT toString(trace_id) FROM spans FINAL WHERE {base} "
            "  AND (start_time, toString(trace_id)) > (%(anchor_st)s, %(anchor_tid)s) "
            "ORDER BY start_time ASC, toString(trace_id) ASC LIMIT 1",
            parameters=params,
        ).result_rows
        return (
            prev[0][0] if prev else None,
            nxt[0][0] if nxt else None,
        )

    # ─── Aggregations ────────────────────────────────────────────────────────
    def trace_aggregate(self, trace_id: str) -> dict[str, Any]:
        """Computes the same aggregate the eval runner needs for trace-level
        evals: total tokens, total cost, span count, max end_time.
        """
        # Do not shadow token columns inside _UNKNOWN_COST's countIf: ClickHouse
        # resolves same-SELECT aliases before columns by default.
        rows = self._client.query(
            "SELECT count() AS span_count, "
            "sum(prompt_tokens) AS pt, "
            "sum(completion_tokens) AS ct, "
            "sum(total_tokens) AS tt, "
            f"{_COMPLETE_COST_SUM} AS cost, "
            "max(end_time) AS last_end "
            "FROM spans FINAL WHERE trace_id = %(trace_id)s AND is_deleted = 0",
            parameters={"trace_id": trace_id},
        ).result_rows
        if not rows:
            return {}
        n, pt, ct, tt, c, last_end = rows[0]
        return {
            "span_count": int(n or 0),
            "prompt_tokens": int(pt or 0),
            "completion_tokens": int(ct or 0),
            "total_tokens": int(tt or 0),
            "cost": _known_cost(c),
            "last_end": last_end,
        }

    # ─── Convenience: JSON-decoded input/output ──────────────────────────────
    @staticmethod
    def input_as_json(span: CHSpan) -> Any:
        return _maybe_json(span.input)

    @staticmethod
    def output_as_json(span: CHSpan) -> Any:
        return _maybe_json(span.output)

    @staticmethod
    def attributes_extra_as_dict(span: CHSpan) -> dict:
        if not _projects_pointers():
            try:
                return (
                    json.loads(span.attributes_extra) if span.attributes_extra else {}
                )
            except json.JSONDecodeError:
                return {}
        try:
            parsed = json.loads(span.attributes_extra) if span.attributes_extra else {}
        except json.JSONDecodeError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return restore_promoted_attributes(
            parsed,
            span_input=span.input,
            span_output=span.output,
            payload_encoding=span.payload_encoding,
        )

    @staticmethod
    def to_django_dict(span: CHSpan) -> dict[str, Any]:
        """Convert a CHSpan to a dict shaped like ObservationSpanSerializer output.

        Drop-in for consumers that did:

            spans_data = ObservationSpanSerializer(qs, many=True).data

        Mapping notes (per the serializer's `fields` list in
        tracer/serializers/observation_span.py):
          • FK fields (`project`, `trace`, `project_version`, `custom_eval_config`,
            `prompt_version`) are emitted as ID strings — same as the
            PrimaryKeyRelatedField serializer output.
          • Derived `provider_logo` / `span_attributes` are computed from
            the span (provider→logo URL is a static map; span_attributes is
            the merge of attrs_string/number/bool + attributes_extra).
          • Fields that exist in the Django model but NOT in the CH spans
            table (`model_parameters`, `response_time`, `eval_id`,
            `org_user_id`) emit None. The consumer either doesn't read them
            (most cases — frontend just renders what's present) or will
            need the CH schema to add them in a future migration.
        """
        metadata_parsed = nonspan_attributes(span.metadata)
        # span_attributes is the legacy serializer field that flattens
        # attrs_string/number/bool + attributes_extra into one dict — the
        # shape v1 consumers expect. Single source of truth: _ch_span_attributes.
        span_attributes = _ch_span_attributes(span)
        # tags / span_events come from CH as JSON strings; the serializer
        # returns them as Python objects.
        try:
            tags_parsed = json.loads(span.tags) if span.tags else []
        except json.JSONDecodeError:
            tags_parsed = []
        return {
            "id": span.id,
            "project": span.project_id,
            "project_version": span.project_version_id,
            "trace": span.trace_id,
            "parent_span_id": span.parent_span_id or None,
            "name": span.name,
            "observation_type": span.observation_type,
            "start_time": span.start_time.isoformat() if span.start_time else None,
            "end_time": span.end_time.isoformat() if span.end_time else None,
            "input": _maybe_json(span.input),
            "output": _maybe_json(span.output),
            "model": span.model,
            "model_parameters": None,  # not on CH spans yet — see docstring
            "latency_ms": span.latency_ms,
            "org_id": span.org_id,
            "org_user_id": None,  # not on CH spans yet
            "prompt_tokens": span.prompt_tokens,
            "completion_tokens": span.completion_tokens,
            "total_tokens": span.total_tokens,
            "response_time": None,  # not on CH spans yet
            "eval_id": None,  # not on CH spans yet
            "cost": span.cost,
            "status": span.status,
            "status_message": span.status_message,
            "tags": tags_parsed,
            "metadata": metadata_parsed,
            "span_events": stored_events(span.span_events),
            "provider": span.provider,
            "provider_logo": _provider_logo_url(span.provider),
            "span_attributes": span_attributes,
            "custom_eval_config": span.custom_eval_config_id,
            "eval_status": span.eval_status,
            "prompt_version": span.prompt_version_id,
            **_unavailable_marker(span),
        }


def _unavailable_marker(
    obj: Any, *, columns: set[str] | None = None
) -> dict[str, list[str]]:
    """``{"content_unavailable": [...]}`` for a row or span with a missing
    side (its value is a preview), else ``{}``: a projection never drops
    the state silently, and inline results are unchanged. With ``columns``
    (a column projection) a side is reported when its own column is
    projected, or ``attributes_extra`` is (a missing side leaves its promoted
    attribute absent there); a side the caller did not ask for is not."""
    sides = content_unavailable_sides(obj)
    if columns is not None and "attributes_extra" not in columns:
        sides = [side for side in sides if side in columns]
    return {CONTENT_UNAVAILABLE_KEY: sides} if sides else {}


# A projection naming none of these reads no content: its SQL does not
# depend on 040 beyond the state it is built under.
_CONTENT_PROJECTION_COLUMNS = frozenset({"input", "output", "attributes_extra"})


def _content_free_call(kwargs: dict[str, Any]) -> bool:
    """The call projects explicit ``columns`` and none of them is content."""
    columns = kwargs.get("columns")
    return columns is not None and not (set(columns) & _CONTENT_PROJECTION_COLUMNS)


def _with_read_snapshot(method):
    """Resolve the read state once per call and pin it, so the SQL a method
    builds and the rows it decodes and hydrates see one state.

    When the state cannot be resolved (``TrajectoryHydrationUnavailable``),
    a call whose ``columns`` name no content column still runs, under
    NOT_READY: that SQL is the dev SQL, valid in every schema state, and
    carries no preview. Every other call raises."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            state = trajectory_read_state(self)
        except TrajectoryHydrationUnavailable:
            if not _content_free_call(kwargs):
                raise
            state = TrajectoryReadState.NOT_READY
        with pinned_read_state(state):
            return method(self, *args, **kwargs)

    return wrapper


# The reader methods whose SQL or decoding depends on the read state.
_SNAPSHOT_METHODS = (
    "get",
    "list_by_trace",
    "first_span_by_type",
    "list_by_session",
    "list_by_session_bounded",
    "list_by_trace_bounded",
    "list_by_trace_ids",
    "roots_by_trace_ids",
    "roots_by_session_ids",
    "roots_by_end_user_ids",
    "activity_by_trace_ids",
    "list_by_parent",
    "list_by_ids",
    "export_fields_by_ids",
    "child_tree_spans_by_trace_ids",
    "list_by_project",
    "list_root_spans_by_trace_ids",
)
for _name in _SNAPSHOT_METHODS:
    setattr(CHSpanReader, _name, _with_read_snapshot(getattr(CHSpanReader, _name)))
del _name


def merge_span_attributes(
    attrs_string: dict[str, Any] | None,
    attrs_number: dict[str, Any] | None,
    attrs_bool: dict[str, Any] | None,
    attributes_extra: Any,
    *,
    span_input: str | None = None,
    span_output: str | None = None,
    payload_encoding: str | None = None,
) -> dict[str, Any]:
    """Merge typed maps + ``attributes_extra`` into one ``span_attributes`` dict.

    Single source of truth. Maps first, ``attributes_extra`` (str or dict)
    overrides; bad JSON skipped; ``attrs_bool`` coerced to real booleans.
    Compaction sentinels are handled by ``restore_promoted_attributes``: a
    promoted attribute is restored from ``span_input`` / ``span_output`` only
    when ``payload_encoding`` says which row they came from (items_v1: the
    caller passes hydrated content; inline: the column is the content).
    Without it, collector-shaped sentinels are removed and nothing is
    restored, and a customer key that merely shares a sentinel name stays.
    """
    out: dict[str, Any] = {}
    out.update(attrs_string or {})
    out.update(attrs_number or {})
    out.update({k: bool(v) for k, v in (attrs_bool or {}).items()})
    extra = attributes_extra
    if isinstance(extra, str):
        try:
            extra = json.loads(extra) if extra else {}
        except json.JSONDecodeError:
            extra = {}
    if isinstance(extra, dict):
        out.update(extra)
    restore_promoted_attributes(
        out,
        span_input=span_input,
        span_output=span_output,
        payload_encoding=payload_encoding,
    )
    merged: dict[str, Any] = stored_file_attributes(out, ch_numbers=True)
    return merged


def _ch_span_attributes(span: CHSpan) -> dict[str, Any]:
    """CHSpan adapter for :func:`merge_span_attributes`."""
    return merge_span_attributes(
        span.attrs_string,
        span.attrs_number,
        span.attrs_bool,
        span.attributes_extra,
        span_input=span.input,
        span_output=span.output,
        payload_encoding=span.payload_encoding,
    )


def _ch_json_obj(raw: str, *, default: Any) -> Any:
    """``json.loads`` a CH JSON-string column, returning *default* (``{}`` / ``[]``)
    on null/empty/malformed input rather than raising — so one bad span row does
    not 500 the annotate-detail render. Parse failures are the caller's to log."""
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default
    return parsed


def chspan_to_annotation_source_dict(span: CHSpan) -> dict[str, Any]:
    """Map a :class:`CHSpan` to the ``observation_span`` content/preview dict the
    annotation selectors emit for a PG ``ObservationSpan`` — the single place that
    owns the CHSpan field renames (attrs_* merge, json.loads of the string columns,
    latency→response_time, start/end→created/updated, eval_attributes={}) so the
    preview and content branches never diverge. Pure (no IO)."""
    return {
        "type": "observation_span",
        "span_id": str(span.id),
        "trace_id": str(span.trace_id) if span.trace_id else None,
        "name": span.name or "",
        "observation_type": span.observation_type or "",
        "project_id": str(span.project_id) if span.project_id else None,
        "created_at": span.start_time,
        "updated_at": span.end_time,
        "start_time": span.start_time,
        "end_time": span.end_time,
        "input": _maybe_json(span.input),
        "output": _maybe_json(span.output),
        "metadata": nonspan_attributes(span.metadata),
        "events": stored_events(span.span_events),
        "latency_ms": span.latency_ms,
        # CH has no response_time column; latency_ms is the only timing signal.
        "response_time_ms": span.latency_ms,
        "model": span.model or None,
        "provider": span.provider or None,
        "cost": span.cost,
        "prompt_tokens": span.prompt_tokens,
        "completion_tokens": span.completion_tokens,
        "total_tokens": span.total_tokens,
        "status": span.status or None,
        "status_message": span.status_message or None,
        "tags": _ch_json_obj(span.tags, default=[]),
        "span_attributes": _ch_span_attributes(span),
        "resource_attributes": nonspan_attributes(span.resource_attrs),
        # empty (not omitted) for PG-branch shape parity — CH has no per-eval dict
        "eval_attributes": {},
        # A side listed here is the stored preview, not the full content: the
        # annotator UI marks it and exports refuse or mark it (inline: no key).
        **_unavailable_marker(span),
    }


# Provider → logo URL map. Mirrors what the serializer's get_provider_logo() does
# in tracer/serializers/observation_span.py. Cached as a module constant.
_PROVIDER_LOGOS: dict[str, str] = {
    "openai": "https://app.futureagi.com/static/providers/openai.svg",
    "anthropic": "https://app.futureagi.com/static/providers/anthropic.svg",
    "google": "https://app.futureagi.com/static/providers/google.svg",
    "gcp.vertex.agent": "https://app.futureagi.com/static/providers/google.svg",
    "vapi": "https://app.futureagi.com/static/providers/vapi.svg",
    "retell": "https://app.futureagi.com/static/providers/retell.svg",
}


def _provider_logo_url(provider: str | None) -> str | None:
    """Return the provider logo URL, or None if the provider isn't mapped.

    Kept simple — the serializer has more elaborate fallback logic but
    most callers just render the URL or fall back to a generic icon.
    """
    if not provider:
        return None
    return _PROVIDER_LOGOS.get(provider.lower())


def _maybe_json(s: str) -> Any:
    if not s:
        return None
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return s

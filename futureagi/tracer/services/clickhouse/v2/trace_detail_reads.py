"""Finite latest-state ClickHouse reads for one trace-detail response.

The production ``spans`` table is direct-write ReplacingMergeTree data. A
logical span version is identified by ``(project_id, trace_id, id,
start_time)``; a bare span id or ``FINAL`` is not a safe identity. This module
first discovers a bounded set of light physical identities, then hydrates only
those exact identities in small partition-pruned batches. Eval and annotation
reads resolve versions with ``argMax`` instead of merging an unbounded table
with ``FINAL``.

Eval reads on ``tracer_eval_logger`` are scoped to the trace, pick the latest
version of each record (``argMax(tuple(...), version).1`` keeps a NULL span)
and only then require that latest span to be one of the trace's live spans.
Filtering spans before the collapse would resurrect an older version after its
newest version left the span. Eval reads on ``tracer_eval_logger_v2`` are
scoped to the same trace/span candidates.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Protocol

import structlog

from tracer.services.clickhouse.eval_logger_table import eval_logger_source
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_query_error,
    is_clickhouse_unknown_identifier,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
from tracer.services.clickhouse.v2.saved_tags_guard import read_saved_tags_tolerant
from tracer.services.clickhouse.v2.saved_tags_overlay import (
    build_saved_tags_query,
    saved_tags_from_rows,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    hydrate_span_dicts,
    items_query_row_cap,
    trajectory_read_state,
)
from tracer.services.simulation_recordings import (
    recording_resource_marks,
    recording_resource_path_sql,
)

logger = structlog.get_logger(__name__)

_MAX_ACCESSIBLE_PROJECTS = 4096
_MAX_PHYSICAL_SPANS = 1000
_CONTENT_BATCH_SIZE = 200
_MAX_EVAL_ROWS = 5000
_MAX_ANNOTATION_ROWS = 5000
MAX_TRACE_DETAIL_EVAL_CONFIGS = 4096
MAX_TRACE_DETAIL_ANNOTATION_LABELS = 4096
TRACE_DETAIL_DEADLINE_MS = 9_500
_QUERY_TIMEOUT_MS = 9_500
# One thread per statement is the production default (set when these reads
# were hardened): a trace-detail request runs several statements, and more
# threads per statement multiply ClickHouse CPU per request. An operator who
# has measured latency and CPU on large traces can raise it through the
# ``TRACE_DETAIL_READ_MAX_THREADS`` Django setting or environment variable.
_DEFAULT_READ_MAX_THREADS = 1
_MAX_READ_MAX_THREADS = 16
_READ_SETTINGS = {
    "max_threads": _DEFAULT_READ_MAX_THREADS,
    "optimize_use_projections": 1,
    "max_block_size": 8192,
    "max_memory_usage": 36 * 1024 * 1024 * 1024,
    "max_bytes_to_read": 36 * 1024 * 1024 * 1024,
    "read_overflow_mode": "throw",
    "result_overflow_mode": "throw",
}


# The per-column content projections replaced by the packed tuple when the
# pointer columns are read (exact text of the flag-off SQL).
_PACKED_CONTENT_LINES = (
    """
                    argMax(input, _version) AS latest_input,""",
    """
                    argMax(output, _version) AS latest_output,""",
    """
                    argMax(tuple(attributes_extra), _version).1
                        AS latest_attributes_extra,""",
)


def _read_max_threads() -> int:
    """The configured per-statement thread count, clamped to [1, 16]."""
    import os

    from django.conf import settings as django_settings

    raw = (
        getattr(django_settings, "TRACE_DETAIL_READ_MAX_THREADS", None)
        if django_settings.configured
        else None
    )
    if raw is None:
        raw = os.environ.get("TRACE_DETAIL_READ_MAX_THREADS") or None
    try:
        threads = int(raw) if raw is not None else _DEFAULT_READ_MAX_THREADS
    except (TypeError, ValueError):
        threads = _DEFAULT_READ_MAX_THREADS
    # A value of 0 or less would let the application read policy substitute
    # its own (higher) default, so never pass one through.
    return min(max(threads, 1), _MAX_READ_MAX_THREADS)


def _read_settings(max_result_rows: int) -> dict[str, Any]:
    return {
        **_READ_SETTINGS,
        "max_threads": _read_max_threads(),
        "max_result_rows": max_result_rows,
    }


class TraceDetailReadUnavailable(RuntimeError):
    """A finite detail read could not prove a complete response."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class TraceDetailNotFound(LookupError):
    """No live trace exists inside the authorized project scope."""


@dataclass(frozen=True)
class PhysicalSpanIdentity:
    project_id: str
    trace_id: str
    span_id: str
    start_time: datetime

    @property
    def start_us(self) -> int:
        value = (
            self.start_time.replace(tzinfo=UTC)
            if self.start_time.tzinfo is None
            else self.start_time.astimezone(UTC)
        )
        delta = value - datetime(1970, 1, 1, tzinfo=UTC)
        return (
            delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds
        )


class _Result(Protocol):
    data: list[dict[str, Any]]


class _Analytics(Protocol):
    def execute_ch_query(
        self,
        query: str,
        params: dict[str, Any],
        *,
        timeout_ms: int,
        settings: dict[str, Any],
    ) -> _Result: ...


@dataclass(frozen=True)
class TraceDetailRead:
    project_id: str
    spans: tuple[dict[str, Any], ...]
    eval_config_ids: tuple[str, ...]
    evals: tuple[dict[str, Any], ...]
    annotations: tuple[dict[str, Any], ...]
    query_count: int
    elapsed_ms: float
    # Optional enrichments failed independently of the complete span tree.
    # Bounds, deadline and core content failures never return a partial read.
    eval_unavailable: bool = False
    annotation_unavailable: bool = False
    # Only the recording gate reads these objects; they are not span payloads.
    resource_json_by_span: dict[str, str] = field(default_factory=dict)
    # A span of the trace has a deleted or superseded stored row, or is left out
    # by the span limit, so the latest content does not represent every stored
    # row of the trace.
    has_unserved_span_rows: bool = False
    # How many live spans the trace has where only the first ones were read;
    # None where every live span is in ``spans``.
    truncated_span_count: int | None = None


class TraceDetailReadBuilder:
    TABLE = "spans"
    SCORE_TABLE = "model_hub_score"
    # The authorized config tuple is written into the SQL text once, bound to
    # this alias, and both config checks name the alias. The driver inlines
    # parameters client-side, so two copies of 4,096 UUID configs took
    # 327,680 bytes, past ClickHouse's 262,144-byte max_query_size. The name
    # must never be a column of an eval table: inside the subquery a column
    # would win over the outer alias.
    _EVAL_CONFIG_SET = "detail_eval_config_set"

    def __init__(self, *, project_ids: list[str], trace_id: str) -> None:
        normalized = tuple(dict.fromkeys(str(value) for value in project_ids if value))
        if not normalized:
            raise TraceDetailNotFound
        if len(normalized) > _MAX_ACCESSIBLE_PROJECTS:
            raise TraceDetailReadUnavailable("project_scope_too_large")
        self.project_ids = normalized
        self.trace_id = str(trace_id)

    def build_identity_query(self) -> tuple[str, dict[str, Any]]:
        # Keep the raw ``project_id`` column unshadowed inside the inner FROM
        # block so ClickHouse evaluates ``PREWHERE project_id IN ...`` against
        # the primary key index instead of ``toString(project_id)``.
        return (
            f"""
            SELECT
                toString(grouped_project_id) AS project_id,
                trace_id,
                span_id,
                start_time,
                latest_is_deleted,
                latest_version,
                has_superseded_rows
            FROM (
                SELECT
                    project_id AS grouped_project_id,
                    trace_id,
                    id AS span_id,
                    start_time,
                    argMax(is_deleted, _version) AS latest_is_deleted,
                    max(_version) AS latest_version,
                    count() > 1 AS has_superseded_rows
                FROM {self.TABLE}
                PREWHERE project_id IN %(detail_project_ids)s
                  AND trace_id = %(detail_trace_id)s
                GROUP BY project_id, trace_id, id, start_time
            )
            ORDER BY start_time ASC, span_id ASC
            LIMIT {_MAX_PHYSICAL_SPANS + 1}
            """,  # noqa: S608 - Only internal SQL fragments are interpolated.
            {
                "detail_project_ids": self.project_ids,
                "detail_trace_id": self.trace_id,
            },
        )

    def build_large_trace_query(self) -> tuple[str, dict[str, Any]]:
        """The project whose copy of a trace over the span limit is served (the
        most recently written one), its live span count and its first root."""
        return (
            f"""
            SELECT
                toString(grouped_project_id) AS project_id,
                count() AS live_spans,
                max(latest_version) AS newest_version,
                argMinIf(span_id, (start_time, span_id), latest_parent = '')
                    AS root_span_id
            FROM (
                SELECT
                    project_id AS grouped_project_id,
                    id AS span_id,
                    start_time,
                    ifNull(argMax(tuple(parent_span_id), _version).1, '')
                        AS latest_parent,
                    argMax(is_deleted, _version) AS latest_is_deleted,
                    max(_version) AS latest_version
                FROM {self.TABLE}
                PREWHERE project_id IN %(detail_project_ids)s
                  AND trace_id = %(detail_trace_id)s
                GROUP BY project_id, trace_id, id, start_time
                HAVING latest_is_deleted = 0
            )
            GROUP BY grouped_project_id
            ORDER BY newest_version DESC, project_id DESC
            LIMIT 1
            """,  # noqa: S608 - Only internal SQL fragments are interpolated.
            {
                "detail_project_ids": self.project_ids,
                "detail_trace_id": self.trace_id,
            },
        )

    def build_first_spans_query(
        self, *, project_id: str, root_span_id: str
    ) -> tuple[str, dict[str, Any]]:
        """The first live spans of the trace in one project, in order of time.
        The root is one of them even where its clock puts it after the limit."""
        return (
            f"""
            SELECT
                toString(grouped_project_id) AS project_id,
                trace_id,
                span_id,
                start_time,
                latest_is_deleted,
                latest_version
            FROM (
                SELECT
                    project_id AS grouped_project_id,
                    trace_id,
                    id AS span_id,
                    start_time,
                    argMax(is_deleted, _version) AS latest_is_deleted,
                    max(_version) AS latest_version
                FROM {self.TABLE}
                PREWHERE project_id IN %(detail_project_ids)s
                  AND trace_id = %(detail_trace_id)s
                GROUP BY project_id, trace_id, id, start_time
                HAVING latest_is_deleted = 0
            )
            ORDER BY span_id = %(detail_root_span_id)s DESC,
                     start_time ASC, span_id ASC
            LIMIT {_MAX_PHYSICAL_SPANS}
            """,  # noqa: S608 - Only internal SQL fragments are interpolated.
            {
                "detail_project_ids": (project_id,),
                "detail_trace_id": self.trace_id,
                "detail_root_span_id": root_span_id,
            },
        )

    def build_span_anchor_query(self, span_id: str) -> tuple[str, dict[str, Any]]:
        """Resolve one span id inside the authorized project scope.

        Span ids are not a globally unique physical identity: a replay,
        re-import or shared provider account writes the same span into
        several projects.  Collapse every candidate identity to its latest
        tombstone state and pick the most recently written live copy, so an
        id collision is a deterministic choice rather than an arbitrary
        ``LIMIT 1``.
        """

        # Keep ``project_id`` unshadowed in the inner FROM block so ClickHouse
        # prunes granules on the primary key before evaluating ``id = ...``.
        return (
            f"""
            SELECT
                toString(grouped_project_id) AS project_id,
                trace_id,
                span_id,
                start_time,
                latest_is_deleted,
                latest_version
            FROM (
                SELECT
                    project_id AS grouped_project_id,
                    trace_id,
                    id AS span_id,
                    start_time,
                    argMax(is_deleted, _version) AS latest_is_deleted,
                    max(_version) AS latest_version
                FROM {self.TABLE}
                PREWHERE project_id IN %(detail_project_ids)s
                  AND id = %(detail_span_id)s
                GROUP BY project_id, trace_id, id, start_time
                HAVING latest_is_deleted = 0
            )
            ORDER BY latest_version DESC, project_id DESC, trace_id DESC,
                     start_time DESC
            LIMIT 1
            """,  # noqa: S608 - Only internal SQL fragments are interpolated.
            {
                "detail_project_ids": self.project_ids,
                "detail_span_id": str(span_id),
            },
        )

    def build_content_query(
        self,
        identities: list[PhysicalSpanIdentity],
        *,
        state: TrajectoryReadState | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """``state`` is the caller's read-state snapshot (resolved when None)."""
        if not identities:
            return "", {}
        if len(identities) > _CONTENT_BATCH_SIZE:
            raise ValueError("trace detail content batch exceeds bounded limit")
        params = {
            "detail_project_ids": tuple(
                dict.fromkeys(identity.project_id for identity in identities)
            ),
            "detail_trace_id": self.trace_id,
            "detail_span_ids": tuple(
                dict.fromkeys(identity.span_id for identity in identities)
            ),
            "detail_span_dates": tuple(
                dict.fromkeys(identity.start_time.date() for identity in identities)
            ),
            "detail_span_identities": tuple(
                (
                    identity.project_id,
                    identity.trace_id,
                    identity.span_id,
                    identity.start_us,
                )
                for identity in identities
            ),
            "detail_content_limit": len(identities) + 1,
        }
        if state is None:
            state = trajectory_read_state()
        include_traj = state.projects_pointers
        traj_outer = (
            """,
                latest_input_item_hashes AS input_item_hashes,
                latest_output_item_hashes AS output_item_hashes,
                latest_tool_def_hashes AS tool_def_hashes,
                latest_item_scope_id AS item_scope_id,
                latest_payload_encoding AS payload_encoding,
                latest_payload_envelope AS payload_envelope,
                latest_created_at AS created_at"""
            if include_traj
            else ""
        )
        # With pointers, the content columns and pointers come from ONE
        # argMax over a tuple: two physical rows with an equal _version (an
        # items_v1 row and its inline copy) can never mix into a preview
        # labelled inline.
        traj_inner = (
            """
                    argMax(
                        tuple(
                            input, output, attributes_extra,
                            input_item_hashes, output_item_hashes,
                            tool_def_hashes, item_scope_id,
                            payload_encoding, payload_envelope, created_at
                        ),
                        _version
                    ) AS latest_content_tuple,
                    tupleElement(latest_content_tuple, 1) AS latest_input,
                    tupleElement(latest_content_tuple, 2) AS latest_output,
                    tupleElement(latest_content_tuple, 3)
                        AS latest_attributes_extra,
                    tupleElement(latest_content_tuple, 4)
                        AS latest_input_item_hashes,
                    tupleElement(latest_content_tuple, 5)
                        AS latest_output_item_hashes,
                    tupleElement(latest_content_tuple, 6)
                        AS latest_tool_def_hashes,
                    tupleElement(latest_content_tuple, 7) AS latest_item_scope_id,
                    tupleElement(latest_content_tuple, 8)
                        AS latest_payload_encoding,
                    tupleElement(latest_content_tuple, 9)
                        AS latest_payload_envelope,
                    tupleElement(latest_content_tuple, 10) AS latest_created_at,"""
            if include_traj
            else ""
        )
        sql = f"""
            SELECT
                toString(grouped_project_id) AS project_id,
                grouped_id AS id,
                grouped_trace_id AS trace_id,
                latest_parent_span_id AS parent_span_id,
                latest_name AS name,
                latest_observation_type AS observation_type,
                grouped_start_time AS start_time,
                latest_end_time AS end_time,
                latest_input AS input,
                latest_output AS output,
                latest_model AS model,
                latest_latency_ms AS latency_ms,
                latest_prompt_tokens AS prompt_tokens,
                latest_completion_tokens AS completion_tokens,
                latest_total_tokens AS total_tokens,
                latest_cost AS cost,
                latest_status AS status,
                latest_status_message AS status_message,
                latest_tags AS tags,
                latest_span_events AS span_events,
                latest_provider AS provider,
                latest_attributes_extra AS span_attributes,
                latest_project_version_id AS project_version_id,
                latest_custom_eval_config_id AS custom_eval_config_id,
                toString(latest_trace_session_id) AS trace_session_id,
                toJSONString(latest_metadata) AS metadata_json,
                latest_resource_json AS recording_resource_json,
                has_superseded_rows,
                latest_attrs_string AS attrs_string,
                latest_attrs_number AS attrs_number,
                latest_attrs_bool AS attrs_bool{traj_outer}
            FROM (
                SELECT
                    project_id AS grouped_project_id,
                    trace_id AS grouped_trace_id,
                    id AS grouped_id,
                    start_time AS grouped_start_time,
                    argMax(tuple(parent_span_id), _version).1
                        AS latest_parent_span_id,
                    argMax(name, _version) AS latest_name,
                    argMax(observation_type, _version) AS latest_observation_type,
                    argMax(tuple(end_time), _version).1 AS latest_end_time,
                    argMax(input, _version) AS latest_input,
                    argMax(output, _version) AS latest_output,
                    argMax(model, _version) AS latest_model,
                    argMax(latency_ms, _version) AS latest_latency_ms,
                    argMax(prompt_tokens, _version) AS latest_prompt_tokens,
                    argMax(completion_tokens, _version)
                        AS latest_completion_tokens,
                    argMax(total_tokens, _version) AS latest_total_tokens,
                    argMax(cost, _version) AS latest_cost,
                    argMax(status, _version) AS latest_status,
                    argMax(status_message, _version) AS latest_status_message,
                    argMax(tags, _version) AS latest_tags,
                    argMax(span_events, _version) AS latest_span_events,
                    argMax(provider, _version) AS latest_provider,
                    argMax(tuple(attributes_extra), _version).1
                        AS latest_attributes_extra,
                    argMax(tuple(project_version_id), _version).1
                        AS latest_project_version_id,
                    argMax(tuple(custom_eval_config_id), _version).1
                        AS latest_custom_eval_config_id,
                    argMax(tuple(trace_session_id), _version).1
                        AS latest_trace_session_id,
                    argMax(metadata, _version) AS latest_metadata,
                    argMax(if({recording_resource_path_sql()},
                              toJSONString(resource_attrs), '{{}}'), _version)
                        AS latest_resource_json,
                    argMax(attrs_string, _version) AS latest_attrs_string,
                    argMax(attrs_number, _version) AS latest_attrs_number,
                    argMax(attrs_bool, _version) AS latest_attrs_bool,{traj_inner}
                    count() > 1 AS has_superseded_rows,
                    argMax(is_deleted, _version) AS latest_is_deleted
                FROM {self.TABLE}
                PREWHERE project_id IN %(detail_project_ids)s
                  AND trace_id = %(detail_trace_id)s
                  AND id IN %(detail_span_ids)s
                WHERE toDate(start_time) IN %(detail_span_dates)s
                  AND (
                      toString(project_id), trace_id, id,
                      toUnixTimestamp64Micro(start_time)
                  ) IN %(detail_span_identities)s
                GROUP BY project_id, trace_id, id, start_time
            ) AS latest_physical_spans
            WHERE latest_is_deleted = 0
            ORDER BY grouped_start_time ASC, grouped_id ASC
            LIMIT %(detail_content_limit)s
            """  # noqa: S608 - Only internal SQL fragments are interpolated.
        if include_traj:
            for packed in _PACKED_CONTENT_LINES:
                if packed not in sql:
                    raise RuntimeError("trace detail content projection drifted")
                sql = sql.replace(packed, "")
        return sql, params

    def build_eval_query(
        self,
        *,
        project_id: str,
        span_ids: list[str],
        eval_config_ids: Iterable[str],
    ) -> tuple[str, dict[str, Any]]:
        normalized_config_ids = tuple(
            dict.fromkeys(str(value) for value in eval_config_ids if value)
        )
        if not span_ids or not normalized_config_ids:
            return "", {}
        if len(normalized_config_ids) > MAX_TRACE_DETAIL_EVAL_CONFIGS:
            raise TraceDetailReadUnavailable("eval_config_scope_too_large")
        table, _ = eval_logger_source()
        v2 = table.endswith("_v2")
        version = "_version" if v2 else "_peerdb_version"
        status_aggregate = "'completed'" if v2 else f"argMax(status, {version})"
        skipped_reason_aggregate = (
            "CAST(NULL AS Nullable(String))"
            if v2
            else f"argMax(tuple(skipped_reason), {version}).1"
        )
        deleted = (
            f"argMax(is_deleted, {version})"
            if v2
            else (
                f"greatest(argMax(_peerdb_is_deleted, {version}), "
                f"coalesce(argMax(deleted, {version}), 0))"
            )
        )
        if v2:
            # tracer_eval_logger_v2 is not sorted by trace_id, so a trace-scoped
            # scan is not bounded by its primary key. It keeps the span
            # candidate filter until it has its own latest-first read.
            span_aggregate = f"argMax(observation_span_id, {version})"
            span_candidate_filter = (
                "AND observation_span_id IN %(detail_eval_span_ids)s"
            )
            live_span_filter = ""
        else:
            # tracer_eval_logger is sorted by trace_id first: one trace-scoped
            # scan reads only this trace's granules, so every version of an id
            # is read and the latest one is chosen before its span is tested.
            # In PREWHERE the live-span check would drop a newer version that
            # moved to a NULL, tombstoned or foreign span, and argMax would then
            # serve the older version still on a live span. ``tuple(...).1``
            # keeps a NULL latest span (plain argMax skips NULLs), so the outer
            # IN drops it.
            span_aggregate = f"argMax(tuple(observation_span_id), {version}).1"
            span_candidate_filter = ""
            live_span_filter = "AND latest_span_id IN %(detail_eval_span_ids)s"
        return (
            f"""
            WITH %(detail_eval_config_ids)s AS {self._EVAL_CONFIG_SET}
            SELECT
                latest_span_id AS span_id,
                toString(latest_eval_config_id) AS eval_config_id,
                latest_output_float AS output_float,
                latest_output_bool AS output_bool,
                latest_output_str AS output_str,
                latest_output_str_list AS output_str_list,
                latest_eval_explanation AS eval_explanation,
                latest_error AS error,
                latest_error_message AS error_message,
                latest_status AS status,
                latest_skipped_reason AS skipped_reason,
                latest_created_at AS created_at,
                latest_target_type AS target_type,
                toString(grouped_eval_id) AS log_id
            FROM (
                SELECT
                    id AS grouped_eval_id,
                    {span_aggregate} AS latest_span_id,
                    argMax(custom_eval_config_id, {version})
                        AS latest_eval_config_id,
                    argMax(tuple(output_float), {version}).1 AS latest_output_float,
                    argMax(tuple(output_bool), {version}).1 AS latest_output_bool,
                    argMax(tuple(output_str), {version}).1 AS latest_output_str,
                    argMax(tuple(output_str_list), {version}).1
                        AS latest_output_str_list,
                    argMax(tuple(eval_explanation), {version}).1
                        AS latest_eval_explanation,
                    argMax(error, {version}) AS latest_error,
                    argMax(tuple(error_message), {version}).1
                        AS latest_error_message,
                    {status_aggregate} AS latest_status,
                    {skipped_reason_aggregate} AS latest_skipped_reason,
                    argMax(created_at, {version}) AS latest_created_at,
                    argMax(target_type, {version}) AS latest_target_type,
                    {deleted} AS latest_is_deleted
                FROM {table}
                PREWHERE trace_id = %(detail_eval_trace_id)s
                  {span_candidate_filter}
                  AND toString(custom_eval_config_id)
                        IN {self._EVAL_CONFIG_SET}
                GROUP BY id
            ) AS latest_trace_evals
            WHERE latest_is_deleted = 0
              {live_span_filter}
              AND toString(latest_eval_config_id)
                    IN {self._EVAL_CONFIG_SET}
            ORDER BY span_id ASC, eval_config_id ASC
            LIMIT {_MAX_EVAL_ROWS + 1}
            """,
            {
                "detail_eval_trace_id": self.trace_id,
                "detail_eval_span_ids": tuple(dict.fromkeys(span_ids)),
                "detail_eval_config_ids": normalized_config_ids,
                # Retained for executor auditing/log correlation and to make
                # the tenant proof explicit at the call boundary; the eval
                # table itself has no tracer-project column.
                "detail_project_id": project_id,
            },
        )

    def build_annotation_query(
        self,
        *,
        project_id: str,
        span_ids: list[str],
        label_ids: Iterable[str] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        if not span_ids:
            return "", {}
        if str(project_id) not in self.project_ids:
            raise TraceDetailReadUnavailable("annotation_project_out_of_scope")
        label_predicate = ""
        params: dict[str, Any] = {
            "detail_annotation_project_id": project_id,
            "detail_annotation_trace_id": self.trace_id,
            "detail_annotation_span_ids": tuple(dict.fromkeys(span_ids)),
        }
        if label_ids is not None:
            normalized_label_ids = tuple(
                dict.fromkeys(str(value) for value in label_ids if value)
            )
            if not normalized_label_ids:
                return "", {}
            if len(normalized_label_ids) <= MAX_TRACE_DETAIL_ANNOTATION_LABELS:
                # ``model_hub_score`` is ordered by ``(label_id, created_at, id)``.
                # Leading with ``label_id IN`` lets ClickHouse seek via the primary key.
                label_predicate = (
                    "label_id IN %(detail_annotation_label_ids)s\n"
                    "                  AND "
                )
                params["detail_annotation_label_ids"] = normalized_label_ids
        return (
            f"""
            SELECT
                latest_span_id AS span_id,
                toString(latest_label_id) AS label_id,
                latest_value AS value
            FROM (
                SELECT
                    id AS grouped_score_id,
                    argMax(observation_span_id, _peerdb_version)
                        AS latest_span_id,
                    argMax(label_id, _peerdb_version) AS latest_label_id,
                    argMax(value, _peerdb_version) AS latest_value,
                    greatest(
                        argMax(_peerdb_is_deleted, _peerdb_version),
                        argMax(deleted, _peerdb_version)
                    ) AS latest_is_deleted
                FROM {self.SCORE_TABLE}
                PREWHERE {label_predicate}tracer_project_id = %(detail_annotation_project_id)s
                  AND trace_id = %(detail_annotation_trace_id)s
                  AND observation_span_id IN %(detail_annotation_span_ids)s
                GROUP BY id
            ) AS latest_trace_annotations
            WHERE latest_is_deleted = 0
            ORDER BY span_id ASC, label_id ASC
            LIMIT {_MAX_ANNOTATION_ROWS + 1}
            """,  # noqa: S608 - Only internal SQL fragments are interpolated.
            params,
        )


def read_trace_detail(
    *,
    analytics: _Analytics,
    project_ids: list[str],
    trace_id: str,
    eval_config_ids_resolver: Callable[[str], Iterable[str]] | None = None,
    annotation_label_ids_resolver: (
        Callable[[str], Iterable[str] | None] | None
    ) = None,
    include_annotations: bool = True,
    deadline_ms: int = TRACE_DETAIL_DEADLINE_MS,
    allow_truncated: bool = False,
) -> TraceDetailRead:
    """Execute the finite identity/content/eval/annotation read plan.

    A trace over the span limit raises ``span_limit_exceeded``. With
    ``allow_truncated`` its first spans in order of time are read instead, and
    ``truncated_span_count`` says how many it has."""

    builder = TraceDetailReadBuilder(project_ids=project_ids, trace_id=trace_id)
    try:
        # One snapshot for the whole read: the content SQL and its hydration
        # agree even if the cached state changes meanwhile.
        read_state = trajectory_read_state(analytics)
    except TrajectoryHydrationUnavailable as exc:
        raise TraceDetailReadUnavailable("trajectory_read_state_unavailable") from exc
    started = monotonic()
    deadline = started + deadline_ms / 1000
    query_count = 0

    def execute(
        query: str,
        params: dict[str, Any],
        *,
        max_result_rows: int,
        identity_lookup: bool = False,
        allow_unknown_identifier: bool = False,
    ) -> list[dict[str, Any]]:
        nonlocal query_count
        remaining_ms = int((deadline - monotonic()) * 1000)
        if remaining_ms < 25:
            raise TraceDetailReadUnavailable("deadline_exceeded")
        try:
            settings = _read_settings(max_result_rows)
            if identity_lookup and settings["max_threads"] == 1:
                # Without a date bound we probe a small bloom filter in each part.
                # Avoid a thread-pool round trip per local read on this serial path.
                settings["local_filesystem_read_method"] = "pread"
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=min(_QUERY_TIMEOUT_MS, remaining_ms),
                settings=settings,
            )
        except Exception as exc:
            if is_read_budget_error(exc):
                raise TraceDetailReadUnavailable("read_budget_exceeded") from None
            if is_clickhouse_query_error(exc) or (
                allow_unknown_identifier and is_clickhouse_unknown_identifier(exc)
            ):
                raise TraceDetailReadUnavailable("clickhouse_query_failed") from None
            raise
        query_count += 1
        return list(result.data or [])

    identity_query, identity_params = builder.build_identity_query()
    identity_rows = execute(
        identity_query,
        identity_params,
        max_result_rows=_MAX_PHYSICAL_SPANS + 1,
        identity_lookup=True,
    )
    truncated_span_count: int | None = None
    over_limit = len(identity_rows) > _MAX_PHYSICAL_SPANS
    if over_limit:
        if not allow_truncated:
            raise TraceDetailReadUnavailable("span_limit_exceeded")
        # The rows over the limit may be deleted spans or copies in another
        # project, so the live spans of the project served are counted.
        large_query, large_params = builder.build_large_trace_query()
        served = execute(large_query, large_params, max_result_rows=1)
        if not served:
            raise TraceDetailNotFound
        first_query, first_params = builder.build_first_spans_query(
            project_id=str(served[0]["project_id"]),
            root_span_id=str(served[0]["root_span_id"] or ""),
        )
        identity_rows = sorted(
            execute(first_query, first_params, max_result_rows=_MAX_PHYSICAL_SPANS),
            key=lambda row: (row["start_time"], str(row["span_id"])),
        )
        live_spans = int(served[0]["live_spans"])
        if live_spans > len(identity_rows):
            truncated_span_count = live_spans

    live_rows = [
        row
        for row in identity_rows
        if not row.get("latest_is_deleted")
        and row.get("project_id")
        and row.get("trace_id")
        and row.get("span_id")
        and isinstance(row.get("start_time"), datetime)
    ]
    if not live_rows:
        raise TraceDetailNotFound

    # A trace id is not unique across projects: a replay, re-import or shared
    # provider account writes the same trace into several projects. Every
    # candidate is already inside the authorized scope, so serve the most
    # recently written copy as one project's coherent tree.
    project_id = str(
        max(
            live_rows,
            key=lambda row: (row.get("latest_version") or 0, str(row["project_id"])),
        )["project_id"]
    )
    identities = [
        PhysicalSpanIdentity(
            project_id=project_id,
            trace_id=str(row["trace_id"]),
            span_id=str(row["span_id"]),
            start_time=row["start_time"],
        )
        for row in live_rows
        if str(row["project_id"]) == project_id
    ]
    duplicate_ids = [
        span_id
        for span_id, count in Counter(
            identity.span_id for identity in identities
        ).items()
        if count > 1
    ]
    if duplicate_ids:
        # Parent links and the public response use a bare span id. Returning
        # either live physical span would silently attach children/evals to the
        # wrong node, so fail closed instead of guessing.
        raise TraceDetailReadUnavailable("ambiguous_span_identity")

    # A deleted or superseded row is not served, yet the recording verdict of
    # the lists reads every stored row of the trace. Over the limit the rows
    # left out are not known, so they are taken to exist.
    has_unserved_span_rows = over_limit or any(
        row.get("latest_is_deleted") or row.get("has_superseded_rows")
        for row in identity_rows
        if str(row.get("project_id")) == project_id
    )
    content_rows: list[dict[str, Any]] = []
    resource_json_by_span: dict[str, str] = {}
    for offset in range(0, len(identities), _CONTENT_BATCH_SIZE):
        batch = identities[offset : offset + _CONTENT_BATCH_SIZE]
        query, params = builder.build_content_query(batch, state=read_state)
        rows = execute(query, params, max_result_rows=len(batch) + 1)
        if len(rows) != len(batch):
            raise TraceDetailReadUnavailable("incomplete_content_replay")
        for row in rows:
            # Another version may have arrived after the identity read.
            if row.pop("has_superseded_rows", False):
                has_unserved_span_rows = True
            # The recording gate reads the resource; the span never serves it.
            resource = row.pop("recording_resource_json", None)
            if not resource or resource == "{}":
                continue
            marks = recording_resource_marks(resource)
            if marks is not None:
                resource_json_by_span[str(row["id"])] = json.dumps(
                    marks, separators=(",", ":")
                )
        content_rows.extend(rows)

    if read_state.projects_pointers:
        try:
            hydrate_span_dicts(
                content_rows,
                lambda sql, params: execute(
                    sql, params, max_result_rows=items_query_row_cap(params)
                ),
                project_id_fallback=project_id,
                attr_key="span_attributes",
                state=read_state,
                surface="trace_detail",
            )
        except TrajectoryHydrationUnavailable as exc:
            raise TraceDetailReadUnavailable(
                "trajectory_hydration_unavailable"
            ) from exc

    span_ids = [identity.span_id for identity in identities]

    # The eval table has no tracer-project column. Resolve the selected
    # project's authorized config IDs only after CH has proved the trace's
    # project identity, then bind those IDs into the eval query. With no
    # resolver/configs the read fails closed to an empty eval collection.
    eval_config_ids = tuple(
        dict.fromkeys(
            str(value)
            for value in (
                eval_config_ids_resolver(project_id)
                if eval_config_ids_resolver is not None
                else ()
            )
            if value
        )
    )
    if len(eval_config_ids) > MAX_TRACE_DETAIL_EVAL_CONFIGS:
        raise TraceDetailReadUnavailable("eval_config_scope_too_large")
    eval_query, eval_params = builder.build_eval_query(
        project_id=project_id,
        span_ids=span_ids,
        eval_config_ids=eval_config_ids,
    )
    eval_unavailable = False
    try:
        eval_rows = (
            execute(
                eval_query,
                eval_params,
                max_result_rows=_MAX_EVAL_ROWS + 1,
            )
            if eval_query
            else []
        )
    except TraceDetailReadUnavailable as exc:
        # Only the enrichment query's ClickHouse execution failure becomes an
        # explicit unavailable marker. A proven read-budget/deadline/bounds
        # failure remains a 503 because a partial read must never look complete.
        if exc.code != "clickhouse_query_failed":
            raise
        eval_rows = []
        eval_unavailable = True
    if len(eval_rows) > _MAX_EVAL_ROWS:
        raise TraceDetailReadUnavailable("eval_limit_exceeded")

    annotation_rows: list[dict[str, Any]] = []
    annotation_unavailable = False
    if include_annotations:
        resolved_label_ids = (
            annotation_label_ids_resolver(project_id)
            if annotation_label_ids_resolver is not None
            else None
        )
        annotation_query, annotation_params = builder.build_annotation_query(
            project_id=project_id,
            span_ids=span_ids,
            label_ids=resolved_label_ids,
        )
        if annotation_query:
            try:
                annotation_rows = execute(
                    annotation_query,
                    annotation_params,
                    max_result_rows=_MAX_ANNOTATION_ROWS + 1,
                    # Some score-table replicas lack the project scope column. Do
                    # not retry unscoped or weaken classification for core reads.
                    allow_unknown_identifier=True,
                )
            except TraceDetailReadUnavailable as exc:
                if exc.code != "clickhouse_query_failed":
                    raise
                annotation_unavailable = True
                logger.warning(
                    "trace_detail_annotations_unavailable",
                    trace_id=trace_id,
                    error_code=exc.code,
                )
    if len(annotation_rows) > _MAX_ANNOTATION_ROWS:
        raise TraceDetailReadUnavailable("annotation_limit_exceeded")

    return TraceDetailRead(
        project_id=project_id,
        spans=tuple(content_rows),
        resource_json_by_span=resource_json_by_span,
        has_unserved_span_rows=has_unserved_span_rows,
        truncated_span_count=truncated_span_count,
        eval_config_ids=eval_config_ids,
        evals=tuple(eval_rows),
        eval_unavailable=eval_unavailable,
        annotations=tuple(annotation_rows),
        annotation_unavailable=annotation_unavailable,
        query_count=query_count,
        elapsed_ms=(monotonic() - started) * 1000,
    )


def read_saved_tags(
    *,
    analytics: _Analytics,
    project_id: str,
    entity_type: str,
    entity_ids: Iterable[str],
) -> dict[str, list[str | dict[str, str]]]:
    """``{entity_id: tags}`` saved through Observe for the project's span or
    trace ids, each tag a name string or a ``{"name", "color"}`` object as
    stored. An id with no saved row is absent, so the caller keeps its
    ingested tags. A failed read also returns nothing, like the other optional
    detail enrichments, and nothing is read while ``FI_SAVED_TAGS_ENABLED`` is
    off."""

    if not saved_tags_enabled():
        return {}
    ids = list(dict.fromkeys(str(value) for value in entity_ids if value))
    if not ids:
        return {}
    query, params = build_saved_tags_query(
        project_id=project_id, entity_type=entity_type, entity_ids=ids
    )
    try:
        # A missing saved_tags table (UNKNOWN_TABLE) reads as no saved rows.
        result = read_saved_tags_tolerant(
            lambda: analytics.execute_ch_query(
                query,
                params,
                timeout_ms=_QUERY_TIMEOUT_MS,
                settings={**_READ_SETTINGS, "max_result_rows": len(ids) + 1},
            ),
            default=None,
        )
    except Exception as exc:
        if is_read_budget_error(exc) or is_clickhouse_query_error(exc):
            logger.warning(
                "trace_detail_saved_tags_unavailable", entity_type=entity_type
            )
            return {}
        raise
    if result is None:
        return {}
    return saved_tags_from_rows(
        (row.get("entity_id"), row.get("latest_tags")) for row in result.data or []
    )


def read_span_detail(
    *,
    analytics: _Analytics,
    project_ids: list[str],
    span_id: str,
    eval_config_ids_resolver: Callable[[str], Iterable[str]] | None = None,
    annotation_label_ids_resolver: (
        Callable[[str], Iterable[str] | None] | None
    ) = None,
    include_annotations: bool = True,
    deadline_ms: int = TRACE_DETAIL_DEADLINE_MS,
) -> TraceDetailRead:
    """Resolve a public span id, then reuse the exact trace-detail replay.

    The light anchor and the trace replay share one request wall budget.  A
    tombstoned id is absent; when several live physical identities share the
    id, the most recently written one inside the authorized scope is served.
    """

    started = monotonic()
    deadline = started + deadline_ms / 1000
    anchor_builder = TraceDetailReadBuilder(project_ids=project_ids, trace_id="")
    anchor_query, anchor_params = anchor_builder.build_span_anchor_query(span_id)
    remaining_ms = int((deadline - monotonic()) * 1000)
    if remaining_ms < 25:
        raise TraceDetailReadUnavailable("deadline_exceeded")
    try:
        anchor_result = analytics.execute_ch_query(
            anchor_query,
            anchor_params,
            timeout_ms=min(_QUERY_TIMEOUT_MS, remaining_ms),
            settings=_read_settings(1),
        )
    except Exception as exc:
        if is_read_budget_error(exc):
            raise TraceDetailReadUnavailable("read_budget_exceeded") from None
        if is_clickhouse_query_error(exc):
            raise TraceDetailReadUnavailable("clickhouse_query_failed") from None
        raise

    live_rows = [
        row for row in anchor_result.data or [] if not row.get("latest_is_deleted")
    ]
    if not live_rows:
        raise TraceDetailNotFound

    anchor = live_rows[0]
    project_id = str(anchor.get("project_id") or "")
    trace_id = str(anchor.get("trace_id") or "")
    if (
        not project_id
        or not trace_id
        or str(anchor.get("span_id") or "") != str(span_id)
    ):
        raise TraceDetailReadUnavailable("invalid_span_anchor")

    remaining_ms = int((deadline - monotonic()) * 1000)
    if remaining_ms < 25:
        raise TraceDetailReadUnavailable("deadline_exceeded")
    detail = read_trace_detail(
        analytics=analytics,
        project_ids=[project_id],
        trace_id=trace_id,
        eval_config_ids_resolver=eval_config_ids_resolver,
        annotation_label_ids_resolver=annotation_label_ids_resolver,
        include_annotations=include_annotations,
        deadline_ms=remaining_ms,
    )
    matches = [row for row in detail.spans if str(row.get("id") or "") == str(span_id)]
    if not matches:
        raise TraceDetailNotFound
    if len(matches) != 1:
        raise TraceDetailReadUnavailable("ambiguous_span_identity")
    return detail


__all__ = [
    "PhysicalSpanIdentity",
    "MAX_TRACE_DETAIL_ANNOTATION_LABELS",
    "MAX_TRACE_DETAIL_EVAL_CONFIGS",
    "TRACE_DETAIL_DEADLINE_MS",
    "TraceDetailNotFound",
    "TraceDetailRead",
    "TraceDetailReadBuilder",
    "TraceDetailReadUnavailable",
    "read_saved_tags",
    "read_span_detail",
    "read_trace_detail",
]

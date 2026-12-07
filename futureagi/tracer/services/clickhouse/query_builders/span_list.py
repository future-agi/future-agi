"""
Span List Query Builder for ClickHouse.

Replaces the ``list_spans_observe()`` method in ``tracer.views.observation_span``
with a three-phase ClickHouse query strategy:

Phase 1 -- Paginated spans from the denormalized ``spans`` table (all spans,
not just root spans).

Phase 2 -- Eval scores from ``tracer_eval_logger FINAL`` for the page of
span IDs, grouped by ``(observation_span_id, custom_eval_config_id)``.

Phase 3 -- Annotations from ``model_hub_score FINAL`` for the page of
span IDs, grouped by ``(observation_span_id, label_id)``.

The three result sets are merged in Python to produce the final response.
"""

import json
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from django.conf import settings

from tracer.services.clickhouse.eval_logger_table import (
    count_mode_choice_array,
    eval_logger_live_state_columns,
    eval_logger_source,
    eval_logger_version_column,
    latest_completed_eval_rows,
)
from tracer.services.clickhouse.query_builders.base import (
    BaseQueryBuilder,
    filtered_window_statement,
)
from tracer.services.clickhouse.query_builders.eval_status import (
    non_terminal_eval_marker,
)
from tracer.services.clickhouse.query_builders.expressions import (
    nullable_score_project_expr,
)
from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
    SkillEvidenceWindow,
    is_skill_filter,
    normalize_filter_op,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    partition_span_filter_plans,
    supports_span_filters,
    targets_span_filter_domain,
)
from tracer.services.clickhouse.trace_name_sql import (
    TraceNameRootSets,
    bind_trace_name_root_sets,
    exact_trace_name_root_bounds_in_sql,
)
from tracer.services.clickhouse.v2.id_remap_sql import (
    remap_left_join,
    resolved_id_expr,
)

_INDEXED_SPAN_ANCHOR_COLUMNS = frozenset(
    {
        "id",
        "trace_id",
        "parent_span_id",
        "trace_session_id",
        "end_user_id",
        "custom_eval_config_id",
        "model",
        "provider",
        "status",
        "eval_status",
        "latency_ms",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost",
        "input_length",
        "output_length",
    }
)
_UNINDEXED_POSITIVE_MICRO_SEED_WIDTH = timedelta(minutes=5)
_UNINDEXED_POSITIVE_MICRO_SEED_STRATA = 4
_LONG_WINDOW_VALUE_ANCHOR_SENTINEL = 64
_LONG_WINDOW_VALUE_ANCHOR_TIMEOUT_MS = 300
_LONG_WINDOW_VALUE_ANCHOR_STRATA = 4
_LONG_WINDOW_VALUE_ANCHOR_MAX_BYTES_TO_READ = 96 * 1024 * 1024
_TIME_ONLY_CURSOR_SPARSE_PROBE_MIN_WINDOW = timedelta(days=2)
_TIME_ONLY_CURSOR_SPARSE_PROBE_MAX_ROWS = 512
_TIME_ONLY_CURSOR_SPARSE_PROBE_MAX_QUERIES = 49


def _unix_microseconds(value: datetime) -> int:
    """Encode DateTime64(6) without driver tuple-datetime precision loss."""

    utc_value = (
        value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    )
    delta = utc_value - datetime(1970, 1, 1, tzinfo=UTC)
    return delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds


# The latest-state aggregates every classifier statement carries, whatever the
# filter shape: the published timestamp, the tombstone and the root test.
_SPAN_MATCH_INVARIANT_AGGREGATES_SQL = (
    "argMax(start_time, _peerdb_version) AS latest_start_time,\n"
    "                    argMax(_peerdb_is_deleted, _peerdb_version) AS latest_is_deleted,\n"
    "                    argMax(tuple(parent_span_id), _peerdb_version).1"
    " AS latest_parent_span_id"
)


_NORMAL_SPAN_PRESENTATION_COLUMNS_SQL = (
    "project_id, id, trace_id, name, observation_type, status, start_time, "
    "end_time, latency_ms, cost, total_tokens, prompt_tokens, "
    "completion_tokens, model, provider, end_user_id, created_at, is_deleted"
)


class SpanListQueryBuilder(BaseQueryBuilder):
    """Build queries for the paginated span list (observe) view.

    Args:
        project_id: Project UUID string.
        page_number: Zero-based page index.
        page_size: Number of spans per page.
        filters: Frontend filter list.
        sort_params: Frontend sort specification list.
        eval_config_ids: List of ``CustomEvalConfig`` UUID strings.
        annotation_label_ids: List of ``AnnotationsLabels`` UUID strings.
    """

    TABLE = "spans"
    ANNOTATION_TABLE = "model_hub_score"
    # Eval storage is selected independently from the spans generation. A
    # CH25 span query can legitimately read the legacy-named authoritative
    # eval table on the same connection.
    _EVAL_LOGGER_SOURCE = staticmethod(eval_logger_source)
    # Filter compiler class; the v2 list builder overrides this to the v2
    # builder so it reads the v2 dimension tables (end_users, etc.).
    _FILTER_BUILDER_CLS = ClickHouseFilterBuilder
    # Legacy spans are partitioned by arrival time, so retain that pruning
    # guard in addition to the public event-time window. The CH25 subclass
    # overrides this fragment because its direct-write table is partitioned
    # and ordered by ``start_time`` and has no useful ``created_at`` index.
    _NORMAL_TIME_WHERE = (
        "AND created_at >= %(start_date)s - INTERVAL 1 DAY "
        "AND start_time >= %(start_date)s "
        "AND start_time < %(end_date)s"
    )

    # Legacy defaults. CH25 overrides these boundaries rather than changing
    # the historical four-part key for every caller of this builder.
    _FILTER_SOURCE_SCOPE = "PREWHERE"
    _FILTER_SEED_PREDICATE_SCOPE = "WHERE"
    _FILTER_READ_SETTINGS = ""
    _FILTER_ORDER_FIELDS = ("id", "trace_id", "project_id")

    def _filter_keyset_sql(self, params, before_start_time, before_id, direction):
        if not (
            isinstance(before_id, tuple)
            and len(before_id) == len(self._FILTER_ORDER_FIELDS)
            and all(isinstance(value, str) for value in before_id)
        ):
            raise ValueError("span keyset identity must match the builder order tuple")
        prefix = "filter_before" if direction == "older" else "filter_after"
        comparator = "<" if direction == "older" else ">"
        params[f"{prefix}_start_us"] = _unix_microseconds(before_start_time)
        # Keep the legacy lexicographic expansion (and its parameter names).
        tail = ""
        for field, value in reversed(
            list(zip(self._FILTER_ORDER_FIELDS, before_id, strict=True))
        ):
            params[f"{prefix}_{field}"] = value
            column = f"toString({field})" if field == "project_id" else field
            comparison = f"{column} {comparator} %({prefix}_{field})s"
            tail = (
                f"({comparison} OR ({column} = %({prefix}_{field})s AND {tail}))"
                if tail
                else comparison
            )
        return f"""
              AND (
                  toUnixTimestamp64Micro(start_time) {comparator} %({prefix}_start_us)s
                  OR (toUnixTimestamp64Micro(start_time) = %({prefix}_start_us)s
                      AND {tail})
              )
        """

    def _filter_seed_source_sql(
        self, *, raw_key_predicate: str = "", consumer_sql: str = ""
    ) -> str:
        """The acquisition source. ``consumer_sql`` is every variable fragment
        of the consuming statement that may reference a span column, so a
        latest-state source can project exactly what its caller reads."""

        return self.TABLE

    def _filter_seed_plan_predicate(self, plan: Any, *, ordinary_seed: bool) -> str:
        """Legacy acquisition remains a raw-row necessary superset."""

        return plan.raw_witness_predicate or plan.seed_predicate

    def _filter_population_plan_predicate(
        self, plan: Any, *, ordinary_seed: bool
    ) -> str | None:
        """Legacy/nonordinary population proofs retain their key-only policy."""

        if plan.raw_witness_predicate == plan.raw_key_witness_predicate:
            return plan.raw_key_witness_predicate
        return None

    def _filter_anchor_source_sql(self, *, consumer_sql: str = "") -> str:
        return self.TABLE

    def _normal_span_source_sql(self, *, consumer_sql: str = "") -> str:
        return self.TABLE

    def _normal_span_identity_extra_sql(self) -> str:
        return ""

    def _normal_span_order_sql(self, order: str) -> str:
        return order

    def _filter_identity_columns_sql(self) -> str:
        return "project_id, trace_id, id, start_time"

    def _filter_seed_extra_columns_sql(self) -> str:
        return ""

    def _filter_order_sql(self, direction: str = "older") -> str:
        order = "DESC" if direction == "older" else "ASC"
        return (
            f"ORDER BY start_time {order}, id {order}, trace_id {order},\n"
            f"            toString(project_id) {order}"
        )

    def _filter_match_source_sql(
        self, candidate_scope: str, *, consumer_sql: str = ""
    ) -> str:
        return self.TABLE

    def _filter_match_outer_scope_sql(self, candidate_scope: str) -> str:
        return candidate_scope

    def _filter_match_identity_fragments(self) -> tuple[str, str]:
        return "", ""

    def _filter_match_limit_sql(self, limit, identities, explicit_limit) -> str:
        return f"LIMIT {limit}"

    def _filter_candidate_scope_sql(self, identities, params) -> str:
        params["candidate_span_dates"] = tuple(
            dict.fromkeys(identity[3].date() for identity in identities)
        )
        params["candidate_span_identities"] = tuple(
            (identity[0], identity[1], identity[2], _unix_microseconds(identity[3]))
            for identity in identities
        )
        return """
                  AND trace_id IN %(candidate_span_trace_ids)s
                  AND project_id IN %(candidate_span_project_ids)s
                WHERE toDate(start_time) IN %(candidate_span_dates)s
                  AND (
                      toString(project_id), trace_id, id,
                      toUnixTimestamp64Micro(start_time)
                  )
                      IN %(candidate_span_identities)s
            """

    @staticmethod
    def _normalize_span_entities(
        span_entities: list[tuple[str, str]] | None,
    ) -> tuple[tuple[str, str], ...] | None:
        """Return a finite, de-duplicated set of trace-scoped span IDs.

        ``None`` preserves the legacy bare-ID builder contract for callers that
        have not yet propagated trace identity. An explicitly supplied empty or
        malformed set stays empty and therefore fails closed.
        """

        if span_entities is None:
            return None
        return tuple(
            dict.fromkeys(
                (str(trace_id), str(span_id))
                for trace_id, span_id in span_entities
                if trace_id and span_id
            )
        )

    @staticmethod
    def _normalize_span_identities(
        span_identities: list[tuple[str, str, str, Any]] | None,
    ) -> tuple[tuple[str, str, str, Any], ...] | None:
        """Normalize physical span identities used by the spans table."""

        if span_identities is None:
            return None
        return tuple(
            dict.fromkeys(
                (str(project_id), str(trace_id), str(span_id), start_time)
                for project_id, trace_id, span_id, start_time in span_identities
                if project_id and trace_id and span_id and start_time is not None
            )
        )

    SORT_FIELD_MAP: dict[str, str] = {
        "created_at": "start_time",
        "start_time": "start_time",
        "latency": "latency_ms",
        "latency_ms": "latency_ms",
        "cost": "cost",
        "total_tokens": "total_tokens",
        "name": "name",
        "span_name": "name",
        "status": "status",
    }

    def __init__(
        self,
        project_id: str | None = None,
        project_ids: list[str] | None = None,
        page_number: int = 0,
        page_size: int = 50,
        filters: list[dict] | None = None,
        sort_params: list[dict] | None = None,
        eval_config_ids: list[str] | None = None,
        annotation_label_ids: list[str] | None = None,
        annotation_label_ids_by_project: dict[str, list[str]] | None = None,
        eval_filter_metadata: dict[str, Any] | None = None,
        end_user_id: str | None = None,
        project_version_id: str | None = None,
        bounded_internal_scan: bool = False,
        bounded_identity_only: bool = False,
        bounded_anchor_probe: bool = False,
        bounded_sampling_salt: str | None = None,
        bounded_sampling_rate: float | None = None,
        eval_count_mode: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id=project_id, project_ids=project_ids, **kwargs)
        self.page_number = page_number
        self.page_size = page_size
        self.filters = filters or []
        self.sort_params = sort_params or []
        self._eval_config_ids_known = eval_config_ids is not None
        self.eval_config_ids = eval_config_ids or []
        self._annotation_label_set_known = annotation_label_ids is not None
        self.annotation_label_ids = annotation_label_ids or []
        self.annotation_label_ids_by_project = (
            {
                str(project_key): list(
                    dict.fromkeys(str(label_id) for label_id in label_ids if label_id)
                )
                for project_key, label_ids in annotation_label_ids_by_project.items()
            }
            if annotation_label_ids_by_project is not None
            else None
        )
        self.eval_filter_metadata = eval_filter_metadata
        self.eval_count_mode = eval_count_mode
        self.end_user_id = end_user_id
        self.project_version_id = project_version_id
        self._bounded_internal_scan = bool(bounded_internal_scan)
        self._bounded_identity_only = bool(bounded_identity_only)
        self._bounded_anchor_probe = bool(bounded_anchor_probe)
        if (bounded_sampling_salt is None) != (bounded_sampling_rate is None):
            raise ValueError(
                "bounded_sampling_salt and bounded_sampling_rate must be paired"
            )
        if bounded_sampling_rate is not None and not (
            0 <= float(bounded_sampling_rate) <= 100
        ):
            raise ValueError("bounded_sampling_rate must be between 0 and 100")
        self._bounded_sampling_salt = bounded_sampling_salt
        self._bounded_sampling_rate = bounded_sampling_rate
        # The default range is derived from ``utcnow``. Pin it once so the
        # bounded selector and every seed/classifier query use identical
        # half-open boundaries instead of drifting forward by microseconds.
        self._bounded_request_window = BaseQueryBuilder.parse_time_range(
            self.filters, strict=True
        )

    def parse_time_range(
        self, filters: list[dict]
    ) -> tuple[datetime | None, datetime | None]:
        if filters is self.filters or filters == self.filters:
            return self._bounded_request_window
        return BaseQueryBuilder.parse_time_range(filters, strict=True)

    def supports_bounded_filter_scan(self) -> bool:
        """Whether the latest-state bounded reader can represent this request."""

        try:
            partition_span_filter_plans(self.filters)
        except (TypeError, ValueError):
            return False
        # An unfiltered/time-only custom sort or legacy remapped end-user read
        # is intentionally handled by the finite top-N legacy builder below.
        # The bounded selector has one fixed newest-first order and no remap
        # join, so routing these requests through it would silently change the
        # result even though no attribute filter requires bounded replay.
        if (
            self.sort_params or self.end_user_id
        ) and not self._active_non_time_filters():
            return False
        return (
            supports_span_filters(self.filters)
            and self.bounded_filter_degraded_error_code() is None
        )

    def _active_non_time_filters(self) -> list[dict[str, Any]]:
        return [
            item
            for item in self.filters
            if isinstance(item, dict) and not BaseQueryBuilder.is_datetime_filter(item)
        ]

    def requires_cursor_for_long_filtered_read(self) -> bool:
        """Whether exact numbered pagination is unsafe for this list window.

        A numbered page has no signed scan checkpoint to resume after a finite
        request budget.  Once an attribute-filtered window exceeds the safe
        short-read lane, callers must use the existing cursor contract instead
        of risking a wide ClickHouse sort or a falsely exhausted prefix.
        """

        request_start, request_end = self._bounded_request_window
        return bool(
            self._active_non_time_filters()
            and request_end - request_start > timedelta(hours=1)
        )

    def bounded_filter_degraded_error_code(self) -> str | None:
        """Explain why a supported filter must not use the broad legacy read."""

        # With no row filter, the top-N legacy path is already project/time
        # bounded and is the only implementation that honours a custom sort or
        # the remapped end-user constraint.  Once a row filter is active those
        # modifiers cannot be combined with the bounded selector's fixed order,
        # so fail closed instead of widening back to a broad filtered scan.
        if not self._active_non_time_filters():
            return None
        if not supports_span_filters(self.filters):
            return (
                "unsupported_filter_shape"
                if targets_span_filter_domain(self.filters)
                else None
            )
        if self.sort_params or self.end_user_id:
            return "unsupported_filter_modifiers"
        return None

    def bounded_filter_row_identity(
        self,
        row: dict[str, Any],
    ) -> tuple[str, str, str, Any]:
        """Return the OTel span identity used by the direct-write table.

        OTel span IDs are unique only inside a trace. Direct-write ``spans``
        rows treat ``(project_id, trace_id, id, start_time)`` as immutable;
        bounded pagination must use that same physical identity instead of
        collapsing unrelated spans that happen to share the 8-byte span ID.
        """

        return (
            str(row.get("project_id") or self.project_id or ""),
            str(row.get("trace_id", "")),
            str(row.get("id", "")),
            row.get("start_time"),
        )

    @staticmethod
    def bounded_filter_row_order_token(
        row: dict[str, Any],
    ) -> tuple[str, str, str]:
        """Stable keyset tiebreak matching the span seed query order."""

        return (
            str(row.get("id", "")),
            str(row.get("trace_id", "")),
            str(row.get("project_id", "")),
        )

    @staticmethod
    def recommended_filter_seed_batch_size() -> int:
        return 200

    @staticmethod
    def recommended_filter_classify_batch_size() -> int:
        return 200

    def recommended_filter_max_query_count(self) -> int | None:
        """Keep the pre-probe 24 seed + 24 classifier fallback budget intact."""

        if self._supports_time_only_cursor_sparse_probe():
            return _TIME_ONLY_CURSOR_SPARSE_PROBE_MAX_QUERIES
        return None

    def _positive_annotation_seed_filter(self) -> dict[str, Any] | None:
        """Choose a necessary live Score relation for exact span acquisition.

        A label value (including negative value comparisons) requires a live
        Score. Absence does not. The same span-scoped compiler resolves trace
        Scores to roots only and span Scores to their own span, never siblings.
        The finite classifier still repeats all filters against latest state.
        """
        if (
            not self.project_id
            or self.project_ids is not None
            or self.sort_params
            or self.end_user_id
            or self._bounded_sampling_rate is not None
            or self._bounded_anchor_probe
        ):
            return None
        positive_ops = {
            "equals",
            "not_equals",
            "in",
            "not_in",
            "contains",
            "not_contains",
            "starts_with",
            "ends_with",
            "greater_than",
            "greater_than_or_equal",
            "less_than",
            "less_than_or_equal",
            "between",
            "not_between",
            "is_not_null",
        }
        for item in self._active_non_time_filters():
            cfg = item.get("filter_config") or item.get("filterConfig") or {}
            if not isinstance(cfg, dict):
                continue
            key = item.get("column_id") or item.get("columnId")
            if (
                str(cfg.get("col_type") or cfg.get("colType") or "").upper()
                == "ANNOTATION"
                and isinstance(key, str)
                and key
                not in {"annotator", "has_annotation", "has_eval", "my_annotations"}
                and normalize_filter_op(cfg.get("filter_op") or cfg.get("filterOp"))
                in positive_ops
                and str(cfg.get("filter_type") or cfg.get("filterType") or "").lower()
                in {
                    "text",
                    "number",
                    "boolean",
                    "thumbs",
                    "categorical",
                    "array",
                    "annotator",
                }
            ):
                return item
        return None

    def supports_filter_candidate_seed_page(self) -> bool:
        return self._positive_annotation_seed_filter() is not None

    @staticmethod
    def filter_candidate_seed_proves_result_order() -> bool:
        # This retains the ordinary immutable span start/id/trace/project order.
        return True

    def recommended_filter_initial_slice_width(self) -> timedelta | None:
        if self.supports_filter_candidate_seed_page():
            start, end = self._bounded_request_window
            width = end - start
            # The selector clips its default five-minute slice to shorter
            # requests; an explicit recommendation must satisfy that minimum.
            return width if width >= timedelta(minutes=5) else None
        return None

    def recommended_filter_max_slice_width(self) -> timedelta | None:
        return self.recommended_filter_initial_slice_width()

    def recommended_filter_query_timeout_ms(self) -> int | None:
        if not self.supports_filter_candidate_seed_page():
            return None
        # The request already owns its wall budget. A full-window Score
        # relation should not fail at the tiny chronological-slice cutoff.
        # The selector clips each call to the remaining request time and keeps
        # its finite rows/bytes/memory/thread controls. This is not the SLO.
        return min(
            settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS,
            settings.FILTER_SELECTOR_MAX_BUILDER_QUERY_TIMEOUT_MS,
        )

    def build_filter_candidate_seed_page(self, **kwargs) -> tuple[str, dict[str, Any]]:
        if not self.supports_filter_candidate_seed_page():
            raise ValueError("span annotation candidate seed is unavailable")
        # The outer V2 build wrapper rewrites once, as for navigation seeds.
        return SpanListQueryBuilder.build_filter_seed_page(
            self, **kwargs, _annotation_candidate_first=True
        )

    def _supports_time_only_cursor_sparse_probe(self) -> bool:
        """Whether a cheap full-window sentinel may close an initial cursor.

        The ordinary cursor scanner deliberately starts with five-minute
        slices.  That protects dense projects, but a sparse year-long project
        otherwise needs one public continuation for roughly every month just
        to prove that no older rows exist.  A time-only span request has a
        cheaper exact option: read at most ``page_size + 1`` unordered physical
        rows, then use the unchanged
        latest-state classifier if the sentinel exhausts.  A saturated or
        resource-limited probe proves nothing and falls back to the existing
        narrow scanner.
        """

        request_start, request_end = self._bounded_request_window
        return bool(
            self._bounded_internal_scan
            and not self._bounded_anchor_probe
            and self._bounded_sampling_rate is None
            and not self._active_non_time_filters()
            and request_end - request_start > _TIME_ONLY_CURSOR_SPARSE_PROBE_MIN_WINDOW
        )

    def allow_filter_anchor_probe_for_initial_continuation(self) -> bool:
        """Allow only the first signed cursor request to run the sparse probe."""

        return bool(
            self._supports_time_only_cursor_sparse_probe()
            or self._selective_error_status_anchor_plan() is not None
        )

    def supports_filter_anchor_probe(self) -> bool:
        """Whether an indexed span leaf can seed a sparse graph sentinel."""

        return bool(
            self._supports_time_only_cursor_sparse_probe()
            or self._selective_error_status_anchor_plan() is not None
            or (
                self._filter_anchor_plans()
                and (
                    self._bounded_anchor_probe
                    or self._positive_typed_map_anchor_plan() is not None
                )
            )
        )

    def supports_graph_key_witness_probe(self) -> bool:
        """Whether graph discovery has a positive typed-Map key superset."""

        return bool(self._graph_key_witness_plans())

    @staticmethod
    def _plan_uses_indexed_anchor(plan: Any) -> bool:
        """Return whether CH25 can prune this raw seed with a deployed index."""

        predicate = " ".join(
            str(plan.raw_witness_predicate or plan.seed_predicate or "").split()
        )
        if not predicate or predicate.replace(" ", "") == "1=1":
            return False
        # Structured overflow and call_type parse the raw JSON blob.  They have
        # no production skip index and must never be placed in a broad anchor.
        if "JSONExtract" in predicate:
            return False
        # A direct Map keys subcolumn witness avoids materializing wide values.
        # It is a safe positive superset even when the expression bloom cannot
        # be used on older parts.
        if re.search(r"\bhas\(span_attr_(?:str|num|bool)\.keys,", predicate):
            return True
        # Typed Maps have a deployed key bloom. Positive key predicates remain
        # valid anchors except for literal substring/negative forms whose
        # compiled expressions cannot use an index. Unicode text equality does
        # not claim the ASCII-only value bloom; the keys subcolumn check above
        # is its only safe indexed witness.
        if "mapContains(span_attr_" in predicate:
            if "NOT mapContains(span_attr_" in predicate:
                return False
            if any(
                fragment in predicate
                for fragment in (
                    " != ",
                    " NOT IN ",
                    " NOT BETWEEN ",
                    "positionUTF8(",
                    "startsWith(",
                    "endsWith(",
                )
            ) or re.search(r"\bIS\s+(?:NOT\s+)?NULL\b", predicate):
                return False
            if "lowerUTF8(" in predicate and not (
                "has(arrayMap(x -> lower(x), mapValues(span_attr_str))" in predicate
                or "hasAny(arrayMap(x -> lower(x), mapValues(span_attr_str))"
                in predicate
            ):
                return False
            return True
        # Direct system leaves are safe only on columns with an explicit bloom,
        # set, or minmax index and when the generated expression is the raw
        # indexed column. CH25 EXPLAIN does not use the raw text indexes through
        # lowerUTF8/toString/substring wrappers.
        if any(
            fragment in predicate
            for fragment in (
                "lowerUTF8(",
                "positionUTF8(",
                "startsWith(",
                "endsWith(",
            )
        ):
            return False
        if any(
            fragment in predicate for fragment in (" != ", " NOT IN ", " NOT BETWEEN ")
        ) or re.search(r"\bIS\s+(?:NOT\s+)?NULL\b", predicate):
            return False
        return any(
            re.search(rf"\b{re.escape(column)}\b", predicate)
            for column in _INDEXED_SPAN_ANCHOR_COLUMNS
        )

    @classmethod
    def _plan_uses_selective_graph_anchor(cls, plan: Any) -> bool:
        """Return whether a graph may probe an entire temporal stratum.

        The Map-key bloom safely bounds optional list probes, but common text
        and boolean keys do not prune their value comparisons enough for a
        mandatory graph probe. Numeric equality/IN has a separate value-index
        companion; numeric ranges use the temporal sample lane.
        """

        if not cls._plan_uses_indexed_anchor(plan):
            return False
        predicate = " ".join(
            str(plan.raw_witness_predicate or plan.seed_predicate or "").split()
        )
        typed_map_kinds = set(re.findall(r"\bspan_attr_(str|num|bool)\b", predicate))
        if typed_map_kinds:
            return typed_map_kinds == {"num"} and any(
                fragment in predicate
                for fragment in (
                    "has(mapValues(span_attr_num)",
                    "hasAny(mapValues(span_attr_num)",
                )
            )
        return True

    def _filter_anchor_plans(self) -> list[Any]:
        plans, _ = partition_span_filter_plans(self.filters)
        error_status_plan = self._selective_error_status_anchor_plan()
        candidates = [
            (index, plan)
            for index, plan in enumerate(plans)
            if self._plan_uses_indexed_anchor(plan)
        ]
        if error_status_plan is not None:
            candidates.append((-1, error_status_plan))
        candidates.sort(
            key=lambda item: (
                item[1].raw_witness_rank is None,
                item[1].raw_witness_rank
                if item[1].raw_witness_rank is not None
                else 1_000_000,
                item[0],
            )
        )
        return [plan for _, plan in candidates]

    def _graph_key_witness_plans(self) -> list[Any]:
        """Return all positive Map keys required by one matching span."""

        plans, _ = partition_span_filter_plans(self.filters)
        candidates = [
            (index, plan)
            for index, plan in enumerate(plans)
            if plan.raw_key_witness_predicate
        ]
        candidates.sort(
            key=lambda item: (
                item[1].raw_witness_rank is None,
                item[1].raw_witness_rank
                if item[1].raw_witness_rank is not None
                else 1_000_000,
                item[0],
            )
        )
        return [plan for _, plan in candidates]

    def _positive_typed_map_anchor_plan(self) -> Any | None:
        """Return a rank-zero scalar Map equality/IN anchor, if present."""

        for plan in self._filter_anchor_plans():
            predicate = str(plan.raw_witness_predicate or plan.seed_predicate or "")
            if (
                plan.raw_witness_rank == 0
                and "JSONExtract" not in predicate
                and re.search(
                    r"\bmapContains\(span_attr_(?:str|num|bool),",
                    predicate,
                )
            ):
                return plan
        return None

    def _selective_typed_map_anchor_plan(self) -> Any | None:
        """Return a scalar Map anchor backed by the numeric value index."""

        for plan in self._filter_anchor_plans():
            predicate = str(plan.raw_witness_predicate or plan.seed_predicate or "")
            if (
                plan.raw_witness_rank == 0
                and re.search(r"\bmapContains\(span_attr_num,", predicate)
                and self._plan_uses_selective_graph_anchor(plan)
            ):
                return plan
        return None

    def _selective_error_status_anchor_plan(self) -> Any | None:
        """Return the indexed positive error-status witness used by Display.

        A year-long ``status = ERROR`` request is commonly empty. Walking it
        five minutes at a time creates dozens of honest-but-empty public
        continuations. The deployed status bloom can instead prove the finite
        raw error superset under the existing sentinel and latest-state replay.
        Other status values retain the conservative temporal scanner because
        completed spans are usually dense.
        """

        for item_index, item in enumerate(self._active_non_time_filters()):
            key = str(item.get("column_id") or item.get("columnId") or "")
            if key != "status":
                continue
            config = item.get("filter_config") or item.get("filterConfig") or {}
            operation = normalize_filter_op(
                str(config.get("filter_op") or config.get("filterOp") or "")
            )
            raw_value = config.get("filter_value", config.get("filterValue"))
            values = raw_value if isinstance(raw_value, list) else [raw_value]
            normalized_values = {
                str(value).strip().upper() for value in values if value is not None
            }
            if (
                operation in {"equals", "in"}
                and normalized_values
                and normalized_values <= {"ERROR", "ERRORED", "FAILED"}
            ):
                item_plans, residual = partition_span_filter_plans([item])
                if residual or len(item_plans) != 1:
                    return None
                plan = item_plans[0]
                anchor_param = f"span_error_status_anchor_values_{item_index}"
                return type(plan)(
                    aggregates=plan.aggregates,
                    predicate=plan.predicate,
                    seed_predicate=plan.seed_predicate,
                    params={
                        **plan.params,
                        anchor_param: tuple(sorted(normalized_values)),
                    },
                    scope=plan.scope,
                    raw_witness_predicate=f"status IN %({anchor_param})s",
                    raw_key_witness_predicate=plan.raw_key_witness_predicate,
                    raw_witness_rank=0,
                    source_metric=plan.source_metric,
                )
        return None

    def recommended_filter_anchor_probe_limit(self) -> int | None:
        """Recommend only value-indexed or time-only cursor sentinels.

        String and boolean full-window Map sentinels are speculative: the
        ordered seed and latest-state classifier still have to run when one
        saturates. On large tenants that optional query can consume the
        statement deadline before the exact path starts. Numeric equality/IN
        retains the value-indexed sentinel, while other filtered lists begin
        directly with finite adjacent time slices.
        """

        if self._supports_time_only_cursor_sparse_probe():
            return min(
                self.page_size + 1,
                _TIME_ONLY_CURSOR_SPARSE_PROBE_MAX_ROWS,
            )
        request_start, request_end = self._bounded_request_window
        if (
            not self._bounded_anchor_probe
            and request_end - request_start > timedelta(hours=1)
            and (
                self._selective_typed_map_anchor_plan() is not None
                or self._selective_error_status_anchor_plan() is not None
            )
        ):
            return _LONG_WINDOW_VALUE_ANCHOR_SENTINEL
        return None

    def skip_full_window_filter_anchor_probe(self) -> bool:
        """Skip speculative scalar-Map anchors outside short list windows.

        Graph callers provide an explicit per-stratum anchor limit and are not
        covered by this full-window list recommendation.  Time-only cursor
        reads retain their separate 26-row sparse probe.
        """

        request_start, request_end = self._bounded_request_window
        return bool(
            not self._bounded_anchor_probe
            and request_end - request_start > timedelta(hours=1)
            and self._positive_typed_map_anchor_plan() is not None
            and self._selective_typed_map_anchor_plan() is None
        )

    def recommended_filter_anchor_probe_timeout_ms(self) -> int | None:
        if self.recommended_filter_anchor_probe_limit() is not None:
            return _LONG_WINDOW_VALUE_ANCHOR_TIMEOUT_MS
        return None

    def recommended_filter_anchor_probe_strata(self) -> int | None:
        if self._supports_time_only_cursor_sparse_probe():
            return 1
        if self.recommended_filter_anchor_probe_limit() is not None:
            return _LONG_WINDOW_VALUE_ANCHOR_STRATA
        return None

    def recommended_filter_anchor_probe_max_bytes_to_read(self) -> int | None:
        if self.recommended_filter_anchor_probe_limit() is not None:
            return _LONG_WINDOW_VALUE_ANCHOR_MAX_BYTES_TO_READ
        return None

    def requires_unindexed_graph_sample_slice(self) -> bool:
        """Whether graph discovery must avoid the complete temporal stratum.

        Time-only reads and directly indexed predicates may use the ordered
        stratum seed even when there is no separate unordered anchor.  A graph
        needs the five-minute lane only when it has non-time predicates but no
        positive indexed superset leaf, such as structured JSON/call_type or a
        negative/null predicate.
        """

        plans, _ = partition_span_filter_plans(self.filters)
        return bool(self._active_non_time_filters()) and not any(
            self._plan_uses_selective_graph_anchor(plan) for plan in plans
        )

    def _unindexed_positive_micro_seed_plan(self) -> Any | None:
        """Return one positive call-type JSON plan safe for raw micro-seeding."""

        plans, residual_filters = partition_span_filter_plans(self.filters)
        active_filters = self._active_non_time_filters()
        if residual_filters or len(plans) != len(active_filters):
            return None
        for item, plan in zip(active_filters, plans, strict=True):
            config = item.get("filter_config") or item.get("filterConfig") or {}
            if not isinstance(config, dict):
                continue
            key = str(item.get("column_id") or item.get("columnId") or "")
            operation = normalize_filter_op(
                str(config.get("filter_op") or config.get("filterOp") or "")
            )
            if (
                key == "call_type"
                and operation in {"equals", "in"}
                and "JSONExtract" in plan.seed_predicate
                and not self._plan_uses_indexed_anchor(plan)
            ):
                return plan
        return None

    def recommended_filter_unindexed_micro_seed_width(self) -> timedelta | None:
        """Request one newest fixed-width JSON seed before normal scanning."""

        request_start, request_end = self._bounded_request_window
        if (
            not self._bounded_anchor_probe
            and request_end - request_start > timedelta(hours=1)
            and self._unindexed_positive_micro_seed_plan() is not None
        ):
            return _UNINDEXED_POSITIVE_MICRO_SEED_WIDTH
        return None

    def recommended_filter_unindexed_micro_seed_strata(self) -> int | None:
        """Sample fixed micro-slices across the complete long window."""

        if self.recommended_filter_unindexed_micro_seed_width() is not None:
            return _UNINDEXED_POSITIVE_MICRO_SEED_STRATA
        return None

    def build_filter_unindexed_micro_seed_page(
        self,
        *,
        slice_start: datetime,
        slice_end: datetime,
        limit: int,
    ) -> tuple[str, dict[str, Any]]:
        """Seed finite raw JSON matches inside one fixed micro-slice."""

        return self.build_filter_seed_page(
            slice_start=slice_start,
            slice_end=slice_end,
            limit=limit,
            _unindexed_positive_micro_seed=True,
        )

    @staticmethod
    def filter_unindexed_micro_seed_proves_result_order() -> bool:
        """A physical span micro-seed uses the public span order."""

        return True

    def build_filter_anchor_probe(
        self,
        *,
        limit: int,
        slice_start: datetime | None = None,
        slice_end: datetime | None = None,
        _graph_key_witness: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Return at most ``limit`` unordered physical span candidates.

        An exhausted probe is a complete *superset*, not a final result.  The
        bounded reader still replays every returned physical identity against
        global latest state, which removes stale values and tombstones.  A
        probe that reaches its sentinel is intentionally abandoned in favour
        of the existing ordered/distributed path.
        """

        if limit <= 1:
            raise ValueError("anchor probe limit must include a sentinel")
        if not (
            self.supports_graph_key_witness_probe()
            if _graph_key_witness
            else self.supports_filter_anchor_probe()
        ):
            raise ValueError("span anchor probe requires a direct span filter")

        request_start, request_end = self.parse_time_range(self.filters)
        if (slice_start is None) != (slice_end is None):
            raise ValueError("span anchor slice values must be provided together")
        anchor_start = request_start if slice_start is None else slice_start
        anchor_end = request_end if slice_end is None else slice_end
        if not request_start <= anchor_start < anchor_end <= request_end:
            raise ValueError("span anchor slice must stay inside request window")
        self.params.update({"start_date": request_start, "end_date": request_end})
        seeded_plans = (
            self._graph_key_witness_plans()
            if _graph_key_witness
            else self._filter_anchor_plans()
        )
        seeded_predicates: list[str] = []
        for plan in seeded_plans:
            raw_predicate = plan.raw_witness_predicate or plan.seed_predicate
            numeric_value_indexed = any(
                fragment in raw_predicate
                for fragment in (
                    "has(mapValues(span_attr_num)",
                    "hasAny(mapValues(span_attr_num)",
                )
            )
            graph_predicate = (
                raw_predicate
                if not _graph_key_witness or numeric_value_indexed
                else plan.raw_key_witness_predicate
            )
            if not graph_predicate:  # pragma: no cover - guarded by selection
                raise ValueError("span graph key witness predicate is unavailable")
            seeded_predicates.append(graph_predicate)
        params: dict[str, Any] = {
            **self.params,
            "filter_anchor_start": anchor_start,
            "filter_anchor_end": anchor_end,
            "filter_anchor_start_us": _unix_microseconds(anchor_start),
            "filter_anchor_end_us": _unix_microseconds(anchor_end),
            "filter_anchor_limit": int(limit),
        }
        for plan, seed_predicate in zip(seeded_plans, seeded_predicates, strict=True):
            params.update(
                {
                    key: value
                    for key, value in plan.params.items()
                    if f"%({key})s" in seed_predicate
                }
            )
        # A time-only cursor probe has no value predicate. Its finite sentinel
        # is still a complete raw-identity superset when it exhausts; every row
        # is replayed through the same latest-state classifier before exposure.
        predicate = " AND ".join(seeded_predicates) or "1 = 1"

        datetime_predicate, datetime_params = (
            BaseQueryBuilder.bounded_datetime_exclusion_sql(
                self.filters,
                column="start_time",
                param_prefix="span_anchor_time_exclusion",
            )
        )
        params.update(datetime_params)
        datetime_fragment = (
            f"\n          AND {datetime_predicate}" if datetime_predicate else ""
        )

        project_version_fragment = ""
        if self.project_version_id:
            params["project_version_id"] = self.project_version_id
            project_version_fragment = "AND project_version_id = %(project_version_id)s"

        sampling_fragment = ""
        if self._bounded_sampling_rate is not None:
            params["bounded_sampling_salt"] = str(self._bounded_sampling_salt)
            params["bounded_sampling_rate"] = float(self._bounded_sampling_rate)
            sampling_fragment = """
              AND modulo(
                  cityHash64(
                      %(bounded_sampling_salt)s,
                      toString(project_id),
                      toString(trace_id),
                      toString(id)
                  ), 100
              ) < %(bounded_sampling_rate)s
            """

        # Every variable fragment below that may name a span column. A
        # latest-state source projects the union of these and its own
        # invariant floor, so nothing it collapses is read needlessly.
        anchor_consumer_sql = " ".join(
            (
                self._filter_seed_extra_columns_sql(),
                project_version_fragment,
                predicate,
                datetime_fragment,
                sampling_fragment,
            )
        )

        if self._supports_time_only_cursor_sparse_probe() and not _graph_key_witness:
            # Deliberately unordered and without LIMIT 1 BY. ClickHouse may stop
            # after reading the sentinel instead of sorting/deduplicating a
            # year-long tenant window. Duplicate physical versions can only
            # saturate the sentinel and force the safe narrow fallback. When
            # fewer rows are returned, every raw non-deleted row was exhausted,
            # so their de-duplicated identities are a complete candidate
            # superset for the unchanged latest-state classifier.
            query = f"""
            SELECT project_id, id, trace_id, start_time{self._filter_seed_extra_columns_sql()}
            FROM {self._filter_anchor_source_sql(consumer_sql=anchor_consumer_sql)}
            {self._FILTER_SOURCE_SCOPE} {self.project_filter_sql()}
              AND is_deleted = 0
              {project_version_fragment}
              AND start_time >= fromUnixTimestamp64Micro(%(filter_anchor_start_us)s)
              AND start_time < fromUnixTimestamp64Micro(%(filter_anchor_end_us)s)
            {self._FILTER_SEED_PREDICATE_SCOPE} 1 = 1{datetime_fragment}
            LIMIT %(filter_anchor_limit)s
            {self._FILTER_READ_SETTINGS}
            """
            return query, params

        query = f"""
        SELECT project_id, id, trace_id, start_time{self._filter_seed_extra_columns_sql()}
        FROM {self._filter_anchor_source_sql(consumer_sql=anchor_consumer_sql)}
        {self._FILTER_SOURCE_SCOPE} {self.project_filter_sql()}
          AND is_deleted = 0
          {project_version_fragment}
          AND start_time >= fromUnixTimestamp64Micro(%(filter_anchor_start_us)s)
          AND start_time < fromUnixTimestamp64Micro(%(filter_anchor_end_us)s)
        {self._FILTER_SEED_PREDICATE_SCOPE} {predicate}{datetime_fragment}
          {sampling_fragment}
        ORDER BY
            observation_type DESC,
            service_name DESC,
            toStartOfHour(start_time) DESC,
            trace_id DESC,
            id DESC,
            start_time DESC
        LIMIT 1 BY {self._filter_identity_columns_sql()}
        LIMIT %(filter_anchor_limit)s
        {self._FILTER_READ_SETTINGS}
        """
        return query, params

    def build_filter_graph_key_witness_probe(
        self,
        *,
        limit: int,
        slice_start: datetime | None = None,
        slice_end: datetime | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Return a finite graph candidate sentinel using Map keys only."""

        # Bypass V2RewriteMixin's wrapped public anchor method. The outer graph
        # build wrapper performs the one required v1->v2 rewrite/SETTINGS pass.
        query, params = SpanListQueryBuilder.build_filter_anchor_probe(
            self,
            limit=limit,
            slice_start=slice_start,
            slice_end=slice_end,
            _graph_key_witness=True,
        )
        params["filter_graph_key_witness"] = 1
        return query, params

    def build_filter_seed_page(
        self,
        *,
        slice_start: Any,
        slice_end: Any,
        limit: int,
        before_start_time: Any = None,
        before_id: Any = None,
        direction: str = "older",
        _unindexed_positive_micro_seed: bool = False,
        _annotation_candidate_first: bool = False,
        _navigation_seed: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Return bounded physical matches as a latest-state candidate superset."""

        if direction not in {"older", "newer"}:
            raise ValueError("span seed direction must be older or newer")
        if not self.supports_bounded_filter_scan():
            raise ValueError("unsupported bounded span filter scan")
        if limit <= 0:
            raise ValueError("limit must be greater than zero")
        if (before_start_time is None) != (before_id is None):
            raise ValueError("span keyset values must be provided together")
        request_start, request_end = self.parse_time_range(self.filters)
        if not request_start <= slice_start < slice_end <= request_end:
            raise ValueError("span seed slice must stay inside the request window")
        self.params.update({"start_date": request_start, "end_date": request_end})

        plans, _ = partition_span_filter_plans(self.filters)
        # Ordered list seeds may use indexed scalar leaves as a safe superset,
        # but graph-mode temporal samples retain only genuinely selective
        # leaves. A common text/boolean Map key can make even a five-minute
        # slice cross the server byte-read ceiling before ORDER BY returns its
        # first 50 identities. Graph samples therefore seed a finite raw
        # identity prefix and replay the complete predicate in the candidate-
        # scoped latest-state classifier. Exact list behavior is unchanged.
        # Unindexed JSON/call_type predicates follow the same classifier-only
        # rule because parsing them before ORDER BY would scan the entire slice
        # merely to discover a rare or absent value.
        ordinary_seed = (
            direction == "older"
            and not _navigation_seed
            and not _annotation_candidate_first
            and not _unindexed_positive_micro_seed
            and not self._bounded_anchor_probe
            and self._bounded_sampling_rate is None
            and not self.sort_params
        )
        if _unindexed_positive_micro_seed:
            micro_seed_plan = self._unindexed_positive_micro_seed_plan()
            if micro_seed_plan is None:
                raise ValueError("unindexed positive span seed is unavailable")
            if slice_end - slice_start > _UNINDEXED_POSITIVE_MICRO_SEED_WIDTH:
                raise ValueError("unindexed positive span seed exceeds micro-slice")
            seed_plans = [micro_seed_plan]
            seed_predicates = [micro_seed_plan.seed_predicate]
        else:
            seed_plan_is_usable = (
                self._plan_uses_selective_graph_anchor
                if self._bounded_anchor_probe
                else self._plan_uses_indexed_anchor
            )
            indexed_seed_plans = [plan for plan in plans if seed_plan_is_usable(plan)]
            # Every span filter applies to the same physical row. Once one
            # positive indexed witness bounds acquisition, conjoin every other
            # positive raw witness as well. This is especially important for a
            # typed attribute + Model filter: seeding on the attribute alone
            # can produce thousands of candidates that the latest-state
            # classifier rejects, yielding a long chain of empty cursor pages.
            # Trace builders cannot make this optimization because separate
            # child spans may satisfy separate any-span leaves.
            seed_plans = (
                [plan for plan in plans if plan.raw_witness_predicate is not None]
                if indexed_seed_plans and not self._bounded_anchor_probe
                else indexed_seed_plans
            )
            seed_predicates = [
                self._filter_seed_plan_predicate(
                    plan,
                    ordinary_seed=ordinary_seed,
                )
                for plan in seed_plans
            ]
        params: dict[str, Any] = {
            **self.params,
            "filter_slice_start": slice_start,
            "filter_slice_end": slice_end,
            # clickhouse-driver truncates bound ``datetime`` values to whole
            # seconds.  Retain the datetimes for bounded-reader bookkeeping,
            # while the SQL binds exact DateTime64(6) epoch microseconds.
            "filter_slice_start_us": _unix_microseconds(slice_start),
            "filter_slice_end_us": _unix_microseconds(slice_end),
            "filter_seed_limit": int(limit),
        }
        project_version_fragment = ""
        if self.project_version_id:
            params["project_version_id"] = self.project_version_id
            project_version_fragment = "AND project_version_id = %(project_version_id)s"
        for plan, seed_predicate in zip(seed_plans, seed_predicates, strict=True):
            params.update(
                {
                    key: value
                    for key, value in plan.params.items()
                    if f"%({key})s" in seed_predicate
                }
            )
        predicate = " AND ".join(seed_predicates) or "1 = 1"
        if _annotation_candidate_first:
            necessary_leaf = self._positive_annotation_seed_filter()
            if necessary_leaf is None or _unindexed_positive_micro_seed:
                raise ValueError("span annotation candidate seed is unavailable")
            relation = self._FILTER_BUILDER_CLS(
                eval_count_mode=self.eval_count_mode,
                table=self.TABLE,
                query_mode=self._FILTER_BUILDER_CLS.QUERY_MODE_SPAN,
                project_id=self.project_id,
                score_date_scope=False,
                span_date_scope=False,
                annotation_label_ids=self.annotation_label_ids,
                annotation_label_set_known=self._annotation_label_set_known,
            )
            relation_sql, relation_params = relation.translate([necessary_leaf])
            if not relation_sql:
                raise ValueError("span annotation candidate relation is empty")
            # Annotation placeholders use their own namespace; raw attribute
            # plan parameters stay untouched for the other necessary leaves.
            params.update(relation_params)
            predicate = f"({predicate}) AND ({relation_sql})"
        datetime_predicate, datetime_params = (
            BaseQueryBuilder.bounded_datetime_exclusion_sql(
                self.filters,
                column="start_time",
                param_prefix="span_seed_time_exclusion",
            )
        )
        params.update(datetime_params)
        datetime_fragment = (
            f"\n          AND {datetime_predicate}" if datetime_predicate else ""
        )

        sampling_fragment = ""
        if self._bounded_sampling_rate is not None:
            params["bounded_sampling_salt"] = str(self._bounded_sampling_salt)
            params["bounded_sampling_rate"] = float(self._bounded_sampling_rate)
            sampling_fragment = """
              AND modulo(
                  cityHash64(
                      %(bounded_sampling_salt)s,
                      toString(project_id),
                      toString(trace_id),
                      toString(id)
                  ), 100
              ) < %(bounded_sampling_rate)s
            """

        keyset_fragment = ""
        if before_start_time is not None:
            if not slice_start <= before_start_time < slice_end:
                raise ValueError("span keyset must stay inside its slice")
            keyset_fragment = self._filter_keyset_sql(
                params, before_start_time, before_id, direction
            )

        order_fragment = self._filter_order_sql(direction)
        # A separate compiler-proven raw witness selects immutable CH25
        # prefixes, never mutable versions inside FINAL. Legacy/nonordinary
        # modes retain the key-only policy through the shared population hook.
        raw_key_predicate = (
            " AND ".join(
                f"({witness})"
                for plan in seed_plans
                if (
                    witness := self._filter_population_plan_predicate(
                        plan, ordinary_seed=ordinary_seed
                    )
                )
            )
            if not self._bounded_anchor_probe
            else ""
        )
        for plan in seed_plans:
            params.update(
                {
                    key: value
                    for key, value in plan.params.items()
                    if f"%({key})s" in raw_key_predicate
                }
            )
        seed_consumer_sql = " ".join(
            (
                self._filter_seed_extra_columns_sql(),
                project_version_fragment,
                predicate,
                datetime_fragment,
                sampling_fragment,
                keyset_fragment,
                order_fragment,
            )
        )
        query = f"""
        SELECT project_id, id, trace_id, start_time{self._filter_seed_extra_columns_sql()}
        FROM {self._filter_seed_source_sql(raw_key_predicate=raw_key_predicate, consumer_sql=seed_consumer_sql)}
        {self._FILTER_SOURCE_SCOPE} {self.project_filter_sql()}
          AND is_deleted = 0
          {project_version_fragment}
          AND start_time >= fromUnixTimestamp64Micro(%(filter_slice_start_us)s)
          AND start_time < fromUnixTimestamp64Micro(%(filter_slice_end_us)s)
        {self._FILTER_SEED_PREDICATE_SCOPE} {predicate}{datetime_fragment}
          {sampling_fragment}
          {keyset_fragment}
        {order_fragment}
        LIMIT 1 BY {self._filter_identity_columns_sql()}
        LIMIT %(filter_seed_limit)s
        {self._FILTER_READ_SETTINGS}
        """
        return query, params

    def build_filter_navigation_seed_page(
        self,
        *,
        direction: str,
        slice_start: Any,
        slice_end: Any,
        limit: int,
        cursor_start_time: Any = None,
        cursor_order_token: Any = None,
    ) -> tuple[str, dict[str, Any]]:
        """Return physical span seeds ordered away from a navigation anchor."""

        return SpanListQueryBuilder.build_filter_seed_page(
            self,
            slice_start=slice_start,
            slice_end=slice_end,
            limit=limit,
            before_start_time=cursor_start_time,
            before_id=cursor_order_token,
            direction=direction,
            _navigation_seed=True,
        )

    def build_filter_match_query(
        self,
        candidate_ids: list[str],
        *,
        candidate_full_state: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Hydrate exact matching spans after resolving every latest version."""

        span_ids = tuple(dict.fromkeys(str(value) for value in candidate_ids if value))
        return self._build_filter_match_query(
            span_ids=span_ids,
            candidate_identities=None,
            candidate_full_state=candidate_full_state,
        )

    # The request's trace-name roots, resolved once for every classifier
    # batch (``prepare_trace_name_root_sets``), and the window they cover.
    _trace_name_root_sets: TraceNameRootSets | None = None
    _trace_name_root_sets_window: str | None = None

    def prepare_trace_name_root_sets(
        self, execute: Callable[[str, dict[str, Any]], Any]
    ) -> None:
        """Resolve each trace_name leaf's matching roots once per request.

        A bounded walk classifies its candidates in many batches. Each batch
        statement used to look up the window's matching roots again under
        FINAL; with the set resolved here, every request-window batch binds
        it instead (``_build_filter_match_query``). Idempotent: the walk calls
        it before its first batch. ``execute(sql, params)`` runs the lookup
        with the walk's own executor, budget and settings. Raises
        ``TraceNameFilterTooBroad`` above the root-set cap.
        """

        # The resolver imports this package; resolve it at call time.
        from tracer.services.clickhouse.trace_name_roots import (
            has_trace_name_leaf,
            resolve_trace_name_root_sets,
        )

        if self._trace_name_root_sets is not None:
            return
        if not has_trace_name_leaf(self.filters):
            self._trace_name_root_sets = {}
            return
        window = self.parse_time_range(self.filters)
        self._trace_name_root_sets = resolve_trace_name_root_sets(
            self.filters,
            start=window[0],
            end=window[1],
            execute=execute,
            project_id=self.project_id,
            project_ids=self.project_ids,
        )
        self._trace_name_root_sets_window = self._trace_name_root_window_fingerprint()

    def _trace_name_root_window_fingerprint(self) -> str:
        """The request's time filters, which decide the window a set covers.

        Not the parsed window itself: without a time filter it defaults to
        ``now``, which moves between batches of one request while the set
        stays the one resolved for that request.
        """

        return json.dumps(
            [
                item
                for item in self.filters
                if BaseQueryBuilder.is_datetime_filter(item)
            ],
            sort_keys=True,
            default=str,
        )

    def build_filter_match_query_from_seed_rows(
        self,
        candidate_rows: list[dict[str, Any]],
    ) -> tuple[str, dict[str, Any]]:
        """Classify only the trace-scoped span identities returned by the seed."""

        normalized_rows: list[dict[str, Any]] = []
        for row in candidate_rows:
            if row.get("project_id"):
                normalized_rows.append(row)
            elif self.project_id:
                # Compatibility for single-project executors/tests that project
                # the pre-hardening seed shape. Org-scoped reads must carry the
                # project explicitly and therefore cannot take this fallback.
                normalized_rows.append({**row, "project_id": self.project_id})

        identities: tuple[tuple[str, str, str, Any], ...] = tuple(
            dict.fromkeys(
                self.bounded_filter_row_identity(row)
                for row in normalized_rows
                if row.get("project_id") and row.get("id") and row.get("trace_id")
            )
        )
        span_ids = tuple(dict.fromkeys(identity[2] for identity in identities))
        return self._build_filter_match_query(
            span_ids=span_ids,
            candidate_identities=identities,
            candidate_full_state=False,
        )

    def _build_filter_match_query(
        self,
        *,
        span_ids: tuple[str, ...],
        candidate_identities: tuple[tuple[str, str, str, Any], ...] | None,
        candidate_full_state: bool,
        result_limit: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Resolve candidates by full physical span identity and latest state."""

        if not span_ids:
            return "", {}
        candidate_count = len(candidate_identities or span_ids)
        if candidate_count > 200:
            raise ValueError("candidate span batch exceeds bounded limit")
        output_limit = candidate_count if result_limit is None else int(result_limit)
        if not 1 <= output_limit <= 200:
            raise ValueError("span result limit exceeds bounded limit")
        if not self.supports_bounded_filter_scan():
            raise ValueError("unsupported bounded span filter scan")

        request_start, request_end = self.parse_time_range(self.filters)
        self.params.update({"start_date": request_start, "end_date": request_end})
        has_explicit_time_filter = any(
            BaseQueryBuilder.is_datetime_filter(item) for item in self.filters
        )
        scope_to_request_window = not candidate_full_state or has_explicit_time_filter
        # A trace_name residual looks up the live roots of this batch's own
        # candidate traces (resolved_annotation_candidates). Full-state
        # classification does not limit candidates to the request window, so
        # neither does their root lookup.
        trace_name_root_window = (
            ("start_date", "end_date") if scope_to_request_window else None
        )
        # The request resolved its roots once over this same window
        # (``prepare_trace_name_root_sets``): bind them instead of looking them
        # up again in every batch.
        bind_root_sets = bool(
            trace_name_root_window is not None
            and self._trace_name_root_sets
            and self._trace_name_root_sets_window
            == self._trace_name_root_window_fingerprint()
        )
        plans, residual_filters = partition_span_filter_plans(self.filters)
        params: dict[str, Any] = {
            **self.params,
            "candidate_span_ids": span_ids,
        }
        if scope_to_request_window:
            params.update(
                {
                    "candidate_start_date": request_start,
                    "candidate_end_date": request_end,
                    "candidate_start_date_us": _unix_microseconds(request_start),
                    "candidate_end_date_us": _unix_microseconds(request_end),
                }
            )
        project_version_fragment = ""
        if self.project_version_id:
            params["project_version_id"] = self.project_version_id
            project_version_fragment = "AND project_version_id = %(project_version_id)s"
        candidate_scope_fragment = ""
        candidate_entities_param = None
        if candidate_identities is not None:
            params["candidate_span_trace_ids"] = tuple(
                dict.fromkeys(identity[1] for identity in candidate_identities)
            )
            params["candidate_span_project_ids"] = tuple(
                dict.fromkeys(identity[0] for identity in candidate_identities)
            )
            params["candidate_span_entities"] = tuple(
                dict.fromkeys(
                    (identity[1], identity[2]) for identity in candidate_identities
                )
            )
            candidate_entities_param = "candidate_span_entities"
            candidate_scope_fragment = self._filter_candidate_scope_sql(
                candidate_identities, params
            )
        for plan in plans:
            params.update(plan.params)
        datetime_predicate, datetime_params = (
            BaseQueryBuilder.bounded_datetime_exclusion_sql(
                self.filters,
                column="latest_start_time",
                param_prefix="span_match_time_exclusion",
            )
        )
        params.update(datetime_params)
        datetime_fragment = (
            f"\n              AND {datetime_predicate}" if datetime_predicate else ""
        )
        aggregates = [aggregate for plan in plans for aggregate in plan.aggregates]
        aggregate_fragment = (
            ",\n                " + ",\n                ".join(aggregates)
            if aggregates
            else ""
        )
        predicate = " AND ".join(plan.predicate for plan in plans) or "1 = 1"

        residual_predicate = "1 = 1"
        if residual_filters:
            window = None
            if any(is_skill_filter(item) for item in residual_filters):
                assert request_start is not None and request_end is not None
                window = SkillEvidenceWindow.from_bounds(
                    request_start, request_end, self.filters
                )
            org_scope = self.project_ids is not None
            if org_scope:
                requires_project_label_sets = any(
                    (item.get("column_id") or item.get("columnId")) == "has_annotation"
                    for item in residual_filters
                )
                if (
                    requires_project_label_sets
                    and self.annotation_label_ids_by_project is None
                ):
                    raise ValueError(
                        "organization has_annotation requires per-project labels"
                    )
                # OTel trace/span ids are tenant-local. Compile one finite
                # candidate branch per project so a Score/eval/end-user row in
                # project A cannot satisfy the same textual identity in B.
                identities_by_project: dict[str, list[tuple[str, str, str, Any]]] = {}
                if candidate_identities is not None:
                    for identity in candidate_identities:
                        identities_by_project.setdefault(identity[0], []).append(
                            identity
                        )
                else:
                    for candidate_project_id in self.project_ids or ():
                        identities_by_project[str(candidate_project_id)] = []

                residual_branches: list[str] = []
                for branch_index, (
                    candidate_project_id,
                    project_identities,
                ) in enumerate(identities_by_project.items()):
                    branch_span_ids = (
                        tuple(
                            dict.fromkeys(
                                identity[2] for identity in project_identities
                            )
                        )
                        or span_ids
                    )
                    branch_entities = tuple(
                        dict.fromkeys(
                            (identity[1], identity[2])
                            for identity in project_identities
                        )
                    )
                    branch_label_ids = self.annotation_label_ids
                    branch_label_set_known = self._annotation_label_set_known
                    if self.annotation_label_ids_by_project is not None:
                        if (
                            candidate_project_id
                            not in self.annotation_label_ids_by_project
                        ):
                            raise ValueError(
                                "missing annotation label scope for organization project"
                            )
                        branch_label_ids = self.annotation_label_ids_by_project[
                            candidate_project_id
                        ]
                        branch_label_set_known = True
                    branch_builder = self._FILTER_BUILDER_CLS(
                        skill_window=window,
                        eval_count_mode=self.eval_count_mode,
                        table=self.TABLE,
                        query_mode=self._FILTER_BUILDER_CLS.QUERY_MODE_SPAN,
                        annotation_label_ids=branch_label_ids,
                        project_id=candidate_project_id,
                        # The finite entity batch bounds relation history;
                        # the span window does not bound annotation/eval age.
                        score_date_scope=False,
                        span_date_scope=scope_to_request_window,
                        candidate_ids_param="candidate_span_ids",
                        resolved_candidate_spans_table="resolved_annotation_candidates",
                        trace_name_root_window=trace_name_root_window,
                        candidate_entities_param=(
                            "candidate_span_entities" if branch_entities else None
                        ),
                        strict_trace_project_correlation=True,
                        annotation_label_set_known=branch_label_set_known,
                    )
                    branch_predicate, branch_filter_params = branch_builder.translate(
                        residual_filters
                    )
                    if bind_root_sets:
                        # This branch is one project's: bind only its roots, so
                        # the batch carries the request's set once, not once
                        # per candidate project.
                        branch_predicate, branch_root_params = (
                            bind_trace_name_root_sets(
                                branch_predicate,
                                {
                                    key: tuple(
                                        group
                                        for group in roots
                                        if group[0] == str(candidate_project_id)
                                    )
                                    for key, roots in (
                                        self._trace_name_root_sets or {}
                                    ).items()
                                },
                            )
                        )
                        branch_filter_params = {
                            **branch_filter_params,
                            **branch_root_params,
                        }
                    branch_predicate = branch_predicate or "1 = 1"
                    branch_sources = {
                        **params,
                        **branch_filter_params,
                        "project_id": candidate_project_id,
                        "candidate_span_ids": branch_span_ids,
                        "candidate_span_entities": branch_entities,
                    }
                    placeholder_names = set(
                        re.findall(
                            r"%\(([A-Za-z_][A-Za-z0-9_]*)\)s",
                            branch_predicate,
                        )
                    )
                    for placeholder_name in sorted(placeholder_names):
                        if placeholder_name not in branch_sources:
                            raise AssertionError(
                                "unbound organization span residual parameter "
                                f"{placeholder_name!r}"
                            )
                        namespaced_name = (
                            f"org_span_residual_{branch_index}_{placeholder_name}"
                        )
                        branch_predicate = branch_predicate.replace(
                            f"%({placeholder_name})s",
                            f"%({namespaced_name})s",
                        )
                        params[namespaced_name] = branch_sources[placeholder_name]
                    branch_project_param = (
                        f"org_span_residual_{branch_index}_outer_project_id"
                    )
                    params[branch_project_param] = candidate_project_id
                    residual_branches.append(
                        "(project_id = "
                        f"toUUID(%({branch_project_param})s) "
                        f"AND ({branch_predicate}))"
                    )
                residual_predicate = " OR ".join(residual_branches) or "0 = 1"
            else:
                has_eval_residual = any(
                    (item.get("column_id") or item.get("columnId")) == "has_eval"
                    for item in residual_filters
                )
                residual_builder = self._FILTER_BUILDER_CLS(
                    skill_window=window,
                    eval_count_mode=self.eval_count_mode,
                    table=self.TABLE,
                    query_mode=self._FILTER_BUILDER_CLS.QUERY_MODE_SPAN,
                    annotation_label_ids=self.annotation_label_ids,
                    project_id=self.project_id,
                    project_ids=self.project_ids,
                    score_date_scope=False,
                    span_date_scope=scope_to_request_window,
                    candidate_ids_param="candidate_span_ids",
                    resolved_candidate_spans_table="resolved_annotation_candidates",
                    trace_name_root_window=trace_name_root_window,
                    candidate_entities_param=candidate_entities_param,
                    strict_trace_project_correlation=has_eval_residual,
                    trace_project_eval_config_ids=(
                        self.eval_config_ids if self._eval_config_ids_known else None
                    ),
                    annotation_label_set_known=self._annotation_label_set_known,
                    eval_filter_metadata=self.eval_filter_metadata,
                )
                residual_predicate, residual_params = residual_builder.translate(
                    residual_filters
                )
                params.update(residual_params)
                residual_predicate = residual_predicate or "1 = 1"

        if self._bounded_identity_only:
            select_fragment = (
                "grouped_project_id AS project_id, grouped_id AS id, "
                "latest_trace_id AS trace_id, "
                "latest_start_time AS start_time"
            )
            hydrate_aggregate_fragment = ",\n                argMax(trace_id, _peerdb_version) AS latest_trace_id"
        else:
            select_fragment = """grouped_project_id AS project_id,
            grouped_id AS id,
            latest_trace_id AS trace_id,
            latest_name AS name,
            latest_observation_type AS observation_type,
            latest_status AS status,
            latest_start_time AS start_time,
            latest_end_time AS end_time,
            latest_latency_ms AS latency_ms,
            latest_cost AS cost,
            latest_total_tokens AS total_tokens,
            latest_prompt_tokens AS prompt_tokens,
            latest_completion_tokens AS completion_tokens,
            latest_model AS model,
            latest_provider AS provider,
            latest_end_user_id AS end_user_id,
            latest_created_at AS created_at"""
            hydrate_aggregate_fragment = """,
                argMax(trace_id, _peerdb_version) AS latest_trace_id,
                argMax(name, _peerdb_version) AS latest_name,
                argMax(observation_type, _peerdb_version)
                    AS latest_observation_type,
                argMax(tuple(status), _peerdb_version).1 AS latest_status,
                argMax(tuple(end_time), _peerdb_version).1 AS latest_end_time,
                argMax(tuple(latency_ms), _peerdb_version).1 AS latest_latency_ms,
                argMax(tuple(cost), _peerdb_version).1 AS latest_cost,
                argMax(tuple(total_tokens), _peerdb_version).1
                    AS latest_total_tokens,
                argMax(tuple(prompt_tokens), _peerdb_version).1
                    AS latest_prompt_tokens,
                argMax(tuple(completion_tokens), _peerdb_version).1
                    AS latest_completion_tokens,
                argMax(tuple(model), _peerdb_version).1 AS latest_model,
                argMax(tuple(provider), _peerdb_version).1 AS latest_provider,
                argMax(tuple(end_user_id), _peerdb_version).1 AS latest_end_user_id,
                argMax(created_at, _peerdb_version) AS latest_created_at"""

        # The residual runs outside the election, including on org and
        # identity-only reads. Carry the winner's attributes only for scope
        # filters; they are classifier input, not part of a published row.
        private_columns = "parent_span_id"
        if any(
            is_skill_filter(item) and item.get("column_id") == "skill.in_scope"
            for item in residual_filters
        ):
            # The v2 schema boundary rewrites this legacy JSON projection
            # to the attributes_extra field of its packed physical winner.
            hydrate_aggregate_fragment += ", argMax(tuple(span_attributes_raw), _peerdb_version).1 AS latest_attributes_extra"
            select_fragment += ", latest_attributes_extra AS attributes_extra"
            private_columns += ", attributes_extra"

        identity_select, identity_aggregates = self._filter_match_identity_fragments()
        match_consumer_sql = " ".join(
            (
                _SPAN_MATCH_INVARIANT_AGGREGATES_SQL,
                identity_aggregates,
                hydrate_aggregate_fragment,
                aggregate_fragment,
                project_version_fragment,
                candidate_scope_fragment,
                self._filter_match_outer_scope_sql(candidate_scope_fragment),
            )
        )
        select_fragment += identity_select
        hydrate_aggregate_fragment += identity_aggregates
        latest_time_fragment = (
            "\n              AND latest_start_time >= "
            "fromUnixTimestamp64Micro(%(candidate_start_date_us)s)"
            "\n              AND latest_start_time < "
            "fromUnixTimestamp64Micro(%(candidate_end_date_us)s)"
            if scope_to_request_window
            else ""
        )
        # A page-scoped, latest-live relation is sufficient to resolve span
        # Scores and trace Scores on their current root. Preserve the physical
        # timestamp so root/child instances sharing textual IDs cannot mix.
        query = f"""
        WITH resolved_annotation_candidates AS (
            SELECT
                {select_fragment},
                latest_parent_span_id AS parent_span_id
            FROM (
                SELECT
                    project_id AS grouped_project_id,
                    id AS grouped_id,
                    {_SPAN_MATCH_INVARIANT_AGGREGATES_SQL}
                    {hydrate_aggregate_fragment}
                    {aggregate_fragment}
                FROM {self._filter_match_source_sql(candidate_scope_fragment, consumer_sql=match_consumer_sql)}
                {self._FILTER_SOURCE_SCOPE} {self.project_filter_sql()}
                  {project_version_fragment}
                  AND id IN %(candidate_span_ids)s
                  {self._filter_match_outer_scope_sql(candidate_scope_fragment)}
                GROUP BY {self._filter_identity_columns_sql()}
            )
            WHERE latest_is_deleted = 0{latest_time_fragment}{datetime_fragment}
              AND {predicate}
        )
        SELECT * EXCEPT ({private_columns})
        FROM resolved_annotation_candidates AS latest_candidates
        WHERE {residual_predicate}
        {self._filter_order_sql()}
        {self._filter_match_limit_sql(output_limit, candidate_identities, result_limit)}
        {self._FILTER_READ_SETTINGS}
        """
        if bind_root_sets:
            query, root_params = bind_trace_name_root_sets(
                query, self._trace_name_root_sets
            )
            params.update(root_params)
        # An unbound lookup cuts its roots at the request's exact bounds, as
        # the classifier cuts its candidates. Organization branches renamed
        # those bounds, so the lookup's own names are rendered.
        query = exact_trace_name_root_bounds_in_sql(query, params)
        return query, params

    def build_filter_navigation_target_query(
        self,
        *,
        target_id: str,
        result_limit: int = 2,
    ) -> tuple[str, dict[str, Any]]:
        """Resolve up to two exact filtered rows for an external span id.

        A span id is unique only inside a trace. Returning a two-row sentinel
        lets navigation reject an ambiguous textual id instead of selecting an
        arbitrary trace/start-time identity.
        """

        normalized_target = str(target_id or "")
        if not normalized_target:
            raise ValueError("navigation target id must be non-empty")
        return SpanListQueryBuilder._build_filter_match_query(
            self,
            span_ids=(normalized_target,),
            candidate_identities=None,
            candidate_full_state=False,
            result_limit=result_limit,
        )

    # ------------------------------------------------------------------
    # Phase 1: Paginated span list
    # ------------------------------------------------------------------

    def build(self, since: Any = None) -> tuple[str, dict[str, Any]]:
        """Build the Phase-1 query for paginated span data.

        Args:
            since: Optional narrowed window start (datetime) for progressive
                time-slice pagination. When set, an additional
                ``start_time >= %(slice_start)s`` predicate restricts the scan
                to the newest slice — because the sort is ``start_time DESC``,
                every row in a newer slice sorts before every older row, so a
                slice that yields the full prefix IS the global prefix and the
                caller can stop without scanning the whole window. The regular
                ``start_date``/``end_date`` params are left untouched so
            ``build_count_query()`` still counts the full window.
        """
        if error_code := self.bounded_filter_degraded_error_code():
            raise ValueError(f"unsafe legacy filtered span read blocked: {error_code}")
        start_date, end_date = self.parse_time_range(self.filters)
        self.params["start_date"] = start_date
        self.params["end_date"] = end_date

        fb = self._FILTER_BUILDER_CLS(
            eval_count_mode=self.eval_count_mode,
            table=self.TABLE,
            query_mode=self._FILTER_BUILDER_CLS.QUERY_MODE_SPAN,
            annotation_label_ids=self.annotation_label_ids,
            project_id=self.project_id,
            project_ids=self.project_ids,
        )
        extra_where, extra_params = fb.translate(self.filters)
        self.params.update(extra_params)
        datetime_predicate, datetime_params = (
            BaseQueryBuilder.bounded_datetime_exclusion_sql(
                self.filters,
                column="start_time",
                param_prefix="span_list_time_exclusion",
            )
        )
        self.params.update(datetime_params)

        order_clause = fb.translate_sort(
            self.sort_params, field_map=self.SORT_FIELD_MAP
        )
        if not order_clause:
            # `id DESC` tiebreak: ClickHouse's parallel sort is not stable, so
            # equal start_time rows can permute between requests. Prefix-dedup
            # pagination (page_dedup.py) slices consecutive pages out of what
            # must be ONE stable global order — without the tiebreak a row can
            # appear on two pages or be skipped. Deterministic order also makes
            # the progressive-slice prefix (see `since`) reproducible.
            order_clause = (
                "ORDER BY start_time DESC, id DESC, trace_id DESC, project_id DESC"
            )

        slice_fragment = ""
        if since is not None:
            self.params["slice_start"] = since
            slice_fragment = "AND start_time >= %(slice_start)s"
        order_clause = self._normal_span_order_sql(order_clause)

        # Prefix-fetch pagination: read the sorted prefix [0, offset +
        # 2*page_size) in ONE bounded top-K pass and let the view dedup by
        # span id then slice [offset, offset + page_size) — see
        # tracer/services/clickhouse/page_dedup.py. This preserves the
        # global-dedup semantics `LIMIT 1 BY id` provided (a key can never
        # appear on two pages) without its O(window) full sort; the 2x
        # page_size margin keeps pages exact for up to page_size duplicate
        # rows in the prefix. No SQL OFFSET — slicing happens in Python.
        offset = self.page_number * self.page_size
        self.params["limit"] = offset + 2 * self.page_size

        filter_fragment = f"AND {extra_where}" if extra_where else ""
        datetime_fragment = (
            f"\n          AND {datetime_predicate}" if datetime_predicate else ""
        )

        end_user_fragment = ""
        if self.end_user_id:
            end_user_fragment = "AND end_user_id = %(end_user_id)s"
            self.params["end_user_id"] = self.end_user_id

        pv_fragment = ""
        if self.project_version_id:
            pv_fragment = "AND project_version_id = %(project_version_id)s"
            self.params["project_version_id"] = self.project_version_id

        # P3b step1.5 id-remap resolution (DESIGN §3 / id_remap_sql): this is the
        # per-user span list — `end_user_id` is passed as the OLD curated id
        # (obs_span view resolves `user_id` → `EndUser.objects.get(...).id`). A
        # cross-cutover straddler's NEW (deterministic-id) spans carry
        # `end_user_id = new_id`, so resolve each span new→old through
        # `end_user_id_remap` BEFORE the user filter, and re-project the resolved
        # id AS `end_user_id` so the displayed column also reads under the OLD
        # identity. The non-user predicates (project / time / version / generic
        # `{filter_fragment}`) stay on the bare `{self.TABLE}` inner scan (they
        # may reference span columns this wrap does not project); only the
        # identity resolve+filter moves to the wrapped layer. `resolved_id_expr`
        # is the zero-uuid-guarded new→old map — NOT a COALESCE; an unmatched
        # LEFT JOIN fills `old_id` with the zero-uuid, not NULL (see id_remap_sql).
        # Gated on `self.end_user_id`: a non-user span list keeps the committed
        # bare-`spans` query verbatim (out of scope). Pre-flip even the user path
        # is byte-identical — NO span matches a `new_id`, so the resolved id ==
        # the span's own id (gate B).
        list_consumer_sql = " ".join(
            (
                _NORMAL_SPAN_PRESENTATION_COLUMNS_SQL,
                self._normal_span_identity_extra_sql(),
                self._NORMAL_TIME_WHERE,
                datetime_fragment,
                slice_fragment,
                end_user_fragment,
                pv_fragment,
                filter_fragment,
                order_clause,
            )
        )

        if self.end_user_id:
            remap_join = remap_left_join("rs.end_user_id", "end_user_id_remap")
            resolved_eu = resolved_id_expr("rs.end_user_id")
            inner_scan = f"""
            SELECT
                project_id,
                id,
                trace_id,
                name,
                observation_type,
                status,
                start_time,
                end_time,
                latency_ms,
                cost,
                total_tokens,
                prompt_tokens,
                completion_tokens,
                model,
                provider,
                end_user_id,
                created_at{self._normal_span_identity_extra_sql()}
            FROM {self._normal_span_source_sql(consumer_sql=list_consumer_sql)}
            {self.project_where()}
              {self._NORMAL_TIME_WHERE}
              {slice_fragment}
              {pv_fragment}
              {filter_fragment}
            """
            query = f"""
            SELECT
                project_id,
                id,
                trace_id,
                name,
                observation_type,
                status,
                start_time,
                end_time,
                latency_ms,
                cost,
                total_tokens,
                prompt_tokens,
                completion_tokens,
                model,
                provider,
                resolved_end_user_id AS end_user_id,
                created_at{self._normal_span_identity_extra_sql()}
            FROM (
                SELECT
                    rs.*,
                    {resolved_eu} AS resolved_end_user_id
                FROM ({inner_scan}) AS rs
                {remap_join}
            )
            WHERE resolved_end_user_id = %(end_user_id)s
            {order_clause}
            LIMIT %(limit)s
            {self._FILTER_READ_SETTINGS}
            """
            return filtered_window_statement(
                query,
                self.params,
                self.filters,
                ("start_date", "end_date", "slice_start"),
            )

        # Light columns only — input/output fetched via build_content_query().
        #
        # PERF: no `LIMIT 1 BY id`. On a wide time window that clause forced CH
        # to read + full-sort EVERY matching row (the whole window) to dedup by
        # id before applying ORDER BY … LIMIT — O(rows-in-window) memory that
        # OOM-crashed the server at ~10M+ rows. Dropping it lets `ORDER BY
        # start_time DESC LIMIT n` run as a bounded top-N (a size-n priority
        # queue, O(n) memory), so the page returns without materializing the
        # window. ReplacingMergeTree duplicate span versions are rare + transient
        # (collapsed on the next merge); the view dedups the returned page by
        # span_id in Python to keep one row per span. `is_deleted = 0` (from
        # project_where) still excludes soft-deleted rows.
        query = f"""
        SELECT
            project_id,
            id,
            trace_id,
            name,
            observation_type,
            status,
            start_time,
            end_time,
            latency_ms,
            cost,
            total_tokens,
            prompt_tokens,
            completion_tokens,
            model,
            provider,
            end_user_id,
            created_at{self._normal_span_identity_extra_sql()}
        FROM {self._normal_span_source_sql(consumer_sql=list_consumer_sql)}
        {self.project_where()}
          {self._NORMAL_TIME_WHERE}{datetime_fragment}
          {slice_fragment}
          {end_user_fragment}
          {pv_fragment}
          {filter_fragment}
        {order_clause}
        LIMIT %(limit)s
        {self._FILTER_READ_SETTINGS}
        """
        return filtered_window_statement(
            query, self.params, self.filters, ("start_date", "end_date", "slice_start")
        )

    def build_id_query(
        self,
        *,
        limit: int | None = None,
        created_at_floor: datetime | None = None,
        created_at_ceiling: datetime | None = None,
        resolved_candidate_spans_table: str | None = None,
        observation_types: tuple[str, ...] = (),
    ) -> tuple[str, dict[str, Any]]:
        """Filtered span ids only — same filter/time window as build(), no pivots.

        With ``limit=None`` (default) the full matching id set is returned
        unordered, which is what the eval resolver wants. Pass ``limit`` for a
        capped "select all matching" resolve: the ids are then ordered
        newest-first (``start_time DESC, id DESC`` — same as the observe list and
        the PG bulk-select) so the cap keeps the most recent rows deterministically.

        ``created_at_floor`` (continuous eval tasks only): floor the scan on CH
        arrival time (``created_at``) instead of event time (``start_time``), so a
        span whose ingestion lagged its ``start_time`` is still picked up. ``None``
        keeps the ``start_time`` window used by the UI list and historical tasks.

        For a compiler-owned resolved relation, return (trace_id, id) so that
        projecting the matching rows cannot transfer eligibility between traces.
        """
        id_columns = "id" if resolved_candidate_spans_table is None else "trace_id, id"
        start_date, end_date = self.parse_time_range(self.filters)
        if created_at_floor is not None:
            self.params["created_at_floor"] = created_at_floor
            time_where = "AND created_at >= %(created_at_floor)s"
            if created_at_ceiling is not None:
                self.params["created_at_ceiling"] = created_at_ceiling
                time_where += " AND created_at < %(created_at_ceiling)s"
        else:
            time_where = self._NORMAL_TIME_WHERE
        self.params["start_date"] = start_date
        self.params["end_date"] = end_date

        fb = self._FILTER_BUILDER_CLS(
            eval_count_mode=self.eval_count_mode,
            table=self.TABLE,
            query_mode=self._FILTER_BUILDER_CLS.QUERY_MODE_SPAN,
            annotation_label_ids=self.annotation_label_ids,
            project_id=self.project_id,
            project_ids=self.project_ids,
            resolved_candidate_spans_table=resolved_candidate_spans_table,
        )
        extra_where, extra_params = fb.translate(self.filters)
        self.params.update(extra_params)
        datetime_predicate, datetime_params = (
            BaseQueryBuilder.bounded_datetime_exclusion_sql(
                self.filters,
                column="start_time",
                param_prefix="span_id_time_exclusion",
            )
        )
        self.params.update(datetime_params)
        filter_fragment = f"AND {extra_where}" if extra_where else ""
        datetime_fragment = (
            f"\n          AND {datetime_predicate}" if datetime_predicate else ""
        )

        pv_fragment = ""
        if self.project_version_id:
            pv_fragment = "AND project_version_id = %(project_version_id)s"
            self.params["project_version_id"] = self.project_version_id

        order_fragment = ""
        limit_fragment = ""
        if limit is not None:
            order_fragment = "ORDER BY start_time DESC, id DESC"
            limit_fragment = "LIMIT %(id_limit)s"
            self.params["id_limit"] = int(limit)

        if observation_types:
            self.params["otypes"] = observation_types
            filter_fragment += " AND observation_type IN %(otypes)s"

        query = f"""
        SELECT {id_columns}
        FROM {self.TABLE}
        {self.project_where()}
          {time_where}{datetime_fragment}
          {pv_fragment}
          {filter_fragment}
        {order_fragment}
        LIMIT 1 BY {id_columns}
        {limit_fragment}
        """
        return filtered_window_statement(
            query,
            self.params,
            self.filters,
            ("start_date", "end_date", "created_at_floor", "created_at_ceiling"),
        )

    def build_content_query(
        self,
        span_ids: list[str],
        *,
        span_identities: list[tuple[str, str, str, Any]] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Fetch latest content for exact physical spans on the returned page."""
        identities = self._normalize_span_identities(span_identities)
        if identities is not None:
            span_ids = list(dict.fromkeys(span_id for _, _, span_id, _ in identities))
        if not span_ids or identities == ():
            return "", {}
        if "start_date" not in self.params or "end_date" not in self.params:
            start_date, end_date = self.parse_time_range(self.filters)
            self.params["start_date"] = start_date
            self.params["end_date"] = end_date
        params = {**self.params, "content_span_ids": tuple(span_ids)}
        trace_prewhere = ""
        project_prewhere = ""
        entity_where = ""
        if identities is not None:
            params["content_trace_ids"] = tuple(
                dict.fromkeys(trace_id for _, trace_id, _, _ in identities)
            )
            params["content_project_ids"] = tuple(
                dict.fromkeys(project_id for project_id, _, _, _ in identities)
            )
            params["content_span_dates"] = tuple(
                dict.fromkeys(start_time.date() for _, _, _, start_time in identities)
            )
            params["content_span_identities"] = tuple(
                (
                    project_id,
                    trace_id,
                    span_id,
                    _unix_microseconds(start_time),
                )
                for project_id, trace_id, span_id, start_time in identities
            )
            trace_prewhere = "AND trace_id IN %(content_trace_ids)s"
            project_prewhere = "AND project_id IN %(content_project_ids)s"
            entity_where = (
                "AND toDate(start_time) IN %(content_span_dates)s "
                "AND (toString(project_id), trace_id, id, "
                "toUnixTimestamp64Micro(start_time)) "
                "IN %(content_span_identities)s"
            )
        query = f"""
        SELECT project_id, trace_id, id, start_time, input, output,
               attributes_extra,
               attrs_string, attrs_number, attrs_bool
        FROM (
            SELECT project_id, trace_id, id, start_time, input, output,
                   attributes_extra,
                   span_attr_str AS attrs_string,
                   span_attr_num AS attrs_number,
                   span_attr_bool AS attrs_bool,
                   _peerdb_is_deleted AS latest_is_deleted
            FROM {self.TABLE}
            PREWHERE id IN %(content_span_ids)s
              {trace_prewhere}
              {project_prewhere}
            WHERE {self.project_filter_sql()}
              {entity_where}
              AND start_time >= %(start_date)s - INTERVAL 1 DAY
              AND start_time < %(end_date)s + INTERVAL 1 DAY
            ORDER BY _peerdb_version DESC
            LIMIT 1 BY project_id, trace_id, id, start_time
        )
        WHERE latest_is_deleted = 0
        """
        return query, params

    def build_count_query(self) -> tuple[str, dict[str, Any]]:
        """Build a count query for total matching spans.

        PERF: uses ``count()`` rather than ``uniqExact(id)``. ``uniqExact`` built
        an exact hash set of every matching span id (tens of millions of 16-char
        strings) — hundreds of MB to GBs of unbounded memory that OOM-crashed the
        server on large windows. ``count()`` reads only the filter columns and
        needs O(1) memory. The pagination total is a display value; the only
        difference is that a transient un-merged ReplacingMergeTree duplicate is
        counted once extra, which is immaterial and self-heals on the next merge
        (and matches the list, which no longer de-dups via ``LIMIT 1 BY id``).
        """
        if error_code := self.bounded_filter_degraded_error_code():
            raise ValueError(f"unsafe legacy filtered span count blocked: {error_code}")
        fb = self._FILTER_BUILDER_CLS(
            eval_count_mode=self.eval_count_mode,
            table=self.TABLE,
            query_mode=self._FILTER_BUILDER_CLS.QUERY_MODE_SPAN,
            annotation_label_ids=self.annotation_label_ids,
            project_id=self.project_id,
            project_ids=self.project_ids,
        )
        extra_where, extra_params = fb.translate(self.filters)
        params = dict(self.params)
        params.update(extra_params)
        datetime_predicate, datetime_params = (
            BaseQueryBuilder.bounded_datetime_exclusion_sql(
                self.filters,
                column="start_time",
                param_prefix="span_count_time_exclusion",
            )
        )
        params.update(datetime_params)

        filter_fragment = f"AND {extra_where}" if extra_where else ""
        datetime_fragment = (
            f"\n                      AND {datetime_predicate}"
            if datetime_predicate
            else ""
        )
        datetime_outer_fragment = (
            f"\n          AND {datetime_predicate}" if datetime_predicate else ""
        )

        end_user_fragment = ""
        if self.end_user_id:
            end_user_fragment = "AND end_user_id = %(end_user_id)s"
            params["end_user_id"] = self.end_user_id

        pv_fragment = ""
        if self.project_version_id:
            pv_fragment = "AND project_version_id = %(project_version_id)s"
            params["project_version_id"] = self.project_version_id

        # P3b step1.5 id-remap resolution (DESIGN §3 / id_remap_sql): MUST mirror
        # `build()` exactly — resolve `end_user_id` new→old and count on the
        # resolved id, else a straddler's count splits from the list and
        # has_more/pagination lies. Non-user predicates stay on the bare inner
        # scan; pre-flip a byte-identical no-op (gate B). Gated on
        # `self.end_user_id` like `build()`.
        if self.end_user_id:
            remap_join = remap_left_join("rs.end_user_id", "end_user_id_remap")
            resolved_eu = resolved_id_expr("rs.end_user_id")
            query = f"""
            SELECT count() AS total
            FROM (
                SELECT rs.id AS id, {resolved_eu} AS resolved_end_user_id
                FROM (
                    SELECT id, end_user_id
                    FROM {self.TABLE}
                    {self.project_where()}
                      {self._NORMAL_TIME_WHERE}{datetime_fragment}
                      {pv_fragment}
                      {filter_fragment}
                ) AS rs
                {remap_join}
            )
            WHERE resolved_end_user_id = %(end_user_id)s
            """
            return filtered_window_statement(query, params, self.filters)

        query = f"""
        SELECT count() AS total
        FROM {self.TABLE}
        {self.project_where()}
          {self._NORMAL_TIME_WHERE}{datetime_outer_fragment}
          {end_user_fragment}
          {pv_fragment}
          {filter_fragment}
        """
        return filtered_window_statement(query, params, self.filters)

    # ------------------------------------------------------------------
    # Phase 2: Eval scores for a set of span IDs
    # ------------------------------------------------------------------

    def build_eval_query(
        self,
        span_ids: list[str],
        created_after: Any = None,
        *,
        span_entities: list[tuple[str, str]] | None = None,
        count_mode: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Build the Phase-2 eval-scores query for a page of span IDs.

        Args:
            created_after: Optional datetime lower bound for partition pruning.
                The eval table is ``PARTITION BY toYYYYMM(created_at)``; without
                a ``created_at`` predicate the span-id probe touches EVERY
                monthly partition. An eval row cannot be created before its span
                row exists, so bounding by the page's oldest ``created_at``
                (minus a 7-day safety margin) prunes to the relevant partitions
                — measured 55x fewer rows read at 10M eval rows.
        """
        entities = self._normalize_span_entities(span_entities)
        if entities is not None:
            span_ids = list(dict.fromkeys(span_id for _, span_id in entities))
        if not span_ids or not self.eval_config_ids or entities == ():
            return "", {}

        params: dict[str, Any] = {
            "span_ids": tuple(span_ids),
            "eval_config_ids": tuple(self.eval_config_ids),
        }
        created_fragment = ""
        if created_after is not None:
            params["evals_created_after"] = created_after
            created_fragment = (
                "AND created_at >= %(evals_created_after)s - INTERVAL 7 DAY"
            )

        trace_select = ""
        trace_inner_select = ""
        trace_group = ""
        entity_fragment = ""
        if entities is not None:
            params["eval_trace_ids"] = tuple(
                dict.fromkeys(trace_id for trace_id, _ in entities)
            )
            params["eval_span_entities"] = entities
            trace_select = "toString(trace_id) AS trace_id,"
            trace_inner_select = "trace_id,"
            trace_group = "trace_id,"
            entity_fragment = """
              AND NOT isNull(trace_id)
              AND toString(trace_id) IN %(eval_trace_ids)s
              AND (toString(trace_id), observation_span_id) IN %(eval_span_entities)s
            """

        eval_table, _ = self._EVAL_LOGGER_SOURCE(include_cdc_tombstone_guard=True)
        eval_version_col = eval_logger_version_column(eval_table)
        if eval_table.endswith("_v2"):
            status_projection = "'completed' AS status"
            skipped_reason_projection = (
                "CAST(NULL AS Nullable(String)) AS skipped_reason"
            )
        else:
            status_projection = "status"
            skipped_reason_projection = "skipped_reason"
        live_columns = eval_logger_live_state_columns(eval_table)
        live_projection = ",\n                ".join(
            f"{column} AS latest_state_{index}"
            for index, column in enumerate(live_columns)
        )
        live_predicate = " AND ".join(
            (
                f"latest_state_{index} = 0"
                if column != "deleted"
                else f"(latest_state_{index} = 0 OR latest_state_{index} IS NULL)"
            )
            for index, column in enumerate(live_columns)
        )

        # Aggregates are computed only over *completed*, non-errored rows so a
        # non-terminal (pending/running) or skipped row never skews a score or
        # masquerades as a real value. The per-status counts let the pivot pick
        # one cell state per (span, config) by the precedence
        # completed > errored > skipped > running > pending.
        # ``success_count`` excludes the non-terminal / skipped / errored
        # states via ``status NOT IN (...)``: a bare ``error = 0`` guard also
        # matches pending/running/skipped rows (they carry ``error = 0`` and a
        # NULL output), which would collapse the pivot's "is there a real
        # score?" test. A NOT-IN (rather than ``status = 'completed'``) keeps
        # legacy rows whose mirrored ``status`` is empty/NULL counted as
        # completed, so historical scores don't blank out.
        # ``str_lists`` keeps every completed ``output_str_list`` so the pivot
        # can compute per-choice percentages for CHOICES evals (column shape:
        # ``{config_id}**{choice}``).
        # ``output_str`` is Nullable(String); ClickHouse 3-valued logic makes
        # ``NULL != 'ERROR'`` NULL (not TRUE), so use ``ifNull(...)`` to keep
        # the comparison NULL-safe.
        count_projection = ""
        count_inner_projection = ""
        if count_mode:
            # Only the Observe span list opts into exact tile counts.  The
            # non-Observe list continues to use its percentage pivot below.
            count_projection = """
            , countIf(
                if(isNull(output_bool), output_float >= 0.5, output_bool = 1) AND error = 0 AND ifNull(output_str, '') != 'ERROR' AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored')
            ) AS pass_count
            , countIf(
                if(isNull(output_bool), output_float < 0.5, output_bool = 0) AND error = 0 AND ifNull(output_str, '') != 'ERROR' AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored')
            ) AS fail_count
            , argMax(target_type, created_at) AS target_type
            """
            count_inner_projection = (
                ",\n                id,\n                created_at,"
                "\n                target_type"
            )

        collapsed = f"""(
            SELECT
                {trace_inner_select}
                observation_span_id,
                custom_eval_config_id,
                output_float,
                output_bool,
                output_str,
                output_str_list,
                error,
                {status_projection},
                {skipped_reason_projection},
                {live_projection}{count_inner_projection}
            FROM {eval_table}
            WHERE observation_span_id IN %(span_ids)s
              {entity_fragment}
              AND custom_eval_config_id IN %(eval_config_ids)s
              {created_fragment}
            ORDER BY {eval_version_col} DESC
            LIMIT 1 BY id
        )"""
        if count_mode:
            # A tile shows the span's newest completed result, the row the
            # trace-detail rollup shows for that span.
            eval_source = latest_completed_eval_rows(
                collapsed,
                live_predicate,
                f"{trace_group}observation_span_id, custom_eval_config_id",
            )
        else:
            eval_source = f"""{collapsed}
        WHERE {live_predicate}"""

        query = f"""
        SELECT
            {trace_select}
            observation_span_id,
            toString(custom_eval_config_id) AS eval_config_id,
            -- ifNotFinite(, NULL): avgIf over an all-NULL group returns NaN, which
            -- json.dumps(allow_nan=False) rejects. NULL serializes as null.
            ifNotFinite(avgIf(
                output_float,
                error = 0 AND ifNull(output_str, '') != 'ERROR' AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored')
            ), NULL) AS avg_score,
            ifNotFinite(avgIf(
                CASE WHEN output_bool = 1 THEN 100.0 ELSE 0.0 END,
                error = 0 AND ifNull(output_str, '') != 'ERROR' AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored')
            ), NULL) AS pass_rate,
            countIf(
                error = 0 AND ifNull(output_str, '') != 'ERROR' AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored')
            ) AS success_count,
            countIf(
                error = 1 OR ifNull(output_str, '') = 'ERROR' OR status = 'errored'
            ) AS error_count,
            countIf(status = 'skipped') AS skipped_count,
            countIf(status = 'running') AS running_count,
            countIf(status = 'pending') AS pending_count,
            anyIf(skipped_reason, status = 'skipped') AS skipped_reason,
            count() AS eval_count,
            groupArrayIf(
                {count_mode_choice_array() if count_mode else "output_str_list"},
                error = 0 AND ifNull(output_str, '') != 'ERROR' AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored')
            ) AS str_lists
            {count_projection}
        -- Candidate-scoped latest replay. Live/tombstone predicates are
        -- intentionally outside LIMIT 1 BY id so a newest deletion marker
        -- cannot resurrect an older score.
        FROM {eval_source}
        GROUP BY {trace_group}observation_span_id, custom_eval_config_id
        SETTINGS max_bytes_before_external_group_by = 1073741824, max_bytes_before_external_sort = 1073741824
        """
        return query, params

    # ------------------------------------------------------------------
    # Phase 3: Annotations for a set of span IDs
    # ------------------------------------------------------------------

    def build_annotation_query(
        self,
        span_ids: list[str],
        created_after: Any = None,
        *,
        span_entities: list[tuple[str, str]] | None = None,
        by_project: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Build the Phase-3 annotation query for a page of span IDs.

        Args:
            created_after: Optional datetime lower bound — same partition-prune
                rationale as ``build_eval_query`` (``model_hub_score`` is also
                ``PARTITION BY toYYYYMM(created_at)``; a score row cannot
                pre-date its span row).
            by_project: Also group by and return ``tracer_project_id`` so an
                organization-scoped page can attribute each score to its own
                project's copy of a trace/span id held by several projects.
        """
        entities = self._normalize_span_entities(span_entities)
        if entities is not None:
            span_ids = list(dict.fromkeys(span_id for _, span_id in entities))
        if not span_ids or not self.annotation_label_ids or entities == ():
            return "", {}

        params: dict[str, Any] = {
            "span_ids": tuple(span_ids),
            "label_ids": tuple(self.annotation_label_ids),
        }
        created_fragment = ""
        if created_after is not None:
            params["anns_created_after"] = created_after
            created_fragment = (
                "AND created_at >= %(anns_created_after)s - INTERVAL 7 DAY"
            )

        trace_select = ""
        trace_inner_select = ""
        trace_group = ""
        entity_fragment = ""
        if entities is not None:
            params["annotation_trace_ids"] = tuple(
                dict.fromkeys(trace_id for trace_id, _ in entities)
            )
            params["annotation_span_entities"] = entities
            trace_select = "toString(trace_id) AS trace_id,"
            trace_inner_select = "trace_id,"
            trace_group = "trace_id,"
            entity_fragment = """
              AND NOT isNull(trace_id)
              AND toString(trace_id) IN %(annotation_trace_ids)s
              AND (toString(trace_id), observation_span_id) IN %(annotation_span_entities)s
            """
        project_select = project_inner_select = project_group = ""
        if by_project:
            project_inner_select = (
                f"{nullable_score_project_expr('tracer_project_id')} AS score_project, "
            )
            project_select = "toString(score_project) AS tracer_project_id, "
            project_group = "score_project, "

        # Candidate-scoped latest replay. Deletion predicates remain outside
        # LIMIT 1 BY id so an unmerged tombstone cannot resurrect an old score.
        query = f"""
        SELECT
            {project_select}{trace_select}
            observation_span_id,
            toString(label_id) AS label_id,
            anyLast(value) AS value
        FROM (
            SELECT {project_inner_select}{trace_inner_select} observation_span_id, label_id, value,
                   _peerdb_is_deleted AS latest_cdc_deleted,
                   deleted AS latest_soft_deleted
            FROM {self.ANNOTATION_TABLE}
            WHERE observation_span_id IN %(span_ids)s
              {entity_fragment}
              AND label_id IN %(label_ids)s
              {created_fragment}
            ORDER BY _peerdb_version DESC
            LIMIT 1 BY id
        )
        WHERE latest_cdc_deleted = 0
          AND latest_soft_deleted = false
        GROUP BY {project_group}{trace_group}observation_span_id, label_id
        """
        return query, params

    # ------------------------------------------------------------------
    # Result merging
    # ------------------------------------------------------------------

    @staticmethod
    def pivot_eval_results(
        eval_rows: list[dict],
        *,
        key_by_trace: bool = False,
        count_mode: bool = False,
        output_types: dict[str, str | None] | None = None,
        declared_choices: dict[str, list[str]] | None = None,
    ) -> dict[Any, dict[str, Any]]:
        """Pivot eval query results into a nested dict keyed by span_id.

        Returns:
            ``{span_id: {eval_config_id: cell_value}}``. The value is a number
            for completed evals, ``{"error": True}`` when all rows errored, or a
            ``{"status": "skipped"|"running"|"pending"}`` marker (with
            ``skipped_reason`` when skipped) when the (span, config) pair has no
            completed result yet. For CHOICES evals (non-empty ``str_lists``) the
            value is a ``{choice: pct}`` dict the caller spreads into
            ``{config_id}**{choice}`` keys.
        """
        import json as _json

        result: dict[Any, dict[str, Any]] = {}
        output_types = output_types or {}
        declared_choices = declared_choices or {}
        for row in eval_rows:
            span_id = str(row.get("observation_span_id", ""))
            trace_id = str(row.get("trace_id") or "")
            if key_by_trace and (not trace_id or not span_id):
                # A bare OTel span ID cannot prove ownership. Exact-identity
                # callers intentionally exclude legacy rows lacking trace_id.
                continue
            span_key: Any = (trace_id, span_id) if key_by_trace else span_id
            config_id = str(row.get("eval_config_id", ""))
            avg_score = row.get("avg_score")
            pass_rate = row.get("pass_rate")
            success_count = row.get("success_count", 0) or 0
            error_count = row.get("error_count", 0) or 0
            str_lists = row.get("str_lists") or []

            # All rows errored — surface an explicit error marker so the
            # UI can render an error state (distinct from "no eval run").
            if success_count == 0 and error_count > 0:
                result.setdefault(span_key, {})[config_id] = {"error": True}
                continue

            if count_mode:
                output_type = (
                    (output_types.get(config_id) or "")
                    .replace("/", "_")
                    .replace(" ", "_")
                    .upper()
                )
                if success_count == 0:
                    marker = non_terminal_eval_marker(row)
                    if marker is not None:
                        result.setdefault(span_key, {})[config_id] = marker
                    continue

                if output_type == "PASS_FAIL":
                    result.setdefault(span_key, {})[config_id] = {
                        "pass": row.get("pass_count", 0) or 0,
                        "fail": row.get("fail_count", 0) or 0,
                    }
                    continue

                if output_type == "CHOICES":
                    counts = {
                        str(choice): 0
                        for choice in declared_choices.get(config_id, [])
                        if choice not in (None, "")
                    }
                    for sl in str_lists:
                        if isinstance(sl, str) and sl.startswith("["):
                            try:
                                sl = _json.loads(sl)
                            except _json.JSONDecodeError:
                                sl = []
                        if not isinstance(sl, list):
                            continue
                        for choice in {
                            str(value) for value in sl if value not in (None, "")
                        }:
                            counts[choice] = counts.get(choice, 0) + 1
                    result.setdefault(span_key, {})[config_id] = counts
                    continue

                if (
                    isinstance(avg_score, (int, float))
                    and not isinstance(avg_score, bool)
                    and math.isfinite(avg_score)
                ):
                    result.setdefault(span_key, {})[config_id] = round(
                        avg_score * 100, 2
                    )
                else:
                    result.setdefault(span_key, {})[config_id] = None
                continue

            # CHOICES eval: compute per-choice percentage across all
            # non-errored eval rows for this (span, config) pair.
            #
            # ClickHouse stores ``output_str_list`` as ``String DEFAULT '[]'``,
            # so non-CHOICES evals (Pass/Fail, score) come back as the string
            # ``'[]'`` — truthy, slipping past the ``if not sl`` guard. Only
            # treat entries with actual choice values as CHOICES data; empty
            # inner lists must fall through to ``avg_score``/``pass_rate``.
            parsed = []
            for sl in str_lists:
                if not sl:
                    continue
                if isinstance(sl, list):
                    if sl:
                        parsed.append([str(x) for x in sl])
                elif isinstance(sl, str) and sl.startswith("["):
                    try:
                        p = _json.loads(sl)
                        if isinstance(p, list) and p:
                            parsed.append([str(x) for x in p])
                    except _json.JSONDecodeError:
                        continue
            if parsed:
                total = len(parsed)
                counts: dict[str, int] = {}
                for lst in parsed:
                    for choice in set(lst):
                        counts[choice] = counts.get(choice, 0) + 1
                per_choice = {k: round(100.0 * v / total, 2) for k, v in counts.items()}
                result.setdefault(span_key, {})[config_id] = per_choice
                continue

            # Determine the score value matching PG format
            if avg_score is not None and avg_score != 0:
                score = round(avg_score * 100, 2)
            elif pass_rate is not None:
                score = round(pass_rate, 2)
            else:
                score = None

            # No completed score: surface a non-terminal / skipped lifecycle
            # marker (skipped > running > pending) so the cell renders a
            # loading/pending/skipped state instead of a misleading blank.
            if score is None:
                result.setdefault(span_key, {})[config_id] = non_terminal_eval_marker(
                    row
                )
            else:
                result.setdefault(span_key, {})[config_id] = score

        return result

    @staticmethod
    def pivot_annotation_results(
        annotation_rows: list[dict],
        label_types: dict[str, str] | None = None,
        *,
        key_by_trace: bool = False,
    ) -> dict[Any, dict[str, Any]]:
        """Pivot annotation query results into a nested dict keyed by span_id.

        Args:
            annotation_rows: Rows from the Phase-3 query.
            label_types: Optional mapping of label_id -> annotation type
                (NUMERIC, STAR, THUMBS_UP_DOWN, CATEGORICAL).

        Returns:
            ``{span_id: {label_id: annotation_value}}``.
        """
        import json

        label_types = label_types or {}
        result: dict[Any, dict[str, Any]] = {}
        for row in annotation_rows:
            span_id = str(row.get("observation_span_id", ""))
            trace_id = str(row.get("trace_id") or "")
            if key_by_trace and (not trace_id or not span_id):
                continue
            span_key: Any = (trace_id, span_id) if key_by_trace else span_id
            label_id = str(row.get("label_id", ""))
            label_type = label_types.get(label_id, "").lower()

            raw_val = row.get("value", "{}")
            if isinstance(raw_val, str):
                try:
                    val = json.loads(raw_val)
                except (json.JSONDecodeError, TypeError):
                    val = {}
            else:
                val = raw_val if isinstance(raw_val, dict) else {}

            if label_type in ("numeric", "star"):
                value_key = "value" if label_type == "numeric" else "rating"
                value = val.get(value_key) if isinstance(val, dict) else val
            elif label_type == "thumbs_up_down":
                thumb_val = val.get("value") if isinstance(val, dict) else val
                value = thumb_val in (True, "up", 1, "true")
            elif label_type == "categorical":
                value = val.get("selected", []) if isinstance(val, dict) else val
            elif label_type == "text":
                value = val.get("text", val) if isinstance(val, dict) else val
            else:
                value = val

            result.setdefault(span_key, {})[label_id] = value

        return result

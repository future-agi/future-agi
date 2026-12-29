"""
Session List Query Builder for ClickHouse.

Replaces the ``list_sessions()`` method in ``tracer.views.trace_session``
with a ClickHouse query that groups the denormalized ``spans`` table by
``trace_session_id``.

Because the ``spans`` table denormalizes trace context (including session
ID) into every span row, we can compute per-session aggregates in a single
``GROUP BY`` without JOINs.
"""

import re
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from django.conf import settings

from tracer.services.clickhouse.eval_logger_table import (
    eval_logger_live_state_columns,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.base import (
    NIL_UUID,
    BaseQueryBuilder,
    _unix_microseconds,
)
from tracer.services.clickhouse.query_builders.filter_seed_witness import (
    MAX_WITNESS_SLACK_HOURS,
    witness_envelope_sql,
)
from tracer.services.clickhouse.query_builders.filters import (
    BooleanMetaFilterShapeError,
    ClickHouseFilterBuilder,
    SkillEvidenceWindow,
    boolean_meta_presence_condition,
    build_annotation_value_predicate,
    build_numeric_filter_predicate,
    is_skill_filter,
    parse_boolean_meta_filter,
    resolve_boolean_meta_value,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _attribute_plan,
    partition_span_filter_plans,
)
from tracer.services.clickhouse.query_builders.session_filters import (
    SESSION_ID_FILTER_COLS,
    build_session_id_filter_clause,
)
from tracer.services.clickhouse.query_builders.trace_usage import (
    capture_coverage_from_counts,
    deterministic_sum_sql,
    source_summary_sql,
    usage_aggregate_sql,
    usage_coverage_sql,
)
from tracer.services.clickhouse.v2.id_remap_sql import (
    bounded_survivor_map_subquery,
    remap_left_join,
    resolved_id_expr,
    survivor_map_subquery,
)
from tracer.utils.score_filter import SCORE_FILTER_TYPE

_SESSION_FILTER_ANCHOR_SENTINEL = 64
_SESSION_FILTER_ANCHOR_TIMEOUT_MS = 900
_SESSION_FILTER_ANCHOR_STRATA = 4
_SESSION_FILTER_ANCHOR_MAX_BYTES = 192 * 1024 * 1024
_USER_DETAIL_FILTER_TIMEOUT_MS = 9_500
# The seed's witness subquery sits two levels in; its envelope lines up with
# the ``PREWHERE`` of that subquery, not with the seed's own block.
_SEED_WITNESS_ENVELOPE_INDENT = " " * 22
# The binding a raised candidate slice floor moves. ``_candidate_session_ctes``
# reads it under the ROOT scan only, ``build_candidate_cursor_page_query``
# binds a raised floor into it, and ``candidate_slice_narrows_root_scan``
# asks the rendered statement whether it is referenced at all. One name, so
# the binder, the predicate and the tests cannot drift apart.
CANDIDATE_ROOT_SCAN_FLOOR_PARAM = "candidate_root_scan_start_us"


class ResolvedSpanSource(Enum):
    """Internal compiler relations, never parsed from request data.

    SamplingQuery owns this CTE: it supplies live winners with remaps resolved,
    as of the arrival cutoff for a closed snapshot. A table name alone does
    not establish that contract; ordinary TABLE overrides still require FINAL.
    """

    SAMPLING = "sampling_source"


class SessionListQueryBuilder(BaseQueryBuilder):
    """Build queries for the paginated session list view.

    Computes per-session aggregates:
    - ``min(start_time)`` -- session start
    - ``max(end_time)`` -- session end
    - ``sum(cost)`` -- total cost
    - ``sum(total_tokens)`` -- total tokens
    - ``uniqExact(trace_id)`` -- exact number of traces
    - ``argMin(input, start_time)`` -- first user message
    - ``argMax(input, start_time)`` -- last user message

    Args:
        project_id: Project UUID string.
        page_number: Zero-based page index.
        page_size: Number of sessions per page.
        filters: Frontend filter list.
        sort_params: Frontend sort specification list.
        user_id: Optional end-user ID to restrict sessions.
    """

    TABLE = "spans"
    # The v2 subclass swaps this for the CH25-aware compiler.  Keeping the
    # compiler behind a class attribute also lets the bounded session selector
    # compile candidate-scoped residual predicates without leaking v1 column
    # names into a v2-only deployment.
    _FILTER_BUILDER_CLS = ClickHouseFilterBuilder
    _COST_ATTRIBUTE_MAP = "span_attr_str"
    # The CDC mirror has no materialized content length; CH25 overrides this.
    _INPUT_LENGTH_SQL = "lengthUTF8(input)"
    # A numeric zero from an unpriced native request is a storage placeholder,
    # not a verified zero charge. Ignore non-additive parent summaries.
    _COST_AGGREGATE = (
        "if(countIf(span_attr_str['fi.cost.kind'] = 'unknown' AND "
        "span_attr_str['fi.usage.contribution'] != 'none') > 0, "
        "CAST(NULL, 'Nullable(Float64)'), " + deterministic_sum_sql("cost") + ")"
    )

    def project_where(self, table_alias: str = "") -> str:
        """CDC column vocabulary; the v2 SQL boundary rewrites the tombstone."""
        prefix = f"{table_alias}." if table_alias else ""
        return (
            f"WHERE {self.project_filter_sql(table_alias)} "
            f"AND {prefix}_peerdb_is_deleted = 0"
        )

    def _physical_identity_fields(self) -> tuple[tuple[str, str], ...]:
        """CDC ReplacingMergeTree key; start_time is mutable row state."""
        return (
            ("project_id", "project_id"),
            ("toDate(created_at)", "created_day"),
            ("trace_id", "trace_id"),
            ("id", "id"),
        )

    def _physical_group_by_sql(self) -> str:
        return ", ".join(
            expression for expression, _alias in self._physical_identity_fields()
        )

    def _physical_identity_select_sql(self) -> str:
        return ", ".join(
            expression if expression == alias else f"{expression} AS {alias}"
            for expression, alias in self._physical_identity_fields()
        )

    def _physical_identity_names_sql(self) -> str:
        return ", ".join(
            alias for _expression, alias in self._physical_identity_fields()
        )

    def _physical_time_bounds_sql(
        self,
        *,
        start_param: str = "start_date_us",
        end_param: str = "end_date_us",
    ) -> tuple[str, str]:
        return (
            f"fromUnixTimestamp64Micro(%({start_param})s, 'UTC')",
            f"fromUnixTimestamp64Micro(%({end_param})s, 'UTC')",
        )

    def _physical_time_scope_sql(
        self,
        *,
        enabled: bool = True,
        start_param: str = "start_date_us",
        end_param: str = "end_date_us",
    ) -> str:
        """Bound discovery; replay may prune only immutable key components."""
        if not enabled:
            return ""
        lower, upper = self._physical_time_bounds_sql(
            start_param=start_param, end_param=end_param
        )
        return (
            f"\n              AND toDate(start_time) BETWEEN toDate({lower}) AND toDate({upper})"
            f"\n              AND start_time >= {lower}"
            f"\n              AND start_time < {upper}"
        )

    def _replay_time_scope_sql(self, discovery_time_scope: str) -> str:
        # CDC corrections can move start_time outside discovery's window.
        # Replay stays bounded by project and the discovered full storage keys,
        # including created_day; only the winning row may be time-filtered.
        return ""

    def _latest_time_scope_sql(
        self,
        params: dict[str, Any],
        *,
        enabled: bool = True,
        param_prefix: str = "session_latest_time",
        start_param: str = "start_date_us",
        end_param: str = "end_date_us",
    ) -> str:
        """Apply the frozen native window/exclusions after version collapse."""
        clause = (
            f"\n              AND latest_start_time >= fromUnixTimestamp64Micro(%({start_param})s, 'UTC')"
            f"\n              AND latest_start_time < fromUnixTimestamp64Micro(%({end_param})s, 'UTC')"
            if enabled
            else ""
        )
        exclusion, exclusion_params = self.bounded_datetime_exclusion_sql(
            self.filters, column="latest_start_time", param_prefix=param_prefix
        )
        params.update(exclusion_params)
        if exclusion:
            clause += f"\n              AND {exclusion}"
        return clause

    def _is_default_date_only_shape(self) -> bool:
        return (
            not self.sort_params
            and self._bounded_sampling_rate is None
            and all(
                not self._is_non_native_filter(item)
                and (item.get("column_id") or item.get("columnId"))
                in {"created_at", "start_time"}
                for item in self.filters
            )
        )

    # Mapping from frontend sort column names to ClickHouse expressions
    SORT_FIELD_MAP: dict[str, str] = {
        "created_at": "session_start",
        "start_time": "session_start",
        "end_time": "session_end",
        "duration": "duration",
        "total_cost": "total_cost",
        "total_tokens": "total_tokens",
        "traces_count": "traces_count",
        "total_traces_count": "traces_count",
    }

    # Session-level filter columns that map to computed aggregates
    SESSION_FILTER_MAP: dict[str, str] = {
        "duration": "duration",
        "total_cost": "total_cost",
        "total_tokens": "total_tokens",
        "traces_count": "traces_count",
        "total_traces_count": "traces_count",
    }

    # A duration filter compares whole seconds, as the session graph does
    # (``session_duration``) and saved views expect: "equals 30" matches 30.4 s.
    # The selected ``duration`` keeps its fraction for display and sorting.
    _DURATION_FILTER_SQL = "dateDiff('second', min(start_time), max(end_time))"

    MESSAGE_FILTER_MAP: dict[str, str] = {
        "first_message": "first_message",
        "last_message": "last_message",
    }

    # Aggregate projections shared by build() and build_id_query() so a HAVING on
    # any of these aliases resolves in both (build_id_query returns only session_id
    # but still applies the same HAVING).
    _AGGREGATE_SELECT = (
        "min(start_time) AS session_start, "
        "max(end_time) AS session_end, "
        "dateDiff('millisecond', min(start_time), max(end_time)) / 1000.0 AS duration, "
        "max(session_usage_cost) AS total_cost, "
        "max(session_usage_tokens) AS total_tokens, "
        "uniqExact(trace_id) AS traces_count"
    )
    # Legacy eval sampling SQL (ResolvedSpanSource.SAMPLING) keeps whole-second
    # duration to preserve clean-dev compatibility (test_eval_sampling_legacy_golden.py).
    _SAMPLING_AGGREGATE_SELECT = (
        "min(start_time) AS session_start, "
        "max(end_time) AS session_end, "
        "dateDiff('second', min(start_time), max(end_time)) AS duration, "
        "max(session_usage_cost) AS total_cost, "
        "max(session_usage_tokens) AS total_tokens, "
        "uniqExact(trace_id) AS traces_count"
    )

    _CANDIDATE_SORT_FIELDS: dict[str, str] = {
        **SORT_FIELD_MAP,
        "session": "session_id",
        "session_id": "session_id",
        "trace_session_id": "session_id",
        "first_message": "first_message",
        "last_message": "last_message",
    }

    @classmethod
    def is_sortable_column(cls, column_id: str | None) -> bool:
        return column_id in cls._CANDIDATE_SORT_FIELDS

    def __init__(
        self,
        project_id: str | None = None,
        project_ids: list[str] | None = None,
        page_number: int = 0,
        page_size: int = 50,
        filters: list[dict] | None = None,
        sort_params: list[dict] | None = None,
        user_id: str | None = None,
        eval_config_ids: list[str] | None = None,
        annotation_label_ids: list[str] | None = None,
        annotation_label_ids_by_project: dict[str, list[str]] | None = None,
        eval_filter_metadata: dict[str, Any] | None = None,
        bounded_internal_scan: bool = False,
        bounded_sampling_salt: str | None = None,
        bounded_sampling_rate: float | None = None,
        resolved_source: ResolvedSpanSource | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id=project_id, project_ids=project_ids, **kwargs)
        if (
            resolved_source is not None
            and resolved_source is not ResolvedSpanSource.SAMPLING
        ):
            raise ValueError("Unsupported resolved span source")
        self._resolved_source = resolved_source
        if resolved_source is not None:
            self.TABLE = resolved_source.value
        self.page_number = page_number
        self.page_size = page_size
        self.filters = filters or []
        self.sort_params = sort_params or []
        self.user_id = user_id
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
        self._bounded_internal_scan = bool(bounded_internal_scan)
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
        self.start_date: datetime | None = None
        self.end_date: datetime | None = None
        # The default range is derived from ``utcnow``. Pin it once so the
        # bounded selector and every seed/classifier query use identical
        # half-open boundaries instead of drifting forward by microseconds.
        self._bounded_request_window = BaseQueryBuilder.parse_time_range(
            self._native_session_filters(), strict=True
        )
        request_start, request_end = self._bounded_request_window
        # ``clickhouse-driver`` renders bound datetimes at whole-second
        # precision.  An exact datetime filter is a one-microsecond half-open
        # window, so bind the authoritative bounds as epoch microseconds and
        # reconstruct DateTime64(6) in ClickHouse.
        self.params["start_date_us"] = _unix_microseconds(request_start)
        self.params["end_date_us"] = _unix_microseconds(request_end)

    def parse_time_range(
        self, filters: list[dict]
    ) -> tuple[datetime | None, datetime | None]:
        if filters is self.filters or filters == self.filters:
            return self._bounded_request_window
        return BaseQueryBuilder.parse_time_range(
            [item for item in filters if not self._is_non_native_filter(item)],
            strict=True,
        )

    @staticmethod
    def _is_raw_attribute_filter(item: dict[str, Any]) -> bool:
        config = item.get("filter_config") or item.get("filterConfig") or {}
        return (
            str(config.get("col_type") or config.get("colType") or "").upper()
            == "SPAN_ATTRIBUTE"
        )

    @staticmethod
    def _is_non_native_filter(item: dict[str, Any]) -> bool:
        config = item.get("filter_config") or item.get("filterConfig") or {}
        return str(config.get("col_type") or config.get("colType") or "").upper() in {
            "SPAN_ATTRIBUTE",
            "EVAL_METRIC",
            "ANNOTATION",
            "SKILL",
        }

    def _native_session_filters(self) -> list[dict[str, Any]]:
        """Keep explicit non-native sources out of name-based session routing."""
        return [item for item in self.filters if not self._is_non_native_filter(item)]

    # Session filters answered by the child-aware member usage roll-up.
    SESSION_USAGE_FILTER_COLUMNS = frozenset({"total_cost", "total_tokens"})

    @classmethod
    def filters_need_session_usage(cls, filters: list[dict[str, Any]]) -> bool:
        """True when a native filter reads the session's usage totals."""
        return any(
            not cls._is_non_native_filter(item)
            and (item.get("column_id") or item.get("columnId"))
            in cls.SESSION_USAGE_FILTER_COLUMNS
            for item in filters
        )

    @classmethod
    def bounded_datetime_exclusion_sql(
        cls,
        filters: list[dict],
        *,
        column: str = "start_time",
        param_prefix: str = "bounded_datetime",
    ) -> tuple[str, dict[str, Any]]:
        return BaseQueryBuilder.bounded_datetime_exclusion_sql(
            [item for item in filters if not cls._is_non_native_filter(item)],
            column=column,
            param_prefix=param_prefix,
        )

    @classmethod
    def _session_filter_columns(cls) -> set[str]:
        return {
            "created_at",
            "start_time",
            "end_time",
            *cls._SESSION_ID_FILTER_COLS,
            *cls._ENDUSER_ID_FILTER_COLS,
            *cls.SESSION_FILTER_MAP,
            *cls.MESSAGE_FILTER_MAP,
        }

    def _bounded_scalar_span_filters(self) -> list[dict[str, Any]]:
        """Return any-span predicates not handled as native session fields.

        Session identity, end-user membership, aggregate/message predicates and
        the request window are evaluated by the session CTEs.  Everything else
        (notably customer attributes such as ``final_status``) is compiled as a
        latest-state any-span predicate for a finite candidate-session batch.
        """
        session_columns = self._session_filter_columns()
        return [
            item
            for item in self.filters
            if self._is_non_native_filter(item)
            or (item.get("column_id") or item.get("columnId")) not in session_columns
        ]

    def _bounded_span_filter_parts(self):
        # Session-owned names must reach the attribute compiler explicitly;
        # the shared scalar dispatcher also has native-name shortcuts. Leave
        # ordinary plans and their deterministic indices unchanged.
        ordinary, raw_session_keys, relational_dates = [], [], []
        for item in self._bounded_scalar_span_filters():
            if (
                self._is_raw_attribute_filter(item)
                and (item.get("column_id") or item.get("columnId"))
                in self._session_filter_columns()
            ):
                raw_session_keys.append(item)
            elif self._is_non_native_filter(item) and (
                item.get("column_id") or item.get("columnId")
            ) in {"created_at", "start_time"}:
                # The shared partitioner still recognizes date names first.
                # Explicit relational dates belong to the residual compiler.
                relational_dates.append(item)
            else:
                ordinary.append(item)
        project_scope = self.project_ids or self.project_id
        plans, residual = partition_span_filter_plans(
            ordinary,
            group_attribute_nulls=True,
            project_ids=project_scope,
        )
        for item in raw_session_keys:
            plans.append(
                _attribute_plan(
                    item,
                    index=len(plans),
                    scope="span",
                    group_nulls=True,
                    project_ids=project_scope,
                )
            )
        return plans, [*residual, *relational_dates]

    @staticmethod
    def _bounded_has_eval_values(
        residual_filters: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> tuple[bool, ...]:
        """Parse the one relational filter supported by the session classifier.

        ``has_eval`` cannot safely narrow the raw session seed: absence has no
        positive row witness.  It *can* be evaluated exactly after the seed has
        produced a finite session batch, because those sessions imply a finite
        set of tenant/window-scoped root trace IDs.  Keep this parser deliberately
        strict so malformed or newly introduced relational shapes fail closed.

        The *operator* gate is deliberately narrower than the published boolean
        vocabulary: only a literal ``equals`` is admitted here, because the
        presence operators have no finite latest-state compiler on this lane.
        The *value* half is not this builder's to own, so it is resolved by
        :func:`resolve_boolean_meta_value`, the one rule the list, graph and
        dashboard compilers already reach.  The operator is passed as the
        literal this gate just proved, so the shared rule cannot widen what
        this lane accepts.
        """

        values: list[bool] = []
        missing = object()
        for item in residual_filters:
            if not isinstance(item, dict):
                raise ValueError("invalid relational session filter")
            column_id = item.get("column_id") or item.get("columnId")
            if column_id != "has_eval":
                raise ValueError("unsupported relational session filter")
            config = item.get("filter_config") or item.get("filterConfig")
            if not isinstance(config, dict):
                raise ValueError("invalid has_eval session filter")
            filter_type = config.get("filter_type") or config.get("filterType")
            filter_op = config.get("filter_op") or config.get("filterOp")
            if str(filter_type or "").lower() != "boolean" or filter_op != "equals":
                raise ValueError("invalid has_eval session filter")
            raw_value = config.get("filter_value", config.get("filterValue", missing))
            try:
                value = resolve_boolean_meta_value("has_eval", raw_value, "equals")
            except BooleanMetaFilterShapeError as exc:
                raise ValueError("invalid has_eval session filter") from exc
            values.append(value)
        return tuple(values)

    @classmethod
    def _bounded_relational_filter_groups(
        cls,
        residual_filters: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Split the legacy ``has_eval`` lane from other relational leaves.

        ``has_eval`` already has a purpose-built finite latest-state compiler
        whose SQL contract is pinned by the session-list tests.  Annotation,
        annotator, ``has_annotation`` and eval-value leaves share the canonical
        trace relational compiler, but are applied only after a finite session
        batch has yielded its trace IDs.
        """

        has_eval_filters: list[dict[str, Any]] = []
        generic_filters: list[dict[str, Any]] = []
        for item in residual_filters:
            if not isinstance(item, dict):
                raise ValueError("invalid relational session filter")
            column_id = item.get("column_id") or item.get("columnId")
            if column_id == "has_eval" and not cls._is_non_native_filter(item):
                has_eval_filters.append(item)
            else:
                generic_filters.append(item)
        return has_eval_filters, generic_filters

    def _validate_bounded_relational_filters(
        self,
        residual_filters: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Validate relational leaves without issuing a ClickHouse read.

        Organization-wide session pages are accepted only when every
        ``has_annotation`` branch has an authoritative project-local label set.
        The membership compiler below keeps every other relational leaf inside
        a finite per-project branch, so tenant-local trace ids never cross-match.
        """

        has_eval_filters, generic_filters = self._bounded_relational_filter_groups(
            residual_filters
        )
        self._bounded_has_eval_values(has_eval_filters)

        allowed_keys = {"annotator", "has_annotation", "my_annotations"}
        allowed_types = {"ANNOTATION", "EVAL_METRIC", "SKILL"}
        for item in generic_filters:
            column_id = item.get("column_id") or item.get("columnId")
            config = item.get("filter_config") or item.get("filterConfig")
            if not column_id or not isinstance(config, dict):
                raise ValueError("invalid relational session filter")
            column_type = str(
                config.get("col_type") or config.get("colType") or ""
            ).upper()
            if column_id not in allowed_keys and column_type not in allowed_types:
                raise ValueError("unsupported relational session filter")
            if column_id == "has_annotation" and column_type != "EVAL_METRIC":
                filter_op = config.get("filter_op") or config.get("filterOp")
                if boolean_meta_presence_condition(filter_op) is None:
                    parse_boolean_meta_filter(
                        "has_annotation",
                        config.get("filter_value", config.get("filterValue")),
                        filter_op,
                    )
                if self.project_ids is not None:
                    if self.annotation_label_ids_by_project is None:
                        raise ValueError(
                            "organization has_annotation requires per-project labels"
                        )
                    missing_projects = set(self.project_ids) - set(
                        self.annotation_label_ids_by_project
                    )
                    if missing_projects:
                        raise ValueError(
                            "missing annotation label scope for organization project"
                        )
        return has_eval_filters, generic_filters

    def _bounded_relational_membership_plan(
        self,
        relational_filters: list[dict[str, Any]],
        *,
        scope_to_request_window: bool,
        available_params: dict[str, Any],
    ) -> tuple[str, tuple[str, ...], dict[str, Any]]:
        """Compile exact trace predicates over a finite derived trace set.

        The shared trace filter compiler normally receives candidate trace IDs
        as a Python parameter.  Session classification starts from session IDs,
        so those trace IDs exist only inside ``resolved_root_sessions``.  This
        method replaces the compiler's trusted internal candidate placeholder
        with a CTE over that already-bounded relation.  Any relational leaf
        containing a table read but lacking that candidate guard is rejected;
        this prevents an accidental whole-project score/eval scan.
        """

        if not relational_filters:
            return "", (), {}
        candidate_param = "session_relational_trace_ids"
        candidate_placeholder = f"%({candidate_param})s"
        merged_params: dict[str, Any] = {}
        needs_candidate_cte = False
        needs_session_score_cte = False
        org_scope = self.project_ids is not None
        branch_projects = self.project_ids if org_scope else [self.project_id]

        # All SKILL groups must be witnessed by one trace in the session, and
        # all positive leaves of a group by one load within that trace.
        skill_items = [item for item in relational_filters if is_skill_filter(item)]
        filter_batches = [
            [item] for item in relational_filters if not is_skill_filter(item)
        ]
        window = None
        if skill_items:
            request_start, request_end = self._bounded_request_window
            assert request_start is not None and request_end is not None
            window = SkillEvidenceWindow.from_bounds(
                request_start, request_end, self.filters
            )
        if skill_items:
            filter_batches.append(skill_items)
        predicates_by_leaf: list[list[str]] = [[] for _ in filter_batches]

        for branch_index, branch_project_id in enumerate(branch_projects):
            if not branch_project_id:
                raise ValueError("relational session filter requires a project scope")
            branch_label_ids = self.annotation_label_ids
            branch_label_set_known = self._annotation_label_set_known
            if org_scope and self.annotation_label_ids_by_project is not None:
                if branch_project_id not in self.annotation_label_ids_by_project:
                    raise ValueError(
                        "missing annotation label scope for organization project"
                    )
                branch_label_ids = self.annotation_label_ids_by_project[
                    branch_project_id
                ]
                branch_label_set_known = True

            leaf_predicates: list[str] = []
            for leaf_index, batch in enumerate(filter_batches):
                item = batch[0]
                filter_builder = self._FILTER_BUILDER_CLS(
                    skill_window=window,
                    table=self.TABLE,
                    annotation_label_ids=branch_label_ids,
                    query_mode=self._FILTER_BUILDER_CLS.QUERY_MODE_TRACE,
                    project_id=branch_project_id,
                    # Roots already enforce the entity window. Every Score/
                    # eval read is candidate-guarded below; relation age is not
                    # entity age, and an older live latest value still counts.
                    score_date_scope=False,
                    span_date_scope=scope_to_request_window,
                    candidate_ids_param=candidate_param,
                    resolved_candidate_sessions_table="candidate_relational_session_traces",
                    strict_trace_project_correlation=(
                        org_scope
                        or (item.get("column_id") or item.get("columnId")) == "has_eval"
                    ),
                    trace_project_eval_config_ids=(
                        self.eval_config_ids
                        if self._eval_config_ids_known and not org_scope
                        else None
                    ),
                    annotation_label_set_known=branch_label_set_known,
                    eval_filter_metadata=(
                        self.eval_filter_metadata if not org_scope else None
                    ),
                )
                predicate, leaf_params = filter_builder.translate(batch)
                needs_session_score_cte |= (
                    "candidate_relational_session_traces" in predicate
                )
                if not predicate:
                    raise ValueError("relational session filter compiled no predicate")

                normalized_sql = f" {' '.join(predicate.upper().split())} "
                used_candidate_scope = candidate_placeholder in predicate
                if " FROM " in normalized_sql and not used_candidate_scope:
                    raise ValueError(
                        "relational session filter is missing finite candidate scope"
                    )
                if used_candidate_scope:
                    candidate_select = (
                        "(SELECT trace_id FROM candidate_relational_trace_ids)"
                    )
                    if org_scope:
                        candidate_select = (
                            "(SELECT trace_id FROM candidate_relational_trace_ids "
                            "WHERE project_id = toUUID(%(project_id)s))"
                        )
                    predicate = predicate.replace(
                        candidate_placeholder, candidate_select
                    )
                    needs_candidate_cte = True

                # Each leaf compiler starts its deterministic parameter counter
                # at one. Namespace branch-local values before combining leaves;
                # request window values intentionally remain shared.
                branch_sources = {
                    **available_params,
                    **leaf_params,
                    "project_id": branch_project_id,
                }
                for placeholder_name in sorted(
                    set(re.findall(r"%\(([A-Za-z_][A-Za-z0-9_]*)\)s", predicate))
                ):
                    if placeholder_name in leaf_params or (
                        org_scope and placeholder_name == "project_id"
                    ):
                        if org_scope:
                            namespaced_name = (
                                f"session_relational_{branch_index}_{leaf_index}_"
                                f"{placeholder_name}"
                            )
                        else:
                            namespaced_name = (
                                f"session_relational_{leaf_index}_{placeholder_name}"
                            )
                        predicate = predicate.replace(
                            f"%({placeholder_name})s", f"%({namespaced_name})s"
                        )
                        merged_params[namespaced_name] = branch_sources[
                            placeholder_name
                        ]
                    elif placeholder_name not in branch_sources:
                        raise AssertionError(
                            f"unbound session relational parameter {placeholder_name!r}"
                        )
                leaf_predicates.append(f"({predicate})")

            if org_scope:
                outer_project_param = (
                    f"session_relational_{branch_index}_outer_project_id"
                )
                merged_params[outer_project_param] = branch_project_id
            # Keep each leaf separate until session reduction. A different
            # trace in the same project/session may satisfy the next leaf.
            for leaf_index, predicate in enumerate(leaf_predicates):
                if org_scope:
                    predicate = (
                        "(project_id = "
                        f"toUUID(%({outer_project_param})s) AND ({predicate}))"
                    )
                predicates_by_leaf[leaf_index].append(predicate)

        ctes = ""
        if needs_candidate_cte:
            candidate_project_select = ""
            if org_scope:
                candidate_project_select = "project_id, "
            ctes = f""",
        candidate_relational_trace_ids AS (
            SELECT DISTINCT {candidate_project_select}toString(trace_id) AS trace_id
            FROM resolved_root_sessions
            WHERE notEmpty(toString(trace_id))
        )"""
        if needs_session_score_cte:
            # Inline session Scores carry no trace/span FK. Expand them only
            # over this page's live roots, retaining the project fence and all
            # old/new IDs in the same bounded survivor map used by the list.
            ctes += """,
        candidate_relational_session_traces AS (
            SELECT project_id, trace_id, session_id
            FROM resolved_root_sessions
            UNION DISTINCT
            SELECT roots.project_id, roots.trace_id, remap.any_id AS session_id
            FROM resolved_root_sessions AS roots
            INNER JOIN ts_survivor_map AS remap ON roots.session_id = remap.survivor_id
        )"""
        predicates = tuple(
            "(" + " OR ".join(branches) + ")" for branches in predicates_by_leaf
        )
        return ctes, predicates, merged_params

    def _bounded_eval_membership_ctes(
        self,
        *,
        has_eval_values: tuple[bool, ...],
        scope_to_request_window: bool,
    ) -> tuple[str, tuple[str, ...], dict[str, Any]]:
        """Return finite latest-eval CTEs and root-trace membership predicates.

        The only eval-table read is keyed by trace IDs derived from the already
        candidate-scoped ``resolved_root_sessions`` relation.  Latest state is
        collapsed by eval identity before the live predicate is applied, so a
        tombstone cannot resurrect an older eval.  The predicate is deliberately
        applied to root traces before session aggregation: this preserves the
        established session-list rule that a session matches ``has_eval=false``
        when it contains at least one root trace without an eval.
        """

        if not has_eval_values:
            return "", (), {}
        scoped_config_ids = (
            tuple(self.eval_config_ids) if self._eval_config_ids_known else None
        )
        if scoped_config_ids is None:
            from tracer.models.custom_eval_config import CustomEvalConfig

            project_ids = self.project_ids or (
                [self.project_id] if self.project_id else []
            )
            scoped_config_ids = tuple(
                str(config_id)
                for config_id in CustomEvalConfig.objects.filter(
                    project_id__in=project_ids,
                    deleted=False,
                ).values_list("id", flat=True)
            )
            # The builder is reused across every finite classifier batch in
            # one public session-page proof. Freeze the project-scoped lookup
            # after its first compilation so a 1,000-batch walk cannot issue
            # 1,000 identical PostgreSQL reads. Explicit empty remains a known
            # empty set and therefore never falls back again.
            self.eval_config_ids = list(scoped_config_ids)
            self._eval_config_ids_known = True
        eval_params: dict[str, Any] = {}
        if scoped_config_ids:
            eval_params["session_project_eval_config_ids"] = scoped_config_ids
            eval_project_scope = (
                "\n              AND eval_scan.custom_eval_config_id IN "
                "%(session_project_eval_config_ids)s"
            )
        else:
            # An explicit empty project config set is authoritative. Keep the
            # finite CTE shape so positive/negative predicates retain their
            # existing set semantics without reading unrelated eval rows.
            eval_project_scope = "\n              AND 0 = 1"
        eval_table, _ = eval_logger_source()
        eval_version = eval_logger_version_column(eval_table)
        eval_live_columns = eval_logger_live_state_columns(eval_table)
        _, eval_live_predicate = eval_logger_source(
            "latest_eval", include_cdc_tombstone_guard=True
        )
        live_projection = ",\n                ".join(
            f"eval_scan.{column}" for column in eval_live_columns
        )
        eval_date_scope = (
            "\n              AND eval_scan.created_at >= "
            "fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC') - INTERVAL 7 DAY"
            if scope_to_request_window
            else ""
        )
        ctes = f""",
        candidate_eval_trace_ids AS (
            SELECT DISTINCT trace_id
            FROM resolved_root_sessions
            WHERE isNotNull(trace_id)
        ),
        latest_candidate_evals AS (
            SELECT
                eval_scan.id,
                eval_scan.trace_id,
                {live_projection}
            FROM {eval_table} AS eval_scan
            PREWHERE eval_scan.trace_id IN (
                SELECT trace_id FROM candidate_eval_trace_ids
            ){eval_project_scope}{eval_date_scope}
            ORDER BY eval_scan.{eval_version} DESC
            LIMIT 1 BY eval_scan.id
        ),
        live_candidate_eval_trace_ids AS (
            SELECT DISTINCT toString(latest_eval.trace_id) AS trace_id
            FROM latest_candidate_evals AS latest_eval
            WHERE {eval_live_predicate}
              AND isNotNull(latest_eval.trace_id)
        )"""
        predicates = tuple(
            "trace_id "
            + ("IN" if value else "NOT IN")
            + " (SELECT trace_id FROM live_candidate_eval_trace_ids)"
            for value in has_eval_values
        )
        return ctes, predicates, eval_params

    @staticmethod
    def _bounded_root_witness_plan(plans: list[Any] | tuple[Any, ...]):
        """Choose the most selective safe any-span witness deterministically."""

        candidates = [
            (
                getattr(plan, "raw_witness_rank", None)
                if getattr(plan, "raw_witness_rank", None) is not None
                else 100,
                index,
                plan,
            )
            for index, plan in enumerate(plans)
            if getattr(plan, "raw_witness_predicate", None) is not None
        ]
        return min(candidates, default=(None, None, None))[-1]

    def bounded_filter_degraded_error_code(self) -> str | None:
        """Explain why the finite session bulk selector cannot represent a shape."""

        if self.sort_params:
            # Bulk selection has a fixed newest-session order.  An arbitrary UI
            # sort would require a global aggregate before a finite prefix can
            # be proven.
            return "unsupported_filter_modifiers"
        try:
            _, residual = self._bounded_span_filter_parts()
        except (TypeError, ValueError):
            return "unsupported_filter_shape"
        if residual:
            try:
                self._validate_bounded_relational_filters(residual)
            except ValueError as exc:
                if (
                    "unsupported relational" in str(exc)
                    or "per-project labels" in str(exc)
                    or "annotation label scope" in str(exc)
                ):
                    return "unsupported_relational_session_filter"
                return "unsupported_filter_shape"
        return None

    def supports_bounded_filter_scan(self) -> bool:
        active = any(
            self._is_non_native_filter(item)
            or (item.get("column_id") or item.get("columnId"))
            not in {"created_at", "start_time"}
            for item in self.filters
        )
        return (
            active or self._bounded_internal_scan
        ) and self.bounded_filter_degraded_error_code() is None

    @staticmethod
    def recommended_filter_seed_batch_size() -> int:
        return 200

    @staticmethod
    def recommended_filter_classify_batch_size() -> int:
        # Attribute argMax replay still touches complete Map state for every
        # physical root in the candidate sessions.  Production's largest
        # tenant exceeded the endpoint deadline at 200; keep seed acquisition
        # broad and split only the exact latest-state replay.
        return 50

    @staticmethod
    def filter_seed_proves_result_order() -> bool:
        """The newest raw root is an upper bound for a session's true start.

        Classification returns ``min(live root start_time)``.  An unseen
        session whose newest raw root is below a proved cutoff cannot move ahead
        of that cutoff after latest-version/tombstone replay.
        """

        return True

    @staticmethod
    def filter_seed_can_skip_held_identities() -> bool:
        """``build_filter_seed_page`` takes ``newer_seeds_are_held``."""

        return True

    def supports_filter_candidate_seed_page(self) -> bool:
        """Insert-only rollups cannot prove latest-live membership or order."""
        return False

    @staticmethod
    def filter_candidate_seed_proves_result_order() -> bool:
        return False

    @staticmethod
    def bounded_filter_row_order_token(row: dict[str, Any]) -> str:
        return str(row.get("session_id") or "")

    def recommended_filter_initial_slice_width(self) -> timedelta | None:
        # Scores that name the sessions leave the seed a handful to find, by the
        # index on the session id: one slice finds them all, where the usual
        # narrow ones classify a few of them each. A slice over its read budget
        # is halved, as any other (should_retry_filter_wide_read_budget).
        if self._scores_name_the_sessions():
            return self.recommended_filter_max_slice_width()
        if self.prefers_bounded_filter_page():
            start, end = self.parse_time_range(self.filters)
            width = min(end - start, timedelta(days=1))
            # Keep the selector's existing minimum-width contract/fallback.
            return width if width >= timedelta(minutes=5) else None
        return None

    def recommended_filter_cursor_seed_batch_size(self) -> int | None:
        """Acquire a whole classifier schedule per seed statement.

        Declining a recommendation left cursor reads on the selector's default
        of ``page + 1``: every 26 candidates cost one seed statement plus one
        classifier statement, and each of those classifier statements replays
        latest state across the WHOLE request window regardless of how many
        candidates it carries.  Measured on production's largest tenant, a
        30-day session conjunction spent 18 statements and ~9.5 s covering 182
        candidates - the classifier ran 8 times where 4 would have done and the
        seed re-aggregated its slice 8 times instead of once.

        This is an acquisition size only.  The seed order, the slice schedule,
        the classifier, its own ``recommended_filter_classify_batch_size``
        split and the per-chunk continuation checkpoint are all unchanged, so
        the walk yields exactly the same candidates in exactly the same order
        and publishes exactly the same page - in fewer statements.  Reuse the
        numbered-page acquisition size rather than introduce a second one: it
        is the batch this builder already holds in memory on every non-cursor
        read, and the selector clamps it to ``max_candidates`` anyway.
        """

        return self.recommended_filter_seed_batch_size()

    def recommended_filter_max_slice_width(self) -> timedelta | None:
        """Let an exhausted session slice widen to the request window.

        The shared selector widens a slice only after the previous, half as
        wide one was *exhausted* - it returned fewer roots than its finite
        seed limit.  Capping that schedule below the request width therefore
        does not protect a dense project, which stops widening on its first
        full slice; it only forces a sparse one to prove a twelve-month window
        two days at a time.  Twenty-four seed reads cannot cross a year that
        way, so the cursor hands out checkpoint pages that carry no rows, and
        pagination ends at the page-depth limit instead of at ``has_more:
        false``.  Doubling to the request window reaches the same history in a
        logarithmic number of reads without changing membership, order, or the
        exact latest-state classifier, and a wide read that exceeds its server
        side budget is halved by ``should_retry_filter_wide_read_budget``.

        Lanes constructed with a sampling salt/rate pair keep the conservative
        shared ceiling, and there are two of them.  A genuinely sampled read
        must: an under-full sampled slice is not evidence that the interval is
        sparse.  The eval-task resolver
        (``tracer/selectors/eval_tasks/row_resolver.py``) must for a different
        reason - it always pairs salt and rate, at any rate, and reads a single
        fully buffered page with no continuation and no valve, so one widened
        over-budget seed there would have no checkpoint to fall back on and
        would fail the whole task.  Widening and valve therefore switch
        together, never apart.
        """

        if self._bounded_sampling_rate is not None:
            return None
        start, end = self._bounded_request_window
        width = end - start
        # Keep the selector's existing minimum-width contract/fallback.
        return width if width >= timedelta(minutes=5) else None

    def should_retry_filter_wide_read_budget(self) -> bool:
        """Halve a seed slice that widened past its server-side read budget.

        ``recommended_filter_max_slice_width`` lets an exhausted slice double
        towards the request window.  The session seed aggregates raw roots per
        slice, so one such read can still cross ``max_bytes_to_read`` when the
        walk reaches a dense region of history.  Retrying that unpublished
        identity-only seed on narrower adjacent slices changes neither
        membership nor order, and without it the widened schedule would return
        the same non-advancing checkpoint on every request.  It is off for
        exactly the lanes that keep the shared ceiling above, so no caller can
        receive the widening without the valve.
        """

        return self._bounded_sampling_rate is None

    def filter_candidate_seed_is_sampled(self) -> bool:
        return False

    def build_filter_candidate_seed_page(
        self,
        *,
        slice_start: datetime,
        slice_end: datetime,
        limit: int,
        before_start_time: datetime | None = None,
        before_id: Any = None,
    ) -> tuple[str, dict[str, Any]]:
        """Retired: insert-only minima are not a latest-live candidate superset."""
        raise ValueError("session rollup candidate seed is unavailable")

    def supports_filter_anchor_probe(self) -> bool:
        """Use one positive any-span leaf only as an optional sparse probe.

        The ordinary seed is deliberately root ordered so it can prove the
        newest public page.  A positive raw witness cannot provide that order,
        but an exhausted finite sentinel *does* provide the complete candidate
        set.  The selector still replays every returned session through exact
        latest state before publication; a full/slow sentinel is discarded and
        falls back to the unchanged root-ordered path.
        """

        if self._bounded_sampling_rate is not None:
            # Sampling is defined on the remap-resolved public session ID.  A
            # raw-alias witness must not change that internal hash population.
            return False
        # A sole positive end-user filter is already an indexed, remap-bounded
        # membership seed. Do not put the generic 900 ms speculative anchor in
        # front of the exact CrossProjectUserDetailPage query.
        if self._positive_exact_end_user_detail_filter():
            return False
        try:
            plans, residual = self._bounded_span_filter_parts()
            self._validate_bounded_relational_filters(residual)
        except (TypeError, ValueError):
            return False
        return self._bounded_root_witness_plan(plans) is not None

    def filter_seed_witness_slack_hours(self) -> int | None:
        """The hours of witness slack this seed will use, or ``None`` for none.

        ``None`` means this read has no witness envelope to preserve - the
        seed carries no attribute predicate, which is the shipped contract -
        so a cursor minted from it carries no slack and stays byte-identical
        to one minted before the field existed.

        The lane needs a witness that is a *necessary* condition of a match,
        which is exactly what ``supports_filter_anchor_probe`` already
        establishes (a positive raw any-span witness, no sampling, and not the
        exact end-user detail seed). It also asks
        ``prefers_bounded_filter_page``, which is narrower than "this request
        walks": the bounded walk also runs when that policy is false and no
        candidate lane can represent the shape. Being narrower is the safe
        direction - a shape it excludes keeps today's seed - and it means a
        request on the candidate lane never sees an envelope. Neither does the
        sampled internal lane, whose seed hashes the canonical public session
        ID.

        A running pagination answers with the value it was minted with, so an
        operator turning the knob between two hops cannot move the candidacy
        boundary under a half-published page. One asymmetry is deliberate and
        worth stating, because it differs from the trace lane, where the
        request *shape* decides whether an envelope exists at all: here the
        knob does, so a token minted while the lane was OFF carries no slack,
        is indistinguishable from a token minted before the field existed, and
        resolves to the current setting. If that setting has since been turned
        on, the remaining hops seed. That can only narrow candidacy, never
        admit or duplicate a row - but the narrowing is the cross-hop omission
        class ``_seed_witness_identity_gate`` documents, which is wider than a
        within-request envelope, so such a flip can drop a session the already
        published hops would have carried. Turning the knob back off only
        widens candidacy again.
        """

        if not (
            self.prefers_bounded_filter_page() and self.supports_filter_anchor_probe()
        ):
            return None
        pinned = getattr(self, "_pinned_witness_slack_hours", None)
        hours = (
            pinned
            if pinned is not None
            else int(settings.SESSION_LIST_FILTER_SEED_WITNESS_SLACK_HOURS)
        )
        if hours < 0:
            return None
        return min(hours, MAX_WITNESS_SLACK_HOURS)

    def pin_filter_seed_witness_slack_hours(self, hours: int | None) -> None:
        """Finish a pagination with the witness slack it STARTED with.

        ``None`` clears the pin and returns the builder to the runtime setting,
        which is both the legacy behaviour and what a cursor minted before this
        field carried resolves to. Negative values never reach here: they are
        the setting's "no envelope" state, and a read in that state mints no
        slack at all.
        """

        if hours is None:
            self._pinned_witness_slack_hours = None
            return
        if isinstance(hours, bool) or not isinstance(hours, int):
            raise ValueError("pinned witness slack must be whole hours")
        if not 0 <= hours <= MAX_WITNESS_SLACK_HOURS:
            raise ValueError("pinned witness slack is outside the supported range")
        self._pinned_witness_slack_hours = hours

    def _seed_witness_identity_gate(
        self,
        plans: tuple[Any, ...] | list[Any],
        *,
        slice_start: datetime,
        slice_end: datetime,
    ) -> tuple[str, dict[str, Any]]:
        """Narrow the root seed to sessions that own a witnessing span.

        The seed reads root identity and order columns only, so a raw witness
        applied to the seed's own rows would be wrong: a qualifying attribute
        may live on any child span, and a root that does not carry it is still
        a root of a matching session. The gate is therefore a membership test
        on ``trace_session_id`` - the session owns a witnessing span *anywhere*
        - and not a predicate on the root row.

        Exactness. The witness is a necessary condition of a match (the same
        property ``build_filter_anchor_probe`` rests on), so with an unbounded
        envelope this removes only sessions the classifier would have
        rejected. A bounded envelope omits more than that, and more than the
        trace lane's contract does, because a session is *discovered* by any
        of its roots and *ranked* by its oldest one.

        Inside one request the min-over-roots argument holds: the walk starts
        at the request window's end, so every live root is still reachable and
        the session is seeded from the slice holding the root of the trace its
        witness sits on, which is at or before its own publication rank. A
        continuation hop does not start there. It resumes at the rank the
        previous page last published, ``C`` - its first slice ends at
        ``C + 1us``, inclusive of ``C`` itself - and descends, so every root
        above ``C`` is out of reach on that hop and every envelope the hop
        emits ends at or below ``hour_ceil(C + 1us) + slack``: the end of the
        hour holding ``C``, plus the slack. Because the published order key is
        ``min`` over the live roots, a session due on that hop has its own rank
        at or below ``C``, so the only root it is guaranteed to reach it by is
        its oldest - while its witness may sit on a far newer trace.

        The omission class is therefore: a session is dropped when no
        witnessing span of it starts inside the envelope of any slice of that
        hop that holds one of its roots - which, under the contract that puts
        a witness within the slack of its own trace's root, is exactly the
        case where every witness-bearing trace of the session is rooted above
        the rank the page resumed from. The governing distance is the
        session's root-to-root spread, not the witness-to-its-own-root
        distance, and that spread can be as wide as the request window, so no
        slack short of the window closes it. The lower edge
        ``hour_floor(slice_start) - slack`` stays sound: a witness-bearing
        root at or below ``C`` is reached by this hop's own descent, and the
        contract puts its witness within the slack of it. The repair,
        deliberately not taken here, is an asymmetric upper edge of
        ``hour_ceil(request_end) + slack``, which widens as the walk descends
        and costs an unmeasured share of the pruning this lane exists for.

        ``test_session_seed_witness_gate.py`` pins both halves through the
        real ``read_bounded_filter_page``: a multi-root session whose only
        witness sits on its newest trace survives a single request, and is
        lost by a two-hop continuation at slack 1 while slack 0 and a slack
        wider than its root spread keep it. ``build_filter_match_query`` stays
        unbounded and remains the authority on what is published, so nothing
        the current contract rejects can be admitted; the gate only narrows
        candidacy.

        Physical versions and tombstones deliberately participate: the
        subquery carries no ``_peerdb_is_deleted`` guard, so it bounds *when* a
        witnessing row starts, never which versions count.

        The envelope is derived from the whole slice rather than from the
        keyset the seed may also carry. A keyset only removes newer roots, so
        the wider bound is the conservative one: it can only admit candidates,
        never omit one this statement could have published.
        """

        slack_hours = self.filter_seed_witness_slack_hours()
        if slack_hours is None:
            return "", {}
        anchor = self._bounded_root_witness_plan(plans)
        if anchor is None or not anchor.raw_witness_predicate:
            return "", {}
        witness = anchor.raw_witness_predicate
        envelope, params = witness_envelope_sql(
            root_start=slice_start,
            root_end=slice_end,
            slack=timedelta(hours=slack_hours),
            # The seed selects ``max(seed_spans.start_time) AS start_time``;
            # qualify the bound so the analyzer cannot substitute that
            # aggregate alias back into this physical-row predicate.
            column="witness_spans.start_time",
            indent=_SEED_WITNESS_ENVELOPE_INDENT,
        )
        params.update(
            {
                key: value
                for key, value in anchor.params.items()
                if f"%({key})s" in witness
            }
        )
        fragment = f"""
              AND seed_spans.trace_session_id IN (
                  SELECT witness_spans.trace_session_id
                  FROM {self.TABLE} AS witness_spans
                  PREWHERE {self.project_filter_sql()}{envelope}
                  WHERE isNotNull(witness_spans.trace_session_id)
                    AND ({witness})
              )"""
        return fragment, params

    @staticmethod
    def _sessions_named_by_score_sql(
        item: dict[str, Any], index: int
    ) -> tuple[str, dict[str, Any]]:
        """The session ids on the Scores one ``score`` filter asks for; nothing
        for any other filter, or one that cannot be read, which the classifier
        matches with no session."""

        config = item.get("filter_config") or item.get("filterConfig") or {}
        kind = config.get("filter_type") or config.get("filterType")
        value = config.get("filter_value", config.get("filterValue"))
        if (
            kind != SCORE_FILTER_TYPE
            or not isinstance(value, dict)
            or value.get("source_type") != "trace_session"
        ):
            return "", {}
        params: dict[str, Any] = {}

        def bind(prefix: str, bound: Any) -> str:
            name = f"seed_score_{index}_{prefix}_{len(params) + 1}"
            params[name] = bound
            return name

        label = bind("label", item.get("column_id") or item.get("columnId"))
        try:
            predicate = build_annotation_value_predicate(
                SCORE_FILTER_TYPE,
                config.get("filter_op") or config.get("filterOp"),
                value,
                bind=bind,
            )
        except ValueError:
            return "", {}
        sql = (
            "SELECT s.trace_session_id FROM model_hub_score AS s "
            "WHERE s.tracer_project_id = toUUID(%(project_id)s) "
            f"AND s.label_id = toUUID(%({label})s) "
            f"AND isNotNull(s.trace_session_id) AND {predicate}"
        )
        return sql, params

    def _scored_session_gate(
        self, residual_filters: list[dict[str, Any]] | tuple[dict[str, Any], ...]
    ) -> tuple[str, dict[str, Any]]:
        """Narrow the root seed to the sessions a ``score`` filter can match.

        Such a filter on sessions is met by one Score that carries the session's
        id, so the Score table names every candidate; without the gate the walk
        classifies every session of the window to find a handful.

        Exactness. The gate is a necessary condition of a match and removes only
        sessions the classifier would reject. It reads Score rows without FINAL,
        so a replaced or deleted version admits its session too, and admits every
        id of a consolidation group that holds a scored one, because a root may
        carry any of them while the Score carries another. Sampling hashes the
        resolved id and an organization read has no single project, so both keep
        the ungated seed.
        """

        if not self.project_id or self._bounded_sampling_rate is not None:
            return "", {}
        fragments: list[str] = []
        params: dict[str, Any] = {}
        for index, item in enumerate(residual_filters):
            scored, scored_params = self._sessions_named_by_score_sql(item, index)
            if not scored:
                continue
            params.update(scored_params)
            remap = "trace_session_id_remap"
            fragments.append(f"""
              AND seed_spans.trace_session_id IN (
                  {scored}
                  UNION ALL
                  SELECT arrayJoin(arrayConcat(groupArray(old_id), [new_id]))
                  FROM {remap}
                  WHERE new_id IN (
                      SELECT new_id FROM {remap}
                      WHERE old_id IN ({scored}) OR new_id IN ({scored})
                  )
                  GROUP BY new_id
              )""")
        return "".join(fragments), params

    def _scores_name_the_sessions(self) -> bool:
        """Whether the seed is gated by the sessions a ``score`` filter names."""

        try:
            _, residual = self._bounded_span_filter_parts()
        except (TypeError, ValueError):
            return False
        return bool(self._scored_session_gate(residual)[0])

    def recommended_filter_query_timeout_ms(self) -> int | None:
        """Use the request's remaining wall time for public session filters.

        Finite candidate, query-count, byte, memory, thread and result controls
        remain authoritative. Optional anchor probes retain their shorter caps.
        """

        return _USER_DETAIL_FILTER_TIMEOUT_MS

    def recommended_filter_anchor_probe_limit(self) -> int | None:
        if not self.supports_filter_anchor_probe():
            return None
        return _SESSION_FILTER_ANCHOR_SENTINEL

    def recommended_filter_anchor_probe_timeout_ms(self) -> int | None:
        if not self.supports_filter_anchor_probe():
            return None
        return _SESSION_FILTER_ANCHOR_TIMEOUT_MS

    def recommended_filter_anchor_probe_strata(self) -> int | None:
        if not self.supports_filter_anchor_probe():
            return None
        return _SESSION_FILTER_ANCHOR_STRATA

    def recommended_filter_anchor_probe_max_bytes_to_read(self) -> int | None:
        if not self.supports_filter_anchor_probe():
            return None
        return _SESSION_FILTER_ANCHOR_MAX_BYTES

    def build_filter_anchor_probe(
        self,
        *,
        limit: int,
        slice_start: datetime | None = None,
        slice_end: datetime | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Return a finite raw any-span witness sentinel for sparse filters.

        Every latest-live match necessarily has a physical live row satisfying
        the chosen positive witness.  Historical matches are harmless false
        positives because ``build_filter_match_query`` remains authoritative.
        """

        if limit <= 0 or limit > 512:
            # Partitioned probes share one aggregate sentinel.  Earlier strata
            # may consume all but its final slot, so the last statement must be
            # allowed to ask for exactly one row; returning it means the shared
            # sentinel was reached and the exact ordered fallback takes over.
            raise ValueError(
                "session anchor limit must stay inside the bounded sentinel"
            )
        request_start, request_end = self.parse_time_range(self.filters)
        if (slice_start is None) != (slice_end is None):
            raise ValueError("session anchor slice values must be provided together")
        anchor_start = request_start if slice_start is None else slice_start
        anchor_end = request_end if slice_end is None else slice_end
        if not request_start <= anchor_start < anchor_end <= request_end:
            raise ValueError("session anchor slice must stay inside request window")

        plans, residual = self._bounded_span_filter_parts()
        self._validate_bounded_relational_filters(residual)
        anchor = self._bounded_root_witness_plan(plans)
        if anchor is None or not anchor.raw_witness_predicate:
            raise ValueError("session anchor requires a positive scalar witness")
        witness = anchor.raw_witness_predicate
        params: dict[str, Any] = {
            **self.params,
            **{
                key: value
                for key, value in anchor.params.items()
                if f"%({key})s" in witness
            },
            "filter_anchor_start": anchor_start,
            "filter_anchor_end": anchor_end,
            "filter_anchor_start_us": _unix_microseconds(anchor_start),
            "filter_anchor_end_us": _unix_microseconds(anchor_end),
            "filter_anchor_limit": int(limit),
        }
        query = f"""
        SELECT
            trace_session_id AS session_id,
            start_time
        FROM {self.TABLE}
        PREWHERE {self.project_filter_sql()}
          AND _peerdb_is_deleted = 0
          AND start_time >= fromUnixTimestamp64Micro(%(filter_anchor_start_us)s, 'UTC')
          AND start_time < fromUnixTimestamp64Micro(%(filter_anchor_end_us)s, 'UTC')
        WHERE isNotNull(trace_session_id)
          AND trace_session_id != toUUID('{NIL_UUID}')
          AND ({witness})
        ORDER BY
            observation_type DESC,
            service_name DESC,
            toStartOfHour(start_time) DESC,
            trace_id DESC,
            id DESC,
            start_time DESC
        LIMIT 1 BY trace_session_id
        LIMIT %(filter_anchor_limit)s
        """
        return query, params

    def _positive_user_scalar_page_plans(self) -> tuple[Any, ...] | None:
        """Keep a project user-detail filter selective after adding attributes.

        The existing user selector obtains complete, remap-resolved session
        membership. Scalar attributes can then be tested across *all* spans of
        those sessions, rather than scanning unrelated root sessions first.
        This is not root-only or same-span conjunction, and never limits the
        user membership set. Other shapes retain their existing exact path.
        """
        if (
            not self.project_id
            or self.project_ids is not None
            or self.sort_params
            or self._bounded_sampling_rate is not None
        ):
            return None
        attributes, users = [], []
        for item in self.filters:
            config = item.get("filter_config") or item.get("filterConfig") or {}
            column = item.get("column_id") or item.get("columnId")
            if self._is_raw_attribute_filter(item):
                kind = config.get("filter_type") or config.get("filterType")
                if kind not in {"text", "string", "number", "boolean"}:
                    return None
                attributes.append(item)
            elif self._is_non_native_filter(item):
                return None
            elif column in {"created_at", "start_time"}:
                continue
            elif column in self._ENDUSER_ID_FILTER_COLS:
                operation = config.get("filter_op") or config.get("filterOp")
                value = config.get("filter_value", config.get("filterValue"))
                values = value if isinstance(value, list) else [value]
                if operation not in {"equals", "in"} or not any(values):
                    return None
                users.append(item)
            else:
                return None
        if len(users) != 1 or not attributes:
            return None
        plans, residual = self._bounded_span_filter_parts()
        if residual or len(plans) != len(attributes):
            return None
        return tuple(plans)

    def _candidate_scalar_page_plans(self) -> tuple[Any, ...] | None:
        """Use a complete positive witness population, or the existing user seed."""
        user_plans = self._positive_user_scalar_page_plans()
        if user_plans is not None:
            return user_plans
        if self.sort_params or self._bounded_sampling_rate is not None:
            return None
        configs = [
            item.get("filter_config") or item.get("filterConfig") or {}
            for item in self.filters
            if self._is_raw_attribute_filter(item)
        ]
        if not configs or any(
            (config.get("filter_type") or config.get("filterType"))
            not in {"text", "string", "number", "boolean"}
            for config in configs
        ):
            return None
        plans, residual = self._bounded_span_filter_parts()
        if (
            residual
            or len(plans) != len(configs)
            or self._bounded_root_witness_plan(plans) is None
        ):
            return None
        return tuple(plans)

    # The typed picker maps a positive scalar plan can witness through. A plan
    # whose key witness names none of them compiled to JSON-only provenance,
    # which carries no key bloom for a seed or a gate to prune on.
    _TYPED_WITNESS_MAPS: tuple[str, ...] = (
        "span_attr_str",
        "span_attr_num",
        "span_attr_bool",
    )

    def prefers_bounded_filter_page(self) -> bool:
        """Page-first policy, not an exact candidate SQL capability change.

        A positive scalar-attribute page on the candidate lane is seeded by an
        ANY-SPAN witness over the whole request window: one scalar subquery
        that materialises every session owning a physical row carrying the
        value, before the statement's root and membership scans can even be
        planned. That cost is the witness scan's, not the value's. Measured
        on production's high-volume tenant at twelve months, one boolean
        ``equals`` leaf: the ``attrs_bool`` key bloom leaves 59% of the
        window's granules, the scan alone is 238 M rows / 13.7 GB / 9.4 s on
        the product's two threads, it yields about 1.44 M sessions, and every
        ``IN`` set built from it is then the table. ClickHouse builds those
        sets while PLANNING, so the statement dies at the 30 s wall as
        ``ExceptionBeforeStart`` with zero bytes read - at 30 days, 3, 6 and
        12 months alike, and at any boolean value, because the witness scan
        does not shrink when the value is rare.

        The bounded walk is exact for the same predicate and bounded per
        statement: root-ordered seeds by slice, then ``build_filter_match_query``
        replays only the seeded sessions' spans (the fused shape, two
        ``spans`` scans) and stops at the first ordered prefix of survivors.
        A value most sessions carry completes inside the first populated
        slice; a rare one exhausts its budget as partial plus cursor, which is
        what a filtered walk publishes for strings today - never a wider
        statement.

        So every plan that witnesses through a TYPED picker map takes the
        walk, whatever the map's type. The earlier rule admitted string maps
        only and kept numeric and boolean plans on the candidate lane as a
        cost preference ("no numeric route is demoted merely because it lacks
        the stronger value witness"); the measurement above is what that
        preference cost. A plan compiled to JSON-only provenance still keeps
        the candidate lane: it has no key bloom for a seed or a gate to prune
        on, so the walk has nothing cheaper to offer it.
        """
        # Native identity/aggregate predicates retain their specialized paths.
        if any(
            not self._is_raw_attribute_filter(item)
            and (item.get("column_id") or item.get("columnId"))
            not in {"created_at", "start_time"}
            for item in self.filters
        ):
            return False
        plans = self._candidate_scalar_page_plans()
        if not plans or any(
            plan.raw_witness_predicate is None or plan.exclude_group_matches
            for plan in plans
        ):
            return False
        # Compiled storage provenance includes typed picker branches; any one
        # typed key witness is the necessary condition the seed gate and the
        # sparse anchor probe rest on, and the classifier applies every plan.
        keys = " ".join(plan.raw_key_witness_predicate or "" for plan in plans)
        return any(column in keys for column in self._TYPED_WITNESS_MAPS)

    def supports_candidate_first_page(self) -> bool:
        """Return true for the exact root-time ordered fast path.

        The physical-root selector below proves the default/created-at ordering.
        Session-id filters are applied to remap-resolved root IDs before paging.
        Positive end-user filters use a user-ID-keyed membership selector;
        negated/null filters use the same project/time-scoped latest-state
        membership stream without unsafe ID pruning. Session aggregate/message
        predicates and their sorts are computed from the narrow physical-latest
        root stream before paging. Positive scalar witnesses supply a complete
        session candidate relation. Other scalar/eval/annotation shapes retain
        finite bulk classification after ordinary root discovery.
        """

        scalar_plans = self._candidate_scalar_page_plans()
        for item in self.filters:
            if self._is_raw_attribute_filter(item):
                if scalar_plans is None:
                    return False
                continue
            if self._is_non_native_filter(item):
                return False
            column_id = item.get("column_id") or item.get("columnId")
            if column_id in {"created_at", "start_time"}:
                continue
            if column_id in self._SESSION_ID_FILTER_COLS:
                continue
            if column_id in self._ENDUSER_ID_FILTER_COLS:
                config = item.get("filter_config") or item.get("filterConfig") or {}
                operator = config.get("filter_op") or config.get("filterOp")
                if operator in {
                    "equals",
                    "in",
                    "not_equals",
                    "not_in",
                    "is_null",
                    "is_not_null",
                }:
                    continue
            if (
                column_id in self.SESSION_FILTER_MAP
                or column_id in self.MESSAGE_FILTER_MAP
                or column_id == "end_time"
            ):
                continue
            return False
        return all(
            self.is_sortable_column(item.get("column_id") or item.get("columnId"))
            and str(item.get("direction") or "desc").lower() in {"asc", "desc"}
            for item in self.sort_params
        )

    def supports_candidate_cursor_page(self) -> bool:
        """Use canonical latest-root order for default or positive-identity pages.

        Cursor mode normally uses the generic bounded classifier so arbitrary
        span predicates can publish a resumable prefix.  A user-detail page is
        different: the view has already resolved its external ``user_id`` to a
        positive ``end_user_id`` set, and ``_candidate_session_ctes`` can apply
        that selective membership before reading root sessions.  Sending this
        shape through the generic root scan makes a sparse user search replay
        unrelated roots until its wall deadline.

        An explicit positive session-ID filter is even narrower.  The selected
        IDs (including remap aliases) are a finite authorization-scoped seed,
        so every other candidate-safe session/user predicate can be evaluated
        against only those sessions.  Keeping that shape on the generic scan
        path turns a one-session lookup into a project-wide 12-month search.

        Default/date-only cursors also use this complete latest-state selector:
        insert-only rollup minima cannot prove their membership or order.
        Complete positive scalar populations use the same final root order.
        Other predicates and custom sorts retain their existing bounded path.
        """

        if (
            self.sort_params
            or self._bounded_sampling_rate is not None
            or not self.supports_candidate_first_page()
        ):
            return False
        return (
            self._is_default_date_only_shape()
            or bool(
                self._candidate_positive_filter_values(self._SESSION_ID_FILTER_COLS)
            )
            or self._positive_exact_end_user_detail_filter()
            or self._candidate_scalar_page_plans() is not None
        )

    def _positive_exact_end_user_detail_filter(self) -> bool:
        """Recognize only the structural user-detail membership predicate."""

        active_filters = [
            item
            for item in self.filters
            if self._is_non_native_filter(item)
            or (item.get("column_id") or item.get("columnId"))
            not in {"created_at", "start_time"}
        ]
        if len(active_filters) != 1:
            return False
        item = active_filters[0]
        if self._is_non_native_filter(item):
            return False
        if (item.get("column_id") or item.get("columnId")) not in (
            self._ENDUSER_ID_FILTER_COLS
        ):
            return False
        config = item.get("filter_config") or item.get("filterConfig") or {}
        operator = config.get("filter_op") or config.get("filterOp")
        raw_values = config.get("filter_value", config.get("filterValue"))
        values = raw_values if isinstance(raw_values, list) else [raw_values]
        return operator in {"equals", "in"} and any(values)

    def _candidate_order_clause(self) -> str:
        if not self.sort_params:
            return "ORDER BY session_start DESC, session_id DESC"
        parts: list[str] = []
        sorted_by_session_id = False
        tie_direction = "DESC"
        for item in self.sort_params:
            column_id = item.get("column_id") or item.get("columnId")
            if not self.is_sortable_column(column_id):
                raise ValueError("unsupported session sort column")
            column = self._CANDIDATE_SORT_FIELDS[column_id]
            direction = str(item.get("direction") or "desc").upper()
            tie_direction = direction
            parts.append(f"{column} {direction}")
            sorted_by_session_id = sorted_by_session_id or column == "session_id"
        if not sorted_by_session_id:
            # A total order is required for stable numbered pages.
            parts.append(f"session_id {tie_direction}")
        return f"ORDER BY {', '.join(parts)}"

    def _candidate_positive_filter_values(
        self, columns: frozenset[str]
    ) -> tuple[str, ...]:
        """Return positive equality/IN IDs used to prune candidate identities."""

        values: list[str] = []
        for item in self._native_session_filters():
            column_id = item.get("column_id") or item.get("columnId")
            if column_id not in columns:
                continue
            config = item.get("filter_config") or item.get("filterConfig") or {}
            operator = config.get("filter_op") or config.get("filterOp")
            if operator not in {"equals", "in"}:
                continue
            raw = config.get("filter_value", config.get("filterValue"))
            raw_values = raw if isinstance(raw, list) else [raw]
            values.extend(str(value) for value in raw_values if value)
        return tuple(dict.fromkeys(values))

    def _candidate_survivor_map_sql(
        self,
        params: dict[str, Any],
        session_ids: tuple[str, ...],
        *,
        candidate_array_sql: str | None = None,
    ) -> str:
        """Return an exact survivor map for one finite session-ID set.

        The remap table is ordered only by ``old_id``. Resolve old-ID inputs with
        a primary-key point probe, then perform one authoritative reverse
        ``new_id`` pass for both old and new inputs. The caller materializes this
        relation once as a scalar tuple array, so ClickHouse never repeats that
        reverse pass when the classifier consumes the map in several stages.
        """

        if not session_ids and candidate_array_sql is None:
            raise ValueError("candidate survivor map requires bounded IDs")
        if session_ids:
            params["candidate_filter_session_id_array"] = list(session_ids)
        candidate_array_sql = (
            candidate_array_sql or "%(candidate_filter_session_id_array)s"
        )
        return f"""
            WITH
            candidate_filter_ids AS (
                SELECT arrayJoin(
                    CAST({candidate_array_sql} AS Array(UUID))
                ) AS candidate_id
            ),
            candidate_target_new_ids AS (
                SELECT DISTINCT new_id
                FROM trace_session_id_remap FINAL
                PREWHERE old_id IN (
                    SELECT candidate_id FROM candidate_filter_ids
                )
                UNION DISTINCT
                SELECT candidate_id AS new_id
                FROM candidate_filter_ids
            ),
            candidate_remap_groups AS (
                SELECT
                    new_id,
                    argMin(old_id, toString(old_id)) AS survivor_id,
                    arrayDistinct(
                        arrayConcat(groupArray(old_id), [new_id])
                ) AS group_ids
                FROM trace_session_id_remap FINAL
                WHERE new_id IN (
                    SELECT new_id FROM candidate_target_new_ids
                )
                GROUP BY new_id
            )
            SELECT arrayJoin(group_ids) AS any_id, survivor_id
            FROM candidate_remap_groups
        """

    def _candidate_survivor_map_ctes(
        self,
        params: dict[str, Any],
        session_ids: tuple[str, ...],
        *,
        candidate_array_sql: str | None = None,
    ) -> str:
        """Materialize one finite map as a query-wide scalar tuple array.

        ClickHouse table CTEs are macros, not materialized results. The session
        classifier references its map while seeding, expanding and replaying;
        embedding the base relation directly would repeat the dimension/remap
        reads for each reference. A scalar subquery is executed once as a set,
        while the tiny array can be expanded repeatedly without table reads.
        """

        map_sql = self._candidate_survivor_map_sql(
            params, session_ids, candidate_array_sql=candidate_array_sql
        )
        return f"""
        (
            SELECT groupArray(tuple(any_id, survivor_id))
            FROM ({map_sql})
        ) AS candidate_session_pairs,
        ts_survivor_map AS (
            SELECT
                tupleElement(pair, 1) AS any_id,
                tupleElement(pair, 2) AS survivor_id
            FROM (
                SELECT arrayJoin(candidate_session_pairs) AS pair
            )
        )
        """

    def _candidate_session_ctes(
        self,
        params: dict[str, Any],
        *,
        candidate_session_ids: tuple[str, ...] = (),
        root_filter_plans: tuple[Any, ...] = (),
        candidate_full_state: bool = False,
        include_trace_id: bool = False,
        additional_root_ctes: str = "",
        root_membership_predicates: tuple[str, ...] = (),
    ) -> str:
        """Build the shared exact session candidate CTEs.

        Root identities are selected from the root projection and replayed to
        latest physical state. Structural session predicates bind to the
        remap-resolved session ID. Positive end-user predicates build a narrow
        membership set from only the requested user IDs, replaying those span
        identities before resolving both user and session remaps.
        """

        if candidate_full_state and not candidate_session_ids:
            raise ValueError("full-state session scan requires bounded candidates")

        resolved_session = resolved_id_expr("latest_trace_session_id", "ts_remap")
        resolved_session_clause = build_session_id_filter_clause(
            self._native_session_filters(),
            params,
            session_col="session_id",
            param_prefix="candidate_sess_",
        )
        # Compile directly into the statement-owned bindings. Copying all of
        # self.params here can overwrite page_size+1 / OFFSET with a previous
        # build() call's pagination and falsely report an exhausted cursor.
        aggregate_clause = self._build_having_clauses(params=params)

        candidate_columns = {
            item.get("column_id") or item.get("columnId")
            for item in [*self.filters, *self.sort_params]
            if not self._is_non_native_filter(item)
        }
        needs_end_time = bool(candidate_columns & {"end_time", "duration"})
        needs_cost = "total_cost" in candidate_columns
        needs_tokens = "total_tokens" in candidate_columns
        needs_traces = bool(candidate_columns & {"traces_count", "total_traces_count"})
        needs_messages = bool(candidate_columns & {"first_message", "last_message"})

        latest_metric_columns: list[str] = []
        resolved_metric_columns: list[str] = []
        session_metric_columns: list[str] = []
        scalar_filter_aggregates: list[str] = []
        scalar_filter_aliases: list[str] = []
        for plan in root_filter_plans:
            params.update(plan.params)
            for aggregate in plan.aggregates:
                scalar_filter_aggregates.append(aggregate)
                alias = aggregate.rsplit(" AS ", 1)[-1].strip()
                if not alias or alias == aggregate:
                    raise ValueError(
                        "latest-state span filter aggregate requires an alias"
                    )
                scalar_filter_aliases.append(alias)
        if needs_end_time:
            latest_metric_columns.append(
                "argMax(tuple(end_time), _peerdb_version).1 AS latest_end_time"
            )
            resolved_metric_columns.append("latest_end_time AS end_time")
            session_metric_columns.extend(
                [
                    "max(end_time) AS session_end",
                    "dateDiff('millisecond', min(start_time), max(end_time)) / 1000.0 AS duration",
                ]
            )
        if needs_cost:
            session_metric_columns.append("max(member_total_cost) AS total_cost")
        if needs_tokens:
            session_metric_columns.append("max(member_total_tokens) AS total_tokens")
        if needs_traces or include_trace_id:
            resolved_metric_columns.append("trace_id")
        if needs_traces:
            session_metric_columns.append("uniqExact(trace_id) AS traces_count")
        if needs_messages:
            latest_metric_columns.append(
                f"argMax(tuple({self._message_input_sql()}), _peerdb_version).1"
                " AS latest_input"
            )
            resolved_metric_columns.append("latest_input AS input")
            session_metric_columns.extend(
                [
                    "argMin(input, start_time) AS first_message",
                    "argMax(input, start_time) AS last_message",
                ]
            )
        latest_metric_select = (
            ",\n                " + ",\n                ".join(latest_metric_columns)
            if latest_metric_columns
            else ""
        )
        resolved_metric_select = (
            ",\n                " + ",\n                ".join(resolved_metric_columns)
            if resolved_metric_columns
            else ""
        )
        session_metric_select = (
            ",\n                " + ",\n                ".join(session_metric_columns)
            if session_metric_columns
            else ""
        )

        end_time_filters = [
            item
            for item in self._native_session_filters()
            if (item.get("column_id") or item.get("columnId")) == "end_time"
        ]
        root_value_clause = ""
        if end_time_filters:
            filter_builder = ClickHouseFilterBuilder(
                table=self.TABLE,
                annotation_label_ids=self.annotation_label_ids,
                project_id=self.project_id,
                project_ids=self.project_ids,
            )
            root_value_clause, root_value_params = filter_builder.translate(
                end_time_filters
            )
            params.update(root_value_params)

        has_explicit_time_filter = any(
            (item.get("column_id") or item.get("columnId"))
            in {"created_at", "start_time"}
            for item in self._native_session_filters()
        )
        scope_to_request_window = not candidate_full_state or has_explicit_time_filter
        span_time_scope = self._physical_time_scope_sql(enabled=scope_to_request_window)
        latest_time_scope = self._latest_time_scope_sql(
            params,
            enabled=scope_to_request_window,
            param_prefix="session_candidate_time_exclusion",
        )
        # A bounded candidate slice raises the floor of the ROOT scan only, and
        # these are the bindings it moves.  Everything below that proves a
        # session MATCHES the filter - the end-user span, the scalar-attribute
        # spans, the raw witness - keeps the request window above, because a
        # session is discovered by a root AND by membership evidence that any
        # span may carry.  Narrow the second and a session whose root sits
        # inside the slice is never discovered at all, and the exactness gate
        # in ``selectors.session_candidate_slice`` vouches for a page that has
        # silently lost it.  Root evidence is safe to narrow by the same token:
        # a root the slice cannot see is a root below the floor, which puts the
        # session's true start below every row the slice can publish.  Session
        # metadata (traces, duration, messages and the org-scope project count)
        # is computed from roots too, and the FLOOR
        # stays consistent with them for the same reason: a set it truncates
        # belongs to a session whose true start is below it.  The CEILING does
        # not - it drops roots ABOVE the cursor from a session that still
        # belongs on the page - so the statement withholds it whenever one of
        # those aggregates decides admission.  See
        # ``page_admission_reads_the_root_set``.
        params.setdefault(CANDIDATE_ROOT_SCAN_FLOOR_PARAM, params["start_date_us"])
        params.setdefault("candidate_root_scan_end_us", params["end_date_us"])
        root_span_time_scope = self._physical_time_scope_sql(
            enabled=scope_to_request_window,
            start_param=CANDIDATE_ROOT_SCAN_FLOOR_PARAM,
            end_param="candidate_root_scan_end_us",
        )
        root_latest_time_scope = self._latest_time_scope_sql(
            params,
            enabled=scope_to_request_window,
            param_prefix="session_candidate_time_exclusion",
            start_param=CANDIDATE_ROOT_SCAN_FLOOR_PARAM,
            end_param="candidate_root_scan_end_us",
        )

        positive_session_ids = self._candidate_positive_filter_values(
            self._SESSION_ID_FILTER_COLS
        )
        seed_session_ids = candidate_session_ids or positive_session_ids
        witness_cte = ""
        candidate_array_sql = None
        if (
            not seed_session_ids
            and root_filter_plans
            and self._positive_user_scalar_page_plans() is None
        ):
            # Cost tie-break only; retain every plan for latest group membership.
            # Prefer the compiler's proven numeric value-index companion, not
            # a same-span conjunction or a new discovery scan.
            witness_plans = sorted(
                root_filter_plans,
                key=lambda plan: (
                    not (
                        plan.raw_graph_value_witness_predicate
                        and "mapValues(span_attr_num)"
                        in plan.raw_graph_value_witness_predicate
                    )
                ),
            )
            witness = self._bounded_root_witness_plan(witness_plans)
            if witness is not None:
                # Complete any-span candidates, materialized once. Values only
                # select a superset here; every touched session's whole physical
                # state and all roots are replayed below before ordering.
                candidate_array_sql = "candidate_witness_session_ids"
                # The compiler proves this value witness exhaustive even when
                # missing-key defaults and independent argMax fields matter.
                # Otherwise retain its conservative necessary raw witness.
                # The candidate witness is added alongside the complete
                # latest-state predicate below.  For very large text IN
                # values, repeating the value comparison in this discovery
                # CTE pushes the rendered statement past ClickHouse's
                # ``max_query_size`` before execution.  The compiler exposes
                # ``population_witness_predicate`` for this exact situation:
                # it keeps the typed key/index superset when a second inline
                # copy would not fit, while the latest-state replay remains
                # authoritative.  Ordinary values retain their graph/value
                # witness through that property.
                predicate = (
                    witness.raw_population_witness_predicate
                    if witness.raw_population_witness_predicate is not None
                    else witness.raw_graph_value_witness_predicate
                    or witness.raw_witness_predicate
                )
                witness_cte = f"""
        (SELECT groupUniqArray(assumeNotNull(trace_session_id))
         FROM {self.TABLE}
         PREWHERE {self.project_filter_sql()}
           AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC')
           AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')
         WHERE isNotNull(trace_session_id)
           AND trace_session_id != toUUID('{NIL_UUID}')
           AND ({predicate})
        ) AS candidate_witness_session_ids,
                """
        has_candidate_scope = bool(seed_session_ids or candidate_array_sql)
        # The ordinary candidate page has no finite Python session-id set yet,
        # but it does have a finite request scope: physical root rows in the
        # selected project(s) and time window. Use those raw IDs as an exact
        # remap superset, then expand only the consolidation groups they touch.
        # Historical/tombstoned root versions can add harmless map rows; latest
        # physical replay below remains authoritative for page membership.
        ts_map_ctes = f"""
        candidate_root_raw_session_ids AS (
            SELECT DISTINCT trace_session_id AS raw_session_id
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{root_span_time_scope}
            WHERE (parent_span_id IS NULL OR parent_span_id = '')
              AND isNotNull(trace_session_id)
              AND trace_session_id != toUUID('{NIL_UUID}')
        ),
        candidate_root_session_group_ids AS (
            SELECT DISTINCT remap_match.new_id
            FROM trace_session_id_remap AS remap_match FINAL
            WHERE remap_match.old_id IN (
                SELECT raw_session_id FROM candidate_root_raw_session_ids
            )
               OR remap_match.new_id IN (
                SELECT raw_session_id FROM candidate_root_raw_session_ids
            )
        ),
        ts_survivor_map AS (
            SELECT
                any_id,
                argMin(survivor_id, toString(survivor_id)) AS survivor_id
            FROM (
                SELECT
                    arrayJoin(arrayDistinct(arrayConcat(
                        groupArray(remap.old_id),
                        [remap.new_id]
                    ))) AS any_id,
                    argMin(remap.old_id, toString(remap.old_id)) AS survivor_id
                FROM trace_session_id_remap AS remap FINAL
                WHERE remap.new_id IN (
                    SELECT new_id FROM candidate_root_session_group_ids
                )
                GROUP BY remap.new_id
            )
            GROUP BY any_id
        )
        """
        candidate_session_cte = ""
        root_session_seed = ""
        if has_candidate_scope:
            if seed_session_ids:
                params["candidate_filter_session_ids"] = seed_session_ids
            # A seed may carry any member of a consolidation group: its
            # survivor old ID, a non-survivor old ID, or the deterministic new
            # ID. Resolve the finite old-ID side by primary key, reverse the
            # resulting/new input IDs in one authoritative pass, and materialize
            # that tiny map once. This preserves the exact many-old→one-new
            # survivor rule without repeating the non-key scan at every CTE use.
            ts_map_ctes = witness_cte + self._candidate_survivor_map_ctes(
                params, seed_session_ids, candidate_array_sql=candidate_array_sql
            )
            candidate_array_sql = (
                candidate_array_sql or "%(candidate_filter_session_id_array)s"
            )
            resolved_candidate_session = resolved_id_expr(
                "candidate_raw_session_id", "candidate_ts_remap"
            )
            candidate_session_cte = f""",
        candidate_filter_sessions AS (
            SELECT DISTINCT {resolved_candidate_session} AS session_id
            FROM (
                SELECT arrayJoin(
                    CAST({candidate_array_sql} AS Array(UUID))
                ) AS candidate_raw_session_id
            ) AS candidate_raw_sessions
            LEFT JOIN ts_survivor_map AS candidate_ts_remap
                ON candidate_raw_session_id = candidate_ts_remap.any_id
        )"""
            root_session_seed = """
              AND (
                  trace_session_id IN (
                      SELECT session_id FROM candidate_filter_sessions
                  )
                  OR trace_session_id IN (
                      SELECT any_id
                      FROM ts_survivor_map
                      WHERE survivor_id IN (
                          SELECT session_id FROM candidate_filter_sessions
                      )
                  )
              )
            """

        scalar_filter_ctes = ""
        scalar_filter_membership = ""
        combined_scalar_roots = False
        if root_filter_plans:
            # A user witness can occur on another child/root or session alias.
            # Expand the complete touched session groups, then acquire scalar
            # identities from every span in those groups before latest replay.
            # Do not apply the user predicate directly to scalar witness rows.
            scalar_user_scope = (
                "AND trace_session_id IN (SELECT session_id FROM matching_user_root_ids)"
                if not has_candidate_scope
                and self._positive_user_scalar_page_plans() is not None
                else ""
            )
            scalar_aggregate_select = (
                ",\n                "
                + ",\n                ".join(scalar_filter_aggregates)
            )
            scalar_alias_select = ",\n                " + ",\n                ".join(
                scalar_filter_aliases
            )
            resolved_scalar_session = resolved_id_expr(
                "latest_trace_session_id", "scalar_ts_remap"
            )
            scalar_filter_having = " AND ".join(
                plan.grouped_match_predicate() for plan in root_filter_plans
            )
            # Reuse the all-span replay for root order on the finite String
            # page-first route and on the user-detail scalar route. Both seed
            # ``candidate_scalar_span_identities`` by ``trace_session_id``, and
            # a session's roots are a subset of the spans that scan already
            # acquires, so a second ``trace_session_id`` scan for the roots
            # reads the same granules again for nothing. That scan is a bloom
            # scatter whose false-positive granules grow with the number of
            # seeded sessions, and on a high-volume tenant it was the single
            # largest read in the user-detail Sessions statement. Root-ness is
            # decided on the latest version here exactly as ``latest_roots``
            # decides it, over the same identity population, and ``minIf`` sees
            # the session's complete live root set. Other routes are unchanged.
            combined_scalar_roots = (
                self.project_ids is None
                and not (needs_cost or needs_tokens)
                and not candidate_full_state
                and not include_trace_id
                and not additional_root_ctes
                and not root_membership_predicates
                and (
                    (
                        bool(candidate_session_ids)
                        and getattr(
                            self, "prefers_bounded_filter_page", lambda: False
                        )()
                    )
                    or bool(scalar_user_scope)
                )
            )
            combined_membership = (
                "matching_user_sessions"
                if scalar_user_scope
                else "candidate_filter_sessions"
            )
            if combined_scalar_roots:
                scalar_aggregate_select += ", argMax(tuple(parent_span_id), _peerdb_version).1 AS latest_parent_span_id"
                scalar_alias_select += (
                    ", latest_start_time, (isNull(latest_parent_span_id) "
                    "OR latest_parent_span_id = '') AS is_root"
                )
            scalar_filter_ctes = f""",
        candidate_scalar_span_identities AS (
            SELECT DISTINCT {self._physical_identity_select_sql()}
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{span_time_scope}
            WHERE 1 = 1
              {root_session_seed}
              {scalar_user_scope}
        ),
        latest_candidate_scalar_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                argMax(start_time, _peerdb_version) AS latest_start_time,
                argMax(tuple(trace_session_id), _peerdb_version).1
                    AS latest_trace_session_id,
                argMax(_peerdb_is_deleted, _peerdb_version) AS latest_is_deleted
                {scalar_aggregate_select}
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{self._replay_time_scope_sql(span_time_scope)}
              AND ({self._physical_group_by_sql()}) IN (
                  SELECT {self._physical_identity_names_sql()}
                  FROM candidate_scalar_span_identities
              )
            GROUP BY {self._physical_group_by_sql()}
        ),
        resolved_candidate_scalar_spans AS (
            SELECT
                project_id,
                {resolved_scalar_session} AS session_id,
                trace_id
                {scalar_alias_select}
            FROM latest_candidate_scalar_spans
            LEFT JOIN ts_survivor_map AS scalar_ts_remap
                ON latest_trace_session_id = scalar_ts_remap.any_id
            WHERE latest_is_deleted = 0{latest_time_scope}
              AND isNotNull(latest_trace_session_id)
              AND latest_trace_session_id != toUUID('{NIL_UUID}')
        ),
        {"sessions" if combined_scalar_roots else "matching_scalar_sessions"} AS (
            SELECT project_id, session_id{", minIf(latest_start_time, is_root) AS session_start" if combined_scalar_roots else ""}
            FROM resolved_candidate_scalar_spans{f" WHERE session_id IN (SELECT session_id FROM {combined_membership})" if combined_scalar_roots else ""}
            GROUP BY project_id, session_id
            HAVING {scalar_filter_having}{" AND countIf(is_root) > 0" if combined_scalar_roots else ""}
        )"""
            if self.project_ids is not None:
                scalar_filter_membership = (
                    "(resolved_root_sessions.project_id, session_id) IN ("
                    "SELECT project_id, session_id FROM matching_scalar_sessions)"
                )
            else:
                scalar_filter_membership = (
                    "session_id IN (SELECT session_id FROM matching_scalar_sessions)"
                )

        user_filter_items = [
            item
            for item in self._native_session_filters()
            if (item.get("column_id") or item.get("columnId"))
            in self._ENDUSER_ID_FILTER_COLS
        ]
        user_ids: list[str] = []
        for item in user_filter_items:
            config = item.get("filter_config") or item.get("filterConfig") or {}
            raw = config.get("filter_value", config.get("filterValue"))
            values = raw if isinstance(raw, list) else [raw]
            user_ids.extend(str(value) for value in values if value)
        if self.user_id:
            user_ids.append(str(self.user_id))
        user_ids = list(dict.fromkeys(user_ids))
        user_filter_ops = {
            (item.get("filter_config") or item.get("filterConfig") or {}).get(
                "filter_op"
            )
            or (item.get("filter_config") or item.get("filterConfig") or {}).get(
                "filterOp"
            )
            for item in user_filter_items
        }
        positive_user_seed = bool(user_ids) and user_filter_ops <= {"equals", "in"}
        user_null_op = self._user_null_filter_op()
        resolved_user_clause = (
            "" if user_null_op else self._build_resolved_user_clause(params)
        )
        user_ctes = ""
        user_membership = ""
        user_root_seed = ""
        user_root_ids_cte = ""
        eu_map_cte = ""
        if resolved_user_clause or user_null_op:
            if positive_user_seed:
                params["candidate_filter_user_ids"] = tuple(user_ids)
                eu_map = bounded_survivor_map_subquery(
                    "end_user_id_remap",
                    candidate_param="candidate_filter_user_ids",
                )
            else:
                eu_map = survivor_map_subquery("end_user_id_remap")
            resolved_user_session = resolved_id_expr(
                "latest_trace_session_id", "user_ts_remap"
            )
            resolved_user = resolved_id_expr("latest_end_user_id", "user_eu_remap")
            eu_map_cte = f",\n        eu_survivor_map AS ({eu_map})"

            # Classifier IDs, native session filters and complete witnesses
            # share the same alias-expanded seed for every user operator.
            if has_candidate_scope:
                user_seed_clause = root_session_seed
            elif positive_user_seed:
                user_seed_clause = """
              AND (
                  end_user_id IN %(candidate_filter_user_ids)s
                  OR end_user_id IN (
                      SELECT any_id
                      FROM eu_survivor_map
                      WHERE survivor_id IN %(candidate_filter_user_ids)s
                  )
              )
                """
                # ``matching_user_sessions`` is a selective, remap-aware
                # superset for the exact positive user filter.  Reuse it when
                # acquiring root identities so an organization user page does
                # not replay every root in the requested window before applying
                # the membership it has already computed.
                user_root_seed = """
              AND trace_session_id IN (
                  SELECT session_id FROM matching_user_root_ids
              )
                """
                user_root_ids_cte = f""",
        matching_user_root_ids AS (
            SELECT arrayJoin(arrayFilter(
                session_key -> session_key != toUUID('{NIL_UUID}'),
                arrayPushBack(
                    groupUniqArray(user_session_aliases.any_id),
                    matching_user_sessions.session_id
                )
            )) AS session_id
            FROM matching_user_sessions
            LEFT JOIN ts_survivor_map AS user_session_aliases
                ON matching_user_sessions.session_id = user_session_aliases.survivor_id
            GROUP BY matching_user_sessions.session_id
        )"""
            else:
                # NOT IN / null-presence predicates cannot be seeded by the
                # requested user IDs without changing their meaning.  The scan
                # remains project/time/root-column only and replays latest
                # physical state before forming session membership.
                user_seed_clause = ""
            if positive_user_seed and not has_candidate_scope:
                # A user-detail request has no finite session IDs yet. First
                # replay only spans for the finite requested user aliases, then
                # expand only the session-remap groups touched by those exact
                # live spans. This avoids materializing either tenant-global
                # remap while preserving many-old-to-one-new semantics.
                # ClickHouse inlines relation CTEs at every use. Materialize
                # the reused alias maps and exact raw-session membership as
                # scalar arrays so root/project checks do not repeat the
                # physical replay. Arrays are complete (no candidate LIMIT),
                # and IN consumers still use relation subqueries for CH25.
                resolved_raw_session = resolved_id_expr(
                    "matching_user_raw_sessions.raw_session_id", "user_ts_remap"
                )
                resolved_matching_user_clause = resolved_user_clause.replace(
                    "end_user_id", f"({resolved_user})"
                )
                ts_map_ctes = f"""
        (SELECT groupArray(tuple(any_id, survivor_id)) FROM (
            {eu_map}
        )) AS candidate_user_pairs,
        eu_survivor_map AS (
            SELECT
                tupleElement(pair, 1) AS any_id,
                tupleElement(pair, 2) AS survivor_id
            FROM (SELECT arrayJoin(candidate_user_pairs) AS pair)
        ),
        candidate_user_span_identities AS (
            SELECT DISTINCT {self._physical_identity_select_sql()}
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{span_time_scope}
              {user_seed_clause}
        ),
        latest_user_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                argMax(start_time, _peerdb_version) AS latest_start_time,
                argMax(tuple(trace_session_id), _peerdb_version).1 AS latest_trace_session_id,
                argMax(tuple(end_user_id), _peerdb_version).1 AS latest_end_user_id,
                argMax(_peerdb_is_deleted, _peerdb_version) AS latest_is_deleted
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{self._replay_time_scope_sql(span_time_scope)}
              AND ({self._physical_group_by_sql()}) IN (
                  SELECT {self._physical_identity_names_sql()}
                  FROM candidate_user_span_identities
              )
            GROUP BY {self._physical_group_by_sql()}
        ),
        (SELECT groupArray(tuple(raw_session_id)) FROM (
            SELECT latest_trace_session_id AS raw_session_id
            FROM latest_user_spans
            LEFT JOIN eu_survivor_map AS user_eu_remap
                ON latest_end_user_id = user_eu_remap.any_id
            WHERE latest_is_deleted = 0{latest_time_scope}
              AND isNotNull(latest_trace_session_id)
              AND latest_trace_session_id != toUUID('{NIL_UUID}')
              AND isNotNull(latest_end_user_id)
              AND latest_end_user_id != toUUID('{NIL_UUID}')
              AND {resolved_matching_user_clause}
            GROUP BY raw_session_id
        )) AS candidate_user_raw_session_pairs,
        matching_user_raw_sessions AS (
            SELECT tupleElement(pair, 1) AS raw_session_id
            FROM (SELECT arrayJoin(candidate_user_raw_session_pairs) AS pair)
        ),
        candidate_user_session_group_ids AS (
            SELECT DISTINCT remap_match.new_id
            FROM trace_session_id_remap AS remap_match FINAL
            WHERE remap_match.old_id IN (
                SELECT raw_session_id FROM matching_user_raw_sessions
            )
               OR remap_match.new_id IN (
                SELECT raw_session_id FROM matching_user_raw_sessions
            )
        ),
        (SELECT groupArray(tuple(any_id, survivor_id)) FROM (
            SELECT
                any_id,
                argMin(survivor_id, toString(survivor_id)) AS survivor_id
            FROM (
                SELECT
                    arrayJoin(arrayDistinct(arrayConcat(
                        groupArray(remap.old_id),
                        [remap.new_id]
                    ))) AS any_id,
                    argMin(remap.old_id, toString(remap.old_id)) AS survivor_id
                FROM trace_session_id_remap AS remap FINAL
                WHERE remap.new_id IN (
                    SELECT new_id FROM candidate_user_session_group_ids
                )
                GROUP BY remap.new_id
            )
            GROUP BY any_id
        )) AS candidate_session_pairs,
        ts_survivor_map AS (
            SELECT
                tupleElement(pair, 1) AS any_id,
                tupleElement(pair, 2) AS survivor_id
            FROM (SELECT arrayJoin(candidate_session_pairs) AS pair)
        ),
        matching_user_sessions AS (
            SELECT {resolved_raw_session} AS session_id
            FROM matching_user_raw_sessions
            LEFT JOIN ts_survivor_map AS user_ts_remap
                ON matching_user_raw_sessions.raw_session_id = user_ts_remap.any_id
            GROUP BY session_id
        )
        {user_root_ids_cte}"""
                eu_map_cte = ""
                user_ctes = ""
            else:
                user_ctes = f""",
        candidate_user_span_identities AS (
            SELECT DISTINCT {self._physical_identity_select_sql()}
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{span_time_scope}
              {user_seed_clause}
        ),
        latest_user_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                argMax(start_time, _peerdb_version) AS latest_start_time,
                argMax(tuple(trace_session_id), _peerdb_version).1 AS latest_trace_session_id,
                argMax(tuple(end_user_id), _peerdb_version).1 AS latest_end_user_id,
                argMax(_peerdb_is_deleted, _peerdb_version) AS latest_is_deleted
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{self._replay_time_scope_sql(span_time_scope)}
              AND ({self._physical_group_by_sql()}) IN (
                  SELECT {self._physical_identity_names_sql()}
                  FROM candidate_user_span_identities
              )
            GROUP BY {self._physical_group_by_sql()}
        ),
        resolved_user_spans AS (
            SELECT
                {resolved_user_session} AS session_id,
                {resolved_user} AS end_user_id
            FROM latest_user_spans
            LEFT JOIN ts_survivor_map AS user_ts_remap
                ON latest_trace_session_id = user_ts_remap.any_id
            LEFT JOIN eu_survivor_map AS user_eu_remap
                ON latest_end_user_id = user_eu_remap.any_id
            WHERE latest_is_deleted = 0{latest_time_scope}
              AND isNotNull(latest_trace_session_id)
              AND latest_trace_session_id != toUUID('{NIL_UUID}')
        ),
        matching_user_sessions AS (
            SELECT session_id
            FROM resolved_user_spans
            WHERE isNotNull(end_user_id)
              AND end_user_id != toUUID('{NIL_UUID}')
              {f"AND {resolved_user_clause}" if resolved_user_clause else ""}
            GROUP BY session_id
        )
        {user_root_ids_cte}"""
            membership_op = "NOT IN" if user_null_op == "is_null" else "IN"
            user_membership = (
                f"AND session_id {membership_op} "
                "(SELECT session_id FROM matching_user_sessions)"
            )

        if combined_scalar_roots:
            # ``sessions`` already stands on the all-span replay above, so no
            # root scan, root replay or relational/org tail is emitted. This
            # return waits for the user block: on the user-detail route the
            # scalar CTEs are seeded by ``matching_user_root_ids``, which that
            # block declares inside ``ts_map_ctes``.
            return f"{ts_map_ctes}{candidate_session_cte}{scalar_filter_ctes}"

        session_predicate = (
            f"AND {resolved_session_clause}" if resolved_session_clause else ""
        )
        if has_candidate_scope:
            # A raw witness may since have moved to an unrelated session.
            # We replayed every alias/root of the requested canonical groups,
            # not every root of that unrelated destination. Never publish its
            # partial minimum/metrics from this finite candidate statement.
            session_predicate += (
                "\n              AND session_id IN "
                "(SELECT session_id FROM candidate_filter_sessions)"
            )
        relational_membership_cte = ""
        all_root_membership_predicates = (
            (scalar_filter_membership,) if scalar_filter_membership else ()
        )
        if root_membership_predicates:
            relational_having = " AND ".join(
                f"countIf({predicate}) > 0" for predicate in root_membership_predicates
            )
            relational_membership_cte = f""",
        matching_relational_sessions AS (
            SELECT project_id, session_id
            FROM resolved_root_sessions
            GROUP BY project_id, session_id
            HAVING {relational_having}
        )"""
            # Membership selects the entire entity, not just witness roots;
            # metrics/start time must still use every live root in the session.
            all_root_membership_predicates += (
                "(resolved_root_sessions.project_id, session_id) IN (SELECT project_id, session_id "
                "FROM matching_relational_sessions)",
            )
        root_membership = (
            "\n              AND "
            + "\n              AND ".join(all_root_membership_predicates)
            if all_root_membership_predicates
            else ""
        )
        org_project_count_cte = ""
        org_project_count_join = ""
        org_project_count_select = ""
        org_project_evidence_select = ""
        if self.project_ids is not None:
            # Session UUIDs are generated globally, but an imported/direct-write
            # tenant can still reuse one.  Detect that impossible-to-represent
            # org identity before page hydration: every enrichment API is keyed
            # by the public UUID alone, so merging two projects would be worse
            # than a sanitized retryable failure.  The view rejects project_count
            # > 1 before issuing those hydration reads.
            org_project_count_cte = """,
        candidate_session_project_counts AS (
            SELECT
                session_id,
                uniqExact(project_id) AS project_count
            FROM resolved_root_sessions
            GROUP BY session_id
        )"""
            org_project_count_join = (
                "INNER JOIN candidate_session_project_counts USING (session_id)"
            )
            org_project_count_select = ", max(project_count) AS project_count"
            # Cross-project user-detail rows still need one authoritative
            # project identity for route construction and enrichment. The
            # collision guard proves this aggregate has exactly one project
            # before the view consumes it.
            # Qualify input membership too: CH25 aliases are visible in WHERE.
            org_project_evidence_select = (
                ", any(resolved_root_sessions.project_id) AS project_id"
            )
        usage_ctes = ""
        usage_join = ""
        if needs_cost or needs_tokens:
            usage_ctes = (
                ","
                + self._session_member_ctes(
                    session_source="resolved_root_sessions",
                    physical_time_scope=span_time_scope,
                    latest_time_scope=latest_time_scope,
                )
                + """,
        session_usage AS (
            SELECT project_id, member_session_id AS session_id,
                if(countIf(isNull(usage_cost)) > 0,
                   CAST(NULL, 'Nullable(Float64)'), """
                + deterministic_sum_sql("usage_cost")
                + """) AS member_total_cost,
                sum(usage_total_tokens) AS member_total_tokens
            FROM member_trace_usage
            GROUP BY project_id, member_session_id
        )"""
            )
            usage_join = "LEFT JOIN session_usage USING (project_id, session_id)"
        return f"""
        {ts_map_ctes}
        {candidate_session_cte}
        {eu_map_cte}
        {user_ctes},
        candidate_root_identities AS (
            SELECT DISTINCT {self._physical_identity_select_sql()}
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{root_span_time_scope}
            WHERE (parent_span_id IS NULL OR parent_span_id = '')
              {root_session_seed}
              {user_root_seed}
        ),
        latest_roots AS (
            SELECT
                project_id,
                trace_id,
                id,
                argMax(start_time, _peerdb_version) AS latest_start_time,
                argMax(tuple(parent_span_id), _peerdb_version).1 AS latest_parent_span_id,
                argMax(tuple(trace_session_id), _peerdb_version).1 AS latest_trace_session_id,
                argMax(_peerdb_is_deleted, _peerdb_version) AS latest_is_deleted
                {latest_metric_select}
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{self._replay_time_scope_sql(root_span_time_scope)}
              AND ({self._physical_group_by_sql()}) IN (
                  SELECT {self._physical_identity_names_sql()}
                  FROM candidate_root_identities
              )
            GROUP BY {self._physical_group_by_sql()}
        ),
        resolved_root_sessions AS (
            SELECT
                {resolved_session} AS session_id,
                project_id,
                latest_start_time AS start_time
                {resolved_metric_select}
            FROM latest_roots
            LEFT JOIN ts_survivor_map AS ts_remap
                ON latest_trace_session_id = ts_remap.any_id
            WHERE latest_is_deleted = 0{root_latest_time_scope}
              AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '')
              AND isNotNull(latest_trace_session_id)
              AND latest_trace_session_id != toUUID('{NIL_UUID}')
              {f"AND {root_value_clause}" if root_value_clause else ""}
        )
        {scalar_filter_ctes}
        {additional_root_ctes}
        {relational_membership_cte}
        {org_project_count_cte}
        {usage_ctes},
        sessions AS (
            SELECT
                session_id,
                min(start_time) AS session_start
                {session_metric_select}
                {org_project_count_select}
                {org_project_evidence_select}
            FROM resolved_root_sessions
            {usage_join}
            {org_project_count_join}
            WHERE 1 = 1
              {session_predicate}
              {user_membership}
              {root_membership}
            GROUP BY session_id
            {f"HAVING {aggregate_clause}" if aggregate_clause else ""}
        )
        """

    def build_filter_seed_page(
        self,
        *,
        slice_start: datetime,
        slice_end: datetime,
        limit: int,
        before_start_time: datetime | None = None,
        before_id: str | None = None,
        newer_seeds_are_held: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Seed a finite newest-first superset of session IDs.

        This query deliberately reads only raw root identity/order columns.
        Newer tombstones may create false-positive seeds, but cannot hide a
        live session; ``build_filter_match_query`` replays latest state before
        admitting any seed into the result.

        ``newer_seeds_are_held`` says that the caller still holds every session
        seeded above the keyset of this slice. Each session is then seeded once
        per slice, at its newest root, instead of again at each older root.
        """

        if not self.supports_bounded_filter_scan():
            raise ValueError("unsupported bounded session filter scan")
        # Seed rows contain only an identity/order tuple. Normal list reads use
        # raw session IDs so every adjacent slice avoids a broad FINAL remap;
        # the finite classifier resolves each raw ID to its survivor and expands
        # the complete consolidation group exactly once. Eval sampling retains
        # its canonical-ID hash contract below. Population proofs may acquire
        # the shared 512-row working set, while callers split exact latest-state
        # replay using the smaller recommended classifier batch.
        if limit <= 0 or limit > 512:
            raise ValueError("session seed limit must be between 1 and 512")
        if (before_start_time is None) != (before_id is None):
            raise ValueError("session keyset values must be provided together")
        request_start, request_end = self.parse_time_range(self.filters)
        if not request_start <= slice_start < slice_end <= request_end:
            raise ValueError("session seed slice must stay inside the request window")

        params: dict[str, Any] = {
            **self.params,
            "filter_slice_start": slice_start,
            "filter_slice_end": slice_end,
            "filter_slice_start_us": _unix_microseconds(slice_start),
            "filter_slice_end_us": _unix_microseconds(slice_end),
            "filter_seed_limit": int(limit),
        }
        _plans, residual = self._bounded_span_filter_parts()
        self._validate_bounded_relational_filters(residual)
        witness_fragment, witness_params = self._seed_witness_identity_gate(
            _plans, slice_start=slice_start, slice_end=slice_end
        )
        params.update(witness_params)
        scored_fragment, scored_params = self._scored_session_gate(residual)
        params.update(scored_params)
        datetime_predicate, datetime_params = self.bounded_datetime_exclusion_sql(
            self.filters,
            column="start_time",
            param_prefix="session_seed_time_exclusion",
        )
        # The helper deliberately accepts only a bare identifier. Qualify its
        # trusted output at the call site so ClickHouse's analyzer cannot
        # substitute the outer ``max(...) AS start_time`` aggregate alias back
        # into this physical-row predicate.
        datetime_predicate = datetime_predicate.replace(
            "start_time", "seed_spans.start_time"
        )
        params.update(datetime_params)
        datetime_fragment = (
            f"\n                  AND {datetime_predicate}"
            if datetime_predicate
            else ""
        )
        seed_keyset_template = ""
        if before_start_time is not None:
            if not slice_start <= before_start_time < slice_end:
                raise ValueError("session keyset must stay inside its slice")
            params["filter_before_start_time"] = before_start_time
            params["filter_before_start_time_us"] = _unix_microseconds(
                before_start_time
            )
            params["filter_before_session_id"] = str(before_id)
            seed_keyset_template = (
                "({start_time} < fromUnixTimestamp64Micro("
                "%(filter_before_start_time_us)s, 'UTC') OR ("
                "{start_time} = fromUnixTimestamp64Micro("
                "%(filter_before_start_time_us)s, 'UTC') AND "
                "toString({session_id}) < %(filter_before_session_id)s))"
            )
        outer_predicates: list[str] = []
        if seed_keyset_template and newer_seeds_are_held:
            outer_predicates.append(
                seed_keyset_template.format(
                    start_time="start_time", session_id="session_id"
                )
            )
            seed_keyset_template = ""
        # A session ranks by its oldest live root. Restrict raw roots before
        # taking their maximum so a held match remains reachable below a
        # continuation checkpoint, even when it also has a newer root.
        seed_keyset_fragment = (
            "\n              AND "
            + seed_keyset_template.format(
                start_time="seed_spans.start_time",
                session_id="seed_spans.trace_session_id",
            )
            if seed_keyset_template
            else ""
        )
        if self._bounded_sampling_rate is not None:
            params["bounded_sampling_salt"] = str(self._bounded_sampling_salt)
            params["bounded_sampling_rate"] = float(self._bounded_sampling_rate)
            outer_predicates.append(
                "modulo(cityHash64(%(bounded_sampling_salt)s, "
                "toString(session_id)), 100) < %(bounded_sampling_rate)s"
            )
        outer_where = (
            f"WHERE {' AND '.join(outer_predicates)}" if outer_predicates else ""
        )

        seed_source = f"""
            SELECT
                seed_spans.trace_session_id AS session_id,
                max(seed_spans.start_time) AS start_time
            FROM {self.TABLE} AS seed_spans
            PREWHERE {self.project_filter_sql()}
              AND seed_spans._peerdb_is_deleted = 0
              AND seed_spans.start_time >= fromUnixTimestamp64Micro(%(filter_slice_start_us)s, 'UTC')
              AND seed_spans.start_time < fromUnixTimestamp64Micro(%(filter_slice_end_us)s, 'UTC'){datetime_fragment}
            WHERE (seed_spans.parent_span_id IS NULL OR seed_spans.parent_span_id = '')
              AND isNotNull(seed_spans.trace_session_id)
              AND seed_spans.trace_session_id != toUUID('{NIL_UUID}'){witness_fragment}{scored_fragment}{seed_keyset_fragment}
            GROUP BY seed_spans.trace_session_id
        """
        if self._bounded_sampling_rate is not None:
            # Sampling is defined on the canonical public session ID. Keep the
            # pre-existing remap only for this internal sampled lane; moving the
            # hash to raw aliases would change which straddlers are selected.
            ts_map = survivor_map_subquery("trace_session_id_remap")
            resolved_session = resolved_id_expr("raw_trace_session_id", "seed_ts_remap")
            remapped_keyset_where = (
                "WHERE "
                + seed_keyset_template.format(
                    start_time="raw_roots.start_time",
                    session_id=resolved_session,
                )
                if seed_keyset_template
                else ""
            )
            seed_source = f"""
            SELECT
                {resolved_session} AS session_id,
                max(start_time) AS start_time
            FROM (
                SELECT
                    seed_spans.trace_session_id AS raw_trace_session_id,
                    seed_spans.start_time AS start_time
                FROM {self.TABLE} AS seed_spans
                PREWHERE {self.project_filter_sql()}
                  AND seed_spans._peerdb_is_deleted = 0
                  AND seed_spans.start_time >= fromUnixTimestamp64Micro(%(filter_slice_start_us)s, 'UTC')
                  AND seed_spans.start_time < fromUnixTimestamp64Micro(%(filter_slice_end_us)s, 'UTC'){datetime_fragment}
                WHERE (seed_spans.parent_span_id IS NULL OR seed_spans.parent_span_id = '')
                  AND isNotNull(seed_spans.trace_session_id)
                  AND seed_spans.trace_session_id != toUUID('{NIL_UUID}')
            ) AS raw_roots
            LEFT JOIN ({ts_map}) AS seed_ts_remap
                ON raw_trace_session_id = seed_ts_remap.any_id
            {remapped_keyset_where}
            GROUP BY session_id
            """
        query = f"""
        WITH seed_sessions AS (
            {seed_source}
        )
        SELECT session_id, start_time
        FROM seed_sessions
        {outer_where}
        ORDER BY start_time DESC, toString(session_id) DESC
        LIMIT %(filter_seed_limit)s
        """
        return query, params

    def build_filter_match_query(
        self,
        candidate_ids: list[str],
        *,
        candidate_full_state: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Classify at most 200 session IDs against exact latest root state."""

        session_ids = tuple(
            dict.fromkeys(str(value) for value in candidate_ids if value)
        )
        if not session_ids:
            return "", {}
        if len(session_ids) > 200:
            raise ValueError("candidate session batch exceeds bounded limit")
        if not self.supports_bounded_filter_scan():
            raise ValueError("unsupported bounded session filter scan")

        plans, residual = self._bounded_span_filter_parts()
        has_eval_filters, relational_filters = (
            self._validate_bounded_relational_filters(residual)
        )
        if self.project_ids is not None:
            # The eval log has no project column.  Org reads therefore compile
            # has_eval through the same project-branched trace predicate as the
            # other relational leaves, where config ids and a spans join bind
            # each textual trace id back to its tenant.
            relational_filters = [*has_eval_filters, *relational_filters]
            has_eval_values: tuple[bool, ...] = ()
        else:
            has_eval_values = self._bounded_has_eval_values(has_eval_filters)
        start_date, end_date = self.parse_time_range(self.filters)
        params: dict[str, Any] = {
            **self.params,
            "start_date": start_date,
            "end_date": end_date,
            "bounded_match_limit": len(session_ids),
        }
        has_explicit_time_filter = any(
            (item.get("column_id") or item.get("columnId"))
            in {"created_at", "start_time"}
            for item in self._native_session_filters()
        )
        scope_to_request_window = not candidate_full_state or has_explicit_time_filter
        eval_ctes, eval_predicates, eval_params = self._bounded_eval_membership_ctes(
            has_eval_values=has_eval_values,
            # This residual also derives finite trace IDs from resolved roots.
            scope_to_request_window=False,
        )
        params.update(eval_params)
        relational_ctes, relational_predicates, relational_params = (
            self._bounded_relational_membership_plan(
                relational_filters,
                scope_to_request_window=scope_to_request_window,
                available_params=params,
            )
        )
        params.update(relational_params)
        candidate_ctes = self._candidate_session_ctes(
            params,
            candidate_session_ids=session_ids,
            root_filter_plans=tuple(plans),
            candidate_full_state=candidate_full_state,
            include_trace_id=bool(has_eval_values or relational_filters),
            additional_root_ctes=f"{eval_ctes}{relational_ctes}",
            root_membership_predicates=(
                *eval_predicates,
                *relational_predicates,
            ),
        )

        query = f"""
        WITH
        {candidate_ctes}
        SELECT session_id, session_start AS start_time
            {", project_id, project_count" if self.project_ids is not None else ""}
        FROM sessions
        ORDER BY start_time DESC, toString(session_id) DESC
        LIMIT %(bounded_match_limit)s
        """
        return query, params

    def build_filter_match_query_from_seed_rows(
        self,
        candidate_rows: list[dict[str, Any]],
    ) -> tuple[str, dict[str, Any]]:
        """Reclassify all aliases and publish only canonical latest-root order."""
        return self.build_filter_match_query(
            [str(row["session_id"]) for row in candidate_rows if row.get("session_id")]
        )

    def build_candidate_page_query(self) -> tuple[str, dict[str, Any]]:
        """Select only the exact session page from physical latest root spans.

        Unlike the historical query, this first pass does not read cost/token/
        enrichment columns for every session. It replays the direct-write
        schema-specific physical replacement identity with
        latest-wins tombstone semantics. When membership or ordering depends on
        aggregate/message metrics, only their narrow columns are computed before
        the page. Usage replays live member spans, not root-only placeholders;
        full content/attribute enrichment remains page-scoped.
        """

        if not self.supports_candidate_first_page():
            raise ValueError("session request is not candidate-page safe")
        self.start_date, self.end_date = self.parse_time_range(self.filters)
        params = {
            **self.params,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "limit": self.page_size + 1,
            "offset": self.page_number * self.page_size,
        }
        candidate_ctes = self._candidate_session_ctes(
            params, root_filter_plans=self._candidate_scalar_page_plans() or ()
        )
        order_clause = self._candidate_order_clause()
        query = f"""
        WITH
        {candidate_ctes}
        SELECT
            session_id,
            session_start,
            {"project_id," if self.project_ids is not None else ""}
            {"project_count," if self.project_ids is not None else ""}
            {"max(project_count) OVER() AS max_project_count," if self.project_ids is not None else ""}
            count() OVER() AS total_count
        FROM sessions
        {order_clause}
        LIMIT %(limit)s
        OFFSET %(offset)s
        """
        return query, params

    def page_admission_reads_the_root_set(self) -> bool:
        """Whether a page predicate is a function of the root SET, not of roots.

        Most of this statement turns on root EXISTENCE: a session is a
        candidate because it has a live root, and it ranks by the earliest one.
        Some predicates are not like that.  ``duration`` is a ``dateDiff`` over
        the min and max of a session's whole live-root set, ``traces_count`` a
        ``uniqExact``, and ``first_message``/``last_message`` an
        ``argMin``/``argMax``. Cost and tokens join the full-window member usage;
        they retain this conservative whole-root admission gate too -
        ``_build_having_clauses`` turns any of them into a ``HAVING`` over
        ``resolved_root_sessions``.  The org-scope identity-collision guard is
        the same shape with its comparison in Python: ``uniqExact(project_id)``
        over that relation, which the view refuses a page for once it exceeds
        one.

        Each of these changes VALUE when the relation loses roots, rather than
        only losing a session that could not have been published anyway, which
        is why the root scan's upper bound cannot be narrowed under them.  See
        ``build_candidate_cursor_page_query``.  ``_build_having_clauses`` is
        asked rather than re-deriving its column set here: a second copy of
        that set is how the next sibling of this defect gets written.  The
        throwaway ``params`` keeps the question free of side effects.
        """

        return bool(self._build_having_clauses(params={})) or (
            self.project_ids is not None
        )

    # How ``CANDIDATE_ROOT_SCAN_FLOOR_PARAM`` renders in a statement's text:
    # what a statement that HAS a root scan carries and a fused one does not.
    _CANDIDATE_ROOT_SCAN_FLOOR_TOKEN = f"%({CANDIDATE_ROOT_SCAN_FLOOR_PARAM})s"

    def candidate_slice_narrows_root_scan(self) -> bool:
        """Whether a raised floor changes what the candidate statement reads.

        ``build_candidate_cursor_page_query`` binds the floor into
        ``CANDIDATE_ROOT_SCAN_FLOOR_PARAM`` and the root scan is the only scan
        that reads it. On the user-detail scalar route there is no root scan
        to read it: ``_candidate_session_ctes`` fuses root-ness into the
        all-span replay that the user's own sessions seed and returns before
        the root CTEs are emitted, so a "slice" of that statement is the
        unsliced statement byte for byte and reads the same rows. Measured on
        the high-volume tenant through the view's own entry point at three,
        six and twelve months: eleven or twelve density probes and one or two
        "slices" around the unsliced statement, every candidate statement
        reading the same 7.1-7.4 M rows, 4.3-6.9 s of page wall for a page
        the unsliced statement alone answered in 1.3-1.8 s warm.

        The question is put to the rendered statement rather than to a copy
        of the route condition: whichever route the builder takes, a statement
        whose text carries the floor binding is one the floor narrows, and a
        statement whose text does not is one it cannot. The render is Python
        only and binds into its own copy of ``params``; the one builder state
        it writes is ``start_date`` and ``end_date``, which
        ``build_candidate_cursor_page_query`` re-parses from the filters on
        every call and which the page render then sets to the same values.
        """

        query, _params = self.build_candidate_cursor_page_query()
        return self._CANDIDATE_ROOT_SCAN_FLOOR_TOKEN in query

    def build_candidate_cursor_page_query(
        self,
        *,
        before_start_time: datetime | None = None,
        before_session_id: str | None = None,
        scan_start_time: datetime | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Select an exact finite-identity cursor page in stable root order.

        The cursor order is the same total order as the numbered default page:
        ``(session_start DESC, session_id DESC)``.  ``remaining_count`` is
        evaluated after the keyset predicate, so the view can reconstruct an
        exact current total as ``seen_rows + remaining_count`` without an
        offset scan or a second count statement.

        ``scan_start_time`` raises the floor of the ROOT scan to a newer moment
        inside the request window. The SQL text is unchanged - only the window
        bindings move - so this is the same statement, reading fewer roots.

        IT RAISES THE FLOOR OF THE ROOT SCAN AND OF NOTHING ELSE. A session is
        discovered by two pieces of evidence, and only one of them is a root.
        The other - the span that proves the session matches the filter, an
        end-user id, a scalar attribute, the raw witness - can sit on ANY span
        in the session, so the scans that gather it keep the request window
        (``start_date_us``/``end_date_us``). Narrow those too and a session
        whose root is inside the slice is never discovered at all, its true
        start is never compared against the page, and a row that belongs on the
        page is silently replaced by one that ranks below it. Root evidence is
        safe to narrow by exactly the inference that fails there: a root the
        slice cannot see is a root below the floor, so that session's true
        start is below every row the slice can publish.

        A raised floor makes the statement's ``session_start`` a **candidate**
        order rather than the canonical one: a session whose first root lies
        below the floor keeps only the roots inside the slice, so its start is
        inflated and it can rank anywhere. The slice is therefore a discovery
        pass whose rows MUST be re-resolved over the whole request window
        (``build_filter_match_query``) before publication; that two-phase
        contract lives in ``selectors.session_candidate_slice`` and is the only
        supported caller of this argument.

        A sliced continuation ALSO narrows the ROOT scan's UPPER bound to the
        cursor instant, and that ceiling is a cost lever rather than a
        correctness requirement. A session the ceiling hides has no root in
        [floor, cursor] at all, so with the floor raised its earliest root is
        below the floor, and the gate's rule (2) already places it beneath
        every row the slice can publish. The ceiling is a root argument too, so
        like the floor it moves the root bindings only: membership evidence
        above the cursor instant can be the only proof a session matches.

        THE CEILING IS EXACT ONLY WHILE ADMISSION TURNS ON ROOT EXISTENCE. A
        reviewer found the sibling of the membership defect above: some page
        predicates are a function of the root SET rather than of root
        existence - the ``traces_count``/``duration``/``total_cost``/
        ``total_tokens``/message ``HAVING`` over ``resolved_root_sessions``,
        and the org-scope ``uniqExact(project_id)`` collision guard. Truncating
        the set ABOVE the cursor changes such a predicate's VALUE without
        changing the session's rank: roots at cursor-10h, cursor+2h and
        cursor+3h are three traces to ``traces_count > 2`` and one to the
        ceiling-bounded relation, so the session fails the ``HAVING``, never
        enters ``sessions``, and is absent from both the rows and the count -
        while its true start sits ABOVE the floor and BELOW the cursor, exactly
        where rule (2) claims nothing can hide. The floor cannot do this: a set
        the floor truncates belongs to a session with a root below the floor,
        hence a true start below every publishable row.

        So the ceiling is bound to the cursor instant only when
        ``page_admission_reads_the_root_set()`` is false, and otherwise stays
        at the request end. Computing those aggregates over a wider relation
        while the keyset kept the bounded one was the alternative, and it
        cannot read fewer rows: the aggregate relation and the keyset relation
        are the same physical scan, so widening one widens the scan and the
        second relation only duplicates the ``argMax`` replay over rows already
        read. The narrowing is exact for the unsliced statement too, but it is
        applied only alongside a raised floor so the whole-window statement
        keeps its current bindings.
        """

        if not self.supports_candidate_cursor_page():
            raise ValueError("session request is not candidate-cursor safe")
        if (before_start_time is None) != (before_session_id is None):
            raise ValueError("session cursor keyset values must be provided together")

        self.start_date, self.end_date = self.parse_time_range(self.filters)
        params: dict[str, Any] = {
            **self.params,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "limit": self.page_size + 1,
        }
        if scan_start_time is not None:
            # Bind the floor into this statement's own params, and into the
            # ROOT scan's bindings only. The request window stays on
            # ``start_date_us``/``end_date_us``, which is what the membership
            # scans inside this statement - and the full-state re-resolution of
            # its candidates - have to read.
            if not self.start_date <= scan_start_time < self.end_date:
                raise ValueError("candidate scan floor must stay inside the window")
            params[CANDIDATE_ROOT_SCAN_FLOOR_PARAM] = _unix_microseconds(
                scan_start_time
            )
            if (
                before_start_time is not None
                and not self.page_admission_reads_the_root_set()
            ):
                # Half-open upper bound, so the cursor instant itself is read:
                # a session tied on the cursor start is separated by the id
                # tie-break in the keyset clause below, not by the scan.
                # Withheld when a page predicate reads the root SET, because
                # truncating the set above the cursor changes that predicate's
                # value while leaving the session's rank where it was.
                params["candidate_root_scan_end_us"] = (
                    _unix_microseconds(before_start_time) + 1
                )
        keyset_clause = ""
        if before_start_time is not None:
            params["cursor_before_start_us"] = _unix_microseconds(before_start_time)
            params["cursor_before_session_id"] = str(before_session_id)
            keyset_clause = """
        WHERE session_start < fromUnixTimestamp64Micro(
                  %(cursor_before_start_us)s, 'UTC'
              )
           OR (
               session_start = fromUnixTimestamp64Micro(
                   %(cursor_before_start_us)s, 'UTC'
               )
               AND session_id < toUUID(%(cursor_before_session_id)s)
           )
            """

        candidate_ctes = self._candidate_session_ctes(
            params, root_filter_plans=self._candidate_scalar_page_plans() or ()
        )
        query = f"""
        WITH
        {candidate_ctes}
        SELECT
            session_id,
            session_start,
            {"project_id," if self.project_ids is not None else ""}
            {"project_count," if self.project_ids is not None else ""}
            {"max(project_count) OVER() AS max_project_count," if self.project_ids is not None else ""}
            count() OVER() AS remaining_count
        FROM sessions
        {keyset_clause}
        ORDER BY session_start DESC, session_id DESC
        LIMIT %(limit)s
        """
        return query, params

    def build_candidate_count_query(self) -> tuple[str, dict[str, Any]]:
        """Count exact candidate sessions when an out-of-range page is empty.

        ``count() OVER()`` has no carrier row on an empty page.  This fallback
        repeats only the physical identity/latest-state selector; it does not
        run the historical content/cost/token aggregation.
        """

        if not self.supports_candidate_first_page():
            raise ValueError("session request is not candidate-page safe")
        start_date, end_date = self.parse_time_range(self.filters)
        params = {
            **self.params,
            "start_date": start_date,
            "end_date": end_date,
        }
        candidate_ctes = self._candidate_session_ctes(
            params, root_filter_plans=self._candidate_scalar_page_plans() or ()
        )
        query = f"""
        WITH
        {candidate_ctes}
        SELECT count() AS total{", max(project_count) AS max_project_count" if self.project_ids is not None else ""}
        FROM sessions
        """
        return query, params

    # Column carrying each attribute payload out of the fused page hydration,
    # paired with the key the page's attribute merge reads it back under.
    PAGE_ATTRIBUTE_ARRAY_COLUMNS: tuple[tuple[str, str], ...] = (
        ("session_attribute_json_list", "span_attributes_raw"),
        ("session_attribute_string_list", "span_attr_str"),
        ("session_attribute_number_list", "span_attr_num"),
        ("session_resource_mark_list", "has_resource_mark"),
    )

    def _page_attribute_fragments(self) -> dict[str, str]:
        """Root-span attribute SQL the fused page hydration carries.

        Only the physical attribute columns differ between the legacy and the
        CH25 span schemas, so the v2 builder overrides this fragment set and
        inherits the rest of the statement unchanged.  The projection aliases
        are deliberately schema-neutral: a legacy alias in an emitted SELECT
        list is rewritten by the v2 boundary and would rename the result key.

        Each root also carries one flag: whether any stored row of the root
        holds, in its resource attributes text, a token of a simulation mark
        or link key. It is a text pre-filter (it may be set for a row the
        evidence read then finds unmarked) and never selects the resource
        values, so the page can start its trace evidence read for a mark held
        there.
        """
        from tracer.services.simulation_recordings import (
            _EXTRA_TOKENS,
            _sql_array,
        )

        resource_tokens = _sql_array(_EXTRA_TOKENS)
        return {
            "latest": f"""
                argMax(tuple(span_attributes_raw), _peerdb_version).1 AS latest_span_attributes_raw,
                argMax(span_attr_str, _peerdb_version) AS latest_span_attr_str,
                argMax(span_attr_num, _peerdb_version) AS latest_span_attr_num,
                max(multiSearchAny(resource_attributes_raw, {resource_tokens})) AS root_resource_mark,
            """.strip(),
            "projection": """
                latest_span_attributes_raw AS session_attribute_json,
                latest_span_attr_str AS session_attribute_string,
                latest_span_attr_num AS session_attribute_number,
                root_resource_mark AS session_resource_mark,
            """.strip(),
            "present": """
                (latest_span_attributes_raw != '{}' AND latest_span_attributes_raw != '')
                OR length(mapKeys(latest_span_attr_str)) > 0
                OR length(mapKeys(latest_span_attr_num)) > 0
                OR root_resource_mark != 0
            """.strip(),
            "arrays": """
            groupArrayIf(session_attribute_json, has_span_attributes) AS session_attribute_json_list,
            groupArrayIf(session_attribute_string, has_span_attributes) AS session_attribute_string_list,
            groupArrayIf(session_attribute_number, has_span_attributes) AS session_attribute_number_list,
            groupArrayIf(session_resource_mark, has_span_attributes) AS session_resource_mark_list
            """.strip(),
        }

    @classmethod
    def expand_page_attribute_rows(cls, rows) -> list[dict[str, Any]]:
        """Expand the fused hydration's attribute arrays back to root rows.

        The statement reads each page root once and returns its attribute
        payloads as parallel per-session arrays (one entry per root that
        carries attributes, in the pre-fusion row order of a single read).
        The page's attribute merge still consumes one dict per root, and is
        insensitive to row order, so the arrays are unzipped here.
        """
        expanded: list[dict[str, Any]] = []
        for row in rows:
            session_id = str(row.get("session_id", ""))
            columns = [
                (key, list(row.get(array_column) or []))
                for array_column, key in cls.PAGE_ATTRIBUTE_ARRAY_COLUMNS
            ]
            width = max((len(values) for _key, values in columns), default=0)
            for index in range(width):
                entry: dict[str, Any] = {"session_id": session_id}
                for key, values in columns:
                    if index < len(values):
                        entry[key] = values[index]
                expanded.append(entry)
        return expanded

    def _page_hydration_source_ctes(self, params, *, roots, members, messages):
        """Source seam; usage, message fallback and zipped attributes stay shared."""
        return roots, members, messages

    def _page_attribute_output_columns(self) -> tuple[str, ...]:
        """The per-session attribute arrays the page hydration returns."""
        return tuple(column for column, _key in self.PAGE_ATTRIBUTE_ARRAY_COLUMNS)

    def _page_message_value_sql(self) -> str:
        """What the page hydration selects as a root's or member's message:
        the stored ``input``. A subclass may select a value that carries the
        input (and keep ``_page_message_present_sql`` in step)."""
        return "input"

    def _page_message_present_sql(self, expression: str) -> str:
        """Whether a selected page message is non-empty."""
        return f"{expression} != ''"

    def _candidate_root_identities_cte(
        self, *, physical_time_scope: str, select: str | None = None
    ) -> str:
        """Every physical root version that names a page session, any version.

        A root span version within the discovery time scope whose session is
        a candidate, or an alias of one in ``ts_survivor_map``. The page
        hydration projects the physical identity (the default); ``select``
        projects other columns of the same rows, so a statement outside the
        hydration derives its keys from the very rows the hydration does.
        """
        identity_select = (
            self._physical_identity_select_sql() if select is None else select
        )
        return f"""candidate_root_identities AS (
            SELECT DISTINCT {identity_select}
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{physical_time_scope}
              AND (
                  trace_session_id IN %(candidate_session_ids)s
                  OR trace_session_id IN (
                      SELECT any_id
                      FROM ts_survivor_map
                      WHERE survivor_id IN %(candidate_session_ids)s
                  )
              )
              AND (parent_span_id IS NULL OR parent_span_id = '')
        )"""  # noqa: S608 - fragments built in code; values are bound

    def _candidate_member_identities_ctes(
        self,
        *,
        session_source: str,
        physical_time_scope: str,
        select: str | None = None,
    ) -> str:
        """The scoped sessions and every physical member version naming one.

        Any span version within the discovery time scope whose
        ``(project_id, session)`` is a scoped pair of ``session_source``, or
        an alias of one in ``ts_survivor_map``. The hydration projects the
        physical identity (the default); ``select`` projects other columns
        of the same rows, as ``_candidate_root_identities_cte`` does.
        """
        # PREWHERE, like FINAL, belongs to physical storage, not a resolved CTE.
        is_resolved_source = self._has_resolved_span_source()
        source_filter = "WHERE" if is_resolved_source else "PREWHERE"
        identity_select = (
            self._physical_identity_select_sql() if select is None else select
        )
        return f"""member_session_scope AS (
            SELECT DISTINCT project_id, session_id FROM {session_source}
        ),
        candidate_member_identities AS (
            SELECT DISTINCT {identity_select}
            FROM {self.TABLE}
            {source_filter} {self.project_filter_sql()}{physical_time_scope}
              AND (project_id, trace_session_id) IN (
                  SELECT project_id, session_id FROM member_session_scope
                  UNION ALL
                  SELECT scope.project_id, remap.any_id
                  FROM member_session_scope AS scope
                  INNER JOIN ts_survivor_map AS remap
                      ON scope.session_id = remap.survivor_id
              )
        )"""  # noqa: S608 - fragments built in code; values are bound

    def _session_member_ctes(
        self,
        *,
        session_source: str,
        physical_time_scope: str,
        latest_time_scope: str,
        include_messages: bool = False,
    ) -> str:
        """Replay light member state for scoped sessions, then reduce per trace.

        Selection and hydration share the physical winner, coverage flags and
        summary accounting. The relation stays in ClickHouse; no period-wide
        member array or Python aggregation is needed. CDC nullable numeric
        values become zero only AFTER winner selection, matching sum's legacy
        null semantics; separate coverage flags keep unknown cost nullable.
        Content is read only by hydration's finite message-key lookup (the CDC
        schema lacks lengths).
        """
        # PREWHERE, like FINAL, belongs to physical storage, not a resolved CTE.
        is_resolved_source = self._has_resolved_span_source()
        source_filter = "WHERE" if is_resolved_source else "PREWHERE"
        identity_select = self._physical_identity_select_sql()
        identity_names = self._physical_identity_names_sql()
        group_by = self._physical_group_by_sql()
        member_identity_scope = f"""({group_by}) IN (
                      SELECT {identity_names} FROM candidate_member_identities
                  )"""
        if is_resolved_source:
            # Winners already have canonical membership. Re-reading the CTE to
            # acquire their physical keys repeats the whole bounded source plan.
            member_identity_scope = """(project_id, trace_session_id) IN (
                      SELECT project_id, session_id FROM member_session_scope
                  )"""
        resolved_session = resolved_id_expr("latest_trace_session_id", "member_remap")
        coverage = usage_coverage_sql(
            attrs=self._COST_ATTRIBUTE_MAP, include_summary=True
        )
        message_length = (
            f", argMax(tuple({self._INPUT_LENGTH_SQL}), _peerdb_version).1 AS latest_input_length"
            if include_messages
            else ""
        )
        message_rank = (
            """,
                (latest_parent_span_id IS NULL OR latest_parent_span_id = '') AS latest_is_root,
                multiIf(
                    latest_is_root AND latest_input_length > 0, 0,
                    latest_observation_type = 'llm' AND latest_input_length > 0, 1,
                    latest_is_root, 2, 3
                ) AS message_rank"""
            if include_messages
            else ""
        )
        member_identities = self._candidate_member_identities_ctes(
            session_source=session_source,
            physical_time_scope=physical_time_scope,
        )
        return f"""
        {member_identities},
        session_members AS (
            SELECT
                {resolved_session} AS member_session_id,
                {identity_names},
                id AS latest_id,
                latest_parent_span_id,
                latest_name,
                latest_observation_type,
                ifNull(latest_members.latest_prompt_tokens, 0) AS latest_prompt_tokens,
                ifNull(latest_members.latest_completion_tokens, 0) AS latest_completion_tokens,
                latest_start_time,
                ifNull(latest_members.latest_cost, 0) AS latest_cost,
                ifNull(latest_members.latest_total_tokens, 0) AS latest_total_tokens,
                latest_usage_coverage,
                latest_source_summary_present
                {message_rank}
            FROM (
                SELECT
                    {identity_select},
                    argMax(start_time, _peerdb_version) AS latest_start_time,
                    argMax(tuple(parent_span_id), _peerdb_version).1 AS latest_parent_span_id,
                    argMax(tuple(trace_session_id), _peerdb_version).1 AS latest_trace_session_id,
                    argMax(tuple(observation_type), _peerdb_version).1 AS latest_observation_type,
                    argMax(tuple(name), _peerdb_version).1 AS latest_name,
                    argMax(tuple(prompt_tokens), _peerdb_version).1 AS latest_prompt_tokens,
                    argMax(tuple(completion_tokens), _peerdb_version).1 AS latest_completion_tokens,
                    argMax(tuple(cost), _peerdb_version).1 AS latest_cost,
                    argMax(tuple(total_tokens), _peerdb_version).1 AS latest_total_tokens,
                    argMax({coverage}, _peerdb_version) AS latest_usage_coverage,
                    argMax({source_summary_sql(attrs=self._COST_ATTRIBUTE_MAP)},
                           _peerdb_version) AS latest_source_summary_present,
                    argMax(_peerdb_is_deleted, _peerdb_version) AS latest_is_deleted
                    {message_length}
                FROM {self.TABLE}
                {source_filter} {self.project_filter_sql()}{self._replay_time_scope_sql(physical_time_scope)}
                  AND {member_identity_scope}
                GROUP BY {group_by}
            ) AS latest_members
            LEFT JOIN ts_survivor_map AS member_remap
                ON latest_trace_session_id = member_remap.any_id
            WHERE latest_is_deleted = 0{latest_time_scope}
              AND (project_id, {resolved_session}) IN (
                  SELECT project_id, session_id FROM member_session_scope
              )
        ),
        {self._session_member_usage_cte(include_messages=include_messages)}
        """

    def _session_member_usage_cte(self, *, include_messages=False):
        """Use one coverage-aware reducer for native and pinned member sources."""
        identity_names = self._physical_identity_names_sql()
        message_aggregates = (
            f""",
                minIf(latest_start_time, latest_is_root) AS trace_root_start,
                countIf(latest_is_root) > 0 AS trace_has_root,
                argMinIf(tuple({identity_names}),
                    tuple(message_rank, latest_start_time, id),
                    message_rank < 3) AS trace_message_key"""
            if include_messages
            else ""
        )
        usage = self._member_trace_usage_select(
            "session_members",
            include_messages=include_messages,
            message_aggregates=message_aggregates,
        )
        return f"member_trace_usage AS ({usage})"

    @staticmethod
    def _member_trace_usage_select(
        source: str,
        *,
        include_messages: bool = False,
        message_aggregates: str = "",
        deterministic_cost: bool = True,
    ) -> str:
        """Reduce latest live member spans to one usage row per session trace.

        ``source`` projects project_id, member_session_id, trace_id and the
        ``latest_`` usage columns, coverage tuple and source-summary witness.
        The list replays them from storage; sampling reads them from its frozen
        snapshot. Sharing this reducer keeps wrapper summaries, nonadditive
        spans and unknown cost identical on both paths.
        """
        return f"""
            SELECT project_id, member_session_id, trace_id,
                usage_metrics.1 AS usage_cost_unknown,
                usage_metrics.2 AS usage_cost,
                usage_metrics.3 AS usage_total_tokens,
                usage_metrics.4 AS usage_prompt_tokens,
                usage_metrics.5 AS usage_completion_tokens,
                usage_metrics.6 AS usage_source_summary_present,
                usage_metrics.7 AS usage_request_count
                {", trace_root_start, trace_has_root, trace_message_key" if include_messages else ""}
            FROM (
                SELECT project_id, member_session_id, trace_id,
                    {usage_aggregate_sql(prefix="latest_", coverage="latest_usage_coverage", source_summary="latest_source_summary_present", materialized=True, deterministic_cost=deterministic_cost)}
                    {message_aggregates}
                FROM {source}
                GROUP BY project_id, member_session_id, trace_id
            ) AS member_trace_usage_state
            ARRAY JOIN trace_usage_metrics AS usage_metrics
        """

    @staticmethod
    def _session_usage_rollup_select(
        source: str,
        *,
        session_alias: str,
        deterministic_cost: bool = True,
    ) -> str:
        """Session usage from per-trace rows: unknown cost in any trace is NULL."""
        cost_sum = (
            deterministic_sum_sql("usage_cost")
            if deterministic_cost
            else "sum(usage_cost)"
        )
        return f"""SELECT project_id, member_session_id AS {session_alias},
                    if(countIf(isNull(usage_cost)) > 0,
                       CAST(NULL, 'Nullable(Float64)'), {cost_sum}) AS session_usage_cost,
                    sum(usage_total_tokens) AS session_usage_tokens
                FROM {source}
                GROUP BY project_id, member_session_id"""

    def build_page_hydration_query(
        self, session_ids: list[str]
    ) -> tuple[str, dict[str, Any]]:
        """Hydrate an already selected <=200-session page in one statement.

        The page aggregates, its first/last message and its root-span
        attributes all replay the SAME page-scoped latest-state roots.  Reading
        them once and projecting every payload from that one scan returns the
        same rows, in the same order, with the union of the columns the three
        separate hydrations used to return.

        Cost and tokens sum every live member span of the session in the
        window, as the session detail does, not just the roots: a trace's
        LLM children carry its usage (OpenRouter Broadcast roots carry none,
        and neither do traceAI agent roots).  A session's first/last message
        stays the root input of its first/last trace whenever that root has
        one; only an empty one falls back to the trace's first LLM span with
        input.  The member pass reads light columns only and keeps one
        message key per trace; the page's at most two message inputs per
        session are then read by exact physical key, so no span content
        beyond those is read.
        """

        ids = tuple(dict.fromkeys(str(value) for value in session_ids if value))
        if not ids:
            return "", {}
        if len(ids) > 200:
            raise ValueError("candidate session page exceeds bounded limit")
        start_date, end_date = self.parse_time_range(self.filters)
        params = {
            **self.params,
            "start_date": start_date,
            "end_date": end_date,
            "candidate_session_ids": ids,
        }
        # Hydration owns a finite page (<=200 IDs). Reuse the candidate-scoped
        # remap so a page read cannot materialize the tenant-global bridge.
        ts_map_ctes = self._candidate_survivor_map_ctes(params, ids)
        resolved_session = resolved_id_expr("latest_trace_session_id", "ts_remap")
        physical_time_scope = self._physical_time_scope_sql()
        latest_time_scope = self._latest_time_scope_sql(
            params, param_prefix="build_page_hydration_query_latest_time"
        )
        member_latest_time_scope = self._latest_time_scope_sql(
            params, param_prefix="build_page_hydration_query_member_time"
        )
        identity_names = self._physical_identity_names_sql()
        group_by = self._physical_group_by_sql()
        attributes = self._page_attribute_fragments()
        attribute_columns = ",\n            ".join(
            f"root_page.{array_column} AS {array_column}"
            for array_column in self._page_attribute_output_columns()
        )
        # CH25 inlines relational CTEs at every use. Materialize only this
        # finite page's admitted (project, session) pairs, so the member seed
        # and winner checks do not each rebuild the root replay plan.
        member_ctes = self._session_member_ctes(
            session_source="hydration_member_scope",
            physical_time_scope=physical_time_scope,
            latest_time_scope=member_latest_time_scope,
            include_messages=True,
        )
        root_identities = self._candidate_root_identities_cte(
            physical_time_scope=physical_time_scope
        )
        roots, members, messages = self._page_hydration_source_ctes(
            params,
            roots=f"""
        {ts_map_ctes},
        {root_identities},
        latest_roots AS (
            SELECT
                project_id,
                trace_id,
                id,
                argMax(start_time, _peerdb_version) AS latest_start_time,
                argMax(tuple(parent_span_id), _peerdb_version).1 AS latest_parent_span_id,
                argMax(tuple(trace_session_id), _peerdb_version).1 AS latest_trace_session_id,
                argMax(tuple(end_time), _peerdb_version).1 AS latest_end_time,
                argMax(tuple(cost), _peerdb_version).1 AS latest_cost,
                argMax({self._COST_ATTRIBUTE_MAP}, _peerdb_version) AS latest_cost_attrs,
                argMax(tuple(total_tokens), _peerdb_version).1 AS latest_total_tokens,
                argMax(tuple({self._page_message_value_sql()}), _peerdb_version).1 AS latest_input,
                {attributes["latest"]}
                argMax(_peerdb_is_deleted, _peerdb_version) AS latest_is_deleted
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{self._replay_time_scope_sql(physical_time_scope)}
              AND ({group_by}) IN (
                  SELECT {identity_names}
                  FROM candidate_root_identities
              )
            GROUP BY {group_by}
        ),
        resolved_roots AS (
            SELECT
                {resolved_session} AS session_id,
                project_id,
                trace_id,
                latest_start_time AS start_time,
                latest_end_time AS end_time,
                latest_cost AS cost,
                latest_cost_attrs AS {self._COST_ATTRIBUTE_MAP},
                latest_total_tokens AS total_tokens,
                latest_input AS input,
                {attributes["projection"]}
                ({attributes["present"]}) AS has_span_attributes
            FROM latest_roots
            LEFT JOIN ts_survivor_map AS ts_remap
                ON latest_trace_session_id = ts_remap.any_id
            WHERE latest_is_deleted = 0{latest_time_scope}
              AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '')
              AND {resolved_session} IN %(candidate_session_ids)s
        )""",
            members=member_ctes,
            messages=f"""
        message_inputs AS (
            SELECT
                groupArray(message_key) AS message_keys,
                groupArray(message_input) AS message_input_values
            FROM (
                SELECT
                    tuple({group_by}) AS message_key,
                    argMax(tuple({self._page_message_value_sql()}), _peerdb_version).1 AS message_input
                FROM {self.TABLE}
                PREWHERE {self.project_filter_sql()}{self._replay_time_scope_sql(physical_time_scope)}
                  AND ({group_by}) IN (
                      SELECT arrayJoin([first_message_key, last_message_key])
                      FROM member_rollup
                  )
                GROUP BY {group_by}
            )
        )""",
        )
        query = f"""
        WITH
        {roots},
        root_page AS (
            SELECT
                session_id,
                min(start_time) AS session_start,
                max(end_time) AS session_end,
                dateDiff('millisecond', min(start_time), max(end_time)) / 1000.0 AS duration,
                {self._COST_AGGREGATE} AS root_total_cost,
                sum(total_tokens) AS root_total_tokens,
                uniqExact(trace_id) AS traces_count,
                argMin(input, start_time) AS root_first_message,
                argMax(input, start_time) AS root_last_message,
                {attributes["arrays"]}
            FROM resolved_roots
            GROUP BY session_id
        ),
        (
            SELECT groupArray(tuple(project_id, session_id))
            FROM (SELECT DISTINCT project_id, session_id FROM resolved_roots)
        ) AS hydration_member_scope_rows,
        hydration_member_scope AS (
            SELECT
                tupleElement(scope_row, 1) AS project_id,
                tupleElement(scope_row, 2) AS session_id
            FROM (SELECT arrayJoin(hydration_member_scope_rows) AS scope_row)
        ),
        {members},
        (
            SELECT groupArray(tuple(
                member_session_id, member_total_cost, member_total_tokens,
                first_message_key, last_message_key,
                member_source_summary_present, member_request_count
            ))
            FROM (
                SELECT
                    member_session_id,
                    if(countIf(isNull(usage_cost)) > 0,
                       CAST(NULL, 'Nullable(Float64)'), {deterministic_sum_sql("usage_cost")}) AS member_total_cost,
                    sum(usage_total_tokens) AS member_total_tokens,
                    max(usage_source_summary_present) AS member_source_summary_present,
                    sum(usage_request_count) AS member_request_count,
                    argMinIf(trace_message_key, tuple(trace_root_start, trace_id),
                        trace_has_root) AS first_message_key,
                    argMaxIf(trace_message_key, tuple(trace_root_start, trace_id),
                        trace_has_root) AS last_message_key
                FROM member_trace_usage
                GROUP BY member_session_id
            )
        ) AS member_rollup_rows,
        member_rollup AS (
            SELECT
                tupleElement(member_row, 1) AS member_session_id,
                tupleElement(member_row, 2) AS member_total_cost,
                tupleElement(member_row, 3) AS member_total_tokens,
                tupleElement(member_row, 4) AS first_message_key,
                tupleElement(member_row, 5) AS last_message_key,
                tupleElement(member_row, 6) AS member_source_summary_present,
                tupleElement(member_row, 7) AS member_request_count
            FROM (SELECT arrayJoin(member_rollup_rows) AS member_row)
        ),
        {messages}
        SELECT
            root_page.session_id AS session_id,
            root_page.session_start AS session_start,
            root_page.session_end AS session_end,
            root_page.duration AS duration,
            if(member_rollup.member_session_id = root_page.session_id,
               member_rollup.member_total_cost, root_page.root_total_cost) AS total_cost,
            if(member_rollup.member_session_id = root_page.session_id,
               member_rollup.member_total_tokens, root_page.root_total_tokens) AS total_tokens,
            member_rollup.member_source_summary_present AS source_summary_present,
            member_rollup.member_request_count AS observed_request_count,
            root_page.traces_count AS traces_count,
            if({self._page_message_present_sql("root_page.root_first_message")}, root_page.root_first_message,
               arrayElement(message_input_values,
                   indexOf(message_keys, member_rollup.first_message_key))) AS first_message,
            if({self._page_message_present_sql("root_page.root_last_message")}, root_page.root_last_message,
               arrayElement(message_input_values,
                   indexOf(message_keys, member_rollup.last_message_key))) AS last_message,
            {attribute_columns}
        FROM root_page
        LEFT ANY JOIN member_rollup
            ON root_page.session_id = member_rollup.member_session_id
        CROSS JOIN message_inputs
        """
        return query, params

    def build(self) -> tuple[str, dict[str, Any]]:
        """Build the session list query.

        Returns:
            A ``(query_string, params)`` tuple.
        """
        self.start_date, self.end_date = self.parse_time_range(self.filters)
        self.params["start_date"] = self.start_date
        self.params["end_date"] = self.end_date

        # Translate span-level filters (exclude session-level aggregate
        # filters AND end_user_id filters handled via subquery)
        span_filters = self._extract_span_filters()
        fb = ClickHouseFilterBuilder(
            table=self.TABLE,
            annotation_label_ids=self.annotation_label_ids,
            project_id=self.project_id,
            project_ids=self.project_ids,
        )
        extra_where, extra_params = fb.translate(span_filters)
        self.params.update(extra_params)

        # Build HAVING clauses for aggregate-level filters
        having_clauses = self._build_having_clauses()

        # Sorting
        order_clause = fb.translate_sort(
            self.sort_params, field_map=self.SORT_FIELD_MAP
        )
        if not order_clause:
            order_clause = "ORDER BY session_start DESC"

        # Pagination
        offset = self.page_number * self.page_size
        self.params["limit"] = self.page_size + 1  # +1 for has_more
        self.params["offset"] = offset

        # Optional user filter (legacy path via self.user_id kwarg)
        if self.user_id:
            self.params["user_id"] = self.user_id

        filter_fragment = f"AND {extra_where}" if extra_where else ""
        having_fragment = f"HAVING {having_clauses}" if having_clauses else ""
        message_select = self._message_aggregate_select()

        # Resolve session IDs new→old before grouping so cross-cutover spans
        # remain one session. User membership is handled separately below.
        datetime_predicate, datetime_params = self.bounded_datetime_exclusion_sql(
            self.filters,
            column="start_time",
            param_prefix="session_list_time_exclusion",
        )
        self.params.update(datetime_params)
        datetime_fragment = (
            f"\n          AND {datetime_predicate}" if datetime_predicate else ""
        )
        time_where = (
            "AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC') "
            "AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')"
            f"{datetime_fragment}"
        )
        from_where = self._session_from_where(
            self.params,
            time_where=time_where,
            filter_fragment=filter_fragment,
            scope_usage_to_request_window=True,
        )

        # Keep the common path light. Message aggregates are added only when
        # first_message/last_message participate in filtering.
        query = f"""
        SELECT
            trace_session_id AS session_id,
            {self._AGGREGATE_SELECT}
            {message_select}
        {from_where}
        GROUP BY trace_session_id
        {having_fragment}
        {order_clause}
        LIMIT %(limit)s
        OFFSET %(offset)s
        """
        return query, self.params

    def build_id_query(
        self,
        *,
        created_at_floor: datetime | None = None,
        created_at_ceiling: datetime | None = None,
        project_eval_config_ids: tuple[str, ...] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Filtered session ids only — same grouped, remap-aware scan as build(),
        no pagination/order. Lets the eval resolver select the same sessions this
        list endpoint returns.

        ``created_at_floor`` (continuous eval tasks only): floor the span scan on
        CH arrival time (``created_at``) instead of event time (``start_time``),
        so a session whose spans landed in CH after their ``start_time`` is still
        picked up. ``None`` keeps the ``start_time`` window used by the UI list
        and historical tasks.
        """
        self.start_date, self.end_date = self.parse_time_range(self.filters)
        self.params["start_date"] = self.start_date
        self.params["end_date"] = self.end_date

        span_filters = self._extract_span_filters()
        fb = ClickHouseFilterBuilder(
            table=self.TABLE,
            annotation_label_ids=self.annotation_label_ids,
            project_id=self.project_id,
            project_ids=self.project_ids,
            strict_trace_project_correlation=project_eval_config_ids is not None,
            trace_project_eval_config_ids=project_eval_config_ids,
        )
        extra_where, extra_params = fb.translate(span_filters)
        self.params.update(extra_params)

        having_clauses = self._build_having_clauses()
        if self.user_id:
            self.params["user_id"] = self.user_id

        filter_fragment = f"AND {extra_where}" if extra_where else ""
        having_fragment = f"HAVING {having_clauses}" if having_clauses else ""
        message_select = self._message_aggregate_select()
        if created_at_floor is not None:
            # Window on arrival (created_at), not start_time. NOTE: with a user
            # filter, the membership subqueries still window on start_time, so a
            # filtered task can miss an arrival whose start_time predates
            # parse_time_range's window — pre-existing residual, tracked as a
            # follow-up.
            self.params["created_at_floor"] = created_at_floor
            self.params["created_at_floor_us"] = _unix_microseconds(created_at_floor)
            time_where = (
                "AND created_at >= "
                "fromUnixTimestamp64Micro(%(created_at_floor_us)s, 'UTC')"
            )
            if created_at_ceiling is not None:
                self.params["created_at_ceiling"] = created_at_ceiling
                self.params["created_at_ceiling_us"] = _unix_microseconds(
                    created_at_ceiling
                )
                time_where += (
                    " AND created_at < "
                    "fromUnixTimestamp64Micro(%(created_at_ceiling_us)s, 'UTC')"
                )
        else:
            time_where = (
                "AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC') "
                "AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')"
            )
        datetime_predicate, datetime_params = self.bounded_datetime_exclusion_sql(
            self.filters,
            column="start_time",
            param_prefix="session_id_time_exclusion",
        )
        self.params.update(datetime_params)
        if datetime_predicate:
            time_where += f"\n          AND {datetime_predicate}"
        include_usage = (
            not self._has_resolved_span_source()
            or self.filters_need_session_usage(self.filters)
        )
        from_where = self._session_from_where(
            self.params,
            time_where=time_where,
            filter_fragment=filter_fragment,
            scope_usage_to_request_window=created_at_floor is None,
            include_usage=include_usage,
        )

        # Usage totals always mean the list's child-aware roll-up. Sampling
        # reads nothing else from this statement, so without a usage filter it
        # skips the roll-up (and its extra snapshot read) instead of projecting
        # totals no predicate uses.
        if self._has_resolved_span_source():
            aggregates = (
                "min(start_time) AS session_start, max(end_time) AS session_end, "
                "dateDiff('second', min(start_time), max(end_time)) AS duration, "
                "uniqExact(trace_id) AS traces_count"
                if not include_usage
                else self._SAMPLING_AGGREGATE_SELECT
            )
        else:
            aggregates = (
                "min(start_time) AS session_start, max(end_time) AS session_end, "
                "dateDiff('millisecond', min(start_time), max(end_time)) / 1000.0 AS duration, "
                "uniqExact(trace_id) AS traces_count"
                if not include_usage
                else self._AGGREGATE_SELECT
            )
        query = f"""
        SELECT
            trace_session_id AS session_id,
            {aggregates}
            {message_select}
        {from_where}
        GROUP BY trace_session_id
        {having_fragment}
        """
        return query, self.params

    def has_having_filters(self) -> bool:
        """Return True if any filters target aggregate columns (requiring HAVING)."""
        for f in self._native_session_filters():
            col_id = f.get("column_id") or f.get("columnId")
            if col_id in self.SESSION_FILTER_MAP or col_id in self.MESSAGE_FILTER_MAP:
                return True
        return False

    def build_count_query(self) -> tuple[str, dict[str, Any]]:
        """Build a query to count total matching sessions (for pagination).

        Uses a fast ``count(DISTINCT ...)`` path when no HAVING clauses are
        needed, and falls back to the full aggregation subquery when aggregate
        filters (duration, cost, tokens, traces_count) are present.

        Returns:
            A ``(query_string, params)`` tuple returning a single count.
        """
        if not self.has_having_filters():
            return self._build_simple_count_query()
        return self._build_aggregated_count_query()

    def _build_simple_count_query(self) -> tuple[str, dict[str, Any]]:
        """Fast count using count(DISTINCT ...) — no GROUP BY needed."""
        span_filters = self._extract_span_filters()
        fb = ClickHouseFilterBuilder(
            table=self.TABLE,
            annotation_label_ids=self.annotation_label_ids,
            project_id=self.project_id,
            project_ids=self.project_ids,
        )
        extra_where, extra_params = fb.translate(span_filters)

        params = dict(self.params)
        params.update(extra_params)

        filter_fragment = f"AND {extra_where}" if extra_where else ""

        # P3b step1.5: same id-remap-resolved scan as build() (trace_session_id
        # always, end_user_id when filtered) so `count(DISTINCT trace_session_id)`
        # unifies a straddler and the count matches the listed rows (else
        # has_more/pagination lies). Pre-flip a byte-identical no-op (gate B).
        datetime_predicate, datetime_params = self.bounded_datetime_exclusion_sql(
            self.filters,
            column="start_time",
            param_prefix="session_simple_count_time_exclusion",
        )
        params.update(datetime_params)
        datetime_fragment = (
            f"\n          AND {datetime_predicate}" if datetime_predicate else ""
        )
        time_where = (
            "AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC') "
            "AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')"
            f"{datetime_fragment}"
        )
        from_where = self._session_from_where(
            params,
            time_where=time_where,
            filter_fragment=filter_fragment,
            scope_usage_to_request_window=True,
            include_usage=False,
        )

        query = f"""
        SELECT count(DISTINCT trace_session_id) AS total
        {from_where}
        """
        return query, params

    def _build_aggregated_count_query(self) -> tuple[str, dict[str, Any]]:
        """Full aggregation count — required when HAVING clauses exist."""
        span_filters = self._extract_span_filters()
        fb = ClickHouseFilterBuilder(
            table=self.TABLE,
            annotation_label_ids=self.annotation_label_ids,
            project_id=self.project_id,
            project_ids=self.project_ids,
        )
        extra_where, extra_params = fb.translate(span_filters)

        params = dict(self.params)
        params.update(extra_params)

        having_clauses = self._build_having_clauses(params=params)

        filter_fragment = f"AND {extra_where}" if extra_where else ""
        having_fragment = f"HAVING {having_clauses}" if having_clauses else ""
        message_select = self._message_aggregate_select()

        # P3b step1.5: same id-remap-resolved scan as build()/simple-count so the
        # HAVING-filtered session count unifies a straddler identically (group on
        # the resolved trace_session_id). Pre-flip a byte-identical no-op (gate B).
        datetime_predicate, datetime_params = self.bounded_datetime_exclusion_sql(
            self.filters,
            column="start_time",
            param_prefix="session_aggregate_count_time_exclusion",
        )
        params.update(datetime_params)
        datetime_fragment = (
            f"\n          AND {datetime_predicate}" if datetime_predicate else ""
        )
        time_where = (
            "AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC') "
            "AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')"
            f"{datetime_fragment}"
        )
        from_where = self._session_from_where(
            params,
            time_where=time_where,
            filter_fragment=filter_fragment,
            scope_usage_to_request_window=True,
        )

        # Select the aggregate aliases so HAVING on `duration`/`total_cost`/
        # `total_tokens`/`traces_count` resolves (otherwise CH raises Code 47
        # "Unknown expression identifier" — TH-4316).
        query = f"""
        SELECT count() AS total FROM (
            SELECT
                trace_session_id,
                dateDiff('millisecond', min(start_time), max(end_time)) / 1000.0 AS duration,
                max(session_usage_cost) AS total_cost,
                max(session_usage_tokens) AS total_tokens,
                uniqExact(trace_id) AS traces_count
                {message_select}
            {from_where}
            GROUP BY trace_session_id
            {having_fragment}
        )
        """
        return query, params

    # ------------------------------------------------------------------
    # Result formatting
    # ------------------------------------------------------------------

    @staticmethod
    def format_sessions(
        rows: list[tuple],
        columns: list[str],
    ) -> list[dict[str, Any]]:
        """Convert ClickHouse rows to the session list response format.

        Args:
            rows: Raw rows from ClickHouse (dicts or tuples).
            columns: Column names.

        Returns:
            List of session dicts matching the frontend's expected shape.
        """
        results: list[dict[str, Any]] = []
        col_idx = {name: i for i, name in enumerate(columns)}

        def _get(row, key, idx, default=None):
            if isinstance(row, dict):
                return row.get(key, default)
            return (
                row[col_idx.get(key, idx)]
                if len(row) > col_idx.get(key, idx)
                else default
            )

        for row in rows:
            session_id = str(_get(row, "session_id", 0, ""))
            if session_id == NIL_UUID:
                continue
            session_start = _get(row, "session_start", 1)
            session_end = _get(row, "session_end", 2)
            duration_val = _get(row, "duration", 3, 0)

            results.append(
                {
                    "session_id": session_id,
                    "session_name": None,
                    "start_time": (
                        session_start.isoformat()
                        if hasattr(session_start, "isoformat")
                        else session_start
                    ),
                    "end_time": (
                        session_end.isoformat()
                        if hasattr(session_end, "isoformat")
                        else session_end
                    ),
                    "duration": float(duration_val) if duration_val else 0,
                    "total_cost": (
                        float(cost)
                        if (cost := _get(row, "total_cost", 4)) is not None
                        else None
                    ),
                    "total_tokens": int(_get(row, "total_tokens", 5, 0) or 0),
                    "total_traces_count": int(_get(row, "traces_count", 6, 0) or 0),
                    "first_message": _get(row, "first_message", 7, "") or "",
                    "last_message": _get(row, "last_message", 8, "") or "",
                }
            )
            # New columns are optional for legacy callers. Never use a positional
            # fallback here: index 0 would turn a session ID into a witness.
            capture = capture_coverage_from_counts(
                source_summary_present=bool(
                    _get(row, "source_summary_present", len(row), False)
                ),
                request_count=int(
                    _get(row, "observed_request_count", len(row), 0) or 0
                ),
            )
            if capture is not None:
                results[-1]["capture_coverage"] = capture
        return results

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    # Filter `column_id`s that select a SET of end-user UUIDs against the
    # spans `end_user_id` column. The cross-project user-detail page (and the
    # session view's `user_id` query param) inject one of these as a synthetic
    # `end_user_id IN (...)` filter via `trace_session.py` (it resolves the raw
    # `user_id` string to a list of curated `EndUser.id`s in PG, then passes
    # them here). These must NOT flow into `ClickHouseFilterBuilder.translate()`
    # — they are resolved through the id-remap on a wrapped layer instead (see
    # `_build_resolved_user_clause` / P3b step1.5), so a cross-cutover straddler
    # unifies. `user` is the FilterBuilder alias for `end_user_id`.
    _ENDUSER_ID_FILTER_COLS = frozenset({"end_user_id", "user"})
    _SESSION_ID_FILTER_COLS = SESSION_ID_FILTER_COLS

    def _build_end_user_subquery(self) -> str:
        """Compatibility shim for pre-remap session-list code paths.

        End-user filtering now happens in ``_build_resolved_user_clause`` after
        the span row's ``end_user_id`` has been resolved new->old. Returning an
        empty fragment here prevents duplicate raw predicates.
        """
        return ""

    def _extract_span_filters(self) -> list[dict]:
        """Extract filters that apply at the span level (pre-GROUP BY).

        Filters on aggregate columns (duration, total_cost, etc.) are
        handled separately via HAVING clauses. ``end_user_id``/``user``
        identity filters are ALSO excluded here — they are resolved through
        the id-remap by ``_build_resolved_user_clause`` (P3b step1.5) rather
        than compiled raw by ``ClickHouseFilterBuilder``.
        """
        span_filters: list[dict] = []
        for f in self.filters:
            if self._is_non_native_filter(f):
                span_filters.append(f)
                continue
            col_id = f.get("column_id") or f.get("columnId")
            if col_id in self.SESSION_FILTER_MAP or col_id in self.MESSAGE_FILTER_MAP:
                continue
            if (
                col_id in self._ENDUSER_ID_FILTER_COLS
                or col_id in self._SESSION_ID_FILTER_COLS
            ):
                continue
            span_filters.append(f)
        return span_filters

    def _build_resolved_session_clause(self, params: dict[str, Any]) -> str:
        # Applied in the OUTER WHERE of `_session_from_where`, where the column
        # is already projected as the remap-resolved `trace_session_id`.
        return build_session_id_filter_clause(
            self._native_session_filters(),
            params,
            session_col="trace_session_id",
            param_prefix="sess_",
        )

    def _build_resolved_user_clause(self, params: dict[str, Any]) -> str:
        """Build the id-remap-resolved end-user predicate for the session scan.

        Returns a WHERE-fragment that constrains the (already id-remap-resolved)
        ``end_user_id`` column, or ``""`` when there is no user filter. P3b
        step1.5 (DESIGN §3 / id_remap_sql): the user is selected by the OLD
        curated id(s) — ``self.user_id`` and/or the synthetic ``end_user_id``
        IN-filter both carry ``str(EndUser.id)`` values resolved in PG. A
        cross-cutover straddler's NEW (deterministic-id) spans carry
        ``end_user_id = new_id``; by binding this predicate to the RESOLVED
        (new→old) column produced by the wrapped scan, old + new spans select
        as ONE user. Pre-flip the resolved id == the span's own id, so the
        predicate is identical to the committed bare ``end_user_id = ...`` /
        ``IN (...)`` (gate B). Mutates ``params`` with any bound id values.

        Combines, when both present, ``self.user_id`` (equality) AND every
        extracted ``end_user_id``/``user`` filter (IN / NOT IN) with ``AND`` —
        matching how the committed code would have ``AND``-stitched a
        ``user_clause`` plus a synthetic-filter fragment.
        """
        clauses: list[str] = []

        if self.user_id:
            params["user_id"] = self.user_id
            clauses.append("end_user_id = %(user_id)s")

        eu_param_idx = 0
        for f in self._native_session_filters():
            col_id = f.get("column_id") or f.get("columnId")
            if col_id not in self._ENDUSER_ID_FILTER_COLS:
                continue
            config = f.get("filter_config") or f.get("filterConfig") or {}
            filter_op = config.get("filter_op") or config.get("filterOp")
            raw_val = config.get("filter_value", config.get("filterValue"))
            ids = raw_val if isinstance(raw_val, list) else [raw_val]
            ids = [str(v) for v in ids if v]
            if not ids:
                # An empty id-set means "match nothing" — preserve that
                # (the synthetic filter falls back to [NIL_UUID] upstream, but
                # guard here too so we never silently drop the constraint).
                clauses.append("0 = 1")
                continue
            outer_op = "NOT IN" if filter_op in ("not_equals", "not_in") else "IN"
            eu_param_idx += 1
            pname = f"eu_remap_{eu_param_idx}"
            params[pname] = tuple(ids)
            clauses.append(f"end_user_id {outer_op} %({pname})s")

        return " AND ".join(clauses)

    def _user_null_filter_op(self) -> str | None:
        """Return ``is_null``/``is_not_null`` when a user filter tests presence.

        A ``user_id``/``end_user_id`` filter with a null operator carries no
        value to resolve — it asks "does this session have a user at all" —
        and is answered by ``_build_user_presence_clause`` instead of the
        id-set membership in ``_build_resolved_user_clause``.
        """
        for f in self._native_session_filters():
            col_id = f.get("column_id") or f.get("columnId")
            if col_id not in self._ENDUSER_ID_FILTER_COLS:
                continue
            config = f.get("filter_config") or f.get("filterConfig") or {}
            op = config.get("filter_op") or config.get("filterOp")
            if op in ("is_null", "is_not_null"):
                return op
        return None

    def _build_user_presence_clause(self, null_op: str) -> str:
        """Membership over sessions that have ANY end user.

        ``is_not_null`` → the session IS in that set; ``is_null`` → it is NOT.
        The outer session query groups by remap-resolved ``trace_session_id``,
        so the presence set must resolve session ids too. Otherwise a straddler
        whose user appears only on its deterministic-id spans can be compared
        against the old survivor id and misclassified as user-less.
        """
        ts_join = remap_left_join(
            "us.trace_session_id", "trace_session_id_remap", "user_presence_ts_remap"
        )
        resolved_ts = resolved_id_expr("us.trace_session_id", "user_presence_ts_remap")
        membership = f"""(
            SELECT trace_session_id
            FROM (
                SELECT {resolved_ts} AS trace_session_id
                FROM (
                    SELECT trace_session_id
                    FROM {self.TABLE}
                    {self.project_where()}
                      AND trace_session_id IS NOT NULL
                      AND trace_session_id != toUUID('{NIL_UUID}')
                      AND end_user_id IS NOT NULL
                      AND end_user_id != toUUID('{NIL_UUID}')
                      AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC')
                      AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')
                ) AS us
                {ts_join}
            )
            GROUP BY trace_session_id
        )"""
        op = "NOT IN" if null_op == "is_null" else "IN"
        return f"trace_session_id {op} {membership}"

    def _build_session_user_membership_clause(self, params: dict[str, Any]) -> str:
        null_op = self._user_null_filter_op()
        if null_op:
            return self._build_user_presence_clause(null_op)

        resolved_user_clause = self._build_resolved_user_clause(params)
        if not resolved_user_clause:
            return ""

        ts_join = remap_left_join(
            "us.trace_session_id", "trace_session_id_remap", "user_ts_remap"
        )
        eu_join = remap_left_join(
            "us.end_user_id", "end_user_id_remap", "user_eu_remap"
        )
        resolved_ts = resolved_id_expr("us.trace_session_id", "user_ts_remap")
        resolved_eu = resolved_id_expr("us.end_user_id", "user_eu_remap")
        return f"""trace_session_id IN (
            SELECT trace_session_id
            FROM (
                SELECT
                    {resolved_ts} AS trace_session_id,
                    {resolved_eu} AS end_user_id
                FROM (
                    SELECT trace_session_id, end_user_id
                    FROM {self.TABLE}
                    {self.project_where()}
                      AND trace_session_id IS NOT NULL
                      AND trace_session_id != toUUID('{NIL_UUID}')
                      AND end_user_id IS NOT NULL
                      AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC')
                      AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')
                ) AS us
                {ts_join}
                {eu_join}
            )
            WHERE {resolved_user_clause}
            GROUP BY trace_session_id
        )"""

    # Span columns the session aggregates read (kept narrow so the id-remap
    # wrap projects only what the GROUP BY needs).
    _SESSION_SCAN_COLS = (
        "trace_session_id",
        "trace_id",
        "start_time",
        "end_time",
        "cost",
        "total_tokens",
        "span_attr_str",
    )

    def _has_resolved_span_source(self) -> bool:
        if self._resolved_source is None:
            return False
        if self.TABLE != self._resolved_source.value:
            raise ValueError("Resolved span source does not match TABLE")
        return True

    def _session_root_source_sql(self) -> str:
        if self._has_resolved_span_source():
            return self.TABLE
        return f"{self.TABLE} FINAL"

    def _session_from_where(
        self,
        params: dict[str, Any],
        *,
        time_where: str,
        filter_fragment: str,
        scope_usage_to_request_window: bool,
        include_usage: bool = True,
    ) -> str:
        """Return the ``FROM … WHERE …`` clause for a session aggregation query.

        The scan resolves ``trace_session_id`` new→old before grouping, so a
        cross-cutover straddler remains one session. User filters use a separate
        remap-aware membership subquery; this selects sessions without shrinking
        their aggregate rows. Span predicates remain on the inner root-span scan.

        Root metadata remains separate from member usage: after physical
        replacement collapse, each session joins one child-aware rollup. Taking
        its maximum during root aggregation preserves the value without adding
        it once per root. Unfiltered counts omit this extra relation entirely.
        Arrival-window discovery instead resolves all members of the admitted
        sessions, without an unrelated event lookback; date exclusions still
        apply to winners. Ordinary list/count/id reads retain the request window.
        """
        base_predicates = f"""{self.project_where()}
          AND trace_session_id IS NOT NULL
          AND trace_session_id != toUUID('{NIL_UUID}')
          AND (parent_span_id IS NULL OR parent_span_id = '')
          {time_where}
          {filter_fragment}"""
        resolved_session_clause = self._build_resolved_session_clause(params)
        user_membership_clause = self._build_session_user_membership_clause(params)
        resolved_ts = resolved_id_expr("rs.trace_session_id", "ts_remap")
        scan_cols = ["project_id", *self._SESSION_SCAN_COLS]
        if self._needs_message_aggregates():
            scan_cols.extend(self._message_scan_columns())
        outer_select = [f"{resolved_ts} AS trace_session_id"] + [
            f"rs.{c} AS {c}" for c in scan_cols if c != "trace_session_id"
        ]
        outer_clauses = [
            c for c in (resolved_session_clause, user_membership_clause) if c
        ]
        where_clause = f"WHERE {' AND '.join(outer_clauses)}" if outer_clauses else ""
        # Sampling supplies an already deduplicated CTE, not a MergeTree table.
        # ClickHouse rejects FINAL on that CTE; ordinary session reads keep FINAL.
        if self._has_resolved_span_source():
            # The canonical sampling CTE already freezes one winner per span.
            # The list's physical member replay recursively inlines that CTE
            # through its scope/witness joins, exhausting bounded sampling reads.
            # Roots come from one bounded scan. Add a second snapshot read
            # only when the caller projects usage or filters on its totals.
            remap = remap_left_join(
                "rs.trace_session_id", "trace_session_id_remap", "ts_remap"
            )
            roots_from = f"""FROM (SELECT {", ".join(scan_cols)} FROM {self.TABLE} {base_predicates}) AS rs
                {remap}"""
            if not include_usage:
                return f"""FROM (
                SELECT {", ".join(outer_select)}
                {roots_from}
            ) {where_clause}"""
            usage = self._snapshot_session_usage_select(
                params, scope_usage_to_request_window=scope_usage_to_request_window
            )
            # Join on the snapshot's own canonical session id: the members
            # carry exactly that id, whatever the survivor map resolves.
            return f"""FROM (
                SELECT roots.*,
                    snapshot_usage.session_usage_cost AS session_usage_cost,
                    snapshot_usage.session_usage_tokens AS session_usage_tokens
                FROM (
                    SELECT {", ".join(outer_select)},
                        rs.trace_session_id AS snapshot_session_id
                    {roots_from}
                ) AS roots
                LEFT JOIN ({usage}) AS snapshot_usage
                    ON roots.project_id = snapshot_usage.project_id
                    AND roots.snapshot_session_id = snapshot_usage.snapshot_session_id
            ) {where_clause}"""
        if not include_usage:
            return f"""FROM (
                SELECT {", ".join(outer_select)}
                FROM (
                    SELECT {", ".join(scan_cols)}
                    FROM {self._session_root_source_sql()}
                    {base_predicates}
                ) AS rs
                {remap_left_join("rs.trace_session_id", "trace_session_id_remap", "ts_remap")}
            ) {where_clause}"""
        member_ctes = self._session_member_ctes(
            session_source="legacy_member_sessions",
            physical_time_scope=self._physical_time_scope_sql(
                enabled=scope_usage_to_request_window
            ),
            latest_time_scope=self._latest_time_scope_sql(
                params,
                enabled=scope_usage_to_request_window,
                param_prefix="session_aggregate_member_time",
            ),
        )
        return f"""FROM (
            WITH
            ts_survivor_map AS ({survivor_map_subquery("trace_session_id_remap")}),
            legacy_roots AS (
                SELECT {", ".join(outer_select)}
                FROM (
                    SELECT {", ".join(scan_cols)}
                    FROM {self._session_root_source_sql()}
                    {base_predicates}
                ) AS rs
                LEFT JOIN ts_survivor_map AS ts_remap
                    ON rs.trace_session_id = ts_remap.any_id
            ),
            legacy_member_sessions AS (
                SELECT DISTINCT project_id, trace_session_id AS session_id
                FROM legacy_roots
                {where_clause}
            ),
            {member_ctes},
            legacy_usage AS (
                {self._session_usage_rollup_select("member_trace_usage", session_alias="trace_session_id")}
            )
            SELECT roots.*, session_usage_cost, session_usage_tokens
            FROM legacy_roots AS roots
            LEFT JOIN legacy_usage USING (project_id, trace_session_id)
            {where_clause}
        )"""

    def _snapshot_session_usage_select(
        self, params: dict[str, Any], *, scope_usage_to_request_window: bool
    ) -> str:
        """The list's child-aware session usage, over the sampling snapshot.

        The snapshot already holds one latest, live, canonical row per span,
        so no physical replay is needed: every member span in the request
        window is read with ONE more snapshot reference (no semi-join back to
        the roots, which would inline the snapshot again), then reduced by the
        list's own per-trace reducer and session roll-up. Usage therefore
        includes child spans, drops wrapper summaries equal to their LLM calls
        and nonadditive spans, and is NULL when any trace's cost is unknown.
        """
        time_scope = ""
        if scope_usage_to_request_window:
            time_scope = (
                "\n                  AND start_time >= fromUnixTimestamp64Micro(%(start_date_us)s, 'UTC')"
                "\n                  AND start_time < fromUnixTimestamp64Micro(%(end_date_us)s, 'UTC')"
            )
            exclusion, exclusion_params = self.bounded_datetime_exclusion_sql(
                self.filters,
                column="start_time",
                param_prefix="session_snapshot_member_time",
            )
            params.update(exclusion_params)
            if exclusion:
                time_scope += f"\n                  AND {exclusion}"
        attrs = self._COST_ATTRIBUTE_MAP
        members = f"""(
                SELECT project_id, trace_session_id AS member_session_id, trace_id,
                    id AS latest_id,
                    parent_span_id AS latest_parent_span_id,
                    name AS latest_name,
                    observation_type AS latest_observation_type,
                    ifNull(prompt_tokens, 0) AS latest_prompt_tokens,
                    ifNull(completion_tokens, 0) AS latest_completion_tokens,
                    ifNull(cost, 0) AS latest_cost,
                    ifNull(total_tokens, 0) AS latest_total_tokens,
                    {usage_coverage_sql(attrs=attrs, include_summary=True)} AS latest_usage_coverage,
                    {source_summary_sql(attrs=attrs)} AS latest_source_summary_present
                FROM {self.TABLE}
                {self.project_where()}
                  AND trace_session_id IS NOT NULL
                  AND trace_session_id != toUUID('{NIL_UUID}'){time_scope}
            ) AS snapshot_members"""
        # Legacy eval sampling SQL (ResolvedSpanSource.SAMPLING) keeps plain
        # sum(...) / arraySum(...) to preserve clean-dev compatibility
        # (test_eval_sampling_legacy_golden.py).
        trace_usage = self._member_trace_usage_select(members, deterministic_cost=False)
        return self._session_usage_rollup_select(
            f"({trace_usage}) AS snapshot_trace_usage",
            session_alias="snapshot_session_id",
            deterministic_cost=False,
        )

    def _build_having_clauses(self, *, params: dict[str, Any] | None = None) -> str:
        """Build HAVING clause fragments for aggregate-level filters."""
        target_params = self.params if params is None else params
        conditions: list[str] = []
        param_counter = 900  # Use high numbers to avoid conflicts

        for f in self._native_session_filters():
            col_id = f.get("column_id") or f.get("columnId")
            if (
                col_id not in self.SESSION_FILTER_MAP
                and col_id not in self.MESSAGE_FILTER_MAP
            ):
                continue

            config = f.get("filter_config") or f.get("filterConfig") or {}
            filter_op = config.get("filter_op") or config.get("filterOp")
            filter_value = config.get("filter_value", config.get("filterValue"))
            ch_col = (
                self.SESSION_FILTER_MAP.get(col_id) or self.MESSAGE_FILTER_MAP[col_id]
            )
            if col_id == "duration" and not self._has_resolved_span_source():
                # The sampling statements select whole seconds as ``duration``.
                ch_col = self._DURATION_FILTER_SQL

            if col_id in self.MESSAGE_FILTER_MAP:
                if filter_op in ("is_null", "is_not_null"):
                    conditions.append(
                        f"({ch_col} IS NULL OR {ch_col} = '')"
                        if filter_op == "is_null"
                        else f"({ch_col} IS NOT NULL AND {ch_col} != '')"
                    )
                    continue
                if filter_op in ("equals", "not_equals"):
                    param_counter += 1
                    param_name = f"having_{param_counter}"
                    op = "=" if filter_op == "equals" else "!="
                    target_params[param_name] = filter_value
                    conditions.append(f"{ch_col} {op} %({param_name})s")
                    continue
                if filter_op in (
                    "contains",
                    "not_contains",
                    "starts_with",
                    "ends_with",
                ):
                    from tracer.services.clickhouse.query_builders.filters import (
                        build_literal_text_predicate,
                    )

                    param_counter += 1
                    param_name = f"having_{param_counter}"
                    target_params[param_name] = filter_value
                    conditions.append(
                        build_literal_text_predicate(
                            ch_col,
                            param_name,
                            filter_op,
                            case_insensitive=True,
                        )
                    )
                    continue
                conditions.append("0 = 1")
                continue

            param_counter += 1
            param_name = f"having_{param_counter}"
            conditions.append(
                build_numeric_filter_predicate(
                    ch_col,
                    filter_op,
                    filter_value,
                    param_prefix=param_name,
                    params=target_params,
                )
            )

        return " AND ".join(conditions)

    def _has_message_filters(self) -> bool:
        return any(
            (f.get("column_id") or f.get("columnId")) in self.MESSAGE_FILTER_MAP
            for f in self._native_session_filters()
        )

    def _has_message_sort(self) -> bool:
        return any(
            (s.get("column_id") or s.get("columnId")) in self.MESSAGE_FILTER_MAP
            for s in self.sort_params
        )

    def _needs_message_aggregates(self) -> bool:
        """The argMin/argMax message aggregates must be projected whenever a
        message column is filtered OR sorted on. Sorting alone (without a
        matching filter) still emits ``ORDER BY first_message`` via
        ``translate_sort``, so the column must be selected or CH fails with
        "Unknown expression identifier".
        """
        return self._has_message_filters() or self._has_message_sort()

    def _message_input_sql(self) -> str:
        """The span value the first/last-message aggregates read."""
        return "input"

    def _message_scan_columns(self) -> tuple[str, ...]:
        """The root columns ``_message_input_sql`` reads."""
        return ("input",)

    def _message_aggregate_select(self) -> str:
        if not self._needs_message_aggregates():
            return ""
        value = self._message_input_sql()
        return (
            f",\n            argMin({value}, start_time) AS first_message,"
            f"\n            argMax({value}, start_time) AS last_message"
        )

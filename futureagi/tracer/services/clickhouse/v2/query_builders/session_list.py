"""
v2 SessionList query builder — targets the CH 25.3 spans schema.

Subclass + post-rewrite, same as v2/span_list.py and v2/trace_list.py.
The v1 SessionList builder aggregates spans by trace_session_id; v2's
materialized `trace_session_id` column is queried unchanged. `V2RewriteMixin`
routes every inherited `build*` method's SQL through the v2 rewriter at one
boundary, so only the span-attribute columns of the page hydration — which
have no legacy counterpart for the boolean map — are declared here.
"""

from __future__ import annotations

import weakref
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from tracer.selectors.filter_seed_width import (
    EMPTY_DENSITY_ESTIMATE,
    EmptyDensityEstimate,
)
from tracer.services.clickhouse.query_builders.base import _unix_microseconds
from tracer.services.clickhouse.query_builders.filter_seed_witness import (
    ceil_hour,
    floor_hour,
)
from tracer.services.clickhouse.query_builders.session_list import (
    SessionListQueryBuilder,
)
from tracer.services.clickhouse.query_builders.trace_usage import (
    source_summary_sql,
    usage_coverage_sql,
)
from tracer.services.clickhouse.v2.id_remap_sql import resolved_id_expr
from tracer.services.clickhouse.v2.query_builders._rewrite import V2RewriteMixin
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)

# The page hydration's per-root content refs, parallel to the attribute arrays
# (only while the page selects content refs); consumed and removed by
# ``hydrate_session_page_rows``.
SESSION_ATTRIBUTE_REF_LIST = "session_attribute_ref_list"
# Per-builder trajectory decisions, kept off the builder's own attributes
# (callers compare a builder's bindings before and after a render).
_TRAJECTORY_DECISIONS: weakref.WeakKeyDictionary[Any, dict[str, bool]] = (
    weakref.WeakKeyDictionary()
)

# Current facts hold no resource attributes, so a page hydrated from them has no
# source for the per-session resource-mark flag. Until a page-scoped bounded
# probe on spans supplies that flag, no bound current-facts read may serve a
# page, whatever the read itself permits. Set this True only together with that
# probe.
CURRENT_FACTS_RESOURCE_MARK_SOURCE = False

# Most page sessions one member-span attribute read takes.
SESSION_ATTRIBUTE_PAGE_LIMIT = 200


class SessionListQueryBuilderV2(V2RewriteMixin, SessionListQueryBuilder):
    """Drop-in v2 SessionList builder."""

    _FILTER_BUILDER_CLS = ClickHouseFilterBuilderV2
    _COST_ATTRIBUTE_MAP = "attrs_string"
    _INPUT_LENGTH_SQL = "input_length"
    _COST_AGGREGATE = SessionListQueryBuilder._COST_AGGREGATE.replace(
        "span_attr_str", "attrs_string"
    )
    _AGGREGATE_SELECT = SessionListQueryBuilder._AGGREGATE_SELECT.replace(
        SessionListQueryBuilder._COST_AGGREGATE, _COST_AGGREGATE
    )
    _SESSION_SCAN_COLS = tuple(
        "attrs_string" if col == "span_attr_str" else col
        for col in SessionListQueryBuilder._SESSION_SCAN_COLS
    )

    # CH25 keeps booleans in their own typed map, so the page hydration carries
    # one array the legacy schema has no source for.
    PAGE_ATTRIBUTE_ARRAY_COLUMNS: tuple[tuple[str, str], ...] = (
        ("session_attribute_json_list", "span_attributes_raw"),
        ("session_attribute_string_list", "attrs_string"),
        ("session_attribute_number_list", "attrs_number"),
        ("session_attribute_bool_list", "attrs_bool"),
        ("session_resource_mark_list", "has_resource_mark"),
    )

    def _reads_message_content(self) -> bool:
        """Whether a filter compares, or a sort orders, ``first_message`` /
        ``last_message`` text (emptiness checks read a preview exactly)."""
        content_ops = {
            (f.get("filter_config") or f.get("filterConfig") or {}).get("filter_op")
            or (f.get("filter_config") or f.get("filterConfig") or {}).get("filterOp")
            for f in self._native_session_filters()
            if (f.get("column_id") or f.get("columnId")) in self.MESSAGE_FILTER_MAP
        } - {"is_null", "is_not_null"}
        sorted_on_message = any(
            (s.get("column_id") or s.get("columnId")) in self.MESSAGE_FILTER_MAP
            for s in self.sort_params
        )
        return bool(content_ops or sorted_on_message)

    def _refuse_logical_messages(self) -> None:
        """``first_message`` / ``last_message`` aggregate a span's stored
        ``input``, which is a preview on a compacted side. They have no logical
        rewrite yet, so a non-emptiness filter or a sort on them refuses while
        the trajectory store is readable (503) in a project scope that can
        hold compacted rows, instead of comparing previews. NOT_READY keeps
        the dev SQL; a scope without compacted rows keeps it too, with the
        inline-scope guard on the input it aggregates
        (``_message_input_sql``)."""
        from tracer.services.clickhouse.v2 import trajectory_sql
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        if self._reads_message_content() and (
            trajectory_sql.require_logical_reads_for(
                trajectory_sql.builder_project_ids(self)
            )
        ):
            raise TrajectoryHydrationUnavailable("logical_session_message_unsupported")

    def _guards_message_input(self) -> bool:
        """Whether the message aggregates read the stored input under the
        inline-scope guard: while the pointer columns exist (READY or KILLED)
        and a filter or sort reads the message text. A compacted scope has
        refused by then (``_refuse_logical_messages``), so the guard runs in
        a scope the item gate found without items, where a compacted root it
        could not see fails the statement instead of supplying its preview:
        ``LOGICAL_CONTENT_NOT_YET_VISIBLE`` (retried) when the root was
        written within the fresh window and can be replica lag, else
        ``LOGICAL_CONTENT_UNAVAILABLE``. The roots it reads therefore carry
        their ``created_at`` (``_message_scan_columns``). Emptiness-only
        filters keep the dev SQL in every state."""
        if not self._reads_message_content():
            return False
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            trajectory_read_state,
        )

        return trajectory_read_state().projects_pointers

    def _message_input_sql(self) -> str:
        if not self._guards_message_input():
            return super()._message_input_sql()
        from tracer.services.clickhouse.v2 import trajectory_sql

        return trajectory_sql.inline_scope_guard_text_sql(trajectory_sql.INPUT_SIDE)

    def _message_scan_columns(self) -> tuple[str, ...]:
        columns = super()._message_scan_columns()
        if self._guards_message_input():
            columns += ("payload_encoding", "payload_envelope", "created_at")
        return columns

    def _has_message_filters(self) -> bool:
        used = super()._has_message_filters()
        if used:
            self._refuse_logical_messages()
        return used

    def _has_message_sort(self) -> bool:
        used = super()._has_message_sort()
        if used:
            self._refuse_logical_messages()
        return used

    def _build_having_clauses(self, *, params: dict[str, Any] | None = None) -> str:
        self._refuse_logical_messages()
        return super()._build_having_clauses(params=params)

    def bind_current_facts(self, read):
        """Borrow a source-qualified publication pin for this builder only.

        The HTTP route must not fabricate coverage from a discovery watermark.
        An absent/expired/unqualified capability leaves every native SQL path
        unchanged. Non-default filters retain their existing exact compiler.
        """
        from tracer.services.derived_metrics.base_list_current import CurrentFactsRead

        if read is not None and not isinstance(read, CurrentFactsRead):
            raise TypeError("expected a qualified current-fact read")
        self._current_facts = read
        # The content-ref choice follows the source; the scope answer stays.
        _TRAJECTORY_DECISIONS.get(self, {}).pop("refs", None)

    def _current_facts_available(self):
        """Whether the qualified current-fact relation answers this read.

        The relation copies each span's stored ``input`` and
        ``attributes_extra`` and none of the trajectory pointers, so on a
        compacted span it holds a preview and the sentinel keys. A project
        that can hold compacted rows (``scope_has_compacted_content``) is
        therefore always read natively, where the page carries content refs
        and is hydrated. That answer is decided once per builder (kept off
        the builder's own attributes), so every statement of one request
        reads the same source; the pin's own conditions are checked on every
        call, as before. No pin serves a page while
        ``CURRENT_FACTS_RESOURCE_MARK_SOURCE`` is False.
        """
        if not CURRENT_FACTS_RESOURCE_MARK_SOURCE:
            return False
        read = getattr(self, "_current_facts", None)
        available = bool(
            read is not None
            and self.project_ids is None
            and not self.user_id
            and self._is_default_date_only_shape()
            and read.permits(self.project_id)
        )
        return available and not self._compacted_scope()

    def _compacted_scope(self) -> bool:
        """Whether this builder's project can hold compacted rows while the
        store projects pointers. Decided once per builder."""
        decisions = _TRAJECTORY_DECISIONS.setdefault(self, {})
        if "compacted" not in decisions:
            from tracer.services.clickhouse.v2 import trajectory_sql

            state = trajectory_sql.trajectory_read_state()
            decisions["compacted"] = bool(
                state.projects_pointers
                and trajectory_sql.scope_has_compacted_content(
                    self.project_id, state=state
                )
            )
        return decisions["compacted"]

    def _page_message_refs(self) -> bool:
        """Whether the page hydration selects content refs for messages.

        Only while the read state projects pointers, and only on the native
        source (the current-fact relation has no pointers). Decided once per
        builder, when the page hydration is built."""
        decisions = _TRAJECTORY_DECISIONS.setdefault(self, {})
        if "refs" not in decisions:
            from tracer.services.clickhouse.v2.trajectory_hydration import (
                trajectory_read_state,
            )

            decisions["refs"] = bool(
                trajectory_read_state().projects_pointers
                and not self._current_facts_available()
            )
        return decisions["refs"]

    def _page_attribute_output_columns(self) -> tuple[str, ...]:
        columns = super()._page_attribute_output_columns()
        if self._page_message_refs():
            columns += (SESSION_ATTRIBUTE_REF_LIST,)
        return columns

    def _page_message_value_sql(self) -> str:
        if not self._page_message_refs():
            return super()._page_message_value_sql()
        from tracer.services.clickhouse.v2.trajectory_refs import content_ref_sql

        return content_ref_sql("input")

    def _page_message_present_sql(self, expression: str) -> str:
        if not self._page_message_refs():
            return super()._page_message_present_sql(expression)
        # A ref's first element is the stored input. A compacted side's
        # preview is empty exactly when its content is (the collector never
        # compacts an empty side), so emptiness reads the same either way.
        return f"tupleElement({expression}, 1) != ''"

    def _candidate_session_ctes(self, params, **kwargs):
        if self._current_facts_available() and not any(
            kwargs.get(key)
            for key in (
                "root_filter_plans",
                "include_trace_id",
                "additional_root_ctes",
                "root_membership_predicates",
            )
        ):
            assert self._current_facts is not None  # _current_facts_available()
            return self._current_facts.session_ctes(
                self,
                params,
                candidate_session_ids=kwargs.get("candidate_session_ids", ()),
            )
        return super()._candidate_session_ctes(params, **kwargs)

    def candidate_slice_narrows_root_scan(self):
        # The qualified current relation already holds the exact full root set.
        # Do not pay raw-source density probes or relabel it a truncated slice.
        if self._current_facts_available():
            return False
        return super().candidate_slice_narrows_root_scan()

    def _page_hydration_source_ctes(self, params, **native):
        if not self._current_facts_available():
            return super()._page_hydration_source_ctes(params, **native)
        assert self._current_facts is not None  # _current_facts_available()
        sql, bound = self._current_facts.rows(members=True)
        params.update(bound)
        time_scope = self._latest_time_scope_sql(
            params, param_prefix="current_member_time"
        )
        # The manifest has already collapsed immutable physical keys. Restrict
        # mutable session/time membership only OUTSIDE that collapse. Keep the
        # existing trace-usage reducer and message precedence in the base builder.
        # Current facts hold no resource data, so the constant-zero
        # ``session_resource_mark`` below is unreachable while
        # CURRENT_FACTS_RESOURCE_MARK_SOURCE is False.
        current = f"""current_members AS (
            SELECT *, unit_start AS latest_start_time FROM ({sql})
            WHERE is_deleted = 0
                AND canonical_session_id IN %(candidate_session_ids)s
                {time_scope}
        )"""
        roots = f"""{current}, resolved_roots AS (
            SELECT toUUID(canonical_session_id) AS session_id, project_id, trace_id,
                attrs_string,
                unit_start AS start_time, end_time, cost, total_tokens, input,
                attributes_extra AS session_attribute_json,
                attrs_string AS session_attribute_string,
                attrs_number AS session_attribute_number,
                attrs_bool AS session_attribute_bool,
                toUInt8(0) AS session_resource_mark,
                ((attributes_extra != '{{}}' AND attributes_extra != '')
                    OR length(mapKeys(attrs_string)) > 0
                    OR length(mapKeys(attrs_number)) > 0
                    OR length(mapKeys(attrs_bool)) > 0) AS has_span_attributes
            FROM current_members
            WHERE isNull(parent_span_id) OR parent_span_id = ''
        )"""
        members = f"""session_members AS (
            SELECT toUUID(canonical_session_id) AS member_session_id,
                project_id, observation_type, service_name, start_hour, trace_id,
                span_id AS id, span_id AS latest_id,
                parent_span_id AS latest_parent_span_id, name AS latest_name,
                observation_type AS latest_observation_type,
                ifNull(prompt_tokens, 0) AS latest_prompt_tokens,
                ifNull(completion_tokens, 0) AS latest_completion_tokens,
                unit_start AS latest_start_time, ifNull(cost, 0) AS latest_cost,
                ifNull(total_tokens, 0) AS latest_total_tokens,
                {usage_coverage_sql(attrs="attrs_string", include_summary=True)} AS latest_usage_coverage,
                {source_summary_sql(attrs="attrs_string")} AS latest_source_summary_present,
                (isNull(parent_span_id) OR parent_span_id = '') AS latest_is_root,
                multiIf(
                    latest_is_root AND lengthUTF8(input) > 0, 0,
                    observation_type = 'llm' AND lengthUTF8(input) > 0, 1,
                    latest_is_root, 2, 3
                ) AS message_rank
            FROM current_members
            WHERE (project_id, toUUID(canonical_session_id)) IN (
                SELECT project_id, session_id FROM hydration_member_scope
            )
        ),
        {self._session_member_usage_cte(include_messages=True)}"""
        messages = """message_inputs AS (
            SELECT groupArray(message_key) AS message_keys,
                groupArray(input) AS message_input_values
            FROM (
                SELECT tuple(project_id, observation_type, service_name,
                    start_hour, trace_id, span_id) AS message_key, input
                FROM current_members
                WHERE message_key IN (
                    SELECT arrayJoin([first_message_key, last_message_key])
                    FROM member_rollup
                )
            )
        )"""
        return roots, members, messages

    def _physical_identity_fields(self) -> tuple[tuple[str, str], ...]:
        # CH25 replaces by storage hour, not the mutable microsecond timestamp.
        return (
            ("project_id", "project_id"),
            ("observation_type", "observation_type"),
            ("service_name", "service_name"),
            ("toStartOfHour(start_time)", "start_hour"),
            ("trace_id", "trace_id"),
            ("id", "id"),
        )

    def _physical_time_bounds_sql(
        self,
        *,
        start_param: str = "start_date_us",
        end_param: str = "end_date_us",
    ) -> tuple[str, str]:
        lower, _upper = super()._physical_time_bounds_sql(
            start_param=start_param, end_param=end_param
        )
        # end is exclusive; use its preceding microsecond to avoid reading an
        # extra hour when the request already ends on an hour boundary.
        return (
            f"toStartOfHour({lower})",
            f"toStartOfHour(fromUnixTimestamp64Micro(%({end_param})s - 1, 'UTC'))"
            " + INTERVAL 1 HOUR",
        )

    def _replay_time_scope_sql(self, discovery_time_scope: str) -> str:
        # Native discovery already rounds out to complete storage-hour keys.
        return discovery_time_scope

    def build_session_span_attributes_query(
        self,
        session_identities: Iterable[tuple[str, str]],
        attribute_keys: Iterable[str],
    ) -> tuple[str, dict[str, Any]]:
        """The latest live member-span value of each requested key per session.

        One row per ``(project_id, session_id, attribute_key)`` that some live
        member span of a page session carries; the winner is chosen as the
        trace list chooses it (``requested_attribute_values_sql``). Membership
        is the page hydration's: candidate member versions of the exact page
        pairs (survivor aliases included) inside the physical time scope, then
        the session and time filters on the latest version after the collapse,
        so a span moved to another session or deleted feeds none. Each row
        also carries ``member_resource_mark``: whether any live member span of
        its session has a simulation mark among its resource paths, for the
        page's recording gate (never served).
        """
        from tracer.services.clickhouse.v2.query_builders.trace_list import (
            requested_attribute_values_sql,
        )
        from tracer.services.clickhouse.v2.trajectory_sql import (
            builder_project_ids,
            refuse_promoted_attribute_sql,
        )
        from tracer.services.simulation_recordings import recording_resource_path_sql

        identities = tuple(
            dict.fromkeys(
                (str(project_id), str(session_id))
                for project_id, session_id in session_identities
                if project_id and session_id
            )
        )
        requested_keys = tuple(dict.fromkeys(str(key) for key in attribute_keys if key))
        if not identities or not requested_keys:
            return "", {}
        if len(identities) > SESSION_ATTRIBUTE_PAGE_LIMIT:
            raise ValueError("session attribute page exceeds bounded limit")
        allowed_project_ids = (
            {str(value) for value in self.project_ids}
            if self.project_ids is not None
            else {str(self.project_id)}
        )
        if any(project_id not in allowed_project_ids for project_id, _ in identities):
            raise ValueError("session attribute identities escaped request scope")
        refuse_promoted_attribute_sql(
            requested_keys,
            surface="session_attribute_columns",
            project_ids=builder_project_ids(self),
        )

        session_ids = tuple(dict.fromkeys(session_id for _, session_id in identities))
        params: dict[str, Any] = {
            **self.params,
            "attr_session_identities": list(identities),
            # A list, so ARRAY JOIN gets an Array for a single key too.
            "requested_attribute_keys": list(requested_keys),
        }
        ts_map_ctes = self._candidate_survivor_map_ctes(params, session_ids)
        physical_time_scope = self._physical_time_scope_sql()
        latest_time_scope = self._latest_time_scope_sql(
            params, param_prefix="build_session_span_attributes_query_latest_time"
        )
        member_identities = self._candidate_member_identities_ctes(
            session_source="attr_session_scope",
            physical_time_scope=physical_time_scope,
        )
        identity_select = self._physical_identity_select_sql()
        identity_names = self._physical_identity_names_sql()
        group_by = self._physical_group_by_sql()
        resolved_session = resolved_id_expr("latest_trace_session_id", "ts_remap")
        # Version collapse first; session, tombstone and time on the winner.
        latest_members = f"""
            SELECT
                latest_spans.project_id AS project_id,
                {resolved_session} AS session_id,
                id,
                observation_type,
                service_name,
                latest_start_time,
                latest_attributes_extra,
                latest_attrs_string,
                latest_attrs_number,
                latest_attrs_bool,
                latest_is_deleted,
                max(latest_resource_mark) OVER (
                    PARTITION BY latest_spans.project_id, {resolved_session}
                ) AS session_resource_mark
            FROM (
                SELECT
                    {identity_select},
                    argMax(tuple(start_time, trace_session_id, attributes_extra,
                        attrs_string, attrs_number, attrs_bool, is_deleted),
                        _version) AS latest_span,
                    latest_span.1 AS latest_start_time,
                    latest_span.2 AS latest_trace_session_id,
                    latest_span.3 AS latest_attributes_extra,
                    latest_span.4 AS latest_attrs_string,
                    latest_span.5 AS latest_attrs_number,
                    latest_span.6 AS latest_attrs_bool,
                    latest_span.7 AS latest_is_deleted,
                    max({recording_resource_path_sql()}) AS latest_resource_mark
                FROM {self.TABLE}
                PREWHERE {self.project_filter_sql()}{self._replay_time_scope_sql(physical_time_scope)}
                  AND ({group_by}) IN (
                      SELECT {identity_names} FROM candidate_member_identities
                  )
                GROUP BY {group_by}
            ) AS latest_spans
            LEFT JOIN ts_survivor_map AS ts_remap
                ON latest_trace_session_id = ts_remap.any_id
            WHERE latest_is_deleted = 0{latest_time_scope}
              AND (latest_spans.project_id, {resolved_session}) IN (
                  SELECT project_id, session_id FROM member_session_scope
              )
        """  # noqa: S608 - fragments built in code; values are bound
        values = requested_attribute_values_sql(
            latest_members,
            group_select=(
                "toString(project_id) AS project_id, toString(session_id) AS session_id"
            ),
            group_columns="project_id, session_id, session_resource_mark",
            group_by="project_id, session_id",
            extra_aggregates=",\n            max(session_resource_mark) AS member_resource_mark",
        )
        query = f"""
        WITH
        {ts_map_ctes},
        attr_session_scope AS (
            SELECT
                toUUID(tupleElement(scope_pair, 1)) AS project_id,
                toUUID(tupleElement(scope_pair, 2)) AS session_id
            FROM (SELECT arrayJoin(%(attr_session_identities)s) AS scope_pair)
        ),
        {member_identities}
        {values}
        """  # noqa: S608 - fragments built in code; values are bound
        return query, params

    def build_candidate_slice_density_probe_query(
        self, *, slice_start: datetime, slice_end: datetime
    ) -> tuple[str, dict[str, Any]]:
        """Cost a candidate slice from the primary index, reading no data.

        The candidate page statement replays latest state over everything its
        window contains, so its cost tracks the ROWS inside the slice, not the
        slice's duration. Production measurement of one tenant's thirty-day
        window: the newest nine days hold 0.3% of the window's rows and the day
        before them holds four million, so a width chosen by doubling alone
        lands on dense history and reads a statement's worth of it. This probe
        is what makes that impossible - a candidate width is costed before the
        statement is issued.

        ``EXPLAIN ESTIMATE`` answers from the primary index: for each part the
        key condition selects it reports parts, marks and the rows a real
        statement WOULD read. Measured, it costs one row of 54 bytes.

        Deliberately the cheapest statement that answers the question: project
        plus a half-open ``start_time`` range on whole hours (the granularity
        of the ``toStartOfHour(start_time)`` key component), rounded OUT so the
        estimate stays an upper bound on the slice it approves. No tombstone
        predicate - ``is_deleted`` is not in the primary key, so it could not
        narrow an index estimate, and leaving it out keeps the answer honest
        about every physical version the statement would walk past. No ``IN``
        subquery either: ``EXPLAIN`` executes one to plan around it, which
        would put a real read inside a statement whose whole point is not to
        have one.

        DO NOT respell the bounds as ``toStartOfHour(start_time)``. It looks
        like the tighter form of the key component and it is the one change
        that is unsafe: ``spans`` carries aggregate projections keyed on that
        expression, and a predicate the optimizer can answer from one of them
        reports the PROJECTION's aggregate rows - orders of magnitude below
        the slice, which would approve the widest possible width. Raw bounds on
        whole hours prune identically through the key expression's
        monotonicity, plus the table's ``PARTITION BY toDate(start_time)``.

        The estimate is an upper bound twice over - whole granules, and every
        version inside them - and it is roughly a THIRD of what the candidate
        statement actually reads, because that statement inlines its CTEs and
        touches the window about four times. Both facts belong to the caller's
        budget, which is stated on this probe's scale.

        It answers a cost question only. Narrowing a slice never changes which
        rows are exact: the two-phase re-resolution decides that.
        """

        request_start, request_end = self.parse_time_range(self.filters)
        if not request_start <= slice_start < slice_end <= request_end:
            raise ValueError("candidate density probe must stay inside the window")
        probe_start = max(request_start, floor_hour(slice_start))
        probe_end = min(request_end, ceil_hour(slice_end))
        params = {
            **self.params,
            "candidate_density_start_us": _unix_microseconds(probe_start),
            "candidate_density_end_us": _unix_microseconds(probe_end),
        }
        return (
            f"""
            EXPLAIN ESTIMATE
            SELECT count()
            FROM {self.TABLE}
            WHERE {self.project_filter_sql()}
              AND start_time >= fromUnixTimestamp64Micro(%(candidate_density_start_us)s)
              AND start_time < fromUnixTimestamp64Micro(%(candidate_density_end_us)s)
            """,
            params,
        )

    def candidate_slice_density_estimate(
        self,
        rows: Iterable[Mapping[str, Any]],
        columns: Iterable[str] | None = None,
    ) -> int | EmptyDensityEstimate | None:
        """Reduce one estimate result to a row bound, an empty, or unknown.

        The statement returns one row per part it would read - ``database``,
        ``table``, ``parts``, ``rows``, ``marks`` - and several part rows for
        this table SUM. Three answers have to stay distinct, and the reported
        ``columns`` are what separate the last one:

        * part rows are their summed ``rows``;
        * the estimate table with NO part rows is ``EMPTY_DENSITY_ESTIMATE``,
          explicitly not the integer zero: a key condition that selected no
          part and a plan that carried no readable step give the same answer
          here and call for opposite widths, so this method refuses to pick;
        * anything else is ``None``, meaning unknown.

        The caller resolves the empty reading, and for this lane it can do so
        from its own first statement: the probe over the FULL request window
        runs before any sub-slice is proposed, so a readable answer there
        proves the shape is readable, and an empty answer for a narrower key
        condition of the identical statement is then a genuine zero.
        """

        names = {str(name) for name in (columns or ())}
        if not {"table", "rows"}.issubset(names):
            return None
        counted_any = False
        estimate = 0
        for row in rows or ():
            counted_any = True
            if not isinstance(row, Mapping):
                return None
            if str(row.get("table") or "") != self.TABLE:
                return None
            counted = row.get("rows")
            if isinstance(counted, bool) or not isinstance(counted, int | float):
                return None
            estimate += max(0, int(counted))
        return estimate if counted_any else EMPTY_DENSITY_ESTIMATE

    # The density probe begins ``EXPLAIN``, which the rewrite boundary leaves
    # alone. (#2801 fused the native CH25 attribute hydration into
    # ``build_page_hydration_query``, so ``build_span_attributes_query`` no
    # longer exists on this builder and is not listed.)
    _v2_rewrite_exclude = frozenset({"build_candidate_slice_density_probe_query"})

    def _page_attribute_fragments(self) -> dict[str, str]:
        """Native CH25 attribute columns for the fused page hydration.

        These carry no legacy token, so the single rewrite boundary leaves
        them untouched while it still translates the rest of the statement.

        Each root also carries one flag: whether any stored row of the root
        has a resource path that is a simulation mark or link key. The flag
        is read from the resource paths only (never the resource values), so
        the page can start its trace evidence read for a mark held there.

        With content refs, each attributed root also carries its input and
        output refs (``session_attribute_ref_list``, parallel to the
        attribute arrays), so a compacted root's sentinels are replaced by
        the promoted attribute rebuilt from its content.
        """
        fragments = self._native_page_attribute_fragments()
        if not self._page_message_refs():
            return fragments
        from tracer.services.clickhouse.v2.trajectory_refs import content_ref_sql

        fragments["latest"] += (
            f"\n                argMax(tuple({content_ref_sql('output')}), _version).1"
            " AS latest_output_ref,"
        )
        fragments["projection"] += (
            "\n                tuple(latest_input, latest_output_ref)"
            " AS session_attribute_ref,"
        )
        fragments["arrays"] += (
            ",\n            groupArrayIf(session_attribute_ref, has_span_attributes)"
            f" AS {SESSION_ATTRIBUTE_REF_LIST}"
        )
        return fragments

    def _native_page_attribute_fragments(self) -> dict[str, str]:
        from tracer.services.simulation_recordings import recording_resource_path_sql

        return {
            "latest": f"""
                argMax(tuple(attributes_extra), _version).1 AS latest_attributes_extra,
                argMax(attrs_string, _version) AS latest_attrs_string,
                argMax(attrs_number, _version) AS latest_attrs_number,
                argMax(attrs_bool, _version) AS latest_attrs_bool,
                max({recording_resource_path_sql()}) AS root_resource_mark,
            """.strip(),
            "projection": """
                latest_attributes_extra AS session_attribute_json,
                latest_attrs_string AS session_attribute_string,
                latest_attrs_number AS session_attribute_number,
                latest_attrs_bool AS session_attribute_bool,
                root_resource_mark AS session_resource_mark,
            """.strip(),
            "present": """
                (latest_attributes_extra != '{}' AND latest_attributes_extra != '')
                OR length(mapKeys(latest_attrs_string)) > 0
                OR length(mapKeys(latest_attrs_number)) > 0
                OR length(mapKeys(latest_attrs_bool)) > 0
                OR root_resource_mark != 0
            """.strip(),
            "arrays": """
            groupArrayIf(session_attribute_json, has_span_attributes) AS session_attribute_json_list,
            groupArrayIf(session_attribute_string, has_span_attributes) AS session_attribute_string_list,
            groupArrayIf(session_attribute_number, has_span_attributes) AS session_attribute_number_list,
            groupArrayIf(session_attribute_bool, has_span_attributes) AS session_attribute_bool_list,
            groupArrayIf(session_resource_mark, has_span_attributes) AS session_resource_mark_list
            """.strip(),
        }


SESSION_MESSAGE_COLUMNS = ("first_message", "last_message")
# Row key listing the page messages whose full content could not be read.
SESSION_MESSAGES_UNAVAILABLE_KEY = "_messages_content_unavailable"


def hydrate_session_page_rows(
    rows: list[dict[str, Any]],
    query_fn: Any,
    *,
    state: Any,
    surface: str,
    csv: bool = False,
    project_id: str | None = None,
    project_ids: Any = None,
) -> list[dict[str, Any]]:
    """Turn a page hydration's content refs back into content, in place.

    ``first_message`` / ``last_message`` become the hydrated input of the
    span they were selected from; a missing one keeps its preview (marked
    for a CSV) and is listed under ``SESSION_MESSAGES_UNAVAILABLE_KEY``.
    Each attributed root of ``SESSION_ATTRIBUTE_REF_LIST`` whose stored
    attributes carry the promoted sentinels gets them replaced by the
    promoted attribute rebuilt from its hydrated content (absent when that
    content is missing), as the span detail does. Plain values are left as
    they are, so a page read without refs is unchanged. At most two items
    reads (inputs, then outputs).
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CSV_UNAVAILABLE_PREFIX,
        ENCODING_ITEMS_V1,
        restore_promoted_in_attributes_extra,
    )
    from tracer.services.clickhouse.v2.trajectory_refs import (
        hydrate_refs,
        is_content_ref,
    )

    inputs: list[Any] = []
    outputs: list[Any] = []
    message_slots: list[tuple[dict[str, Any], str, int]] = []
    attribute_slots: list[tuple[list[Any], int, int, int]] = []
    for row in rows:
        for column in SESSION_MESSAGE_COLUMNS:
            if is_content_ref(row.get(column)):
                message_slots.append((row, column, len(inputs)))
                inputs.append(row[column])
        refs = row.pop(SESSION_ATTRIBUTE_REF_LIST, None) or []
        attributes = row.get("session_attribute_json_list")
        if not refs or not isinstance(attributes, list):
            continue
        attributes = list(attributes)
        row["session_attribute_json_list"] = attributes
        for index, pair in enumerate(refs[: len(attributes)]):
            in_ref, out_ref = pair
            stored = attributes[index]
            if not (
                is_content_ref(in_ref)
                and in_ref[2] == ENCODING_ITEMS_V1
                and isinstance(stored, str)
                and "__fi_promoted_" in stored
            ):
                continue
            attribute_slots.append((attributes, index, len(inputs), len(outputs)))
            inputs.append(in_ref)
            outputs.append(out_ref)
    if not inputs:
        return rows
    hydrated_in = hydrate_refs(
        inputs,
        column="input",
        query_fn=query_fn,
        state=state,
        surface=surface,
        project_id=project_id,
        project_ids=project_ids,
    )
    hydrated_out = (
        hydrate_refs(
            outputs,
            column="output",
            query_fn=query_fn,
            state=state,
            surface=surface,
            project_id=project_id,
            project_ids=project_ids,
        )
        if outputs
        else []
    )
    for row, column, position in message_slots:
        side = hydrated_in[position]
        text = side.text if side.text is not None else ""
        if side.missing:
            row.setdefault(SESSION_MESSAGES_UNAVAILABLE_KEY, []).append(column)
            if csv and not str(text).startswith(CSV_UNAVAILABLE_PREFIX):
                text = CSV_UNAVAILABLE_PREFIX + str(text)
        row[column] = text
    for attributes, index, in_position, out_position in attribute_slots:
        side_in = hydrated_in[in_position]
        side_out = hydrated_out[out_position]
        attributes[index] = restore_promoted_in_attributes_extra(
            attributes[index],
            span_input=None if side_in.missing else side_in.text,
            span_output=None if side_out.missing else side_out.text,
            enabled=True,
            payload_encoding=ENCODING_ITEMS_V1,
        )
    return rows


__all__ = [
    "SESSION_ATTRIBUTE_REF_LIST",
    "SESSION_MESSAGES_UNAVAILABLE_KEY",
    "SESSION_MESSAGE_COLUMNS",
    "SessionListQueryBuilderV2",
    "hydrate_session_page_rows",
]

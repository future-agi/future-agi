"""ClickHouse statements behind the public runs/traces/threads reads.

``PublicObserveQueryBuilder`` extends the CH25 span-list builder so every
statement reuses its project predicate, latest-state collapse
(``argMax(tuple(...), _version)`` over the ReplacingMergeTree key), request
window parsing, the canonical filter compiler and the single v1->v2 rewrite
boundary.  What it adds is the one thing the Observe list layer cannot do: a
keyset page over an allowlisted sort column combined with an arbitrary
filter.  Every value is a driver-bound parameter; identifiers and sort
expressions are code constants chosen from :mod:`fields` allowlists.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, NamedTuple

from tracer.services.clickhouse.query_builders.base import (
    BaseQueryBuilder,
    exact_datetime_bounds_in_sql,
)
from tracer.services.clickhouse.query_builders.trace_usage import (
    deterministic_sum_sql,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ENVIRONMENT_READ_SQL,
    RELEASE_READ_SQL,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.public_query.fields import OrderSpec

# Light presentation columns of one span row. Fat payloads (input/output and
# the attribute maps) are read by ``build_public_content`` for the page only.
_SPAN_COLUMNS_SQL = (
    "project_id, id, trace_id, parent_span_id, trace_session_id, name, "
    "observation_type, service_name, status, status_message, start_time, "
    "end_time, latency_ms, model, provider, prompt_tokens, completion_tokens, "
    "total_tokens, cost, tags"
)
# Tie-breakers after the requested sort: together with project_id they are the
# CH25 latest-state identity, so the order is total and a keyset is exact.
_SPAN_TIEBREAK_SQL = (
    "toUnixTimestamp64Micro(start_time)",
    "trace_id",
    "id",
    "observation_type",
    "service_name",
)
# A span is non-additive when its usage is a summary of its children.
_ADDITIVE_SQL = "attrs_string['fi.usage.contribution'] != 'none'"
_TRACE_COST_SUM_SQL = deterministic_sum_sql(f"if({_ADDITIVE_SQL}, cost, 0.0)")

_HOUR_US = 3_600_000_000
# Hours read by the first statements of a page ordered by start time; the one
# after them reads the rest of the window.
_SLICE_HOURS = (2, 12, 48)


class TimeSlice(NamedTuple):
    """One part of a request window: ``[start_us, end_us)`` in UTC epoch
    microseconds. ``narrow`` is False for the part that is the window's rest."""

    start_us: int
    end_us: int
    narrow: bool


def _epoch_us(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    delta = value.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _sort_key_sql(order: OrderSpec) -> str:
    if order.value_kind == "datetime":
        return f"toUnixTimestamp64Micro({order.expression})"
    return order.expression


def _keyset_sql(
    columns: tuple[str, ...],
    keyset: tuple[Any, ...] | None,
    params: dict[str, Any],
    *,
    descending: bool,
) -> str:
    if keyset is None:
        return ""
    if len(keyset) != len(columns):
        raise ValueError("public keyset does not match the order tuple")
    placeholders = []
    for index, value in enumerate(keyset):
        name = f"public_keyset_{index}"
        params[name] = value
        placeholders.append(f"%({name})s")
    comparator = "<" if descending else ">"
    return f"AND ({', '.join(columns)}) {comparator} ({', '.join(placeholders)})"


class PublicObserveQueryBuilder(SpanListQueryBuilderV2):
    """Project-scoped public reads; never constructed in org-wide mode."""

    def __init__(self, *, project_id: str, filters: list[dict] | None = None):
        if not project_id:
            raise ValueError("public Observe reads are always project scoped")
        super().__init__(project_id=str(project_id), filters=filters or [])

    # ------------------------------------------------------------------
    # shared fragments
    # ------------------------------------------------------------------

    _WINDOW_BOUNDS = ("start_date", "end_date")

    def _window(self) -> None:
        start_date, end_date = self.parse_time_range(self.filters)
        self.params["start_date"] = start_date
        self.params["end_date"] = end_date

    def _exact_window(self, query: str) -> str:
        """Render the request window at DateTime64(6) precision."""
        return exact_datetime_bounds_in_sql(query, self.params, self._WINDOW_BOUNDS)

    _TRACE_AGG_NUMERIC_COLUMNS = {
        "cost": "cost",
        "avg_cost": "cost",
        "tokens": "total_tokens",
        "total_tokens": "total_tokens",
        "prompt_tokens": "prompt_tokens",
        "input_tokens": "prompt_tokens",
        "completion_tokens": "completion_tokens",
        "output_tokens": "completion_tokens",
    }

    def _compile_trace_aggregate_leaf(
        self,
        *,
        index: int,
        item: Any,
        bind_params: bool = True,
    ) -> str | None:
        if not isinstance(item, dict):
            return None
        config = item.get("filter_config")
        if not isinstance(config, dict):
            return None
        col_type = str(
            config.get("col_type") or config.get("colType") or "SYSTEM_METRIC"
        ).upper()
        if col_type not in {"", "NORMAL", "SYSTEM_METRIC"}:
            return None
        column = item.get("column_id")
        op = config.get("filter_op") or config.get("filterOp")
        if not isinstance(op, str):
            return None
        value = config.get("filter_value")
        if "filter_value" not in config and "filterValue" in config:
            value = config.get("filterValue")
        name = f"public_trace_agg_{index}"
        numeric_col = (
            self._TRACE_AGG_NUMERIC_COLUMNS.get(column)
            if isinstance(column, str)
            else None
        )
        if numeric_col is not None:
            if op in self._OP_SQL and value is not None:
                if bind_params:
                    self.params[name] = value
                return f"AND {numeric_col} {self._OP_SQL[op]} %({name})s"
            if (
                op in {"between", "not_between"}
                and isinstance(value, (list, tuple))
                and len(value) == 2
            ):
                if bind_params:
                    self.params[f"{name}_lo"] = value[0]
                    self.params[f"{name}_hi"] = value[1]
                keyword = "BETWEEN" if op == "between" else "NOT BETWEEN"
                return f"AND {numeric_col} {keyword} %({name}_lo)s AND %({name}_hi)s"
            if op == "is_null":
                return "AND 0 = 1"
            if op == "is_not_null":
                return "AND 1 = 1"
            return None
        if column == "status":
            if op in {"equals", "not_equals"} and value is not None:
                if bind_params:
                    self.params[name] = str(value).lower()
                sql_op = "=" if op == "equals" else "!="
                return f"AND lowerUTF8(toString(status)) {sql_op} %({name})s"
            if op in {"in", "not_in"}:
                values = (
                    list(value)
                    if isinstance(value, (list, tuple))
                    else ([] if value is None else [value])
                )
                if not values:
                    return "AND 0 = 1" if op == "in" else "AND 1 = 1"
                if bind_params:
                    self.params[name] = tuple(str(v).lower() for v in values)
                negate = "NOT " if op == "not_in" else ""
                return f"AND lowerUTF8(toString(status)) {negate}IN %({name})s"
            if op == "is_null":
                return "AND (status IS NULL OR status = '')"
            if op == "is_not_null":
                return "AND (status IS NOT NULL AND status != '')"
        return None

    def _trace_aggregate_predicates(self) -> tuple[list[dict], list[str]]:
        """Partition trace-level aggregate leaves from ``self.filters``.

        ``_TRACE_AGGREGATES_FROM_SQL`` aggregates ``cost``, token totals and
        effective ``status`` across every live span of each trace. Evaluating
        those system-metric leaves directly on the aggregated trace row keeps
        filtering consistent with the returned and sorted values.
        """
        remaining: list[dict] = []
        predicates: list[str] = []
        for index, item in enumerate(self.filters):
            predicate = self._compile_trace_aggregate_leaf(index=index, item=item)
            if predicate is None:
                remaining.append(item)
            else:
                predicates.append(predicate)
        return remaining, predicates

    def _has_trace_aggregate_filters(self) -> bool:
        return any(
            self._compile_trace_aggregate_leaf(
                index=index, item=item, bind_params=False
            )
            is not None
            for index, item in enumerate(self.filters)
        )

    def _filter_sql(self, *, trace_mode: bool) -> str:
        if trace_mode:
            compiler_filters, aggregate_predicates = self._trace_aggregate_predicates()
        else:
            compiler_filters, aggregate_predicates = self.filters, []
        fb = self._FILTER_BUILDER_CLS(
            table=self.TABLE,
            query_mode=(
                self._FILTER_BUILDER_CLS.QUERY_MODE_TRACE
                if trace_mode
                else self._FILTER_BUILDER_CLS.QUERY_MODE_SPAN
            ),
            project_id=self.project_id,
            span_date_scope=trace_mode,
        )
        where, params = fb.translate(compiler_filters)
        self.params.update(params)
        exclusion, exclusion_params = BaseQueryBuilder.bounded_datetime_exclusion_sql(
            self.filters, column="start_time", param_prefix="public_time_exclusion"
        )
        self.params.update(exclusion_params)
        fragments = [
            f"AND {where}" if where else "",
            *aggregate_predicates,
            f"AND {exclusion}" if exclusion else "",
        ]
        return "\n          ".join(fragment for fragment in fragments if fragment)

    def public_time_slices(
        self,
        *,
        order: OrderSpec,
        keyset: tuple[Any, ...] | None,
        roots_only: bool,
    ) -> list[TimeSlice | None]:
        """The parts of the window a runs/traces page is read from, in page order.

        The latest-state collapse behind a page reads every span of the hours
        it is given, so a page the nearest hours can fill should not collapse
        the whole window. Parts do not overlap and meet on whole hours: the
        physical key holds the start hour, so all versions of a span are in
        one part. ``[None]`` is one statement over the whole window: any other
        order needs every row, and a filter with a subquery would read that
        subquery's rows again for each part.
        """

        whole: list[TimeSlice | None] = [None]
        filter_sql = self._filter_sql(trace_mode=roots_only)
        if order.expression != "start_time" or re.search(r"\bSELECT\b", filter_sql):
            return whole
        start_date, end_date = self.parse_time_range(self.filters)
        if start_date is None or end_date is None:
            return whole
        low, high = _epoch_us(start_date), _epoch_us(end_date)
        if keyset is not None:
            hour = int(keyset[0]) // _HOUR_US * _HOUR_US
            if order.descending:
                high = min(high, hour + _HOUR_US)
            else:
                low = max(low, hour)
        if low >= high:
            return whole
        slices: list[TimeSlice | None] = []
        for hours in _SLICE_HOURS:
            width = hours * _HOUR_US
            if order.descending:
                last_hour_end = ((high - 1) // _HOUR_US + 1) * _HOUR_US
                edge = max(low, last_hour_end - width)
                slices.append(TimeSlice(edge, high, True))
                high = edge
            else:
                edge = min(high, low // _HOUR_US * _HOUR_US + width)
                slices.append(TimeSlice(low, edge, True))
                low = edge
            if low == high:
                break
        else:
            slices.append(TimeSlice(low, high, False))
        return whole if keyset is None and len(slices) == 1 else slices

    def _slice_traces_source_sql(self, consumer_sql: str) -> str:
        """Every span from window start onward for traces with a root in the slice.

        A trace is listed at its earliest live root in the window, so a root
        in the slice only makes its trace a candidate: every live span of that
        trace from the window start onward (including child spans starting
        after ``end_date``) decides its root, usage totals, model/provider,
        and error status. The candidates are read from raw rows, so a root's
        older versions can add a trace but never leave one out.
        """

        return str(
            self._latest_state_source_sql(
                "latest_slice_traces",
                scope_sql=f"""{self.project_filter_sql()}
              AND toStartOfHour(start_time) >= toStartOfHour(toDateTime64(%(start_date)s, 6, 'UTC'))
              AND trace_id IN (
                  SELECT DISTINCT trace_id FROM {self.TABLE}
                  WHERE {self.project_filter_sql()}
                    AND parent_span_id = ''
                    AND toStartOfHour(start_time) >= toStartOfHour(fromUnixTimestamp64Micro(%(public_page_start_us)s, 'UTC'))
                    AND toStartOfHour(start_time) <= toStartOfHour(fromUnixTimestamp64Micro(%(public_page_end_us)s - 1, 'UTC'))
              )""",
                consumer_sql=consumer_sql,
            )
        )

    def _window_traces_source_sql(self, consumer_sql: str) -> str:
        """Every span from window start onward for traces with a root in the window.

        Dropping the outer upper time bound preserves child spans starting
        after ``end_date`` so list rows match ``build_public_trace``, while
        restricting ``trace_id`` to raw roots in ``[start_date, end_date]``
        keeps the scan bounded to candidate traces of the requested window.
        """

        return str(
            self._latest_state_source_sql(
                "latest_window_traces",
                scope_sql=f"""{self.project_filter_sql()}
              AND toStartOfHour(start_time)
                  >= toStartOfHour(toDateTime64(%(start_date)s, 6, 'UTC'))
              AND trace_id IN (
                  SELECT DISTINCT trace_id FROM {self.TABLE}
                  WHERE {self.project_filter_sql()}
                    AND parent_span_id = ''
                    AND toStartOfHour(start_time)
                        >= toStartOfHour(toDateTime64(%(start_date)s, 6, 'UTC'))
                    AND toStartOfHour(start_time)
                        <= toStartOfHour(toDateTime64(%(end_date)s, 6, 'UTC'))
              )""",
                consumer_sql=consumer_sql,
            )
        )

    def _span_page(
        self,
        *,
        order: OrderSpec,
        keyset: tuple[Any, ...] | None,
        limit: int,
        roots_only: bool,
        time_slice: TimeSlice | None = None,
    ) -> tuple[str, dict[str, Any]]:
        self._window()
        filter_sql = self._filter_sql(trace_mode=roots_only)
        direction = "DESC" if order.descending else "ASC"
        sort_key = _sort_key_sql(order)
        order_columns = (sort_key, *_SPAN_TIEBREAK_SQL)
        keyset_sql = _keyset_sql(
            order_columns, keyset, self.params, descending=order.descending
        )
        self.params["public_limit"] = int(limit)
        order_sql = ", ".join(f"{column} {direction}" for column in order_columns)
        if roots_only:
            # Collapse every live span of each trace onto its earliest live
            # root with trace-level additive cost/tokens, effective any-span
            # ERROR status, and model/provider fallback BEFORE the window,
            # filter, sort, keyset and LIMIT apply. The trace id is then unique
            # per row, the keyset stays total, and list/detail stay identical.
            from_sql = self._trace_aggregates_sql()
        else:
            from_sql = f"""{{source}}
        {self.project_where()}"""
        slice_sql = ""
        if time_slice is not None:
            self.params["public_page_start_us"] = time_slice.start_us
            self.params["public_page_end_us"] = time_slice.end_us
            slice_sql = self._PAGE_BUCKET_SQL
        body = f"""
        SELECT {_SPAN_COLUMNS_SQL},
               {sort_key} AS public_sort_key,
               toUnixTimestamp64Micro(start_time) AS public_start_us
        FROM {from_sql}
          {self._NORMAL_TIME_WHERE}
          {slice_sql}
          {filter_sql}
          {keyset_sql}
        ORDER BY {order_sql}
        LIMIT %(public_limit)s
        {self._FILTER_READ_SETTINGS}
        """
        if roots_only:
            if time_slice is not None and time_slice.narrow:
                source = self._slice_traces_source_sql(body)
            else:
                source = self._window_traces_source_sql(body)
        elif time_slice is None:
            source = self._normal_span_source_sql(consumer_sql=body)
        else:
            source = self._page_source_sql(body)
        return self._exact_window(body.replace("{source}", source, 1)), self.params

    # ------------------------------------------------------------------
    # runs
    # ------------------------------------------------------------------

    def build_public_runs_page(
        self,
        *,
        order: OrderSpec,
        keyset: tuple[Any, ...] | None,
        limit: int,
        time_slice: TimeSlice | None = None,
    ) -> tuple[str, dict[str, Any]]:
        return self._span_page(
            order=order,
            keyset=keyset,
            limit=limit,
            roots_only=False,
            time_slice=time_slice,
        )

    def build_public_run(self, span_id: str) -> tuple[str, dict[str, Any]]:
        params = {"project_id": self.project_id, "public_span_id": str(span_id)}
        body = f"""
        SELECT {_SPAN_COLUMNS_SQL},
               toUnixTimestamp64Micro(start_time) AS public_start_us
        FROM {{source}}
        WHERE is_deleted = 0
        ORDER BY start_time DESC, trace_id DESC
        LIMIT 1
        {self._FILTER_READ_SETTINGS}
        """
        source = self._latest_state_source_sql(
            "public_run",
            scope_sql=f"{self.project_filter_sql()} AND id = %(public_span_id)s",
            consumer_sql=body,
        )
        return body.replace("{source}", source, 1), params

    def build_public_content(
        self, identities: list[tuple[str, str]]
    ) -> tuple[str, dict[str, Any]]:
        """Fat columns for a finite page of ``(trace_id, span_id)`` pairs."""

        pairs = tuple(dict.fromkeys((str(t), str(s)) for t, s in identities))
        if not pairs:
            return "", {}
        params = {
            "project_id": self.project_id,
            "public_content_ids": tuple(dict.fromkeys(s for _t, s in pairs)),
            "public_content_trace_ids": tuple(dict.fromkeys(t for t, _s in pairs)),
            "public_content_pairs": pairs,
        }
        body = f"""
        SELECT trace_id, id, toUnixTimestamp64Micro(start_time) AS public_start_us,
               input, output, attrs_string, attrs_number, attrs_bool
        FROM {{source}}
        WHERE is_deleted = 0 AND (trace_id, id) IN %(public_content_pairs)s
        {self._FILTER_READ_SETTINGS}
        """
        source = self._latest_state_source_sql(
            "public_content",
            scope_sql=(
                f"{self.project_filter_sql()} AND id IN %(public_content_ids)s "
                "AND trace_id IN %(public_content_trace_ids)s"
            ),
            consumer_sql=body,
        )
        return body.replace("{source}", source, 1), params

    # ------------------------------------------------------------------
    # traces (earliest live root + trace-level aggregates across live spans)
    # ------------------------------------------------------------------

    # Unpack the root tuple and aggregate aliases one SELECT level above the
    # GROUP BY so ClickHouse 25.3's analyzer never sees an alias cycle against
    # source columns such as ``start_time`` or ``status``.
    _TRACE_AGGREGATES_FROM_SQL = f"""(
            SELECT
                project_id,
                trace_id,
                _trace_root.1 AS id,
                _trace_root.2 AS parent_span_id,
                _trace_root.3 AS trace_session_id,
                _trace_root.4 AS name,
                _trace_root.5 AS observation_type,
                _trace_root.6 AS service_name,
                if(_trace_has_error > 0, 'ERROR', toString(_trace_root.7))
                    AS status,
                if(
                    _trace_has_error > 0 AND _trace_root.8 = '',
                    _trace_first_error_message,
                    _trace_root.8
                ) AS status_message,
                _trace_root.9 AS start_time,
                _trace_root.10 AS end_time,
                _trace_root.11 AS latency_ms,
                multiIf(
                    _trace_root.12 != '',
                    _trace_root.12,
                    _trace_first_llm_model != '',
                    _trace_first_llm_model,
                    _trace_first_any_model
                ) AS model,
                multiIf(
                    _trace_root.13 != '',
                    _trace_root.13,
                    _trace_first_llm_provider != '',
                    _trace_first_llm_provider,
                    _trace_first_any_provider
                ) AS provider,
                _trace_prompt_tokens AS prompt_tokens,
                _trace_completion_tokens AS completion_tokens,
                _trace_total_tokens AS total_tokens,
                _trace_cost AS cost,
                _trace_root.14 AS tags
            FROM (
                SELECT
                    project_id,
                    trace_id,
                    argMinIf(
                        tuple(
                            id,
                            parent_span_id,
                            trace_session_id,
                            name,
                            observation_type,
                            service_name,
                            status,
                            status_message,
                            start_time,
                            end_time,
                            latency_ms,
                            model,
                            provider,
                            tags
                        ),
                        tuple(start_time, id, observation_type, service_name),
                        parent_span_id = ''
                    ) AS _trace_root,
                    countIf(upperUTF8(toString(status)) = 'ERROR')
                        AS _trace_has_error,
                    argMinIf(
                        status_message,
                        tuple(start_time, id, observation_type, service_name),
                        upperUTF8(toString(status)) = 'ERROR'
                            AND status_message != ''
                    ) AS _trace_first_error_message,
                    argMinIf(
                        model,
                        tuple(start_time, id, observation_type, service_name),
                        observation_type = 'llm' AND model != ''
                    ) AS _trace_first_llm_model,
                    argMinIf(
                        model,
                        tuple(start_time, id, observation_type, service_name),
                        model != ''
                    ) AS _trace_first_any_model,
                    argMinIf(
                        provider,
                        tuple(start_time, id, observation_type, service_name),
                        observation_type = 'llm' AND provider != ''
                    ) AS _trace_first_llm_provider,
                    argMinIf(
                        provider,
                        tuple(start_time, id, observation_type, service_name),
                        provider != ''
                    ) AS _trace_first_any_provider,
                    sumIf(prompt_tokens, {_ADDITIVE_SQL})
                        AS _trace_prompt_tokens,
                    sumIf(completion_tokens, {_ADDITIVE_SQL})
                        AS _trace_completion_tokens,
                    sumIf(total_tokens, {_ADDITIVE_SQL})
                        AS _trace_total_tokens,
                    {_TRACE_COST_SUM_SQL} AS _trace_cost
                FROM {{source}}
                {{project_where}}
                GROUP BY project_id, trace_id
                HAVING countIf(parent_span_id = '') > 0
            ) AS _public_trace_agg
        ) AS public_trace_roots
        WHERE 1 = 1"""

    def _trace_aggregates_sql(self) -> str:
        return self._TRACE_AGGREGATES_FROM_SQL.replace(
            "{project_where}", self.project_where()
        )

    def build_public_traces_page(
        self,
        *,
        order: OrderSpec,
        keyset: tuple[Any, ...] | None,
        limit: int,
        time_slice: TimeSlice | None = None,
    ) -> tuple[str, dict[str, Any]]:
        return self._span_page(
            order=order,
            keyset=keyset,
            limit=limit,
            roots_only=True,
            time_slice=time_slice,
        )

    def build_public_trace(self, trace_id: str) -> tuple[str, dict[str, Any]]:
        params = {"project_id": self.project_id, "public_trace_id": str(trace_id)}
        from_sql = self._trace_aggregates_sql()
        body = f"""
        SELECT {_SPAN_COLUMNS_SQL},
               toUnixTimestamp64Micro(start_time) AS public_start_us
        FROM {from_sql}
        LIMIT 1
        {self._FILTER_READ_SETTINGS}
        """
        source = self._latest_state_source_sql(
            "public_trace",
            scope_sql=f"{self.project_filter_sql()} AND trace_id = %(public_trace_id)s",
            consumer_sql=body,
        )
        return body.replace("{source}", source, 1), params

    def build_public_trace_tags(
        self, trace_ids: list[str]
    ) -> tuple[str, dict[str, Any]]:
        """Latest live native trace tags for a finite page of trace ids."""

        ids = tuple(dict.fromkeys(str(value) for value in trace_ids if value))
        if not ids:
            return "", {}
        params = {"project_id": self.project_id, "public_tag_trace_ids": ids}
        query = """
        SELECT trace_id, latest.1 AS tags
        FROM (
            SELECT toString(id) AS trace_id,
                   argMax(tuple(tags, is_deleted), _version) AS latest
            FROM traces
            WHERE project_id = %(project_id)s
              AND toString(id) IN %(public_tag_trace_ids)s
            GROUP BY id
        )
        WHERE latest.2 = 0
        """
        return query, params

    # ------------------------------------------------------------------
    # daily metrics (aggregates over the project's traces and their runs)
    # ------------------------------------------------------------------

    # Each trace is represented by its earliest live root span, exactly like
    # ``_span_page`` (trace mode) and ``build_public_trace``.
    _TRACE_ROOTS_FROM_SQL = """(
            SELECT *
            FROM {source}
            {project_where}
              AND parent_span_id = ''
            ORDER BY trace_id ASC, start_time ASC, id ASC
            LIMIT 1 BY trace_id
        ) AS public_trace_roots
        WHERE 1 = 1"""

    # The page's own days. Bound as UTC epoch microseconds so the driver can
    # not shift them to the server zone.
    _PAGE_BUCKET_SQL = (
        "AND toUnixTimestamp64Micro(start_time) >= %(public_page_start_us)s "
        "AND toUnixTimestamp64Micro(start_time) < %(public_page_end_us)s"
    )

    def _trace_roots_sql(self) -> str:
        return self._TRACE_ROOTS_FROM_SQL.replace(
            "{project_where}", self.project_where()
        )

    def _metrics_scope(self, page_start: datetime, page_end: datetime) -> str:
        """Bind the full and page windows; return the trace-mode filter.

        The filters carry the FULL requested ``[from, to)``: it is what
        ``start_date``/``end_date`` bind, so the latest-state source, the root
        collapse and the trace-scope membership never depend on how the
        window is paged. Only the page bucket (``_PAGE_BUCKET_SQL``) uses the
        page's days.
        """

        self._window()
        self.params["public_page_start_us"] = _epoch_us(page_start)
        self.params["public_page_end_us"] = _epoch_us(page_end)
        return self._filter_sql(trace_mode=True)

    def _matching_traces_sql(self, filter_sql: str) -> str:
        """Representative roots in the full window that pass the filters."""

        source_sql = (
            self._trace_aggregates_sql()
            if self._has_trace_aggregate_filters()
            else self._trace_roots_sql()
        )
        return f"""{source_sql}
          {self._NORMAL_TIME_WHERE}
          {filter_sql}"""

    def _matching_traces_source_sql(self, consumer_sql: str) -> str:
        if self._has_trace_aggregate_filters():
            return self._window_traces_source_sql(consumer_sql)
        return str(self._normal_span_source_sql(consumer_sql=consumer_sql))

    def _page_source_sql(self, consumer_sql: str) -> str:
        """Latest-state spans of the page's hours only (bucketing source)."""

        return str(
            self._latest_state_source_sql(
                "latest_page_spans",
                scope_sql=f"""{self.project_filter_sql()}
              AND toStartOfHour(start_time) >= toStartOfHour(fromUnixTimestamp64Micro(%(public_page_start_us)s, 'UTC'))
              AND toStartOfHour(start_time) <= toStartOfHour(fromUnixTimestamp64Micro(%(public_page_end_us)s - 1, 'UTC'))""",
                consumer_sql=consumer_sql,
            )
        )

    def build_public_daily_traces(
        self, *, page_start: datetime, page_end: datetime
    ) -> tuple[str, dict[str, Any]]:
        """Per UTC day of the page: matching traces and their root latency.

        A trace is its earliest live root in the full window, and is counted
        on that root's UTC day. ``quantileExact`` returns the value at rank
        ``floor(level * n)`` without interpolation (p50 of [1000, 3000] is
        3000).
        """

        filter_sql = self._metrics_scope(page_start, page_end)
        body = f"""
        SELECT toString(toDate(start_time, 'UTC')) AS day,
               count() AS trace_count,
               quantileExact(0.5)(latency_ms) AS latency_p50,
               quantileExact(0.95)(latency_ms) AS latency_p95
        FROM {self._matching_traces_sql(filter_sql)}
          {self._PAGE_BUCKET_SQL}
        GROUP BY day
        ORDER BY day DESC
        {self._FILTER_READ_SETTINGS}
        """
        source = self._matching_traces_source_sql(body)
        return self._exact_window(body.replace("{source}", source, 1)), self.params

    def build_public_daily_usage(
        self, *, page_start: datetime, page_end: datetime
    ) -> tuple[str, dict[str, Any]]:
        """Per UTC day of the page and model: runs, cost and tokens.

        The population is the runs of the matching traces (filtered or not),
        so a filter every trace satisfies returns the unfiltered totals. Runs
        are bucketed by their own start day; their trace is chosen over the
        full window, so a child past midnight of its root is counted on its
        own day whatever the page size.
        """

        filter_sql = self._metrics_scope(page_start, page_end)
        matching_traces = self._matching_traces_sql(filter_sql)
        body = f"""
        SELECT toString(toDate(start_time, 'UTC')) AS day,
               ifNull(model, '') AS model_name,
               count() AS run_count,
               sumIf(cost, {_ADDITIVE_SQL}) AS usage_cost,
               sumIf(prompt_tokens, {_ADDITIVE_SQL}) AS usage_input_tokens,
               sumIf(completion_tokens, {_ADDITIVE_SQL}) AS usage_output_tokens
        FROM {{page_source}}
        {self.project_where()}
          {self._PAGE_BUCKET_SQL}
          AND trace_id IN (
              SELECT trace_id
              FROM {matching_traces}
          )
        GROUP BY day, model_name
        ORDER BY day DESC, usage_cost DESC, model_name ASC
        {self._FILTER_READ_SETTINGS}
        """
        query = body.replace(
            "{source}", self._matching_traces_source_sql(matching_traces)
        )
        query = query.replace("{page_source}", self._page_source_sql(body))
        return self._exact_window(query), self.params

    # ------------------------------------------------------------------
    # metrics with group-by
    # ------------------------------------------------------------------

    _ZERO_UUID_SQL = "toUUID('00000000-0000-0000-0000-000000000000')"
    # Each dimension reads the latest-state run and yields a String; an empty
    # string is "no value" and the service turns it into the null group. The
    # expressions mirror the dashboard breakdown columns (``_BREAKDOWN_COL_MAP``)
    # so the public API groups exactly like the in-app charts. Environment and
    # release use the filter builder's read expressions (the stored column, or
    # the OTEL attributes where it still holds the 028 constant).
    _GROUP_SQL = {
        "model": "toString(ifNull(model, ''))",
        "environment": ENVIRONMENT_READ_SQL,
        "release": RELEASE_READ_SQL,
        # The label comes from ``_GROUP_JOIN_SQL["end_user"]``; a user with no
        # curated row in this project keeps its id.
        "end_user": (
            f"if(ifNull(end_user_id, {_ZERO_UUID_SQL}) = {_ZERO_UUID_SQL}, '', "
            "if(public_end_user.public_end_user_found = 1, "
            "public_end_user.public_end_user_label, "
            f"toString(ifNull(end_user_id, {_ZERO_UUID_SQL}))))"
        ),
        "attribute": (
            "multiIf("
            "mapContains(attrs_string, %(public_group_key)s), "
            "attrs_string[%(public_group_key)s], "
            "mapContains(attrs_number, %(public_group_key)s), "
            "toString(attrs_number[%(public_group_key)s]), "
            "mapContains(attrs_bool, %(public_group_key)s), "
            "if(attrs_bool[%(public_group_key)s] = 1, 'true', 'false'), "
            "'')"
        ),
    }
    # Joins a group expression needs, keyed like ``_GROUP_SQL``: the curated
    # users of this project only, in place of the all-tenant dictionary.
    _GROUP_JOIN_SQL = {
        "end_user": (
            "LEFT JOIN ("
            "SELECT end_user_id AS public_end_user_id, "
            "user_id AS public_end_user_label, "
            "toUInt8(1) AS public_end_user_found "
            "FROM end_users FINAL "
            "WHERE project_id = %(project_id)s AND is_deleted = 0"
            ") AS public_end_user "
            "ON end_user_id = public_end_user.public_end_user_id"
        ),
    }
    _GROUP_NONE_SQL = "''"
    _BUCKET_SQL = {
        "hour": "toUnixTimestamp(toStartOfHour(start_time, 'UTC'))",
        "day": "toUnixTimestamp(toStartOfDay(start_time, 'UTC'))",
        "none": "toUInt32(0)",
    }
    # A figure with no run reporting it is NULL, never 0.
    _METRIC_SQL = {
        "trace_count": "uniqExact(trace_id)",
        "span_count": "count()",
        "error_rate": "countIf(status = 'ERROR') / count()",
        "total_cost": (
            "if(countIf(is_additive AND cost > 0) = 0, NULL, sumIf(cost, is_additive))"
        ),
        "input_tokens": (
            "if(countIf(is_additive AND prompt_tokens > 0) = 0, NULL, "
            "sumIf(prompt_tokens, is_additive))"
        ),
        "output_tokens": (
            "if(countIf(is_additive AND completion_tokens > 0) = 0, NULL, "
            "sumIf(completion_tokens, is_additive))"
        ),
        "p50_latency_ms": "quantileExact(0.5)(latency_ms)",
        "p95_latency_ms": "quantileExact(0.95)(latency_ms)",
    }

    # Stored columns outside the shared collapse that the metrics statement
    # carries in the winner tuple; every other read keeps the shared column
    # set. None today: environment and release are in ``_PHYSICAL_SPAN_COLUMNS``
    # and pack on demand whenever referenced.
    _METRICS_PACKED_COLUMNS: tuple[str, ...] = ()
    _extra_packed_columns: tuple[str, ...] = ()

    def _latest_state_packed_columns(self, consumer_sql):  # type: ignore[override]
        columns = SpanListQueryBuilderV2._latest_state_packed_columns(consumer_sql)
        extra = tuple(
            name
            for name in self._extra_packed_columns
            if re.search(rf"\b{name}\b", consumer_sql)
        )
        return columns + extra

    def build_public_metrics(
        self,
        *,
        start: datetime,
        end: datetime,
        interval: str,
        group: str | None,
        group_key: str | None,
        metrics: list[str],
        groups_limit: int,
    ) -> tuple[str, dict[str, Any]]:
        """Series of ``metrics`` per group and bucket over ``[start, end)``.

        The population is the runs of the matching traces (the traces whose
        root run starts in the window), bucketed by each run's own start,
        like ``build_public_daily_usage``. Groups are ranked by additive cost
        (then key) over the whole window and ``groups_limit`` of them are
        read; the caller asks for one more than it returns to learn whether
        more exist. The runs are aggregated per group and bucket once and the
        groups are ranked over those points with window functions, so the
        latest-state collapse behind ``public_metric_rows`` is read once.
        Every identifier comes from the allowlists above; the attribute key
        and the limit are bound parameters.
        """

        self._extra_packed_columns = self._METRICS_PACKED_COLUMNS
        filter_sql = self._metrics_scope(start, end)
        if group is None:
            group_sql = self._GROUP_NONE_SQL
        else:
            group_sql = self._GROUP_SQL[group]
        group_join = self._GROUP_JOIN_SQL.get(group or "", "")
        if group_key is not None:
            self.params["public_group_key"] = group_key
        self.params["public_group_limit"] = int(groups_limit)
        selected = ",\n                           ".join(
            f"{self._METRIC_SQL[name]} AS {name}" for name in metrics
        )
        carried = "".join(f", {name}" for name in metrics)
        matching_traces = self._matching_traces_sql(filter_sql)
        body = f"""
        WITH public_metric_rows AS (
            SELECT {group_sql} AS grp,
                   {self._BUCKET_SQL[interval]} AS bucket,
                   trace_id, status, latency_ms, cost, prompt_tokens,
                   completion_tokens,
                   {_ADDITIVE_SQL} AS is_additive
            FROM {{page_source}}
            {group_join}
            {self.project_where()}
              {self._PAGE_BUCKET_SQL}
              AND trace_id IN (
                  SELECT trace_id
                  FROM {matching_traces}
              )
        )
        SELECT grp, bucket, rank_cost{carried}
        FROM (
            SELECT grp, bucket, rank_cost{carried},
                   dense_rank() OVER (
                       ORDER BY group_rank_cost DESC, grp ASC
                   ) AS group_rank
            FROM (
                SELECT grp, bucket, rank_cost{carried},
                       sum(rank_cost) OVER (PARTITION BY grp) AS group_rank_cost
                FROM (
                    SELECT grp,
                           bucket,
                           ifNull(sumIf(cost, is_additive), 0) AS rank_cost,
                           {selected}
                    FROM public_metric_rows
                    GROUP BY grp, bucket
                ) AS public_metric_points
            ) AS public_metric_group_costs
        ) AS public_metric_ranked
        WHERE group_rank <= %(public_group_limit)s
        ORDER BY grp ASC, bucket ASC
        {self._FILTER_READ_SETTINGS}
        """
        query = body.replace(
            "{source}", self._matching_traces_source_sql(matching_traces)
        )
        query = query.replace("{page_source}", self._page_source_sql(body))
        return self._exact_window(query), self.params

    # ------------------------------------------------------------------
    # threads (sessions aggregated from their spans)
    # ------------------------------------------------------------------

    _THREAD_AGGREGATES_SQL = f"""
            toString(trace_session_id) AS session_id,
            min(start_time) AS session_start,
            max(ifNull(end_time, start_time)) AS session_end,
            intDiv(dateDiff('microsecond', session_start, session_end), 1000)
                AS agg_latency_ms,
            uniqExact(trace_id) AS trace_count,
            count() AS run_count,
            countIf(status = 'ERROR') AS error_count,
            sumIf(prompt_tokens, {_ADDITIVE_SQL}) AS agg_prompt_tokens,
            sumIf(completion_tokens, {_ADDITIVE_SQL}) AS agg_completion_tokens,
            sumIf(total_tokens, {_ADDITIVE_SQL}) AS agg_total_tokens,
            sumIf(cost, {_ADDITIVE_SQL}) AS agg_cost"""
    # Canonical session filter columns (SessionListQueryBuilder.SESSION_FILTER_MAP)
    # -> aggregate alias above.
    _THREAD_HAVING_COLUMNS = {
        # Public thread latency is whole milliseconds: filter on the same
        # aggregate the response and the latency order return.
        "duration": "agg_latency_ms",
        "total_cost": "agg_cost",
        "total_tokens": "agg_total_tokens",
        "traces_count": "trace_count",
    }
    _THREAD_ORDER_ALIASES = {
        "session_start": "session_start",
        "session_end": "session_end",
        "latency_ms": "agg_latency_ms",
        "cost": "agg_cost",
        "total_tokens": "agg_total_tokens",
        "trace_count": "trace_count",
    }
    _OP_SQL = {
        "equals": "=",
        "not_equals": "!=",
        "greater_than": ">",
        "greater_than_or_equal": ">=",
        "less_than": "<",
        "less_than_or_equal": "<=",
    }

    def _thread_predicates(self) -> tuple[str, str]:
        """(WHERE, HAVING) fragments for the validated canonical session leaves."""

        where: list[str] = []
        having: list[str] = []
        for index, item in enumerate(self.filters):
            column = item["column_id"]
            config = item["filter_config"]
            op = config["filter_op"]
            value = config.get("filter_value")
            if BaseQueryBuilder.is_datetime_filter(item):
                continue  # the request window / exclusion below
            name = f"public_thread_{index}"
            if column == "session_id":
                values = value if isinstance(value, list) else [value]
                self.params[name] = tuple(str(v) for v in values)
                negate = "NOT " if op in {"not_equals", "not_in"} else ""
                where.append(f"AND toString(trace_session_id) {negate}IN %({name})s")
                continue
            alias = self._THREAD_HAVING_COLUMNS.get(column)
            if alias is None or op not in self._OP_SQL:
                raise ValueError(f"unsupported public thread filter {column!r}")
            self.params[name] = value
            having.append(f"AND {alias} {self._OP_SQL[op]} %({name})s")
        exclusion, exclusion_params = BaseQueryBuilder.bounded_datetime_exclusion_sql(
            self.filters, column="start_time", param_prefix="public_time_exclusion"
        )
        self.params.update(exclusion_params)
        if exclusion:
            where.append(f"AND {exclusion}")
        return "\n          ".join(where), "\n          ".join(having)

    def build_public_threads_page(
        self, *, order: OrderSpec, keyset: tuple[Any, ...] | None, limit: int
    ) -> tuple[str, dict[str, Any]]:
        self._window()
        where_sql, having_sql = self._thread_predicates()
        alias = self._THREAD_ORDER_ALIASES[order.expression]
        sort_key = (
            f"toUnixTimestamp64Micro({alias})"
            if order.value_kind == "datetime"
            else alias
        )
        order_columns = (sort_key, "session_id")
        keyset_sql = _keyset_sql(
            order_columns, keyset, self.params, descending=order.descending
        )
        self.params["public_limit"] = int(limit)
        direction = "DESC" if order.descending else "ASC"
        body = f"""
        SELECT {self._THREAD_AGGREGATES_SQL},
               {sort_key} AS public_sort_key
        FROM {{source}}
        {self.project_where()}
          {self._NORMAL_TIME_WHERE}
          AND trace_session_id IS NOT NULL
          {where_sql}
        GROUP BY trace_session_id
        HAVING 1 = 1
          {having_sql}
          {keyset_sql}
        ORDER BY {sort_key} {direction}, session_id {direction}
        LIMIT %(public_limit)s
        {self._FILTER_READ_SETTINGS}
        """
        source = self._normal_span_source_sql(consumer_sql=body)
        return self._exact_window(body.replace("{source}", source, 1)), self.params

    def build_public_thread(self, session_id: str) -> tuple[str, dict[str, Any]]:
        params = {"project_id": self.project_id, "public_session_id": str(session_id)}
        # trace_session_id is mutable row state, so it may not narrow the
        # latest-state collapse itself. Discover the (immutable) trace ids that
        # ever carried the session, collapse exactly those traces, then apply
        # the session predicate to the latest state.
        body = f"""
        SELECT {self._THREAD_AGGREGATES_SQL}
        FROM {{source}}
        WHERE is_deleted = 0
          AND trace_session_id = toUUID(%(public_session_id)s)
        GROUP BY trace_session_id
        {self._FILTER_READ_SETTINGS}
        """
        source = self._latest_state_source_sql(
            "public_thread",
            scope_sql=f"""{self.project_filter_sql()}
              AND trace_id IN (
                  SELECT DISTINCT trace_id FROM {self.TABLE}
                  WHERE {self.project_filter_sql()}
                    AND trace_session_id = toUUID(%(public_session_id)s)
              )""",
            consumer_sql=body,
        )
        return body.replace("{source}", source, 1), params

    def build_public_thread_names(
        self, session_ids: list[str]
    ) -> tuple[str, dict[str, Any]]:
        ids = tuple(dict.fromkeys(str(value) for value in session_ids if value))
        if not ids:
            return "", {}
        params = {"project_id": self.project_id, "public_name_session_ids": ids}
        query = """
        SELECT session_id, latest.1 AS name
        FROM (
            SELECT toString(trace_session_id) AS session_id,
                   argMax(tuple(external_session_id, is_deleted), version) AS latest
            FROM trace_sessions
            WHERE project_id = %(project_id)s
              AND toString(trace_session_id) IN %(public_name_session_ids)s
            GROUP BY trace_session_id
        )
        WHERE latest.2 = 0
        """
        return query, params


__all__ = ["PublicObserveQueryBuilder"]

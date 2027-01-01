"""The charts beside a trace, span, session or user list.

``ObserveChartReader`` draws what the span list shows for the filters. Beside
another list a chart is of all spans (or evals) of the traces that list shows:
those of the trace list, or those of the sessions or users.

It needs the app's models, so only the graph dispatch imports it, when asked.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .dashboard_view_helpers import (
    _CHART_TRACE_MARGIN,
    _MEASURED,
    _NUMERIC_COLUMNS,
    ObserveChartReader,
    bucket_sql,
)
from .dashboard_base import bucket_sql as bucket_sql_ns
from .filters import ROOT_MARK_SQL, root_arms
from .merged_ids import NIL_ID, SESSION_REMAP, USER_REMAP, every_id_sql, survivor_map_sql
from .trace_view_helpers import SpanViewListBuilder
from .user_time_series import UserDetailTimeSeriesQueryBuilder
from .user_usage import one_user_sql, user_usage_ctes


def _renamed(sql: str, params: Mapping[str, Any], prefix: str) -> tuple[str, dict[str, Any]]:
    """A statement of another builder, whose parameters may be named as ours."""
    for name in sorted(params, key=len, reverse=True):
        sql = sql.replace(f"{{{name}:", f"{{{prefix}{name}:")
    return sql, {f"{prefix}{name}": value for name, value in params.items()}


def matching_owners(context: str, project_id: str, filters: Sequence[Mapping[str, Any]], organization_id: str | None) -> tuple[str, dict[str, Any]]:
    """The ids of the users (``context`` ``user``) or sessions that their own
    page lists for these filters, each by its surviving id."""
    from .session_user_view_helpers import session_page, user_page

    page: Any
    if context == "session":
        page = session_page(project_id, filters)
    else:
        if not organization_id:
            from tracer.models.project import Project

            found = Project.no_workspace_objects.filter(id=project_id)
            organization_id = found.values_list("organization_id", flat=True).get()
        page = user_page(project_id, filters, str(organization_id))
    bound = page._start()
    return _renamed(f"SELECT base.k AS asked_id {page._matching(bound)}", bound.params, "owner_")


# The span a voice call is listed by, when it is a root; its turns are the spans
# below it. Which spans are roots is asked with ``root_arms``: a test of
# ``parent_span_id`` reads every call whole, its transcript included.
_CALL = "attributes['observation_type'] = 'conversation'"
# What only the root of a call has. The test that it is one is taken out of the
# value, which then needs nothing but attributes.
_OF_CALLS = frozenset({"agent_talk_percentage"})
_ROOT_TEST = "parent_span_id IS NULL AND "


def _is_voice_list(filters: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the filters are of the voice call list: it adds a private one
    that keeps the traces to those whose root is a call."""
    return any(item.get("_eval_task_trace_root") is True and item.get("column_id") == "observation_type" for item in filters)


class GridChartReader(ObserveChartReader):
    """``grain`` is what the list is of: ``trace``, ``span`` or ``voice``. A
    ``session``'s charts are of its traces. ``context`` says whose filters they
    are: the list's own, or a ``session``'s or ``user``'s.

    Beside a trace list the lines are of the traces' spans and the bars count
    the traces that began in the bucket. A voice call is its root alone: the
    turns below it are neither calls nor as long as one."""

    def __init__(self, *args: Any, grain: str = "trace", context: str = "trace", organization_id: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if grain not in {"trace", "span", "voice", "session"} or context not in {"trace", "session", "user"}:
            raise ValueError("unsupported graph grain or context")
        if grain == "session":
            grain = "trace"
        if grain == "trace" and _is_voice_list(self.filters):
            grain = "voice"
        self.grain, self.context = grain, context
        self.organization_id = organization_id

    def chosen_traces(self) -> tuple[str, dict[str, Any]] | None:
        """A statement of the traces to draw, ``None`` for all of them."""
        if not self.narrowing:
            return None
        params: dict[str, Any] = {}
        if self.context != "trace":
            owners, params = matching_owners(self.context, self.project_id, self.filters, self.organization_id)
            column, table = ("user_id", USER_REMAP) if self.context == "user" else ("session_id", SESSION_REMAP)
            scope = "project_id = {graph_project:String} AND is_deleted = 0"
            return f"SELECT trace_id FROM spans WHERE {scope} AND {column} != '' AND {column} IN {every_id_sql(table, f'({owners})')} GROUP BY trace_id", {**params, "graph_project": self.project_id}
        if self.grain == "span":
            return self.chosen_spans("trace_id")
        sql = super()._scored_traces(params)
        return _renamed(sql, params, "graph_")

    def chosen_spans(self, column: str = "span_id") -> tuple[str, dict[str, Any]]:
        relation, tests, params = super()._chosen_spans()
        return _renamed(f"SELECT {column} FROM ({relation}) AS listed WHERE {tests} GROUP BY {column}", params, "graph_")

    def _scored_traces(self, params: dict[str, Any]) -> str:
        found = self.chosen_traces()
        assert found is not None  # asked only when the filters narrow
        params.update(found[1])
        return found[0]

    def traffic_query(self) -> tuple[str, dict[str, Any]]:
        """Per bucket the traces that began in it, each once, by its first span.
        That is its root; asking for the root itself takes 2 s for 100,000 spans
        instead of 0.02 s. A trace that began before the window is not of it."""
        from .why_events import to_ns

        params: dict[str, Any] = {
            "project_id": self.project_id,
            **self._window_params(),
            "trace_floor_ns": to_ns(self.start - _CHART_TRACE_MARGIN),
        }
        when = ["began >= {chart_start_ns:Int64} AND began < {chart_end_ns:Int64}"]
        for number, (first, last) in enumerate(self.exclusions):
            params[f"unasked_from_{number}"], params[f"unasked_to_{number}"] = to_ns(first), to_ns(last)
            when.append(f"(began < {{unasked_from_{number}:Int64}} OR began >= {{unasked_to_{number}:Int64}})")
        when_sql = " AND ".join(when)
        bucket = bucket_sql(self.interval, "began", self.start, self.end)
        if self._is_simulation_exclusion_only():
            from tracer.services.simulation_visibility import marked_row_sql
            from .trace_view_helpers import CHILD_START_FLOOR

            first = self.start - _CHART_TRACE_MARGIN
            last = self.end + _CHART_TRACE_MARGIN
            params.update(
                excl_near_ns=to_ns(first - CHILD_START_FLOOR),
                excl_trace_end_ns=to_ns(last),
            )
            near_scope = (
                "project_id = {project_id:String} AND is_deleted = 0 "
                "AND start_ns >= {excl_near_ns:Int64}"
            )
            trace_scope = (
                "project_id = {project_id:String} AND is_deleted = 0 "
                "AND start_ns >= {trace_floor_ns:Int64} "
                "AND start_ns < {excl_trace_end_ns:Int64}"
            )
            # Single-pass Path 4.6 per-trace scan when all spans carry ROOT_MARK_SQL:
            # avoids _scored_traces() materializing millions of trace_ids while staying
            # 100% exact for rootless, multi-root, cross-day, and clock-skewed traces.
            sql = (
                f"WITH sim_traces AS ("
                f"SELECT trace_id AS t FROM spans WHERE {near_scope} AND {marked_row_sql()} GROUP BY t"
                f"), sim_unmarked AS ("
                f"SELECT countIf({ROOT_MARK_SQL} IS NULL) AS n FROM spans WHERE {trace_scope}"
                f"), sim_rooted_mixed AS ("
                f"SELECT trace_id AS t FROM spans WHERE {trace_scope} AND {ROOT_MARK_SQL} = '1' "
                "AND (SELECT n FROM sim_unmarked) > 0 GROUP BY t "
                "UNION ALL "
                f"SELECT trace_id AS t FROM spans WHERE {trace_scope} AND {ROOT_MARK_SQL} IS NULL "
                "AND parent_span_id IS NULL AND (SELECT n FROM sim_unmarked) > 0 GROUP BY t"
                f") SELECT time_bucket, sum(traces) AS traces FROM ("
                f"SELECT {bucket} AS time_bucket, count() AS traces FROM ("
                f"SELECT trace_id, min(start_ns) AS began, countIf({ROOT_MARK_SQL} = '1') AS roots_n "
                f"FROM spans WHERE {trace_scope} AND trace_id NOT IN (SELECT t FROM sim_traces) "
                "AND (SELECT n FROM sim_unmarked) = 0 GROUP BY trace_id"
                f") AS begun WHERE roots_n > 0 AND {when_sql} GROUP BY time_bucket "
                "UNION ALL "
                f"SELECT {bucket} AS time_bucket, count() AS traces FROM ("
                "SELECT trace_id, min(start_ns) AS began FROM spans "
                "WHERE project_id = {project_id:String} AND is_deleted = 0 "
                "AND start_ns >= {trace_floor_ns:Int64} AND start_ns < {chart_end_ns:Int64} "
                "AND trace_id NOT IN (SELECT t FROM sim_traces) "
                "AND trace_id IN (SELECT t FROM sim_rooted_mixed) "
                "AND (SELECT n FROM sim_unmarked) > 0 GROUP BY trace_id"
                f") AS begun_mixed WHERE {when_sql} GROUP BY time_bucket"
                ") AS both_traffic GROUP BY time_bucket ORDER BY time_bucket"
            )
            return sql, params
        among = f" AND trace_id IN ({self._scored_traces(params)})" if self.narrowing else ""
        return (
            f"SELECT {bucket} AS time_bucket, count() AS traces FROM ("
            "SELECT trace_id, min(start_ns) AS began FROM spans WHERE project_id = {project_id:String} AND is_deleted = 0 "
            f"AND start_ns >= {{trace_floor_ns:Int64}} AND start_ns < {{chart_end_ns:Int64}}{among} GROUP BY trace_id"
            f") AS begun WHERE {when_sql} GROUP BY time_bucket ORDER BY time_bucket",
            params,
        )

    def system_metrics(self) -> dict[str, Any]:
        charts = super().system_metrics()
        # The one span of a call is the call, so the calls are counted already.
        if self.grain != "trace" or not charts["query_rows_returned"]:
            return charts
        rows = self._rows(self.traffic_query())
        traces = {row["time_bucket"].isoformat(): row["traces"] for row in rows}
        charts["traffic"] = self._points(traces, "traffic")
        charts["query_count"] += 1
        return charts

    def _chosen_spans(self, only: str = "1 = 1", flags: str = "") -> tuple[str, str, dict[str, Any]]:
        if self.grain == "voice":
            return self._calls(only, flags)
        return self._read_spans(only, flags)

    def _calls(self, only: str, flags: str) -> tuple[str, str, dict[str, Any]]:
        """``_chosen_spans`` of calls: the roots that say so and, one by one, the
        older ones that do not."""
        reads = [self._read_spans(f"({only}) AND {_CALL} AND {arm}", flags) for arm in root_arms(self._WINDOW)]
        relation = " UNION ALL ".join(f"SELECT * FROM ({read}) AS arm_{n}" for n, (read, _, _) in enumerate(reads))
        params = {name: value for _, _, values in reads for name, value in values.items()}
        return relation, reads[0][1], params

    def _read_spans(self, only: str, flags: str) -> tuple[str, str, dict[str, Any]]:
        if self.grain == "span" or not self.narrowing:
            return super()._chosen_spans(only, flags)
        # All spans of the traces: read as if nothing narrowed, then kept to them.
        listed = SpanViewListBuilder(self.project_id, filters=[item for item in self.filters if item not in self.narrowing])
        arms = listed.row_arms()
        params = {**listed.params, "project_id": self.project_id, **self._window_params()}
        return self._read_arms(f"{only} AND trace_id IN ({self._scored_traces(params)})", arms, flags), "1 = 1", params

    def _window_params(self) -> dict[str, int]:
        from .why_events import to_ns

        return {"chart_start_ns": to_ns(self.start), "chart_end_ns": to_ns(self.end)}

    def eval_query(self, eval_config_id: str, output_type: str, choices: Sequence[str] = ()) -> tuple[str, dict[str, Any]]:
        statement = super().eval_query(eval_config_id, output_type, choices)
        if self.grain != "span" or self.context != "trace" or not self.narrowing:
            return statement
        # On the span list an eval is of the listed span, not of its trace.
        sql, params = statement
        head, among, tail = sql.partition(" AND trace_id IN (")
        assert among and " AND trace_id IN (" not in tail
        spans, values = self.chosen_spans()
        return f"{head} AND observation_span_id IN ({spans}){among}{tail}", {**params, **values}

    def derived_metric(self, metric: str) -> list[dict[str, Any]]:
        """The points of a chart whose value is computed from attributes: its
        mean, and nothing where no span has it."""
        rows = []
        if not self.empty:
            value = _NUMERIC_COLUMNS[metric].replace(_ROOT_TEST, "")
            if metric not in _OF_CALLS and self._is_simulation_exclusion_only():
                ctes, relation, tests, params = self._drawn_spans_with_ctes(
                    f"{_MEASURED[metric]} IS NOT NULL", f", {value} AS derived"
                )
                prefix = f"WITH {ctes} " if ctes else ""
                rows = self._rows((
                    f"{prefix}SELECT time_bucket, avg(derived) AS value FROM ({relation}) AS chosen "
                    f"WHERE {tests} AND derived IS NOT NULL GROUP BY time_bucket ORDER BY time_bucket", params))
            else:
                chosen = self._calls if metric in _OF_CALLS else self._chosen_spans
                relation, tests, params = chosen(f"{_MEASURED[metric]} IS NOT NULL", f", {value} AS derived")
                rows = self._rows((
                    f"SELECT time_bucket, avg(derived) AS value FROM ({relation}) AS chosen "
                    f"WHERE {tests} AND derived IS NOT NULL GROUP BY time_bucket ORDER BY time_bucket", params))
        return self._points({row["time_bucket"].isoformat(): row["value"] for row in rows}, "value", fill=None)


def _is_of_trace(item: Mapping[str, Any]) -> bool:
    """Whether a filter is on an eval or an annotation."""
    config = item.get("filter_config") or item.get("filterConfig") or {}
    kind = str(config.get("col_type") or config.get("colType") or "").upper()
    named = item.get("column_id") or item.get("columnId")
    return kind in {"EVAL_METRIC", "ANNOTATION"} or (
        kind != "SPAN_ATTRIBUTE" and named in {"has_eval", "has_annotation", "my_annotations", "annotator"}
    )


class UserDetailChartBuilder(UserDetailTimeSeriesQueryBuilder):
    """One user over time, over the user's spans that the span list shows for the
    filters. An eval or an annotation is of a trace: a filter on one keeps all
    of the user's spans in the traces that the trace list shows for it.

    The plain builder knows neither of them, nor a list attribute. A filter that
    the lists do not take raises ``UnsupportedFilterShapeError``."""

    def _matching(self, params: dict[str, Any]) -> str:
        from tracer.utils.graphs_optimized import _annotation_label_ids

        times, of_trace, of_span = [], [], []
        for item in self.filters:
            kind = times if self.is_datetime_filter(item) else of_trace if _is_of_trace(item) else of_span
            kind.append(item)
        project_id, tests = str(self.project_id), []
        if of_span:
            chosen, values = GridChartReader(project_id, [*times, *of_span], "day", grain="span").chosen_spans()
            params.update(values)
            tests.append(f"span_id IN ({chosen})")
        if of_trace:
            labels = _annotation_label_ids(project_id, of_trace)
            found = GridChartReader(project_id, [*times, *of_trace], "day", annotation_label_ids=labels).chosen_traces()
            assert found is not None  # there is a filter
            chosen, values = _renamed(*found, "of_")
            params.update(values)
            tests.append(f"trace_id IN ({chosen})")
        return " AND ".join(tests)

    def build(self) -> tuple[str, dict[str, Any]]:
        if all(self.is_datetime_filter(item) for item in self.filters):
            return super().build()
        params = {**self.params, "end_user_ids": [self.end_user_id], "organization_id": self.organization_id}
        project = self.project_predicate()
        owned = one_user_sql("{end_user_ids:Array(String)}", project)
        ctes = user_usage_ctes(self.span_scope(params), owned, self._matching(params), bucket_sql_ns(self.interval))
        sql = f"""WITH {ctes}
        SELECT used.bucket AS time_bucket,
            uniqExactIf(ifNull(sessions.survivor, used.session), used.session != '' AND used.session != '{NIL_ID}') AS session_count,
            uniqExact(used.trace) AS trace_count,
            round(sum(used.cost), 12) AS cost, round(sum(used.cost), 12) AS cost_known_subtotal,
            sum(used.priced) AS known_cost_fact_count, sum(used.unpriced) AS unknown_cost_fact_count,
            sum(used.input_tokens) AS input_tokens, sum(used.output_tokens) AS output_tokens
        FROM used LEFT JOIN {survivor_map_sql(SESSION_REMAP, project)} AS sessions ON sessions.any_id = used.session
        GROUP BY time_bucket ORDER BY time_bucket"""
        return sql, params


__all__ = ["GridChartReader", "UserDetailChartBuilder", "matching_owners"]

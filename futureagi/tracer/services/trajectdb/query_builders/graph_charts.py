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
    _NUMERIC_COLUMNS,
    ObserveChartReader,
    bucket_sql,
)
from .merged_ids import SESSION_REMAP, USER_REMAP, every_id_sql
from .trace_view_helpers import SpanViewListBuilder

def _renamed(sql: str, params: Mapping[str, Any], prefix: str) -> tuple[str, dict[str, Any]]:
    """A statement of another builder, whose parameters may be named as ours."""
    for name in sorted(params, key=len, reverse=True):
        sql = sql.replace(f"{{{name}:", f"{{{prefix}{name}:")
    return sql, {f"{prefix}{name}": value for name, value in params.items()}


def matching_owners(context: str, project_id: str, filters: Sequence[Mapping[str, Any]], organization_id: str | None) -> tuple[str, dict[str, Any]]:
    """The ids of the users (``context`` ``user``) or sessions that their own
    page lists for these filters, each by its surviving id."""
    from .session_user_view_helpers import SessionPage, UserPage

    if context == "session":
        page: Any = SessionPage(project_ids=[project_id], filters=filters)
    else:
        if not organization_id:
            from tracer.models.project import Project

            found = Project.no_workspace_objects.filter(id=project_id)
            organization_id = found.values_list("organization_id", flat=True).get()
        page = UserPage(project_ids=[project_id], filters=filters, organization_id=str(organization_id))
    bound = page._start()
    return _renamed(f"SELECT base.k AS asked_id {page._matching(bound)}", bound.params, "owner_")


class GridChartReader(ObserveChartReader):
    """``grain`` is what the list is of: ``trace`` or ``span``. ``context`` says
    whose filters they are: the list's own, or a ``session``'s or ``user``'s."""

    def __init__(self, *args: Any, grain: str = "trace", context: str = "trace", organization_id: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if grain not in {"trace", "span", "voice"} or context not in {"trace", "session", "user"}:
            raise ValueError("unsupported graph grain or context")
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

    def _chosen_spans(self, only: str = "1 = 1", flags: str = "") -> tuple[str, str, dict[str, Any]]:
        if self.grain == "span" or not self.narrowing:
            return super()._chosen_spans(only, flags)
        # All spans of the traces: read as if nothing narrowed, then kept to them.
        listed = SpanViewListBuilder(self.project_id, filters=[item for item in self.filters if item not in self.narrowing])
        predicate, _ = listed.compiled()
        params = {**listed.params, "project_id": self.project_id, **self._window_params()}
        relation = (
            f"SELECT {bucket_sql(self.interval, 'start_ns', self.start, self.end)} AS time_bucket, trace_id, "
            "span_id, name, kind, status, duration_ms, cost_usd, total_tokens, input_tokens, "
            f"output_tokens{flags} FROM spans WHERE {self._WINDOW} AND {only}"
            + (f" AND {predicate}" if predicate else "")
            + f" AND trace_id IN ({self._scored_traces(params)})"
        )
        return relation, "1 = 1", params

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
            relation, tests, params = self._chosen_spans(flags=f", {_NUMERIC_COLUMNS[metric]} AS derived")
            rows = self._rows((
                f"SELECT time_bucket, avg(derived) AS value FROM ({relation}) AS chosen "
                f"WHERE {tests} AND derived IS NOT NULL GROUP BY time_bucket ORDER BY time_bucket", params))
        return self._points({row["time_bucket"].isoformat(): row["value"] for row in rows}, "value", fill=None)


__all__ = ["GridChartReader", "matching_owners"]

"""Session list builder backed by direct span aggregation."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from .base import BaseQueryBuilder, COST_SUM, SPAN_TABLE, _column_id, _filter_config, _operator, datetime_to_ns
from .filters import TrajectDbFilterCompiler, normalize_filter_op, span_filter_leaves
from .merged_ids import SESSION_REMAP, every_id_sql, has_id_sql, stored_id, survivor_map_sql
from .trace_list import _window


class ResolvedSpanSource(str, Enum):
    SPANS = "spans"
    CURATED = "curated_trace_sessions"


def _seed_bounds(params: dict[str, Any], moment: str, identity: str, slice_start: Any, slice_end: Any, before: Any, before_id: str | None) -> str:
    """The rows of one slice below a cursor. A cursor is the ``start_ns`` and
    ``id`` of the last row, or that time as a datetime."""
    if (before is None) != (before_id is None):
        raise ValueError("a cursor is a time and an id")
    bounds = []
    for name, operator, value in (("seed_from", ">=", slice_start), ("seed_to", "<", slice_end), ("seed_before", "<", before)):
        if value is None:
            continue
        params[name] = value if isinstance(value, int) else datetime_to_ns(value)
        test = f"{moment} {operator} {{{name}:Int64}}"
        if name == "seed_before":
            params["seed_before_id"] = str(before_id)
            test = f"({test} OR ({moment} = {{{name}:Int64}} AND {identity} < {{seed_before_id:String}}))"
        bounds.append(test)
    return " AND ".join(bounds) or "1 = 1"


class SessionListQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    SESSION_USAGE_FILTER_COLUMNS = frozenset({"total_cost", "total_tokens"})
    # A filter on the whole session -> the column of its row.
    SESSION_FILTER_COLUMNS = {"total_cost": "total_cost", "total_tokens": "total_tokens", "num_traces": "num_traces", "traces_count": "num_traces", "total_traces_count": "num_traces", "duration": "duration"}

    @classmethod
    def is_sortable_column(cls, column_id: str | None) -> bool: return column_id in {"created_at", "start_time", "last_active", "total_cost", "total_tokens", "num_traces"}
    @classmethod
    def filters_need_session_usage(cls, filters: list[dict[str, Any]]) -> bool: return any(str(item.get("column_id") or item.get("columnId")) in cls.SESSION_USAGE_FILTER_COLUMNS for item in filters)

    def __init__(self, *args: Any, eval_config_ids: list[str] | None = None, annotation_label_ids: list[str] | None = None, eval_filter_metadata: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.eval_config_ids = tuple(eval_config_ids or ())
        self.project_eval_config_ids = eval_config_ids
        self.annotation_label_ids = tuple(annotation_label_ids or ())
        self.eval_filter_metadata = eval_filter_metadata

    def parse_time_range(self, filters: list[dict[str, Any]]) -> tuple[datetime, datetime]: return BaseQueryBuilder.parse_time_range(filters, strict=True)
    def _is_session_filter(self, item: dict[str, Any]) -> bool:
        source = str(_filter_config(item).get("col_type") or _filter_config(item).get("colType") or "").upper()
        return source != "SPAN_ATTRIBUTE" and _column_id(item) in self.SESSION_FILTER_COLUMNS

    def _where(self, *, windowed: bool = True) -> str:
        """The live spans of the sessions that meet every filter. A session
        meets one with any of its spans, so its totals stay those of all of
        them, and two filters can hold for two different spans."""
        scope = f"{self.project_where()} AND {has_id_sql('session_id')}"
        if windowed:
            scope += f" AND {_window(self)}"
        # A time filter chooses spans, not sessions: what it leaves out is out.
        times = [item for item in self.filters if self.is_datetime_filter(item)]
        scope = " AND ".join([scope, *(f"({leaf})" for leaf in span_filter_leaves(times, self.params))])
        spans = [item for item in self.filters if item not in times and not self._is_session_filter(item)]
        values: dict[str, Any] = {}
        parts = [scope]
        for leaf in span_filter_leaves(spans, values, project=self.project_predicate(), eval_config_ids=self.project_eval_config_ids):
            parts.append(f"session_id IN (SELECT session_id FROM {self.TABLE} WHERE {scope} AND ({leaf}) GROUP BY session_id)")
        # The compiler numbers its parameters from 1 again.
        where = " AND ".join(parts)
        for name in sorted(values, key=len, reverse=True):
            where = where.replace(f"{{{name}:", f"{{held_{name}:")
        self.params.update({f"held_{name}": value for name, value in values.items()})
        return where

    def _sessions(self, *, windowed: bool = True, only: str = "") -> str:
        """One row for each session that meets the filters."""
        compiler = TrajectDbFilterCompiler(alias="")
        conditions = []
        for item in filter(self._is_session_filter, self.filters):
            config, column = _filter_config(item), self.SESSION_FILTER_COLUMNS[_column_id(item)]
            conditions.append(f"({compiler._compare(column, normalize_filter_op(_operator(item)) or 'equals', config.get('filter_value', config.get('filterValue')), f'whole_{column}')})")
        self.params.update(compiler.params)
        # Grouped before anything could be joined to it: a join on ``spans``
        # itself holds whole rows, 1,548 ms instead of 7 ms for 50,000 spans.
        return f"""(SELECT * FROM (
            SELECT project_id, session_id,
                min(start_ns) AS first_seen, max(end_ns) AS last_active,
                (max(end_ns) - min(start_ns)) / 1000000000.0 AS duration,
                uniqExact(trace_id) AS num_traces, count() AS num_spans,
                sum(total_tokens) AS total_tokens, {COST_SUM} AS total_cost,
                any(user_id) AS end_user_id
            FROM {self.TABLE}
            WHERE {self._where(windowed=windowed)}{only}
            GROUP BY project_id, session_id
        ) AS grouped WHERE {" AND ".join(conditions) or "1 = 1"})"""

    def build(self) -> tuple[str, dict[str, Any]]:
        order = "first_seen DESC, session_id DESC"
        if self.sort_params:
            order_map = {"created_at": "first_seen", "start_time": "first_seen", "last_active": "last_active", "total_cost": "total_cost", "total_tokens": "total_tokens", "num_traces": "num_traces"}
            item = self.sort_params[0]; field = order_map.get(str(item.get("column_id") or item.get("columnId")), "first_seen"); direction = str(item.get("order") or item.get("direction") or "desc").upper(); order = f"{field} {'DESC' if direction.startswith('DESC') else 'ASC'}, session_id ASC"
        return f"""SELECT project_id, session_id, session_id AS trace_session_id,
            first_seen, last_active, duration, num_traces, num_spans,
            total_tokens, total_cost, end_user_id
        FROM {self._sessions()} AS sessions
        ORDER BY {order}
        {self.pagination(self.page_number, self.page_size, self.params)}""", dict(self.params)

    def build_id_query(self, *, created_at_floor: datetime | None = None, created_at_ceiling: datetime | None = None, project_eval_config_ids: tuple[str, ...] | None = None) -> tuple[str, dict[str, Any]]: query, params = self.build(); return f"SELECT project_id, session_id AS id, first_seen FROM ({query}) AS page", params
    def build_count_query(self) -> tuple[str, dict[str, Any]]: return f"SELECT count() AS count FROM {self._sessions()} AS sessions", dict(self.params)

    def build_filter_seed_page(self, *, slice_start: Any = None, slice_end: Any = None, limit: int | None = None, before_start_time: Any = None, before_id: str | None = None) -> tuple[str, dict[str, Any]]:
        """The sessions that meet the filters and start in ``[slice_start,
        slice_end)``, newest first, after the last row of the page before."""
        bounds = _seed_bounds(self.params, "first_seen", "session_id", slice_start, slice_end, before_start_time, before_id)
        self.params["seed_limit"] = int(limit or self.page_size)
        return f"SELECT project_id, session_id, session_id AS id, first_seen AS start_ns FROM {self._sessions()} AS sessions WHERE {bounds} ORDER BY start_ns DESC, id DESC LIMIT {{seed_limit:UInt64}}", dict(self.params)

    build_filter_candidate_seed_page = build_filter_seed_page

    def build_filter_match_query(self, candidate_ids: list[str], *, candidate_full_state: bool = False) -> tuple[str, dict[str, Any]]:
        """Those of ``candidate_ids`` that meet every filter, by surviving id.

        ``candidate_full_state`` judges a session by all its spans, unless a
        filter sets the time."""
        ids = [stored_id(value) for value in dict.fromkeys(candidate_ids) if value]
        if not ids:
            return "", {}
        self.params["candidate_ids"] = ids
        windowed = not candidate_full_state or any(map(self.is_datetime_filter, self.filters))
        only = " AND session_id IN " + every_id_sql(SESSION_REMAP, "{candidate_ids:Array(String)}")
        return f"""SELECT ifNull(merged.survivor, found.session_id) AS session_id, session_id AS id,
            min(found.first_seen) AS start_ns
        FROM {self._sessions(windowed=windowed, only=only)} AS found
        LEFT JOIN {survivor_map_sql(SESSION_REMAP, self.project_predicate())} AS merged ON merged.any_id = found.session_id
        GROUP BY session_id ORDER BY session_id""", dict(self.params)

    def build_page_hydration_query(self, session_ids: list[str]) -> tuple[str, dict[str, Any]]: self.params["session_ids"] = tuple(session_ids); return f"SELECT project_id, session_id, trace_id, span_id, start_ns, end_ns, name, status, input_text, output_text FROM {self.TABLE} WHERE {self.project_where()} AND session_id IN {{session_ids:Array(String)}} ORDER BY session_id, start_ns", dict(self.params)
    def format_sessions(self, rows: list[tuple], columns: list[str]) -> list[dict[str, Any]]: return [dict(zip(columns, row, strict=False)) for row in rows]
    def supports_bounded_filter_scan(self) -> bool: return True
    def supports_filter_candidate_seed_page(self) -> bool: return True
    def filter_candidate_seed_proves_result_order(self) -> bool: return True
    def candidate_slice_narrows_root_scan(self) -> bool: return True


SessionListQueryBuilderV2 = SessionListQueryBuilder

__all__ = ["ResolvedSpanSource", "SessionListQueryBuilder", "SessionListQueryBuilderV2"]

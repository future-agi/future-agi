"""The rows of one project that an eval task's filters select.

They are read by the builders of the Observe lists, so a task evaluates the rows
its list showed. A filter that cannot be stated raises ``ValueError``: a task
must never fall back to rows its filters did not select.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import EllipsisType
from typing import Any
from uuid import UUID

from tracer.models.eval_task import RowType
from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.trajectdb.errors import TrajectDbQueryError, is_read_budget_error
from tracer.services.trajectdb.query_builders.base import (
    BaseQueryBuilder,
    _column_id,
    _filter_config,
)
from tracer.services.trajectdb.query_builders.filters import (
    ROOT_MARK_SQL,
    normalize_filter_op,
    root_arms,
    union_sql,
)
from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
    RequestWindow,
    SessionPage,
    Statement,
    is_time_filter,
    read_rows,
    skill_trace_lookup,
)
from tracer.services.trajectdb.query_builders.skill_runtime import INDEXED_IDS
from tracer.services.trajectdb.query_builders.trace_skills import is_skill_filter
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    EvalFilterMetadata,
    SpanViewListBuilder,
    TraceViewListBuilder,
    UnstampedScores,
    ViewFilterCompiler,
    VoiceViewListBuilder,
    is_native_session_id_filter,
    parse_session_id_uuid,
    unstamped_score_scope,
    verified_skill_identities,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import (
    LIVE_SQL,
    SESSION_REMAP,
    SpanReadScope,
    TrajectDbSpanReader,
    from_ns,
    to_ns,
)

PAGE_ROWS = 1_000
# How long the statements of one page may take. A page that runs out of it goes
# on from where it stopped, with a shorter part of the window.
_PAGE_MS = 60_000
_STATEMENT_MS = 30_000
# More rows than the ids of one batch can have.
_EVERY_ROW = 1_000_000
# The largest answer one statement may give.
PART_BYTES = 64 * 1024 * 1024
_SHORTEST_PART_NS = 1_000_000_000
# A trace whose first root began at most this long before the window is known not
# to begin in it when the whole window is read.
EARLIER_ROOT_NS = 24 * 3600 * 1_000_000_000

# A part of the window, in nanoseconds, to the statement that reads it.
Statements = Callable[[int, int], tuple[str, dict[str, Any]]]

ALL_HISTORY: dict[str, Any] = {
    "column_id": "start_time",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": ["1971-01-01T00:00:00+00:00", "2200-01-01T00:00:00+00:00"],
    },
}


@dataclass(frozen=True)
class EligibleRow:
    """``id`` is what an eval entry stores: the span, the trace, the session, or
    the root span of a call."""

    id: str
    start_time: datetime
    trace_id: str = ""
    # The span itself, or the root of the trace. A session has none.
    span_id: str = ""


@dataclass(frozen=True)
class Witness:
    """The first span of a trace that meets one of its any-span filters."""

    trace_id: str
    ordinal: int
    span_id: str
    start_time: datetime


class _Limited:
    """A list that can be held to the rows of some traces or spans. Relations
    over a trace's other spans are held to the same traces."""

    LIMIT_COLUMN = "trace_id"
    FIELDS = ("name", "start_time", "version_ns")
    params: dict[str, Any]
    # One more test of the span of a row; its values are in ``params``.
    row_test = ""

    def limit_to(self, ids: Sequence[str]) -> None:
        self.params["only_ids"] = list(ids)

    def of_types(self, observation_types: Sequence[str]) -> None:
        """Rows whose own span has one of these types."""
        self.params["row_types"] = list(observation_types)

    def _limit(self) -> str:
        if "only_ids" not in self.params:
            return ""
        return f"{self.LIMIT_COLUMN} IN {{only_ids:Array(String)}}"

    def nearby_scope(self) -> str:
        scope: str = super().nearby_scope()  # type: ignore[misc]
        limit = self._limit() if self.LIMIT_COLUMN == "trace_id" else ""
        return f"{scope} AND {limit}" if limit else scope

    def _row_predicate(self) -> str:
        parts = [super()._row_predicate(), self._limit(), self.row_test]  # type: ignore[misc]
        if "row_types" in self.params:
            parts.append(
                "attributes['observation_type'] IN {row_types:Array(String)}"
            )
        return " AND ".join(part for part in parts if part)

    def spans_query(
        self,
        columns: Sequence[str],
        *,
        start_ns: int | None = None,
        end_ns: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """``columns``, expressions over ``spans``, of the span of every matching
        row, in no order. The window can be cut to a part of it."""
        builder: Any = self
        low, high = to_ns(builder.start_date), to_ns(builder.end_date)
        names = [f"c{number}" for number in range(len(columns))]
        sql, params = builder._matching(
            low if start_ns is None else max(low, start_ns),
            high if end_ns is None else min(high, end_ns),
            columns="project_id, trace_id",
            computed=list(zip(names, columns, strict=True)),
        )
        return f"SELECT {', '.join(names)} FROM ({sql}) AS candidates", params  # noqa: S608


class _Spans(_Limited, SpanViewListBuilder):
    LIMIT_COLUMN = "span_id"


class _Traces(_Limited, TraceViewListBuilder):
    pass


class _Calls(_Limited, VoiceViewListBuilder):
    pass


class _Sessions(SessionPage):
    """The session list, held to the sessions with these stored ids if set."""

    stored_ids: Sequence[str] | None = None

    def _scope(self, bound: Any, *, owned: bool = True) -> str:
        scope = super()._scope(bound, owned=owned)
        if self.stored_ids is None or not owned:
            return scope
        return f"{scope} AND {self.RAW} IN {bound.texts(self.stored_ids)}"

    @property
    def filters_only_time(self) -> bool:
        return all(map(is_time_filter, self.filters))

    def every_id(self) -> Statement:
        """The id of every session of the list. A merged one can come as several
        when only time is filtered: that read is of plain columns, and fast."""
        bound = self._start()
        if self.filters_only_time:
            sql = (
                f"SELECT session_id AS id, count() AS spans FROM spans "  # noqa: S608
                f"WHERE {self._scope(bound)} GROUP BY session_id"
            )
        else:
            sql = f"SELECT base.k AS id, base.traces_count AS traces {self._matching(bound)}"
        return Statement(sql, bound.params)


_LISTS = {
    RowType.SPANS: _Spans,
    RowType.TRACES: _Traces,
    RowType.VOICE_CALLS: _Calls,
}


# Names of annotation filters that are not the id of a label.
_ANNOTATION_FLAGS = frozenset({"has_annotation", "my_annotations", "annotator"})


def _names_root_types(item: Mapping[str, Any]) -> bool:
    """A trace task's observation types, which are of the root span. The list
    itself knows only the filter "any span has this type"."""
    return item.get("_eval_task_trace_root") is True and (
        item.get("column_id") == "observation_type"
    )


def _reads_scores(item: Mapping[str, Any]) -> bool:
    config = _filter_config(dict(item))
    kind = str(config.get("col_type") or config.get("colType") or "").upper()
    return kind == "ANNOTATION" or (
        kind != "SPAN_ATTRIBUTE" and _column_id(dict(item)) in _ANNOTATION_FLAGS
    )


def _refuse_malformed_ids(item: Mapping[str, Any]) -> None:
    """Refuse a session or an annotation label that is not named by a UUID.

    TrajectDB stores ids as text, so such a filter would be read without an
    error and select no row: the task would evaluate nothing and not say why.
    """
    config = _filter_config(dict(item))
    if is_native_session_id_filter(item):
        op = normalize_filter_op(config.get("filter_op") or config.get("filterOp"))
        if op in {"is_null", "is_not_null"}:
            return
        raw = config.get("filter_value", config.get("filterValue"))
        for value in raw if isinstance(raw, (list, tuple)) else [raw]:
            parse_session_id_uuid(value)
        return
    kind = str(config.get("col_type") or config.get("colType") or "").upper()
    column = _column_id(dict(item)) or ""
    if kind == "ANNOTATION" and column not in _ANNOTATION_FLAGS:
        # "<label id>" or "<label id>**<option>".
        UUID(column.partition("**")[0])


def _batches(values: Iterable[Any]) -> Iterator[list[str]]:
    every = list(dict.fromkeys(str(value) for value in values if value))
    for start in range(0, len(every), INDEXED_IDS):
        yield every[start : start + INDEXED_IDS]


def was_too_much(exc: Exception) -> bool:
    """Whether a smaller read of the same kind could succeed."""
    if isinstance(exc, TrajectDbQueryError):
        return exc.error_class == "payload_too_large"
    return is_read_budget_error(exc)


def read_in_parts(
    read: Callable[[str, dict[str, Any]], list[Sequence[Any]]],
    statement: Statements,
    start_ns: int,
    end_ns: int,
) -> Iterator[list[Sequence[Any]]]:
    """The rows of a window, in shorter parts when it is too much for one
    statement. ``statement`` must be one whose parts can be added up."""
    low, width = start_ns, end_ns - start_ns
    while low < end_ns:
        high = min(end_ns, low + width)
        try:
            rows = read(*statement(low, high))
        except Exception as exc:
            if not was_too_much(exc) or width <= _SHORTEST_PART_NS:
                raise
            width = max(_SHORTEST_PART_NS, width // 8)
            continue
        yield rows
        low = high


class EligibleRows:
    """The rows of a project that match ``filters`` (the frontend's filter list).

    Without a time filter the list's own default window applies, or all history
    with ``all_history``. ``eval_filter_metadata`` and ``eval_config_ids`` hold
    the project's evals as resolved once by the caller; without them each eval
    filter is resolved in Postgres. So is ``unstamped_scores``, whose older
    scores an annotation filter finds, when it is not given.
    """

    def __init__(
        self,
        *,
        project_id: Any,
        row_type: str,
        filters: Sequence[Mapping[str, Any]],
        annotation_label_ids: Iterable[Any] = (),
        eval_config_ids: Iterable[Any] | None = None,
        eval_filter_metadata: Mapping[str, EvalFilterMetadata] | None = None,
        all_history: bool = False,
        service: TrajectDbQueryService | None = None,
        unstamped_scores: UnstampedScores | EllipsisType | None = ...,
    ) -> None:
        if row_type not in _LISTS and row_type != RowType.SESSIONS:
            raise ValueError(f"Unsupported row_type: {row_type!r}")
        self.project_id = str(project_id)
        self.row_type = row_type
        self.filters = [dict(item) for item in filters if not _names_root_types(item)]
        self._root_types = [
            str(value)
            for item in filters
            if _names_root_types(item)
            for value in item["filter_config"]["filter_value"]
        ]
        if all_history and not any(map(BaseQueryBuilder.is_datetime_filter, self.filters)):
            self.filters.append(ALL_HISTORY)
        self._labels = [str(value) for value in annotation_label_ids]
        self._eval_config_ids = [str(value) for value in eval_config_ids or ()]
        self._evals = eval_filter_metadata
        if unstamped_scores is ...:
            scored = any(map(_reads_scores, self.filters))
            unstamped_scores = (
                unstamped_score_scope([self.project_id]) if scored else None
            )
        self._unstamped = unstamped_scores
        self.service = service or TrajectDbQueryService()
        window = RequestWindow.of(self.filters)
        self.start, self.end = window.start, window.end
        # Its open bounds are relative to now: every read has the same ones.
        self.filters.append(
            {
                "column_id": "start_time",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [self.start.isoformat(), self.end.isoformat()],
                },
            }
        )
        self.empty = window.empty
        if not self.empty:
            self._refuse_unsupported()

    def _refuse_unsupported(self) -> None:
        for item in self.filters:
            _refuse_malformed_ids(item)
        if self.row_type == RowType.SESSIONS:
            self._session_page().count()
        else:
            self.list_builder().compiled()

    @property
    def filters_only_time(self) -> bool:
        return not self._root_types and all(map(is_time_filter, self.filters))

    # -- builders ------------------------------------------------------------------

    def list_builder(self) -> Any:
        """A new builder of the list of spans, traces or calls."""
        builder = _LISTS[self.row_type](
            self.project_id,
            filters=self.filters,
            annotation_label_ids=self._labels,
            eval_config_ids=self._eval_config_ids,
            eval_filter_metadata=self._evals,
            unstamped_scores=self._unstamped,
        )
        if self._root_types:
            builder.of_types(self._root_types)
        return builder

    def _eval_configs(self, eval_id: str) -> tuple[dict[str, str], str]:
        if not eval_id:
            return dict.fromkeys(self._eval_config_ids, self.project_id), ""
        if self._evals is None:
            from tracer.services.trajectdb.query_builders.trace_view_helpers import (
                resolve_eval_filter_metadata,
            )

            found = resolve_eval_filter_metadata(eval_id, [self.project_id])
        else:
            found = self._evals.get(eval_id, EvalFilterMetadata((), "SCORE"))
        return dict.fromkeys(found.config_ids, self.project_id), found.output_type

    def _session_page(self) -> _Sessions:
        window = RequestWindow.of(self.filters)
        return _Sessions(
            project_ids=[self.project_id],
            filters=self.filters,
            window=window,
            eval_configs=self._eval_configs,
            annotation_labels=self._labels,
            skill_traces=skill_trace_lookup(
                [self.project_id],
                window,
                self.filters,
                lambda: verified_skill_identities(self.project_id),
            ),
        )

    def _reader(self, deadline: ReadDeadline) -> TrajectDbSpanReader:
        return TrajectDbSpanReader(self.service.client, deadline=deadline)

    # -- the whole list --------------------------------------------------------------

    def newest_first(
        self, *, deadline: ReadDeadline, page_rows: int = PAGE_ROWS
    ) -> Iterator[list[EligibleRow]]:
        """Pages of every matching row, the newest first. Raises
        ``ReadDeadlineExceeded`` when a page cannot be read in time."""
        if self.empty:
            return
        if self.row_type == RowType.SESSIONS:
            yield from self._sessions_newest_first(deadline, page_rows)
            return
        builder = self.list_builder()
        place: dict[str, Any] = {}
        while True:
            page = read_bounded_filter_page(
                builder=builder,
                analytics=self.service,
                filters=builder.filters,
                key_field="id" if self.row_type == RowType.SPANS else "trace_id",
                page_number=0,
                page_size=page_rows,
                deadline_ms=deadline.remaining_ms(_PAGE_MS),
                include_incomplete_rows=True,
                bounded_continuation=True,
                **place,
            )
            if page.rows:
                yield [self._row(row) for row in page.rows]
            if page.complete and not page.has_more:
                return
            if page.complete:
                last = page.rows[-1]
                place = {
                    "cursor_start_time": last["start_time"],
                    "cursor_order_token": self._token(last),
                }
            elif page.continuation_slice_end is not None:
                # Every row that starts at this time or later has been read.
                place = {"continuation_slice_end": page.continuation_slice_end}
            else:
                raise ReadDeadlineExceeded("a page of eligible rows ran out of time")

    def _token(self, row: Mapping[str, Any]) -> tuple[str, ...]:
        if self.row_type == RowType.SPANS:
            return str(row["id"]), str(row["trace_id"]), self.project_id
        return (str(row["trace_id"]),)

    def _row(self, row: Mapping[str, Any]) -> EligibleRow:
        span_id, trace_id = str(row["id"]), str(row["trace_id"])
        return EligibleRow(
            id=trace_id if self.row_type == RowType.TRACES else span_id,
            start_time=row["start_time"],
            trace_id=trace_id,
            span_id=span_id,
        )

    def _sessions_newest_first(
        self, deadline: ReadDeadline, page_rows: int
    ) -> Iterator[list[EligibleRow]]:
        page = self._session_page()
        before = None
        while True:
            rows = read_rows(
                self.service,
                page.page(before=before, limit=page_rows),
                deadline=deadline,
                cap_ms=_PAGE_MS,
            )
            if rows:
                yield [
                    EligibleRow(str(row["session_id"]), row["session_start"])
                    for row in rows
                ]
            if len(rows) < page_rows:
                return
            before = rows[-1]["session_start"], str(rows[-1]["session_id"])

    # -- every id -----------------------------------------------------------------------

    def id_batches(self, *, deadline: ReadDeadline) -> Iterator[list[str]]:
        """The ids of every matching row, in no order. One can come twice."""
        if self.empty:
            return
        if self.row_type == RowType.SESSIONS:
            yield self._session_ids(deadline)
            return
        several = self._with_several_roots(deadline)
        columns = {
            RowType.SPANS: ("span_id",),
            RowType.TRACES: ("trace_id",),
            RowType.VOICE_CALLS: ("trace_id", "span_id"),
        }[RowType(self.row_type)]
        builder = self.list_builder()
        for rows in read_in_parts(
            self._reads(deadline),
            lambda low, high: builder.spans_query(columns, start_ns=low, end_ns=high),
            to_ns(builder.start_date),
            to_ns(builder.end_date),
        ):
            yield [str(row[-1]) for row in rows if row[0] not in several]
        if several:
            yield [row.id for row in self.among(several, deadline=deadline)]

    def count(self, *, deadline: ReadDeadline) -> int:
        """How many rows match: as many as ``id_batches`` has different ids."""
        if self.empty:
            return 0
        read = self._reads(deadline)
        if self.row_type == RowType.SESSIONS:
            page = self._session_page()
            if page.filters_only_time:
                return len(set(self._session_ids(deadline)))
            return int(read(*page.count())[0][0])
        builder = self.list_builder()
        column = "span_id" if self.row_type == RowType.SPANS else "trace_id"
        if self.row_type != RowType.SPANS:
            # Direct vectorized uniqExact(trace_id) on marked spans (with
            # exact legacy unmarked fallback) instead of materializing every
            # root span through UNION ALL.
            sql, params = builder.count_query()
            total = int(read(sql, params)[0][0])
        else:
            sql, params = builder.spans_query((column,))
            total = int(
                read(f"SELECT uniqExact(c0) AS total FROM ({sql}) AS listed", params)[0][0]  # noqa: S608
            )
        if several := self._with_several_roots(deadline):
            # The statement took each of these by any of its roots.
            taken: set[str] = set()
            for batch in _batches(several):
                builder.limit_to(batch)
                taken.update(row[0] for row in read(*builder.spans_query((column,))))
            total += len(self.among(several, deadline=deadline)) - len(taken)
        return total

    def _reads(
        self, deadline: ReadDeadline
    ) -> Callable[[str, dict[str, Any]], list[Sequence[Any]]]:
        return lambda sql, params: self.service.execute(
            sql,
            params,
            deadline=deadline,
            timeout_ms=_PAGE_MS,
            max_response_bytes=PART_BYTES,
        ).rows

    def _session_ids(self, deadline: ReadDeadline) -> list[str]:
        found = [str(row[0]) for row in self._reads(deadline)(*self._session_page().every_id())]
        reader = self._reader(deadline)
        if not reader.query(f"SELECT old_id FROM {SESSION_REMAP} LIMIT 1"):  # noqa: S608
            return found
        survivors = reader.remap_groups(SESSION_REMAP, found)
        return [survivors.get(one, one) for one in found]

    def _with_several_roots(self, deadline: ReadDeadline) -> set[str]:
        """The traces of the window with more than one root. Only the first root
        is the trace's row, so whether these match takes a read of them. One that
        began over a day before the window is not known to have several."""
        if self.row_type == RowType.SPANS:
            return set()
        builder = self.list_builder()
        scope = (
            f"project_id = {{project:String}} AND {LIVE_SQL} "
            "AND start_ns >= {low_ns:Int64} AND start_ns < {high_ns:Int64}"
        )
        # Direct Path 4.6 single-key GROUP BY trace_id when all spans are marked,
        # falling back cleanly to the UNION ALL of marked + legacy unmarked roots.
        sql = f"""WITH unmarked_check AS (
            SELECT count() AS n FROM spans WHERE {scope} AND {ROOT_MARK_SQL} IS NULL
        )
        SELECT trace_id, roots FROM (
            SELECT trace_id, count() AS roots FROM spans
            WHERE (SELECT n FROM unmarked_check) = 0
              AND {scope} AND {ROOT_MARK_SQL} = '1'
            GROUP BY trace_id HAVING count() > 1
            UNION ALL
            SELECT trace_id, count() AS roots FROM (
                SELECT trace_id FROM spans
                WHERE (SELECT n FROM unmarked_check) > 0
                  AND {scope} AND {ROOT_MARK_SQL} = '1'
                UNION ALL
                SELECT trace_id FROM spans
                WHERE (SELECT n FROM unmarked_check) > 0
                  AND {scope} AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL
            ) AS every_root
            GROUP BY trace_id HAVING count() > 1
        ) AS multi"""  # noqa: S608
        rows = self._reads(deadline)(
            sql,
            {
                "project": self.project_id,
                "low_ns": to_ns(builder.start_date) - EARLIER_ROOT_NS,
                "high_ns": to_ns(builder.end_date),
            },
        )
        return {str(row[0]) for row in rows}

    # -- some rows -----------------------------------------------------------------------

    def among(self, ids: Iterable[Any], *, deadline: ReadDeadline) -> list[EligibleRow]:
        """The matching rows of these spans, traces or sessions; for calls the
        ids are those of their traces."""
        if self.empty:
            return []
        found: list[EligibleRow] = []
        if self.row_type == RowType.SESSIONS:
            for batch in _batches(ids):
                page = self._session_page()
                page.stored_ids = page.raw_ids(self._reader(deadline), batch)
                rows = read_rows(
                    self.service,
                    page.page(limit=_EVERY_ROW),
                    deadline=deadline,
                    cap_ms=_STATEMENT_MS,
                )
                found += [
                    EligibleRow(str(row["session_id"]), row["session_start"])
                    for row in rows
                ]
            return found
        builder = self.list_builder()
        for batch in _batches(ids):
            builder.limit_to(batch)
            found += self._matching(builder, deadline)
        return found

    def _matching(self, builder: Any, deadline: ReadDeadline) -> list[EligibleRow]:
        sql, params = builder.spans_query(("trace_id", "span_id", "start_ns"))
        rows = [
            {"trace_id": str(trace), "id": str(span), "start_time": from_ns(start)}
            for trace, span, start in self.service.execute(
                sql, params, deadline=deadline, timeout_ms=_STATEMENT_MS
            ).rows
        ]
        if self.row_type != RowType.SPANS and rows:
            # A later root of a trace is not the trace's row.
            roots = self._reader(deadline).first_roots(
                SpanReadScope.of(project_id=self.project_id),
                [row["trace_id"] for row in rows],
                ["start_time"],
            )
            rows = [
                row for row in rows if roots.get(row["trace_id"], {}).get("id") == row["id"]
            ]
        return [self._row(row) for row in rows]

    # -- which span met a filter ------------------------------------------------------------

    def _any_span_leaves(self, builder: Any) -> list[tuple[dict[str, Any], Any]]:
        compiler = ViewFilterCompiler(builder)
        leaves = []
        for item in self.filters:
            if is_skill_filter(item):
                continue
            before = len(compiler.leaves)
            compiler.add(item)
            leaves += [
                (item, leaf) for leaf in compiler.leaves[before:] if leaf.scope == "any"
            ]
        return leaves

    def any_span_filters(self) -> list[dict[str, Any]]:
        """The filters any span of a trace can meet, by ``Witness.ordinal``."""
        if self.row_type != RowType.TRACES:
            return []
        return [item for item, _ in self._any_span_leaves(self.list_builder())]

    def witnesses(
        self, rows: Sequence[EligibleRow], *, deadline: ReadDeadline
    ) -> list[Witness]:
        """For each of these traces and each any-span filter, the first span that
        meets it. For "no span has it" that is the root."""
        if self.row_type != RowType.TRACES or not rows:
            return []
        builder = self.list_builder()
        # The scope of the statements must hold the ids before it is compiled.
        builder.limit_to([])
        leaves = [leaf for _, leaf in self._any_span_leaves(builder)]
        scope = builder.nearby_scope()
        roots = {row.trace_id: row for row in rows}
        found: list[Witness] = []
        for ordinal, leaf in enumerate(leaves):
            if leaf.absent:
                found += [
                    Witness(trace_id, ordinal, row.span_id, row.start_time)
                    for trace_id, row in roots.items()
                ]
                continue
            columns = "trace_id, span_id, start_ns"
            held = f", {leaf.value} AS {leaf.alias}" if leaf.exact else ""
            sql = f"SELECT {columns}{held} FROM spans WHERE {scope} AND {leaf.where}"  # noqa: S608
            if leaf.exact:
                sql = f"SELECT {columns} FROM ({sql}) AS held WHERE {leaf.exact}"  # noqa: S608
            for batch in _batches(roots):
                builder.limit_to(batch)
                first: dict[str, tuple[int, str]] = {}
                for trace_id, span_id, start_ns in self.service.execute(
                    sql, builder.params, deadline=deadline, timeout_ms=_STATEMENT_MS
                ).rows:
                    place = int(start_ns), str(span_id)
                    first[trace_id] = min(first.get(trace_id, place), place)
                found += [
                    Witness(str(trace_id), ordinal, span_id, from_ns(start_ns))
                    for trace_id, (start_ns, span_id) in first.items()
                ]
        return found


__all__ = [
    "ALL_HISTORY",
    "PAGE_ROWS",
    "EligibleRow",
    "EligibleRows",
    "Witness",
]

"""Bounded, newest-first TrajectDB reads of trace, span and voice-call pages.

A list builder states its whole page (``page_query``), so a page is one keyset
statement and a read of its rows by id. There is no second way to read a list:
what a filter leaves out is decided by that one statement.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, Literal, Protocol

from django.conf import settings

from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.trajectdb.errors import TrajectDbError, is_read_budget_error
from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder
from tracer.services.trajectdb.query_builders.trace_view_helpers import PageIdentity
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader, from_ns, to_ns

# The rows a numbered page may read past. One public ceiling keeps the work of
# the trace, span and session lists finite.
MAX_NUMBERED_PAGE_WORK_ROWS = settings.FILTER_SELECTOR_MAX_NUMBERED_PAGE_WORK_ROWS

PAGE_DEPTH_EXCEEDED_CODE = "page_depth_exceeded"
PAGE_DEPTH_EXCEEDED_MESSAGE = (
    "The requested page is beyond the supported numbered-page depth. "
    "Request an earlier page or narrow the filter time range."
)
CURSOR_REQUIRED_CODE = "cursor_required"
CURSOR_REQUIRED_MESSAGE = (
    "Long-range filtered lists require cursor pagination. "
    "Enable cursor mode or narrow the time range."
)

# A page reads this many rows more than it needs. Rows that start in one
# microsecond are ordered here, so the last group read must be whole.
_PAGE_SLACK = 16
_MICROSECOND_NS = 1_000
_NARROWEST_NS = 60 * 1_000_000_000
# When a statement over the rest of the window runs out of time, the next one
# covers this part of it.
_NARROWING = 8


def long_filtered_read_requires_cursor(
    filters: list[dict[str, Any]],
    *,
    request_start: datetime,
    request_end: datetime,
    search: str | None = None,
) -> bool:
    """Whether a filtered window must page with a cursor: a filter or a search
    over more than an hour. A predicate the view adds itself is not in
    ``filters`` and does not count."""
    filtered = any(not BaseQueryBuilder.is_datetime_filter(item) for item in filters)
    return bool(
        (filtered or search) and request_end - request_start > timedelta(hours=1)
    )


class ListBuilder(Protocol):
    """What a list builder of ``trace_view_helpers`` gives this module."""

    start_date: datetime
    end_date: datetime

    def page_query(
        self,
        *,
        low_ns: int,
        high_ns: int,
        limit: int,
        newest_first: bool = True,
        trace_id: str | None = None,
        span_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]: ...

    def hydrate(
        self, reader: TrajectDbSpanReader, identities: Any
    ) -> list[dict[str, Any]]: ...

    def order_key(self, identity: PageIdentity) -> tuple[int, Any]: ...

    def token(self, identity: PageIdentity) -> Any: ...


ReadFailureReason = Literal["read_deadline", "trajectdb_unavailable"]


def read_error_code(error: BaseException) -> int | None:
    """The numeric code the server sent, never its text."""
    return error.code if isinstance(error, TrajectDbError) else None


def read_failure_reason(error: BaseException) -> ReadFailureReason:
    """Whether the request's own deadline ran out before the server answered, or
    the server did not give an answer."""
    if isinstance(error, ReadDeadlineExceeded) and not isinstance(
        error, TrajectDbError
    ):
        return "read_deadline"
    return "trajectdb_unavailable"


@dataclass(frozen=True)
class FilterReadAttempt:
    """One read of a page: its statement, or the read of its rows by id."""

    kind: str
    slice_start: datetime
    slice_end: datetime
    elapsed_ms: float
    rows_returned: int
    result_payload_bytes: int
    error_code: str | None = None
    # Why it failed, for the log. Never the error itself: its message can hold
    # the statement.
    store_code: int | None = None
    exc_class: str | None = None
    failure_reason: str | None = None


@dataclass(frozen=True)
class BoundedFilterPage:
    rows: list[dict[str, Any]]
    has_more: bool
    complete: bool
    status: str
    error_code: str | None
    total_rows_lower_bound: int
    elapsed_ms: float
    query_count: int
    rows_returned: int
    result_payload_bytes: int
    attempts: tuple[FilterReadAttempt, ...]
    # A page that stopped early was read down to this time: every matching row
    # that starts at it or later is in ``rows``.
    continuation_slice_end: datetime | None = None
    # The same place as a cursor names it, ``(time, token)``. No token stands
    # for "below every row of that time".
    continuation_published_order_floor: tuple[datetime, Any] | None = None
    # The failed read that ended the page. ``attempts`` also holds those that
    # were recovered from.
    terminal_failure: FilterReadAttempt | None = None


@dataclass(frozen=True)
class BoundedFilterNeighbors:
    """The rows next to one row, in the list's newest-first order. A failure
    has a stable, sanitized ``error_code``."""

    newer: dict[str, Any] | None
    current: dict[str, Any] | None
    older: dict[str, Any] | None
    complete: bool
    error_code: str | None
    query_count: int
    rows_scanned: int


def bounded_filter_floor_order(
    floor: tuple[datetime, Any], *, lowest_components: int
) -> tuple[Any, ...]:
    """``continuation_published_order_floor`` as a view's cursor order. "Below
    every row of that time" is spelled as blanks, which sort below any id."""
    floor_time, floor_token = floor
    if floor_token is None:
        return (floor_time, *("" for _ in range(lowest_components)))
    if isinstance(floor_token, tuple):
        return (floor_time, *(str(value) for value in floor_token))
    return (floor_time, str(floor_token))


def numbered_page_depth_exceeded(*, page_number: int, page_size: int) -> bool:
    """Whether a numbered page is deeper than ``MAX_NUMBERED_PAGE_WORK_ROWS``."""
    if page_number < 0 or page_size <= 0:
        raise ValueError("page_number must be non-negative and page_size positive")
    return ((page_number + 2) * page_size) > MAX_NUMBERED_PAGE_WORK_ROWS


def _payload_bytes(rows: list[dict[str, Any]]) -> int:
    text = json.dumps(rows, default=str, ensure_ascii=False, separators=(",", ":"))
    return len(text.encode("utf-8"))


class _WholePageReader:
    """Reads a list in its own order, from one end of a window to the other.

    One statement covers all that is left of the window. Only when it runs out
    of time or memory is a shorter one tried, next to what was read so far, so
    the rows read are always the first ones of the list.
    """

    def __init__(
        self,
        builder: ListBuilder,
        analytics: TrajectDbQueryService,
        *,
        deadline: ReadDeadline,
        hydration: ReadDeadline,
        newest_first: bool = True,
    ) -> None:
        self.builder = builder
        self.analytics = analytics
        self.deadline = deadline
        self.newest_first = newest_first
        self.reader = TrajectDbSpanReader(analytics.client, deadline=hydration)
        self.attempts: list[FilterReadAttempt] = []
        self.rows: list[dict[str, Any]] = []

    def identities(
        self, low_ns: int, high_ns: int, limit: int, timeout_ms: int, **only: str
    ) -> list[PageIdentity]:
        sql, params = self.builder.page_query(
            low_ns=low_ns,
            high_ns=high_ns,
            limit=limit,
            newest_first=self.newest_first,
            **only,
        )
        return self._attempt(
            "page",
            low_ns,
            high_ns,
            lambda: [
                PageIdentity(str(project), str(trace), str(span), int(start))
                for project, trace, span, start in self.analytics.execute(
                    sql, params, timeout_ms=timeout_ms
                ).rows
            ],
        )

    def hydrate(self, found: list[PageIdentity]) -> list[dict[str, Any]]:
        if not found:
            return []
        starts = [identity.start_ns for identity in found]
        return self._attempt(
            "hydrate",
            min(starts),
            max(starts) + 1,
            lambda: self.builder.hydrate(self.reader, found),
        )

    def _attempt(
        self, kind: str, low_ns: int, high_ns: int, read: Callable[[], list[Any]]
    ) -> list[Any]:
        """Run ``read`` and record it. An error is recorded and raised."""
        started = monotonic()
        rows: list[Any] = []
        failure: Exception | None = None
        try:
            rows = read()
        except Exception as error:
            failure = error
            raise
        finally:
            payload = rows if kind == "hydrate" else []
            self.attempts.append(
                FilterReadAttempt(
                    kind=kind,
                    slice_start=from_ns(low_ns) or datetime.min,
                    slice_end=from_ns(high_ns) or datetime.min,
                    elapsed_ms=(monotonic() - started) * 1000,
                    rows_returned=len(rows),
                    result_payload_bytes=_payload_bytes(payload),
                    error_code=None if failure is None else "read_budget_exceeded",
                    store_code=None if failure is None else read_error_code(failure),
                    exc_class=None if failure is None else type(failure).__name__,
                    failure_reason=(
                        None if failure is None else read_failure_reason(failure)
                    ),
                )
            )
        return rows

    def read(
        self, low_ns: int, high_ns: int, need: int, *, after: tuple[int, Any] | None
    ) -> tuple[int, int]:
        """Read until there are ``need`` rows or no window. Returns what is left
        of the window; ``low == high`` says that nothing is.

        ``after`` is the place of the last row already shown. A budget error
        ends the read with the rows so far; any other error is raised.
        """
        width = high_ns - low_ns
        slack = _PAGE_SLACK
        while len(self.rows) < need and low_ns < high_ns:
            near = max(low_ns, high_ns - width) if self.newest_first else low_ns
            far = high_ns if self.newest_first else min(high_ns, low_ns + width)
            limit = need - len(self.rows) + slack
            narrower = width > _NARROWEST_NS
            try:
                left = self.deadline.remaining_ms()
                found = self.identities(
                    near, far, limit, left // 2 if narrower else left
                )
                whole, edge = self._whole_groups(found, limit)
                if not whole and edge is not None:
                    # More rows start in one microsecond than were read.
                    slack *= 8
                    continue
                shown = [
                    identity
                    for identity in whole
                    if after is None or self._is_past(identity, after)
                ]
                self.rows.extend(self.hydrate(shown))
            except Exception as error:
                if not is_read_budget_error(error):
                    raise
                if not narrower or self.deadline.elapsed_ms() >= self.deadline.total_ms:
                    break
                width = max(_NARROWEST_NS, (far - near) // _NARROWING)
                width -= width % _MICROSECOND_NS
                continue
            if edge is None:
                width *= 2
            if self.newest_first:
                high_ns = near if edge is None else (edge + 1) * _MICROSECOND_NS
            else:
                low_ns = far if edge is None else edge * _MICROSECOND_NS
        return low_ns, high_ns

    def _whole_groups(
        self, found: list[PageIdentity], limit: int
    ) -> tuple[list[PageIdentity], int | None]:
        """The rows in the order of the list, without the last microsecond when
        the statement may have cut it; then that microsecond as well."""
        found = sorted(found, key=self.builder.order_key, reverse=self.newest_first)
        if len(found) < limit:
            return found, None
        edge = found[-1].start_us
        return [row for row in found if row.start_us != edge], edge

    def _is_past(self, identity: PageIdentity, place: tuple[int, Any]) -> bool:
        """``place`` holds a token of this list, or of its cursor: the cursor of
        an empty chunk carries blanks, which are below every row."""
        start, token = place
        if identity.start_us != start:
            return (identity.start_us < start) is self.newest_first
        own = _token_texts(self.builder.token(identity))
        held = _token_texts(token)[: len(own)]
        return own < held if self.newest_first else own > held


def _token_texts(token: Any) -> tuple[str, ...]:
    if isinstance(token, (tuple, list)):
        return tuple(str(part) for part in token)
    return (str(token),)


def read_bounded_filter_page(
    *,
    builder: ListBuilder,
    analytics: TrajectDbQueryService,
    filters: list[dict[str, Any]],
    key_field: str,
    page_number: int,
    page_size: int,
    deadline_ms: int = 1_800,
    hydration_deadline_ms: int | None = None,
    include_incomplete_rows: bool = False,
    cursor_start_time: datetime | None = None,
    cursor_order_token: Any = None,
    continuation_slice_end: datetime | None = None,
    bounded_continuation: bool = False,
) -> BoundedFilterPage:
    """One page of a list, in its order.

    A page that could not be read to its end is not ``complete``. It holds the
    first rows of the list with ``include_incomplete_rows``, and none without;
    with ``bounded_continuation`` it says where to go on.

    ``cursor_start_time`` and ``cursor_order_token`` are the place of the last
    row already shown, ``continuation_slice_end`` where an earlier page stopped.
    ``hydration_deadline_ms`` is what is left of the whole request: a page whose
    rows are found only lacks their fields, so that last small read may start
    after ``deadline_ms``. ``filters`` and ``key_field`` are the builder's own;
    they are named so that a caller states what it lists.
    """
    del filters, key_field
    if page_number < 0 or page_size <= 0 or deadline_ms <= 0:
        raise ValueError("page_number, page_size and deadline_ms must be positive")
    if numbered_page_depth_exceeded(page_number=page_number, page_size=page_size):
        return BoundedFilterPage(
            rows=[],
            has_more=False,
            complete=False,
            status="degraded",
            error_code=PAGE_DEPTH_EXCEEDED_CODE,
            total_rows_lower_bound=0,
            elapsed_ms=0.0,
            query_count=0,
            rows_returned=0,
            result_payload_bytes=0,
            attempts=(),
        )
    started = monotonic()
    walk = _WholePageReader(
        builder,
        analytics,
        deadline=ReadDeadline.start(deadline_ms),
        hydration=ReadDeadline.start(max(deadline_ms, hydration_deadline_ms or 0)),
    )
    low, high = to_ns(builder.start_date), to_ns(builder.end_date)
    after = None
    if cursor_start_time is not None:
        after = (to_ns(cursor_start_time) // _MICROSECOND_NS, cursor_order_token)
        high = min(high, (after[0] + 1) * _MICROSECOND_NS)
    if continuation_slice_end is not None:
        high = min(high, to_ns(continuation_slice_end))
    first = page_number * page_size
    _, rest = walk.read(low, high, first + page_size + 1, after=after)
    enough = len(walk.rows) > first + page_size
    complete = enough or rest <= low
    failure = None
    if not complete:
        failure = next((a for a in reversed(walk.attempts) if a.error_code), None)
    publish = complete or (include_incomplete_rows and page_number == 0)
    goes_on = bounded_continuation and not complete and rest < high
    boundary = from_ns(rest) if goes_on else None
    return BoundedFilterPage(
        rows=walk.rows[first : first + page_size] if publish else [],
        has_more=enough,
        complete=complete,
        status="complete" if complete else "degraded",
        error_code=(
            None
            if complete
            else failure.error_code
            if failure is not None
            else "deadline_exceeded"
        ),
        total_rows_lower_bound=len(walk.rows),
        elapsed_ms=(monotonic() - started) * 1000,
        query_count=len(walk.attempts),
        rows_returned=sum(attempt.rows_returned for attempt in walk.attempts),
        result_payload_bytes=sum(a.result_payload_bytes for a in walk.attempts),
        attempts=tuple(walk.attempts),
        continuation_slice_end=boundary,
        # Every row above it is published, and every row still to come is below.
        continuation_published_order_floor=(
            None if boundary is None else (boundary, None)
        ),
        terminal_failure=failure,
    )


def read_bounded_filter_neighbors(
    *,
    builder: ListBuilder,
    analytics: TrajectDbQueryService,
    filters: list[dict[str, Any]],
    key_field: str,
    target_id: str,
    deadline_ms: int,
) -> BoundedFilterNeighbors:
    """The rows next to ``target_id`` in the list. The target must be a row of
    it: one that the filters leave out is not found. ``key_field`` says whether
    it is a trace or a span."""
    del filters
    if not key_field or not target_id:
        raise ValueError("navigation key and target must be non-empty")
    if deadline_ms <= 0:
        raise ValueError("navigation deadline must be positive")
    deadline = ReadDeadline.start(deadline_ms)
    low, high = to_ns(builder.start_date), to_ns(builder.end_date)
    attempts: list[FilterReadAttempt] = []

    def outcome(error_code: str | None = None, **rows: Any) -> BoundedFilterNeighbors:
        found = {"newer": None, "current": None, "older": None, **rows}
        return BoundedFilterNeighbors(
            **found,
            complete=error_code is None,
            error_code=error_code,
            query_count=len(attempts),
            rows_scanned=sum(attempt.rows_returned for attempt in attempts),
        )

    def walk(*, newest_first: bool) -> _WholePageReader:
        side = _WholePageReader(
            builder,
            analytics,
            deadline=deadline,
            hydration=deadline,
            newest_first=newest_first,
        )
        side.attempts = attempts
        return side

    if low >= high:
        return outcome("target_not_found")
    only = {"trace_id" if key_field == "trace_id" else "span_id": target_id}
    target = walk(newest_first=True)
    try:
        found = target.identities(low, high, 100, deadline.remaining_ms(), **only)
        current = target.hydrate(found)
        if len(current) != 1:
            return outcome("ambiguous_identity" if current else "target_not_found")
        shown = current[0]
        place = next(
            identity
            for identity in found
            if identity.span_id == str(shown["id"])
            and identity.trace_id == str(shown["trace_id"])
            and identity.project_id == str(shown["project_id"])
        )
        after = (place.start_us, builder.token(place))
        sides: dict[str, Any] = {}
        for name, newest_first in (("older", True), ("newer", False)):
            side = walk(newest_first=newest_first)
            here = place.start_us * _MICROSECOND_NS
            window = (low, here + _MICROSECOND_NS) if newest_first else (here, high)
            left, right = side.read(*window, 1, after=after)
            if not side.rows and left < right:
                return outcome("read_budget_exceeded")
            sides[name] = side.rows[0] if side.rows else None
    except Exception as error:
        if not is_read_budget_error(error):
            raise
        return outcome("read_budget_exceeded")
    return outcome(current=shown, **sides)


__all__ = [
    "BoundedFilterNeighbors",
    "BoundedFilterPage",
    "CURSOR_REQUIRED_CODE",
    "CURSOR_REQUIRED_MESSAGE",
    "FilterReadAttempt",
    "MAX_NUMBERED_PAGE_WORK_ROWS",
    "PAGE_DEPTH_EXCEEDED_CODE",
    "PAGE_DEPTH_EXCEEDED_MESSAGE",
    "bounded_filter_floor_order",
    "long_filtered_read_requires_cursor",
    "numbered_page_depth_exceeded",
    "read_bounded_filter_neighbors",
    "read_bounded_filter_page",
    "read_error_code",
    "read_failure_reason",
]

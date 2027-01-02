"""Bounded, newest-first ClickHouse reads for filtered trace/span pages."""

from __future__ import annotations

import json
from collections.abc import Callable, Hashable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from math import ceil
from time import monotonic
from typing import Any, Protocol

from django.conf import settings

from tracer.selectors.filter_seed_width import (
    EMPTY_DENSITY_ESTIMATE,
    FilterSeedWidthPolicy,
)
from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.read_budget import (
    clickhouse_error_code,
    clickhouse_read_error_cause,
    clickhouse_read_failure_reason,
    is_read_budget_error,
)

_INITIAL_SLICE = timedelta(minutes=5)
_MAX_SLICE = timedelta(days=2)
_MAX_SEED_ATTEMPTS = 24
_MAX_CANDIDATES = 512
_ABSOLUTE_MAX_CANDIDATES = 512
_ABSOLUTE_MAX_QUERIES = 128
# HTTP list/graph reads intentionally retain the 128-statement contract above.
# Historical eval reconciliation runs as a heartbeating Temporal activity and
# may need to select a genuine 100k-row prefix. Its larger envelope is opt-in,
# still finite, and keeps every physical statement on the same 512-row,
# caller-capped ClickHouse limits and per-kind worker rules. Reconciliation owns a
# three-hour activity timeout; this hard wall leaves ten minutes for buffered
# validation, materializer hand-off, heartbeats, and scheduler jitter.
_WORKFLOW_MAX_SEED_ATTEMPTS = 16_384
_WORKFLOW_MAX_QUERIES = 32_768
_WORKFLOW_MAX_DEADLINE_MS = 170 * 60 * 1000
_SELECTIVE_ANCHOR_SENTINEL = 513
_MAX_OPTIONAL_ANCHOR_STRATA = 4
# Keep one slow-but-bounded statement within the client deadline so the next
# seed/classifier can run. Production showed successful reads at 0.79-1.26 s
# under load, while constrained local qualification observed a valid 1.54 s
# read. The caller's wall deadline, query count, rows, bytes, memory, and
# stage-specific worker settings remain the authoritative envelope. These aliases are
# retained for test and builder compatibility; Django settings own the values.
_QUERY_TIMEOUT_MS = settings.FILTER_SELECTOR_QUERY_TIMEOUT_MS
_MAX_OPT_IN_QUERY_TIMEOUT_MS = settings.FILTER_SELECTOR_MAX_OPT_IN_QUERY_TIMEOUT_MS
_MAX_BUILDER_RECOMMENDED_QUERY_TIMEOUT_MS = (
    settings.FILTER_SELECTOR_MAX_BUILDER_QUERY_TIMEOUT_MS
)
# Do not launch a resumable cursor statement with less than its full bounded
# statement envelope. A short-token final batch can time out even though an
# exact signed checkpoint already exists. Returning that checkpoint is
# deterministic and lets the next request resume without retrying or skipping
# any candidate.
_BOUNDED_CONTINUATION_MIN_QUERY_HEADROOM_MS = _QUERY_TIMEOUT_MS
_CANDIDATE_WITNESS_PREFILTER_TIMEOUT_MS = 250
_CANDIDATE_WITNESS_PREFILTER_MAX_BYTES = 96 * 1024 * 1024
_CANDIDATE_WITNESS_PREFILTER_STRATA = 8
_CANDIDATE_WITNESS_PREFILTER_MAX_ATTEMPTS = 32
_CANDIDATE_WITNESS_PREFILTER_TOTAL_MS = 2_000
_CANDIDATE_WITNESS_EXACT_RESERVE_MS = 1_000
_OPTIONAL_CANDIDATE_SEED_TIMEOUT_MS = 1_500
_OPTIONAL_CANDIDATE_SEED_MAX_BYTES = 1024 * 1024 * 1024
_UNINDEXED_POSITIVE_MICRO_SEED_TIMEOUT_MS = 200
_UNINDEXED_POSITIVE_MICRO_SEED_MAX_BYTES = 96 * 1024 * 1024
_EXACT_ZERO_PROBE_TIMEOUT_MS = 1_500
_EXACT_ZERO_PROBE_MAX_BYTES = 256 * 1024 * 1024
_EXACT_ZERO_FALLBACK_RESERVE_MS = 1_000
_ROOT_TIME_DISCOVERY_MAX_WINDOW = timedelta(hours=24)
_ROOT_TIME_DISCOVERY_TIMEOUT_MS = 1_000
_ROOT_TIME_DISCOVERY_MAX_BYTES = 1024 * 1024 * 1024
_ROOT_TIME_DISCOVERY_MAX_ATTEMPTS = 3
# The density probe a row-budgeted seed must pass before it may widen past its
# unprobed cap. It is the same shape of cheap metadata read as root-time
# discovery - a primary-key range question with no attribute predicate - so it
# carries the same caps: one second, one gibibyte, one worker, and never a
# partial result. Measured in production, only the worker and memory clamps
# actually reach the server (``application_read_settings`` zeroes byte caps and
# ``timeout_ms`` is not a statement deadline on the application read path);
# they are kept because a lane whose probe is a plain aggregate still needs
# them, and because an index-only probe reads no data for them to bound.
_SEED_DENSITY_PROBE_TIMEOUT_MS = 1_000
_SEED_DENSITY_PROBE_MAX_BYTES = 1024 * 1024 * 1024
# An index-estimate probe answers with one row per table it would read, not a
# single scalar. The statement names one table, so this ceiling exists only so
# that a differently shaped answer is truncated into a refusal instead of
# raising through the exact page.
_SEED_DENSITY_PROBE_MAX_RESULT_ROWS = 64
_POPULATION_TIME_DISCOVERY_MAX_THREADS = settings.FILTER_SELECTOR_POPULATION_MAX_THREADS
# A seed over a slice wider than one day - the doubling walk's 32 h and 48 h
# steps and any adaptive width beyond them - replays every physical row the
# value bloom could not exclude through its latest-state state: CPU work over
# pruned granules, like a broad population proof, not the small first-slice
# read. Workers change only how fast the SAME granules are read; the rows,
# bytes, memory caps and result are the statement's own. The gain is bounded
# by the slice's independent mark ranges (2-13 parts, 26-48 marks measured on
# the span list's 48 h seeds), which is why four workers finish what eight
# would. The one-day threshold mirrors the population proof's rule below.
_WIDE_SEED_MAX_THREADS = settings.FILTER_SELECTOR_WIDE_SEED_MAX_THREADS
# Trace/span list queries fetch one additional page-sized de-duplication
# margin; 5,000 is also the existing server-side result ceiling used by those
# endpoints.  Keeping one public ceiling makes numbered-page work finite for
# filtered selectors, unfiltered top-K reads, and session OFFSET reads alike.
MAX_NUMBERED_PAGE_WORK_ROWS = settings.FILTER_SELECTOR_MAX_NUMBERED_PAGE_WORK_ROWS
_READ_SETTINGS = {
    "max_threads": settings.FILTER_SELECTOR_MAX_THREADS,
    "max_block_size": settings.OBSERVABILITY_LIST_MAX_BLOCK_SIZE,
    "max_memory_usage": settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES,
    "max_bytes_to_read": settings.OBSERVABILITY_LIST_MAX_BYTES,
    "read_overflow_mode": "throw",
    "max_result_rows": _MAX_CANDIDATES,
    "result_overflow_mode": "throw",
}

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


def long_filtered_read_requires_cursor(
    filters: list[dict[str, Any]],
    *,
    request_start: datetime,
    request_end: datetime,
    search: str | None = None,
) -> bool:
    """Return whether a filtered window needs a resumable cursor contract.

    Numbered pagination has no signed scan checkpoint.  Keep the legacy lane
    for time-only and short-window reads, but require cursor pagination before
    a user-supplied filter/search can start a scan spanning more than one hour.
    Internal builder predicates (for example the voice-root invariant) are not
    present in ``filters`` and therefore do not turn a time-only request into a
    filtered request.
    """

    has_non_time_filter = any(
        not BaseQueryBuilder.is_datetime_filter(item) for item in filters
    )
    return bool(
        (has_non_time_filter or search)
        and request_end - request_start > timedelta(hours=1)
    )


class FilterPageBuilder(Protocol):
    def parse_time_range(
        self, filters: list[dict[str, Any]]
    ) -> tuple[datetime, datetime]: ...

    def build_filter_seed_page(
        self,
        *,
        slice_start: datetime,
        slice_end: datetime,
        limit: int,
        before_start_time: datetime | None = None,
        before_id: Any = None,
    ) -> tuple[str, dict[str, Any]]: ...

    def build_filter_match_query(
        self, candidate_ids: list[str]
    ) -> tuple[str, dict[str, Any]]: ...


class QueryExecutor(Protocol):
    def execute_ch_query(
        self,
        query: str,
        params: dict[str, Any],
        *,
        timeout_ms: int,
        settings: dict[str, Any],
    ) -> QueryResult: ...


@dataclass(frozen=True)
class FilterReadAttempt:
    kind: str
    slice_start: datetime
    slice_end: datetime
    elapsed_ms: float
    rows_returned: int
    result_payload_bytes: int
    query_count: int = 1
    error_code: str | None = None
    # Server-side work, not result size, and ``None`` whenever the transport
    # reports no native progress. Slice widths are the only thing sized from it.
    read_rows: int | None = None
    # For a ``seed_density_probe`` only: the row estimate the width policy
    # actually used, so a driver or a receipt can record WHY a slice was
    # issued at the width it was. ``None`` on every other kind, and on a probe
    # whose result the lane could not read. It is an upper bound on the rows
    # inside the probed interval, not a measurement of this statement's own
    # work - that is ``read_rows``, which for an index-only probe is roughly
    # nothing whatever this field says.
    probe_rows: int | None = None
    # Safe diagnostics for a caller refusing the page. Do not retain the
    # exception itself: its message and frames can contain the statement.
    ch_code: int | None = None
    exc_class: str | None = None
    # For a read-budget failure only: ``clickhouse_read_failure_reason`` of
    # the exception, decided while its cause is still attached. ``None`` on
    # every other attempt.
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
    # Graph-only two-phase reads may acquire a finite identity superset now and
    # classify the union once later. Keep raw seeds out of ``rows`` so a caller
    # can never mistake an unclassified anchor for a proven match.
    deferred_candidate_rows: tuple[dict[str, Any], ...] = ()
    classification_deferred: bool = False
    # A degraded cursor page may still contain individually classified rows.
    # These fields describe the first candidate position that was *not* fully
    # classified, so the next signed request can resume without rescanning an
    # already-published prefix or skipping unclassified candidates.
    continuation_slice_end: datetime | None = None
    continuation_slice_start: datetime | None = None
    continuation_before_start_time: datetime | None = None
    continuation_before_id: Any = None
    # The public order boundary this page PROVES, in result-order space: every
    # match at or above it is published here, and nothing the walk has still to
    # find can reach it. The scan checkpoint above is in SEED order, which for
    # a route whose rank can lag its seed (a session ranked by its oldest live
    # root, a trace whose canonical root is older than a tombstoned newer one)
    # is a different axis - so a caller that mints its exclusive cursor bound
    # from the checkpoint, or from the last row of a page it never proved,
    # claims a prefix that does not exist. A caller publishes this, verbatim,
    # as the boundary of a checkpoint-carrying page. ``None`` on a complete
    # page and on any page with no committed checkpoint. The second element is
    # the order token, or ``None`` for "below every token at that time".
    continuation_published_order_floor: tuple[datetime, Any] | None = None
    # The failed statement that decided this page's outcome, or ``None`` when
    # no statement failure did (a complete page, a spent scan budget, a
    # classification drift). ``attempts`` also holds optional probes that
    # failed and were recovered from; a caller reporting why the page was
    # refused reads this, not the first failure in that history.
    terminal_failure: FilterReadAttempt | None = None


@dataclass(frozen=True)
class BoundedFilterNeighbors:
    """Exact adjacent rows found through target-anchored bounded reads.

    ``newer`` and ``older`` follow the list's canonical descending order.  A
    complete result proves the target and both available neighbours without
    walking the list's global newest-first prefix. Failures carry only stable,
    sanitized error codes.
    """

    newer: dict[str, Any] | None
    current: dict[str, Any] | None
    older: dict[str, Any] | None
    complete: bool
    error_code: str | None
    query_count: int
    rows_scanned: int


class _BudgetExceeded(Exception):
    def __init__(self, error_code: str):
        self.error_code = error_code
        super().__init__(error_code)


def _published_order_sort_key(boundary: tuple[Any, ...]) -> tuple[Any, ...]:
    """Order two public boundaries, instant first and token second.

    Both sides are in the order the list PUBLISHES. A floor carries a token
    only when it was taken from a keyset the bound can name, which is exactly
    the case where that token is the published one; a floor taken from a slice
    carries ``None``, which stands below every token at its instant, and the
    views spell that same ``None`` as empty components. So the tokens compared
    here are always in one space, and normalising each side to a tuple of
    strings makes the comparison total: an absent token sorts below an empty
    one, which sorts below every real one.
    """

    instant, token = boundary[0], boundary[1] if len(boundary) > 1 else None
    if isinstance(instant, datetime):
        instant = _without_timezone(instant)
    if token is None:
        return instant, ()
    if isinstance(token, tuple):
        return instant, tuple(str(part) for part in token)
    return instant, (str(token),)


def _boundary_to_publish(
    published_floor: tuple[Any, ...] | None,
    cursor_key: tuple[Any, ...] | None,
) -> tuple[Any, ...] | None:
    """The boundary a page may pass on: its floor, unless that would RISE.

    A public boundary is an exclusive upper bound on what is still to come, so
    it may only ever move down. A floor is read off this page's scan position,
    and that position can sit above a row an earlier hop published - which is
    what happens on the pages that publish without a floor at all, where the
    view resumes at a last published row ranked below where the scan had
    reached. Handing the higher value on would un-exclude that row and publish
    it twice, so the boundary this page was handed stands.

    Compared as a whole boundary, instant AND token. Within one instant the
    two can differ, and only the reachable direction is demonstrated: a page
    can stop with a nameable keyset at the instant it was bounded at, at a
    token BELOW that bound, and its floor is then a descent within the instant
    that must be published (pinned through the reader in
    ``test_boundary_instant_continuations.py``). The opposite direction, a
    floor sorting above the bound at the same instant, was not produced by any
    of the four fixtures this branch was reviewed against; the token is in the
    comparison so the decision is total, not because a walk is known to reach
    it. Comparing instants alone would decide that case the wrong way.

    The comparison is sound because a floor carries a token only when it came
    from a keyset the bound can name, which is precisely when that token is
    the one the list publishes. A slice-form floor carries ``None``, and its
    own cursor comes back from the view spelled as an empty component, so
    ``(T, ())`` sorts strictly below ``(T, ("",))`` and the clamp does not fire
    on a boundary this reader produced itself. That asymmetry is harmless:
    both mean "below every token at T", and keeping the floor keeps the
    tighter statement of the two.
    """

    if published_floor is None or cursor_key is None:
        return published_floor
    if _published_order_sort_key(published_floor) >= _published_order_sort_key(
        cursor_key
    ):
        return cursor_key
    return published_floor


def bounded_filter_floor_order(
    floor: tuple[datetime, Any],
    *,
    lowest_components: int,
) -> tuple[Any, ...]:
    """Flatten a reader floor into one list view's public order tuple.

    The floor's token is already in the order the view publishes - that is what
    the reader checks before committing it - so a tuple token flattens straight
    into the view's components. A ``None`` token means "below every token at
    that instant", which is spelled as empty components: no real token sorts
    below one, and a shorter tuple of them still compares low against a longer
    real one, so the boundary can only admit a row, never hide one.
    """

    floor_time, floor_token = floor
    if floor_token is None:
        return (floor_time, *("" for _ in range(lowest_components)))
    if isinstance(floor_token, tuple):
        return (floor_time, *(str(value) for value in floor_token))
    return (floor_time, str(floor_token))


def degraded_bounded_filter_page(error_code: str) -> BoundedFilterPage:
    """Return a sanitized incomplete page without issuing a database read."""

    return BoundedFilterPage(
        rows=[],
        has_more=False,
        complete=False,
        status="degraded",
        error_code=error_code,
        total_rows_lower_bound=0,
        elapsed_ms=0.0,
        query_count=0,
        rows_returned=0,
        result_payload_bytes=0,
        attempts=(),
    )


def numbered_page_depth_exceeded(
    *,
    page_number: int,
    page_size: int,
) -> bool:
    """Return whether numbered-page work exceeds the shared finite ceiling.

    Trace and span lists read a stable ordered prefix through the requested
    page plus one page-sized de-duplication margin. Session and filtered reads
    need no more work than that conservative bound, so one calculation safely
    gates every numbered-list path without changing membership below it.
    """

    if page_number < 0 or page_size <= 0:
        raise ValueError("page_number must be non-negative and page_size positive")
    return ((page_number + 2) * page_size) > MAX_NUMBERED_PAGE_WORK_ROWS


def bounded_numbered_page_depth_exceeded(
    *,
    page_number: int,
    page_size: int,
    max_seed_attempts: int = _MAX_SEED_ATTEMPTS,
    max_candidates: int = _MAX_CANDIDATES,
    max_query_count: int | None = None,
    classify_batch_size: int = 200,
    seed_batch_size: int = 200,
    reserved_query_count: int = 0,
    query_contract_limit: int = _ABSOLUTE_MAX_QUERIES,
) -> bool:
    """Return whether page N cannot fit inside the finite selector contract.

    This is a mechanical prefix-budget check only: it performs no database
    read and makes no claim that an accepted page will contain data.  Keeping
    the calculation public lets list transports reject unsupported deep
    numbered pages as a stable, non-retryable client error before ClickHouse is
    contacted.  Cursor/unbounded pagination is intentionally not implied.
    """

    if page_number < 0 or page_size <= 0:
        raise ValueError("page_number must be non-negative and page_size positive")
    if not 1 <= query_contract_limit <= _WORKFLOW_MAX_QUERIES:
        raise ValueError("query_contract_limit exceeds the hard read contract")
    if not 1 <= max_seed_attempts <= query_contract_limit:
        raise ValueError("max_seed_attempts exceeds the bounded read contract")
    if not 1 <= max_candidates <= _ABSOLUTE_MAX_CANDIDATES:
        raise ValueError("max_candidates exceeds the bounded read contract")
    if max_query_count is None:
        max_query_count = min(max_seed_attempts * 2, query_contract_limit)
    if not 1 <= max_query_count <= query_contract_limit:
        raise ValueError("max_query_count exceeds the bounded read contract")
    if not 0 <= reserved_query_count <= max_query_count:
        raise ValueError("reserved_query_count exceeds max_query_count")
    if not 1 <= classify_batch_size <= max_candidates:
        raise ValueError("classify_batch_size exceeds max_candidates")
    if not 1 <= seed_batch_size <= max_candidates:
        raise ValueError("seed_batch_size exceeds max_candidates")
    prefix_needed = ((page_number + 1) * page_size) + 1
    candidate_limit = min(max_candidates, max(seed_batch_size, prefix_needed))
    minimum_query_count = (
        reserved_query_count
        + ceil(prefix_needed / candidate_limit)
        + ceil(prefix_needed / classify_batch_size)
    )
    return (
        prefix_needed > max_seed_attempts * max_candidates
        or minimum_query_count > max_query_count
    )


def _without_timezone(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


def _result_payload_bytes(rows: list[dict[str, Any]]) -> int:
    return len(
        json.dumps(rows, default=str, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )


def read_bounded_filter_page(
    *,
    builder: FilterPageBuilder,
    analytics: QueryExecutor,
    filters: list[dict[str, Any]],
    key_field: str,
    page_number: int,
    page_size: int,
    deadline_ms: int = 1_800,
    max_seed_attempts: int = _MAX_SEED_ATTEMPTS,
    max_candidates: int = _MAX_CANDIDATES,
    max_query_count: int | None = None,
    classify_batch_size: int | None = None,
    retry_wide_read_budget: bool = False,
    include_incomplete_rows: bool = False,
    cursor_start_time: datetime | None = None,
    cursor_order_token: Any = None,
    continuation_slice_start: datetime | None = None,
    continuation_slice_end: datetime | None = None,
    continuation_before_start_time: datetime | None = None,
    continuation_before_id: Any = None,
    bounded_continuation: bool = False,
    exact_population_time_discovery: bool = False,
    carry_continuation_slice_width: bool = False,
    carried_slice_width_cap: timedelta | None = None,
    widen_to_request_window: bool = False,
    root_time_discovery: bool = False,
    read_settings: dict[str, Any] | None = None,
    classify_read_settings: dict[str, Any] | None = None,
    anchor_probe_only: bool = False,
    anchor_probe_limit: int | None = None,
    defer_classification: bool = False,
    graph_key_witness_probe: bool = False,
    workflow_exact: bool = False,
    query_timeout_ms: int | None = None,
    hydration_deadline_ms: int | None = None,
) -> BoundedFilterPage:
    """Return one exact numbered page or an explicit sanitized degradation.

    Seed reads cover adjacent half-open time slices in descending order. Each
    seed is only an identity/order superset; every ID is reclassified against
    global latest state before it can enter the page. A failed required read is never
    hidden as a complete response; even the legacy opt-in retry path remains
    explicitly degraded. A partial prefix is never exposed as page N.
    Graph callers may opt into proven-but-incomplete page-zero rows; numbered
    list/eval callers retain the exact/empty default.
    ``anchor_probe_only`` stops after a selective-anchor sentinel instead of
    entering the ordered seed loop; it is reserved for callers that provide a
    separate bounded fallback for non-sparse values.
    ``anchor_probe_limit`` lowers that sentinel for a caller whose surrounding
    protocol already partitions the complete request window. It is graph-only
    in practice: short-window numbered pages retain the 513-row sparse/common
    proof, while long-window trace builders may opt directly into ordered root
    batches. A graph stratum can classify its visible rows plus one finite
    sentinel without sorting the stratum's full match set.
    ``defer_classification`` is an internal graph-only acquisition contract. It
    returns finite seeds in ``deferred_candidate_rows`` and always leaves public
    ``rows`` empty; the caller must replay the union through the same builder's
    latest-state classifier before exposing any result.
    ``graph_key_witness_probe`` swaps the optional value predicate for a
    graph-only typed-Map key-presence superset. It is valid only with the
    finite page-zero anchor sentinel; exact list/eval callers never enable it.
    ``carry_continuation_slice_width`` preserves successful adaptive widening
    across empty cursor responses. Without it, each HTTP continuation starts
    again at the builder's initial slice width, so a sparse year-long filter
    can require thousands of otherwise successful transport pages.
    ``hydration_deadline_ms`` is what is left of the whole request. A page
    whose rows are found and classified is only short of their content, so the
    last small read may still start after ``deadline_ms`` has passed.
    ``carried_slice_width_cap`` bounds that carried width for a builder that
    declares no seed width policy. A policy already clamps the carried hint;
    without one, a carried slice could otherwise replay up to the maximum
    slice as the first, unmeasured statement of the next response.
    ``widen_to_request_window`` lets slices go on doubling up to the request
    window instead of stopping at two days. A caller that has to exhaust its
    window needs it: a selection without a time range covers all history, and
    the empty decades before a project's first row are then crossed in some
    twenty statements rather than ten thousand. Only an exhausted slice widens
    the next one, and a row-budgeted lane still proves each wide slice first.
    ``root_time_discovery`` opts exact trace cursors into up to three optional
    raw-root max-time probes, each over at most 24 remaining hours, sharing the
    original one-second optional wall budget. Completed absence skips only
    that interval; hits retain a full candidate hour and the exact classifier.
    Disabled by default until the caller qualifies its bounded probe workload.
    CH25 span cursors separately support raw-population discovery after an
    empty seed. This reads only project/time columns, retains all versions and
    tombstones, and does not depend on per-statement time/scan abort caps. It
    shares the same conservative interval/checkpoint validation below.
    ``exact_population_time_discovery`` enables the same proof for a fully
    buffered page-zero caller that rejects incomplete results.
    """

    if page_number < 0 or page_size <= 0 or deadline_ms <= 0:
        raise ValueError("page_number, page_size and deadline_ms must be positive")
    query_timeout_recommendation = getattr(
        builder, "recommended_filter_query_timeout_ms", None
    )
    raw_recommended_query_timeout_ms = (
        query_timeout_recommendation()
        if callable(query_timeout_recommendation)
        else None
    )
    recommended_query_timeout_ms = (
        int(raw_recommended_query_timeout_ms)
        if raw_recommended_query_timeout_ms is not None
        else None
    )
    if recommended_query_timeout_ms is not None and not (
        25 <= recommended_query_timeout_ms <= _MAX_BUILDER_RECOMMENDED_QUERY_TIMEOUT_MS
    ):
        raise ValueError("recommended query timeout exceeds the bounded read contract")
    if query_timeout_ms is None:
        query_timeout_ms = recommended_query_timeout_ms or _QUERY_TIMEOUT_MS
    max_query_timeout_ms = (
        _MAX_BUILDER_RECOMMENDED_QUERY_TIMEOUT_MS
        if recommended_query_timeout_ms is not None
        else _MAX_OPT_IN_QUERY_TIMEOUT_MS
    )
    if not 25 <= query_timeout_ms <= max_query_timeout_ms:
        raise ValueError("query_timeout_ms exceeds the bounded read contract")
    query_contract_limit = (
        _WORKFLOW_MAX_QUERIES if workflow_exact else _ABSOLUTE_MAX_QUERIES
    )
    seed_contract_limit = (
        _WORKFLOW_MAX_SEED_ATTEMPTS if workflow_exact else _ABSOLUTE_MAX_QUERIES
    )
    if workflow_exact:
        if (
            page_number != 0
            or cursor_start_time is not None
            or continuation_slice_end is not None
            or include_incomplete_rows
            or bounded_continuation
            or anchor_probe_only
            or anchor_probe_limit is not None
            or defer_classification
            or graph_key_witness_probe
        ):
            raise ValueError(
                "workflow exact reads require one fully buffered page-zero proof"
            )
        if deadline_ms > _WORKFLOW_MAX_DEADLINE_MS:
            raise ValueError("workflow exact deadline exceeds the hard read contract")
    if (cursor_start_time is None) != (cursor_order_token is None):
        raise ValueError("cursor order values must be provided together")
    if (continuation_before_start_time is None) != (continuation_before_id is None):
        raise ValueError("continuation seed values must be provided together")
    if continuation_slice_end is None and continuation_before_start_time is not None:
        raise ValueError("continuation seed requires a slice end")
    if continuation_slice_start is not None and continuation_slice_end is None:
        raise ValueError("continuation slice start requires a slice end")
    if cursor_start_time is not None and page_number != 0:
        raise ValueError("cursor reads must use page_number zero")
    if continuation_slice_end is not None and page_number != 0:
        raise ValueError("continuation reads must use page_number zero")
    if bounded_continuation and (not include_incomplete_rows or page_number != 0):
        raise ValueError(
            "bounded continuation requires page-zero classified partial rows"
        )
    if exact_population_time_discovery and (
        page_number != 0
        or cursor_start_time is not None
        or continuation_slice_end is not None
        or include_incomplete_rows
    ):
        raise ValueError(
            "exact population discovery requires a fully buffered page-zero read"
        )
    if carry_continuation_slice_width and not bounded_continuation:
        raise ValueError("continuation slice width carry requires bounded continuation")
    if carried_slice_width_cap is not None and carried_slice_width_cap <= timedelta(0):
        raise ValueError("carried slice width cap must be positive")
    if root_time_discovery and (
        not bounded_continuation or anchor_probe_only or defer_classification
    ):
        raise ValueError("root time discovery requires an exact bounded cursor")
    if include_incomplete_rows and page_number != 0:
        raise ValueError("incomplete rows are available only for page zero")
    if defer_classification and (page_number != 0 or not include_incomplete_rows):
        raise ValueError(
            "deferred classification requires graph page-zero incomplete rows"
        )
    if not 1 <= max_seed_attempts <= seed_contract_limit:
        raise ValueError("max_seed_attempts exceeds the bounded read contract")
    if not 1 <= max_candidates <= _ABSOLUTE_MAX_CANDIDATES:
        raise ValueError("max_candidates exceeds the bounded read contract")
    if anchor_probe_limit is not None:
        if not anchor_probe_only:
            raise ValueError("anchor_probe_limit requires anchor_probe_only")
        if not 2 <= anchor_probe_limit <= max_candidates:
            raise ValueError("anchor_probe_limit exceeds max_candidates")
        if page_size >= anchor_probe_limit:
            raise ValueError("anchor_probe_limit must include a page sentinel")
    if graph_key_witness_probe and (
        not anchor_probe_only
        or anchor_probe_limit is None
        or page_number != 0
        or cursor_start_time is not None
        or not include_incomplete_rows
    ):
        raise ValueError(
            "graph key witness requires a finite graph page-zero anchor probe"
        )
    if defer_classification:
        bounded_anchor_acquisition = (
            anchor_probe_only and anchor_probe_limit is not None
        )
        bounded_fallback_acquisition = (
            not anchor_probe_only
            and max_seed_attempts == 1
            and max_candidates <= 50
            and page_size < max_candidates
        )
        if not (bounded_anchor_acquisition or bounded_fallback_acquisition):
            raise ValueError(
                "deferred classification requires one bounded graph acquisition"
            )
    if max_query_count is None:
        query_count_recommendation = getattr(
            builder, "recommended_filter_max_query_count", None
        )
        raw_query_count_recommendation = (
            query_count_recommendation()
            if callable(query_count_recommendation)
            else None
        )
        if raw_query_count_recommendation is None:
            max_query_count = min(max_seed_attempts * 2, query_contract_limit)
        else:
            recommended_query_count = int(raw_query_count_recommendation)
            if recommended_query_count <= 0:
                raise ValueError("recommended query count must be positive")
            max_query_count = min(recommended_query_count, query_contract_limit)
    if not 1 <= max_query_count <= query_contract_limit:
        raise ValueError("max_query_count exceeds the bounded read contract")

    recommended_batch_size: int | None = None
    batch_recommendation = getattr(
        builder, "recommended_filter_classify_batch_size", None
    )
    if callable(batch_recommendation):
        raw_recommendation = batch_recommendation()
        if raw_recommendation is not None:
            recommended_batch_size = int(raw_recommendation)
            if recommended_batch_size <= 0:
                raise ValueError("recommended classify batch size must be positive")
            recommended_batch_size = min(recommended_batch_size, max_candidates)
    if classify_batch_size is None:
        classify_batch_size = recommended_batch_size or min(200, max_candidates)
    if not 1 <= classify_batch_size <= max_candidates:
        raise ValueError("classify_batch_size exceeds max_candidates")

    effective_classify_read_settings: dict[str, int] = {}
    classify_settings_recommendation = getattr(
        builder, "recommended_filter_classify_read_settings", None
    )
    if callable(classify_settings_recommendation):
        raw_classify_read_settings = classify_settings_recommendation()
        if raw_classify_read_settings is not None:
            if not isinstance(raw_classify_read_settings, dict):
                raise ValueError("recommended classify read settings must be a dict")
            unsupported_settings = set(raw_classify_read_settings) - {
                "max_block_size",
                "preferred_max_column_in_block_size_bytes",
            }
            if unsupported_settings:
                raise ValueError("unsupported recommended classify read setting")
            for setting_name, raw_value in raw_classify_read_settings.items():
                if isinstance(raw_value, bool):
                    raise ValueError(
                        "recommended classify read settings must be positive integers"
                    )
                setting_value = int(raw_value)
                if setting_value <= 0:
                    raise ValueError(
                        "recommended classify read settings must be positive integers"
                    )
                effective_classify_read_settings[setting_name] = setting_value
    if classify_read_settings is not None:
        if not isinstance(classify_read_settings, dict):
            raise ValueError("classify read settings must be a dict")
        unsupported_settings = set(classify_read_settings) - {
            "max_block_size",
            "preferred_max_column_in_block_size_bytes",
        }
        if unsupported_settings:
            raise ValueError("unsupported classify read setting")
        for setting_name, raw_value in classify_read_settings.items():
            if isinstance(raw_value, bool):
                raise ValueError("classify read settings must be positive integers")
            setting_value = int(raw_value)
            if setting_value <= 0:
                raise ValueError("classify read settings must be positive integers")
            previous_cap = effective_classify_read_settings.get(setting_name)
            effective_classify_read_settings[setting_name] = (
                min(previous_cap, setting_value)
                if previous_cap is not None
                else setting_value
            )

    started = monotonic()
    deadline = started + (deadline_ms / 1000)
    seed_order_proof = getattr(builder, "filter_seed_proves_result_order", None)
    seed_proves_result_order = (
        bool(seed_order_proof()) if callable(seed_order_proof) else True
    )
    population_bound_proof = getattr(
        builder,
        "filter_seed_proves_population_bound",
        None,
    )
    seed_proves_population_bound = (
        bool(population_bound_proof()) if callable(population_bound_proof) else False
    )
    if seed_proves_population_bound and (
        page_number != 0
        or cursor_start_time is not None
        or include_incomplete_rows
        or defer_classification
        or anchor_probe_only
        or anchor_probe_limit is not None
    ):
        raise ValueError(
            "population-bound seeds require one exact page-zero population proof"
        )
    request_start, request_end = builder.parse_time_range(filters)
    request_start = _without_timezone(request_start)
    request_end = _without_timezone(request_end)
    if continuation_slice_start is not None:
        continuation_slice_start = _without_timezone(continuation_slice_start)
    if continuation_slice_end is not None:
        continuation_slice_end = _without_timezone(continuation_slice_end)
        if not request_start < continuation_slice_end <= request_end:
            raise ValueError("continuation slice is outside the request window")
    if continuation_slice_start is not None and not (
        request_start
        <= continuation_slice_start
        < (continuation_slice_end or request_end)
    ):
        raise ValueError("continuation slice is outside the request window")
    if continuation_before_start_time is not None:
        continuation_before_start_time = _without_timezone(
            continuation_before_start_time
        )
        if (
            not (continuation_slice_start or request_start)
            <= continuation_before_start_time
            < (continuation_slice_end or request_end)
        ):
            raise ValueError("continuation seed is outside the request window")
    cursor_key: tuple[datetime, Any] | None = None
    if cursor_start_time is not None:
        cursor_key = (_without_timezone(cursor_start_time), cursor_order_token)

    identity_classification_capability = getattr(
        builder, "use_identity_only_filter_classification", None
    )
    identity_match_builder = getattr(
        builder, "build_filter_identity_match_query_from_seed_rows", None
    )
    page_hydration_builder = getattr(builder, "build_filter_page_hydration_query", None)
    candidate_witness_probe_builder = getattr(
        builder,
        "build_filter_candidate_witness_probe",
        None,
    )
    candidate_witness_probe_preference = getattr(
        builder,
        "prefer_filter_candidate_witness_probe_first",
        None,
    )
    candidate_witness_probe_strata_builder = getattr(
        builder,
        "recommended_filter_candidate_witness_probe_strata",
        None,
    )
    candidate_witness_fallback_batch_builder = getattr(
        builder,
        "recommended_filter_candidate_witness_fallback_classify_batch_size",
        None,
    )
    unhydrated_candidate_witness_capability = getattr(
        builder,
        "supports_filter_candidate_witness_prefilter_without_hydration",
        None,
    )
    unhydrated_buffered_identity_capability = getattr(
        builder,
        "use_buffered_identity_filter_classification_without_hydration",
        None,
    )
    hydration_identity_builder = getattr(
        builder, "bounded_filter_page_hydration_identity", None
    )
    hydration_reserve_builder = getattr(
        builder, "recommended_filter_page_hydration_reserve_ms", None
    )
    identity_only_classification = (
        not defer_classification
        # A resumable cursor page may publish a genuine classified prefix
        # before the whole request window is exhausted.  Keep using the
        # identity classifier for that path, then hydrate the public page
        # below.  Ordinary graph-only incomplete reads continue to classify
        # full presentation rows because they have no continuation contract.
        and (not include_incomplete_rows or bounded_continuation)
        and callable(identity_classification_capability)
        and bool(identity_classification_capability())
    )
    unhydrated_candidate_witness_prefilter = bool(
        not include_incomplete_rows
        and not defer_classification
        and callable(unhydrated_candidate_witness_capability)
        and unhydrated_candidate_witness_capability()
    )
    unhydrated_buffered_identity_classification = bool(
        not include_incomplete_rows
        and not defer_classification
        and callable(unhydrated_buffered_identity_capability)
        and unhydrated_buffered_identity_capability()
    )
    if (
        unhydrated_buffered_identity_classification
        and not unhydrated_candidate_witness_prefilter
    ):
        raise ValueError(
            "unhydrated identity buffering requires the bounded witness prefilter"
        )
    candidate_witness_prefilter_allowed = bool(
        identity_only_classification or unhydrated_candidate_witness_prefilter
    )
    candidate_witness_fallback_batch_size = classify_batch_size
    if (
        candidate_witness_prefilter_allowed
        and callable(candidate_witness_probe_preference)
        and candidate_witness_probe_preference()
        and callable(candidate_witness_fallback_batch_builder)
    ):
        raw_fallback_batch_size = candidate_witness_fallback_batch_builder()
        if raw_fallback_batch_size is not None:
            candidate_witness_fallback_batch_size = int(raw_fallback_batch_size)
            if not 1 <= candidate_witness_fallback_batch_size <= classify_batch_size:
                raise ValueError(
                    "candidate witness fallback batch size exceeds classifier batch"
                )
    if identity_only_classification and not (
        callable(identity_match_builder)
        and callable(page_hydration_builder)
        and callable(hydration_identity_builder)
        and callable(hydration_reserve_builder)
    ):
        raise ValueError(
            "identity-only filter classification requires a hydration query"
        )
    reserved_hydration_queries = 1 if identity_only_classification else 0
    reserved_hydration_ms = (
        int(hydration_reserve_builder()) if identity_only_classification else 0
    )
    if identity_only_classification and reserved_hydration_ms < 25:
        raise ValueError("page hydration reserve must be at least 25 ms")
    classification_deadline = deadline - (reserved_hydration_ms / 1000)
    from tracer.services.clickhouse.application_read_policy import (
        supports_bounded_speculative_reads,
    )

    probe_limits_enforced = supports_bounded_speculative_reads(analytics)
    if graph_key_witness_probe and not probe_limits_enforced:
        raise ValueError("graph key witness requires enforced per-query read limits")

    # Resolve the optional anchor plan once, before the numbered-page preflight,
    # and reuse it at execution time.  The probe is speculative: when it reaches
    # its sentinel the ordered seed/classifier path still has to run, so that
    # path must reserve the probe's physical query up front.
    anchor_builder = getattr(
        builder,
        (
            "build_filter_graph_key_witness_probe"
            if graph_key_witness_probe
            else "build_filter_anchor_probe"
        ),
        None,
    )
    anchor_support = getattr(
        builder,
        (
            "supports_graph_key_witness_probe"
            if graph_key_witness_probe
            else "supports_filter_anchor_probe"
        ),
        None,
    )
    anchor_population_proof_builder = getattr(
        builder,
        "filter_anchor_probe_proves_complete_population",
        None,
    )
    anchor_probe_proves_complete_population = bool(
        anchor_population_proof_builder()
        if callable(anchor_population_proof_builder)
        else True
    )
    if graph_key_witness_probe and not (
        callable(anchor_builder) and callable(anchor_support) and bool(anchor_support())
    ):
        raise ValueError("graph key witness probe is unavailable")
    cohort_capability = getattr(builder, "has_runtime_cohort", None)
    runtime_cohort = bool(callable(cohort_capability) and cohort_capability())
    # Runtime datetime bounds describe load evidence, not root timestamps. An
    # unordered load witness scan must exhaust before publishing root order.
    ordered_seed_builder = (
        None
        if runtime_cohort
        else getattr(builder, "build_filter_ordered_seed_page", None)
    )
    candidate_seed_builder = getattr(builder, "build_filter_candidate_seed_page", None)
    candidate_seed_support = getattr(
        builder, "supports_filter_candidate_seed_page", None
    )
    candidate_seed_order_proof = getattr(
        builder, "filter_candidate_seed_proves_result_order", None
    )
    candidate_seed_can_run = bool(
        not workflow_exact
        and not anchor_probe_only
        and not defer_classification
        and not graph_key_witness_probe
        and callable(candidate_seed_builder)
        and callable(candidate_seed_support)
        and candidate_seed_support()
    )
    candidate_seed_proves_result_order = bool(
        candidate_seed_order_proof() if callable(candidate_seed_order_proof) else False
    )
    if candidate_seed_can_run and not candidate_seed_proves_result_order:
        raise ValueError("candidate-first seed must prove result order")
    empty_prefix_seed_support = getattr(
        builder, "filter_candidate_seed_requires_empty_prefix", None
    )
    deferred_candidate_seed = bool(
        candidate_seed_can_run
        and callable(ordered_seed_builder)
        and callable(empty_prefix_seed_support)
        and empty_prefix_seed_support()
    )
    if deferred_candidate_seed:
        candidate_seed_can_run = False
    if candidate_seed_can_run:
        seed_proves_result_order = True
    optional_seed_capability = getattr(
        builder, "filter_candidate_seed_is_optional", None
    )
    optional_candidate_seed = bool(
        candidate_seed_can_run
        and callable(ordered_seed_builder)
        and callable(optional_seed_capability)
        and optional_seed_capability()
    )
    optional_seed_attempted = False
    windowed_seed_builder = getattr(
        builder, "build_filter_windowed_candidate_seed_page", None
    )
    windowed_seed_support = getattr(
        builder, "supports_filter_windowed_candidate_seed_page", None
    )
    windowed_seed_available = bool(
        optional_candidate_seed
        and callable(windowed_seed_builder)
        and callable(windowed_seed_support)
        and windowed_seed_support()
    )
    optional_witness_capability = getattr(
        builder, "filter_candidate_witness_is_optional", None
    )
    optional_candidate_witness = bool(
        candidate_witness_prefilter_allowed
        and callable(optional_witness_capability)
        and optional_witness_capability()
    )
    recommended_anchor_limit: int | None = None
    recommended_anchor_timeout_ms: int | None = None
    recommended_anchor_strata = 1
    recommended_anchor_max_bytes_to_read: int | None = None
    if anchor_probe_limit is None and not anchor_probe_only:
        anchor_limit_builder = getattr(
            builder, "recommended_filter_anchor_probe_limit", None
        )
        if callable(anchor_limit_builder):
            raw_anchor_limit = anchor_limit_builder()
            if raw_anchor_limit is not None:
                recommended_anchor_limit = int(raw_anchor_limit)
                if not 2 <= recommended_anchor_limit <= max_candidates:
                    raise ValueError(
                        "recommended anchor probe limit exceeds max_candidates"
                    )
                anchor_timeout_builder = getattr(
                    builder, "recommended_filter_anchor_probe_timeout_ms", None
                )
                if callable(anchor_timeout_builder):
                    raw_anchor_timeout = anchor_timeout_builder()
                    if raw_anchor_timeout is not None:
                        recommended_anchor_timeout_ms = int(raw_anchor_timeout)
                        if recommended_anchor_timeout_ms <= 0:
                            raise ValueError(
                                "recommended anchor probe timeout must be positive"
                            )
                anchor_strata_builder = getattr(
                    builder, "recommended_filter_anchor_probe_strata", None
                )
                if callable(anchor_strata_builder):
                    raw_anchor_strata = anchor_strata_builder()
                    if raw_anchor_strata is not None:
                        recommended_anchor_strata = int(raw_anchor_strata)
                        if (
                            not 1
                            <= recommended_anchor_strata
                            <= _MAX_OPTIONAL_ANCHOR_STRATA
                        ):
                            raise ValueError(
                                "recommended anchor probe strata exceeds bounded contract"
                            )
                anchor_bytes_builder = getattr(
                    builder,
                    "recommended_filter_anchor_probe_max_bytes_to_read",
                    None,
                )
                if callable(anchor_bytes_builder):
                    raw_anchor_bytes = anchor_bytes_builder()
                    if raw_anchor_bytes is not None:
                        recommended_anchor_max_bytes_to_read = int(raw_anchor_bytes)
                        if not (
                            0
                            < recommended_anchor_max_bytes_to_read
                            < _READ_SETTINGS["max_bytes_to_read"]
                        ):
                            raise ValueError(
                                "recommended anchor byte cap must tighten the read contract"
                            )
    anchor_limit = (
        anchor_probe_limit
        or recommended_anchor_limit
        or min(
            _SELECTIVE_ANCHOR_SENTINEL,
            max_candidates + 1,
        )
    )
    skip_full_anchor_builder = getattr(
        builder,
        "skip_full_window_filter_anchor_probe",
        None,
    )
    skip_full_window_anchor = (
        anchor_limit == _SELECTIVE_ANCHOR_SENTINEL
        and anchor_probe_limit is None
        and not anchor_probe_only
        and callable(skip_full_anchor_builder)
        and bool(skip_full_anchor_builder())
    )
    initial_continuation_anchor_builder = getattr(
        builder,
        "allow_filter_anchor_probe_for_initial_continuation",
        None,
    )
    initial_continuation_anchor_allowed = bool(
        callable(initial_continuation_anchor_builder)
        and initial_continuation_anchor_builder()
    )
    anchor_can_run = (
        not workflow_exact
        and not seed_proves_population_bound
        and (
            not bounded_continuation
            or (
                continuation_slice_end is None
                and cursor_key is None
                and initial_continuation_anchor_allowed
            )
        )
        and cursor_key is None
        and (
            anchor_limit == _SELECTIVE_ANCHOR_SENTINEL
            or anchor_probe_limit is not None
            or recommended_anchor_limit is not None
        )
        and callable(anchor_builder)
        and callable(anchor_support)
        and bool(anchor_support())
        and not skip_full_window_anchor
        # Anchor probes rely on tighter statement/byte caps. A locked executor
        # may strip per-query settings; skip speculation instead of allowing a
        # bounded optimization to inherit the server's 30-second ceiling and
        # crowd out the exact fallback.
        and probe_limits_enforced
        and (callable(ordered_seed_builder) or seed_proves_result_order)
    )

    cursor_seed_keyset_capability = getattr(
        builder, "filter_cursor_seed_keyset_is_safe", None
    )
    cursor_seed_keyset_is_safe = (
        bool(cursor_seed_keyset_capability())
        if callable(cursor_seed_keyset_capability)
        else True
    )
    if (
        cursor_key is not None
        and not cursor_seed_keyset_is_safe
        and not callable(ordered_seed_builder)
        and not runtime_cohort
    ):
        raise ValueError("unsafe cursor seeds require an ordered seed builder")
    # A resolved empty membership set needs no time slices or continuation.
    if (
        request_start >= request_end
        or getattr(builder, "bounded_filter_scope_empty", False) is True
    ):
        return BoundedFilterPage(
            rows=[],
            has_more=False,
            complete=True,
            status="complete",
            error_code=None,
            total_rows_lower_bound=0,
            elapsed_ms=(monotonic() - started) * 1000,
            query_count=0,
            rows_returned=0,
            result_payload_bytes=0,
            attempts=(),
        )

    prefix_needed = ((page_number + 1) * page_size) + 1
    # A builder can lower both the seed and classifier working set when its
    # candidate query is memory-heavy. The requested prefix remains a floor so
    # page zero includes its has-more sentinel in the first ordered root seed.
    seed_batch_recommendation = getattr(
        builder, "recommended_filter_seed_batch_size", None
    )
    cursor_seed_batch_recommendation = getattr(
        builder, "recommended_filter_cursor_seed_batch_size", None
    )
    if (
        bounded_continuation
        and callable(cursor_seed_batch_recommendation)
        and cursor_seed_batch_recommendation() is not None
    ):
        requested_candidate_floor = max(
            prefix_needed, int(cursor_seed_batch_recommendation())
        )
    elif bounded_continuation:
        # A cursor can commit one exact ordered prefix and resume from its
        # signed keyset. Keep each seed page to the requested page plus the
        # has-more sentinel so a memory-heavy classifier can finish the whole
        # seed page before the request deadline and publish a forward
        # checkpoint instead of repeatedly rolling back 200 candidates.
        requested_candidate_floor = prefix_needed
    elif callable(seed_batch_recommendation):
        requested_candidate_floor = int(seed_batch_recommendation())
    else:
        requested_candidate_floor = recommended_batch_size or min(200, max_candidates)
    candidate_floor = min(requested_candidate_floor, max_candidates)
    if not 1 <= candidate_floor <= max_candidates:
        raise ValueError("recommended seed batch size exceeds max_candidates")
    candidate_limit = min(max_candidates, max(candidate_floor, prefix_needed))
    adaptive_candidate_limit = candidate_limit
    adaptive_seed_recommendation = getattr(
        builder, "recommended_filter_cursor_adaptive_seed_batch_size", None
    )
    if (
        bounded_continuation
        and seed_proves_result_order
        and not identity_only_classification
        and not unhydrated_buffered_identity_classification
        and not seed_proves_population_bound
        and not optional_candidate_seed
        and callable(adaptive_seed_recommendation)
    ):
        recommended_limit = adaptive_seed_recommendation()
        if recommended_limit is not None:
            if type(recommended_limit) is not int or recommended_limit <= 0:
                raise ValueError("adaptive seed batch size must be a positive integer")
            adaptive_candidate_limit = max(
                candidate_limit,
                min(recommended_limit, max_candidates, classify_batch_size),
            )
    page_depth_kwargs = {
        "page_number": page_number,
        "page_size": page_size,
        "max_seed_attempts": max_seed_attempts,
        "max_candidates": max_candidates,
        "max_query_count": max_query_count,
        # The optional witness probe may be unavailable, broad, or fail its
        # own read ceiling. Reserve the exact classifier's safe fallback shape
        # up front so speculation can never crowd correctness out of the
        # request's finite query budget.
        "classify_batch_size": candidate_witness_fallback_batch_size,
        "seed_batch_size": candidate_floor,
        "query_contract_limit": query_contract_limit,
    }
    # Numbered pages must prove their entire requested prefix in one finite
    # call. Cursor pages have a different exact contract: they may publish a
    # shorter, fully classified prefix together with a signed checkpoint and
    # resume the same visible page. Applying the numbered-page preflight here
    # made an otherwise valid page_size=500 cursor fail before its first read
    # when a custom-attribute classifier used the qualified ten-ID batches.
    if not bounded_continuation and bounded_numbered_page_depth_exceeded(
        **page_depth_kwargs,
    ):
        return BoundedFilterPage(
            rows=[],
            has_more=False,
            complete=False,
            status="degraded",
            error_code=PAGE_DEPTH_EXCEEDED_CODE,
            total_rows_lower_bound=0,
            elapsed_ms=(monotonic() - started) * 1000,
            query_count=0,
            rows_returned=0,
            result_payload_bytes=0,
            attempts=(),
        )
    if (
        anchor_can_run
        and not anchor_probe_only
        and (
            recommended_anchor_strata > max_query_count
            or bounded_numbered_page_depth_exceeded(
                **page_depth_kwargs,
                reserved_query_count=recommended_anchor_strata,
            )
        )
    ):
        # The optional probe may fall back after its last physical stratum.
        # If the fallback cannot retain its complete budget, skip speculation
        # before contacting ClickHouse.
        anchor_can_run = False

    attempts: list[FilterReadAttempt] = []
    optional_failed_attempts: set[int] = set()
    # A trace any-span seed is a physical *span*, while the classified result
    # identity is its trace.  Keep these namespaces separate: using trace_id as
    # the seed key both breaks keyset continuation when one trace has multiple
    # matching spans and can stop a dense selective scan before it is proven
    # exhaustive.
    seen_seed_ids: set[Hashable] = set()
    seen_candidate_ids: set[Hashable] = set()
    matched_by_id: dict[Hashable, dict[str, Any]] = {}
    deferred_candidate_by_id: dict[Hashable, dict[str, Any]] = {}
    # Normal trace lists classify only identities, so sparse adjacent slices
    # can share one classifier statement without widening its per-query batch.
    # Keep each row's acquisition bounds solely for truthful attempt metadata;
    # the exact classifier is still constrained by the immutable candidate
    # identities carried by the rows themselves.
    pending_identity_candidates: dict[
        Hashable, tuple[dict[str, Any], datetime, datetime]
    ] = {}
    eager_identity_prefix_flush_used = False
    repeated_eager_flush_builder = getattr(
        builder, "allow_repeated_eager_identity_prefix_flushes", None
    )
    allow_repeated_eager_identity_prefix_flushes = bool(
        repeated_eager_flush_builder()
        if callable(repeated_eager_flush_builder)
        else False
    )
    cursor_slice_fill_builder = getattr(
        builder, "fill_bounded_cursor_page_across_slices", None
    )
    fill_bounded_cursor_page_across_slices = bool(
        bounded_continuation
        and identity_only_classification
        and callable(cursor_slice_fill_builder)
        and cursor_slice_fill_builder()
    )
    # A builder may expose a finite raw-witness query only when it is a
    # complete superset of exact latest-state membership. Run that cheap,
    # indexable prefilter before the first full-window classifier batch; the
    # exact classifier still validates every surviving identity. Unsupported
    # filter shapes return no probe and retain the existing exact path.
    candidate_witness_probe_enabled = bool(
        probe_limits_enforced
        and candidate_witness_prefilter_allowed
        and callable(candidate_witness_probe_builder)
        and callable(candidate_witness_probe_preference)
        and candidate_witness_probe_preference()
    )
    initial_batch_recommendation = getattr(
        builder, "recommended_filter_initial_classify_batch_size", None
    )
    initial_identity_flush_pending = bool(
        bounded_continuation
        and key_field == "trace_id"
        and identity_only_classification
        and not (workflow_exact or anchor_probe_only or graph_key_witness_probe)
        and not (optional_candidate_seed or candidate_witness_probe_enabled)
        and classify_batch_size == candidate_limit == 200
        and prefix_needed <= 50
        and callable(initial_batch_recommendation)
        and initial_batch_recommendation() == 50
    )
    adaptive_identity_start = False
    empty_prefix_seed = False
    last_classifier_empty = False
    # Request-local acquisition sizing only; classification and ordered-prefix
    # proofs remain authoritative. Leave special acquisition/buffering modes alone.
    ordered_identity_refill = bool(
        bounded_continuation
        and key_field == "trace_id"
        and identity_only_classification
        and fill_bounded_cursor_page_across_slices
        and prefix_needed <= 50
        and classify_batch_size == candidate_limit
        and not (workflow_exact or anchor_probe_only or graph_key_witness_probe)
        and not (candidate_seed_can_run or deferred_candidate_seed or anchor_can_run)
        and not (seed_proves_population_bound or initial_identity_flush_pending)
        and not candidate_witness_probe_enabled
    )
    identity_refill_limit = candidate_limit
    candidate_witness_probe_strata = 1
    # Slice-aware builders advertise their temporal probe contract through the
    # strata recommendation hook. Legacy one-shot probes expose only
    # ``build_filter_candidate_witness_probe(rows)`` and must fall straight
    # back to exact classification after a failed full-window attempt.
    candidate_witness_global_scope_builder = getattr(
        builder,
        "filter_candidate_witness_replays_global_membership",
        None,
    )
    candidate_witness_replays_global_membership = bool(
        candidate_witness_global_scope_builder()
        if callable(candidate_witness_global_scope_builder)
        else False
    )
    candidate_witness_probe_supports_slices = bool(
        callable(candidate_witness_probe_strata_builder)
        and not candidate_witness_replays_global_membership
    )
    if candidate_witness_probe_enabled and callable(
        candidate_witness_probe_strata_builder
    ):
        raw_candidate_witness_probe_strata = candidate_witness_probe_strata_builder()
        if raw_candidate_witness_probe_strata is not None:
            candidate_witness_probe_strata = int(raw_candidate_witness_probe_strata)
            if not (
                1
                <= candidate_witness_probe_strata
                <= _CANDIDATE_WITNESS_PREFILTER_STRATA
            ):
                raise ValueError(
                    "candidate witness probe strata exceeds bounded contract"
                )
    candidate_witness_probe_timeout_ms = _CANDIDATE_WITNESS_PREFILTER_TIMEOUT_MS
    candidate_witness_probe_timeout_builder = getattr(
        builder, "recommended_filter_candidate_witness_probe_timeout_ms", None
    )
    if candidate_witness_probe_enabled and callable(
        candidate_witness_probe_timeout_builder
    ):
        raw_probe_timeout_ms = candidate_witness_probe_timeout_builder()
        if raw_probe_timeout_ms is not None:
            requested_probe_timeout_ms = int(raw_probe_timeout_ms)
            if not 25 <= requested_probe_timeout_ms <= _QUERY_TIMEOUT_MS:
                raise ValueError("candidate witness probe timeout exceeds contract")
            candidate_witness_probe_timeout_ms = min(
                requested_probe_timeout_ms,
                max(25, deadline_ms - _CANDIDATE_WITNESS_EXACT_RESERVE_MS),
            )
    candidate_witness_probe_max_bytes = _CANDIDATE_WITNESS_PREFILTER_MAX_BYTES
    candidate_witness_probe_bytes_builder = getattr(
        builder, "recommended_filter_candidate_witness_probe_max_bytes", None
    )
    if candidate_witness_probe_enabled and callable(
        candidate_witness_probe_bytes_builder
    ):
        raw_probe_max_bytes = candidate_witness_probe_bytes_builder()
        if raw_probe_max_bytes is not None:
            candidate_witness_probe_max_bytes = int(raw_probe_max_bytes)
            if not (
                _CANDIDATE_WITNESS_PREFILTER_MAX_BYTES
                <= candidate_witness_probe_max_bytes
                <= _READ_SETTINGS["max_bytes_to_read"]
            ):
                raise ValueError("candidate witness probe bytes exceed contract")
    candidate_witness_probe_total_ms = _CANDIDATE_WITNESS_PREFILTER_TOTAL_MS
    candidate_witness_probe_total_builder = getattr(
        builder, "recommended_filter_candidate_witness_probe_total_ms", None
    )
    if candidate_witness_probe_enabled and callable(
        candidate_witness_probe_total_builder
    ):
        raw_probe_total_ms = candidate_witness_probe_total_builder()
        if raw_probe_total_ms is not None:
            requested_probe_total_ms = int(raw_probe_total_ms)
            if requested_probe_total_ms < candidate_witness_probe_timeout_ms:
                raise ValueError("candidate witness total time exceeds contract")
            candidate_witness_probe_total_ms = min(
                requested_probe_total_ms,
                max(
                    candidate_witness_probe_timeout_ms,
                    deadline_ms - _CANDIDATE_WITNESS_EXACT_RESERVE_MS,
                ),
            )
    candidate_witness_probe_abandoned = not probe_limits_enforced
    candidate_witness_probe_attempt_count = 0
    candidate_witness_probe_attempt_limit = min(
        _CANDIDATE_WITNESS_PREFILTER_MAX_ATTEMPTS,
        max(1, max_query_count // 4),
    )
    candidate_witness_probe_started: float | None = None
    if cursor_key is not None and cursor_key[0] < request_start and not runtime_cohort:
        return BoundedFilterPage(
            rows=[],
            has_more=False,
            complete=True,
            status="complete",
            error_code=None,
            total_rows_lower_bound=0,
            elapsed_ms=(monotonic() - started) * 1000,
            query_count=0,
            rows_returned=0,
            result_payload_bytes=0,
            attempts=(),
        )
    # Safe seed/result orders may start directly at the signed cursor. A trace
    # ordered-root builder remains safe with tombstones because its cursor
    # predicate runs before LIMIT 1 BY trace: the older canonical physical root
    # can seed the trace even when a newer raw root was later tombstoned. Direct
    # any-span child order remains unrelated to the public trace order.
    use_cursor_seed_keyset = bool(
        cursor_key is not None
        and cursor_seed_keyset_is_safe
        and continuation_slice_end is None
    )
    slice_end = continuation_slice_end or (
        min(request_end, cursor_key[0] + timedelta(microseconds=1))
        if use_cursor_seed_keyset
        else request_end
    )
    # A scan keyset is meaningful only inside the exact half-open slice that
    # produced it. Preserve that lower boundary across requests. Legacy v3
    # cursors did not carry it, so resume from the frozen window start: slower,
    # but exact and gap-free.
    active_slice_start: datetime | None
    # A carried slice that still owns an in-slice keyset is honoured verbatim:
    # its lower boundary is the exact interval the keyset was proven inside, so
    # narrowing it would strand the rows between the new and old boundaries. A
    # carried slice without a keyset only *proposes* a width and may be shrunk.
    #
    # A cursor signed before a row budget shipped can therefore still carry one
    # keyset-bearing slice far wider than that budget would schedule. This is
    # accepted as a transient bounded by the signed cursor's own maximum age
    # (TRACER_LIST_CURSOR_MAX_AGE_SECONDS), not repaired by CURSOR_VERSION:
    # rejecting those cursors turns every open page into a 400, and the grid
    # answers a 400 by falling back to the numbered lane, whose reads are
    # strictly worse than one wide slice.
    carried_slice_width_is_hint = False
    if (
        continuation_slice_end is not None
        and continuation_before_start_time is not None
    ):
        # Legacy v3 cursors did not carry the lower boundary for an in-slice
        # keyset. Falling back to the frozen request start may rescan, but it
        # cannot skip rows.
        active_slice_start = continuation_slice_start or request_start
    elif continuation_slice_end is not None and carry_continuation_slice_width:
        # An exhausted slice has no keyset. New cursor callers may nevertheless
        # carry the exact lower boundary of the *next* adjacent slice so the
        # successful 1h -> 2h -> 4h widening schedule survives the HTTP round
        # trip. Older cursors omit it and retain the conservative initial width.
        active_slice_start = continuation_slice_start
        carried_slice_width_is_hint = active_slice_start is not None
    else:
        active_slice_start = None
    # Five minutes remains the conservative default for every selector.  A
    # builder whose seed is both partition-pruned and newest-first may opt into
    # a wider first slice to avoid several empty/under-filled round trips on a
    # long window.  This changes only the acquisition boundary: the same
    # finite candidates still cross the exact latest-state classifier and the
    # same result-order proof before publication.
    request_width = request_end - request_start
    max_slice_width = _MAX_SLICE
    max_slice_width_builder = getattr(
        builder, "recommended_filter_max_slice_width", None
    )
    if callable(max_slice_width_builder):
        raw_max_slice_width = max_slice_width_builder()
        if raw_max_slice_width is not None:
            if (
                not isinstance(raw_max_slice_width, timedelta)
                or not _INITIAL_SLICE <= raw_max_slice_width <= request_width
            ):
                raise ValueError("recommended max slice width exceeds bounded contract")
            max_slice_width = max(max_slice_width, raw_max_slice_width)
    # A wall-clock ceiling is the wrong bound for a seed whose statement cost
    # tracks the rows inside its slice rather than the slice's width. Such a
    # builder declares a row budget and every following slice is sized from the
    # rows the previous seed statement actually read. Only the acquisition
    # boundary moves: slices stay contiguous, and predicates, ordering, the
    # exact classifier and the signed cursor payload are unchanged.
    seed_width_policy_builder = getattr(builder, "filter_seed_width_policy", None)
    seed_width_policy: FilterSeedWidthPolicy | None = (
        seed_width_policy_builder() if callable(seed_width_policy_builder) else None
    )
    if seed_width_policy is not None and not isinstance(
        seed_width_policy, FilterSeedWidthPolicy
    ):
        raise ValueError("filter seed width policy must be a FilterSeedWidthPolicy")
    slice_width_ceiling = _MAX_SLICE
    # A numbered page without a row budget schedules its whole window by itself.
    if widen_to_request_window and (
        bounded_continuation or seed_width_policy is not None
    ):
        slice_width_ceiling = max(_MAX_SLICE, request_width)
        max_slice_width = slice_width_ceiling
    # A width above the policy's unprobed cap is a width no measurement in this
    # read justifies: reactive doubling sizes the next slice from the PREVIOUS
    # one's rows and is blind to what the next slice contains. A lane that
    # offers a density probe may buy that knowledge from the primary index,
    # without reading column data; one that does not keeps the cap, which is
    # the behaviour the row budget replaced.
    seed_density_probe_builder = getattr(
        builder, "build_filter_seed_density_probe_query", None
    )
    seed_density_probe_support = getattr(
        builder, "supports_filter_seed_density_probe", None
    )
    # The lane that emits the probe statement also reads its result back. A
    # lane that publishes no reducer answers the plainer question and returns
    # its count in a ``seed_density_rows`` column.
    seed_density_probe_estimator = getattr(
        builder, "filter_seed_density_probe_estimate", None
    )
    seed_density_probe_enabled = bool(
        seed_width_policy is not None
        and callable(seed_density_probe_builder)
        and callable(seed_density_probe_support)
        and seed_density_probe_support() is True
    )
    # A lane whose ABSENCE PROOF is also linear in the rows of the interval it
    # covers declares a second budget for it. It is a second budget rather than
    # a second mechanism: the proof reads far narrower columns than the seed,
    # so the row count that fills a statement's time differs by two orders of
    # magnitude, but the lattice, the floor, the unprobed cap, the density
    # probe and the proportional fit are the same policy doing the same
    # arithmetic. A lane that declares none keeps its builder's own widths.
    discovery_width_policy_builder = getattr(
        builder, "filter_population_discovery_width_policy", None
    )
    discovery_width_policy: FilterSeedWidthPolicy | None = (
        discovery_width_policy_builder()
        if callable(discovery_width_policy_builder)
        else None
    )
    if discovery_width_policy is not None and not isinstance(
        discovery_width_policy, FilterSeedWidthPolicy
    ):
        raise ValueError("discovery width policy must be a FilterSeedWidthPolicy")
    last_discovery_width: timedelta | None = None
    last_discovery_read_rows: int | None = None
    # THE PROBE ALLOWANCE, AND WHY IT IS NOT THE SEED BUDGET.
    #
    # ``max_query_count`` is the budget for the statements that ACQUIRE and
    # classify rows. A density probe acquires nothing: it is a cost question
    # asked so that an acquisition statement can be sized, and spending an
    # acquisition slot on it means a page that was already budget-bound
    # publishes fewer rows than the same page would without the guard -
    # measured at 11 rows against 13, 21 against 25, and 57 against 59 over
    # three hops. That is the guard charging the user for its own safety.
    #
    # So probes are allowed their own bounded allowance, OUTSIDE the
    # acquisition budget and structurally bounded at two per seed statement:
    # at most ``2 * max_seed_attempts`` for the request. They remain counted
    # in ``attempts`` (telemetry, receipts and ``query_count`` are unchanged),
    # and they remain bound by the request deadline and by every per-statement
    # cap, so they cannot buy unbounded wall clock.
    #
    # THE BOUND THIS PRESERVES, stated so it can be tested: a request issues
    # at most ``max_query_count + seed_density_probe_allowance`` statements,
    # and never more than ``query_contract_limit`` - the read contract's
    # absolute ceiling, ``_ABSOLUTE_MAX_QUERIES`` (128) on the product path.
    # The allowance is clipped to whatever headroom that ceiling leaves, so
    # the hard contract binds even if a caller raises the other two. For the
    # trace-list lane's defaults (48 queries, 24 seed attempts) the bound is
    # N = 48 + 48 = 96 <= 128.
    seed_density_probe_allowance = (
        min(2 * max_seed_attempts, max(0, query_contract_limit - max_query_count))
        if seed_density_probe_enabled
        else 0
    )
    seed_density_probe_attempts = 0
    # One probe per distinct candidate slice per request. The schedule only
    # ever proposes a given boundary/width pair once, so this is a guard
    # against a retry paying twice, not an optimization of the common path.
    # The RAW answer is cached - including "the estimate table was empty",
    # which is not a number and whose reading depends on what else this
    # request has proven by the time it is used.
    seed_density_counts: dict[tuple[datetime, datetime], Any] = {}
    # The window an empty-seed root-time discovery narrows to. One hour is the
    # wall-clock lane's smallest useful slice; a row-budgeted lane cannot use a
    # window below the floor it declared, and would be pinned there, because
    # its own rule leaves a sub-floor width alone instead of widening it.
    discovery_reset_width = (
        timedelta(hours=1)
        if seed_width_policy is None
        else max(timedelta(hours=1), seed_width_policy.min_width)
    )
    if (
        seed_width_policy is not None
        and carried_slice_width_is_hint
        and active_slice_start is not None
    ):
        # A carried slice is a width this request has not measured, and cursors
        # signed before this policy shipped can carry many times the cap. Shrink
        # it to what an unmeasured statement may read; the uncovered older part
        # of the carried slice is the next contiguous slice's work, so the scan
        # stays exact.
        active_slice_start = max(
            active_slice_start,
            slice_end - seed_width_policy.carried_width(slice_end - active_slice_start),
        )
    elif (
        carried_slice_width_cap is not None
        and carried_slice_width_is_hint
        and active_slice_start is not None
    ):
        # No policy measures this lane, so the carried width is an unmeasured
        # hint too. Shrink it to the caller's cap; the uncovered older part of
        # the carried slice is the next contiguous slice's work, so the scan
        # stays exact.
        active_slice_start = max(
            active_slice_start, slice_end - carried_slice_width_cap
        )

    slice_width = _INITIAL_SLICE
    initial_slice_width_builder = getattr(
        builder, "recommended_filter_initial_slice_width", None
    )
    if callable(initial_slice_width_builder):
        raw_initial_slice_width = initial_slice_width_builder()
        if raw_initial_slice_width is not None:
            if not isinstance(
                raw_initial_slice_width, timedelta
            ) or not _INITIAL_SLICE <= raw_initial_slice_width <= min(
                max_slice_width, request_width
            ):
                raise ValueError(
                    "recommended initial slice width exceeds bounded contract"
                )
            slice_width = raw_initial_slice_width
    before_start_time: datetime | None = (
        continuation_before_start_time
        if continuation_slice_end is not None
        else (cursor_key[0] if use_cursor_seed_keyset else None)
    )
    before_id: Any = (
        continuation_before_id
        if continuation_slice_end is not None
        else (cursor_key[1] if use_cursor_seed_keyset else None)
    )
    # Once a statement proves a width unsafe, retain the narrower ceiling for
    # every older adjacent slice in this request. Resetting it after one
    # successful half-width read makes the next slice double back to the same
    # known-bad width and repeatedly burns the per-statement timeout.
    forced_width_cap: timedelta | None = None
    # A builder may deliberately seed the complete request window for a
    # one-project, time-only identity scan.  If that optimistic read exceeds
    # its statement budget, logarithmically halving a multi-year window can
    # consume the entire request deadline before reaching a known-conservative
    # slice.  Keep the failed-width ceiling for later widening, but make the
    # immediate recovery attempt use the normal five-minute slice.
    retry_slice_width: timedelta | None = None
    # The row budget's only inputs. Until one seed statement reports progress,
    # the unsignalled cap is the sole ceiling the budget can justify.
    last_seed_read_rows: int | None = None
    seed_read_rows_signalled = False
    page_complete = False
    degraded_error_code: str | None = None
    # Set when a cap ended the seed walk, so the rollback that follows the
    # progress flush can still tell an exception apart from an ordinary
    # unfinished exit.
    walk_hit_a_budget = False
    # Set when a classifier chunk was popped out of the buffer and then failed.
    # Those candidates are in neither place afterwards, so the buffer that
    # remains is not a smaller buffer - it is an INCOMPLETE one, and no
    # position may be committed on the strength of emptying it.
    classifier_flush_interrupted = False
    # Whether the live keyset's token may be compared against a PUBLISHED row's
    # order token. It may when the seed row the keyset was taken from sorts the
    # same way in both orders, which is a property of that row, not of whether
    # the builder spells a seed token: a route that keysets on a physical span
    # can still produce a keyset token identical to the row's. A keyset carried
    # in from a previous hop is always comparable, because a hop that committed
    # an incomparable one gave it up as a slice before publishing it.
    before_key_is_result_comparable = True
    safe_slice_end = slice_end
    safe_active_slice_start = active_slice_start
    safe_before_start_time = before_start_time
    safe_before_id = before_id
    safe_before_key_is_result_comparable = True
    safe_seen_seed_ids: set[Hashable] = set()
    safe_seen_candidate_ids: set[Hashable] = set()
    safe_matched_by_id: dict[Hashable, dict[str, Any]] = {}
    # No ``safe_pending_identity_candidates``: a committed position is now by
    # construction one at which the classifier buffer was EMPTY, so there is
    # never buffered work to restore alongside it, and a rollback empties the
    # buffer instead of repopulating it.
    continuation_progressed = False
    root_discovery_builder = getattr(
        builder, "build_filter_root_time_discovery_query", None
    )
    root_discovery_support = getattr(
        builder, "supports_filter_root_time_discovery", None
    )
    population_discovery_support = getattr(
        builder, "supports_filter_population_time_discovery", None
    )
    population_discovery_builder = getattr(
        builder, "build_filter_population_time_discovery_query", None
    )
    population_discovery = bool(
        (bounded_continuation or exact_population_time_discovery)
        and key_field == "id"
        and not anchor_probe_only
        and not defer_classification
        and callable(population_discovery_support)
        and callable(population_discovery_builder)
        and population_discovery_support() is True
    )
    # Typed-IN gap discovery is independent of deferred global acquisition.
    # Both routes require an empty ordered seed before the raw-root time proof.
    empty_seed_root_support = getattr(
        builder, "supports_filter_empty_seed_root_time_discovery", None
    )
    empty_seed_root_discovery = bool(
        root_time_discovery
        and bounded_continuation
        and key_field == "trace_id"
        and not anchor_probe_only
        and not defer_classification
        and callable(empty_seed_root_support)
        and empty_seed_root_support() is True
    )
    deferred_root_discovery = bool(
        (deferred_candidate_seed and initial_identity_flush_pending)
        or empty_seed_root_discovery
    )
    root_discovery_enabled = bool(
        population_discovery
        or (
            root_time_discovery
            and (probe_limits_enforced or deferred_root_discovery)
            and callable(root_discovery_builder)
            and callable(root_discovery_support)
            and root_discovery_support()
        )
    )
    discovery_ready = not (population_discovery or deferred_root_discovery)
    discovery_window = _ROOT_TIME_DISCOVERY_MAX_WINDOW
    discovery_windows = None
    population_resume_below = None
    if population_discovery:
        root_discovery_builder = population_discovery_builder
        recommend_window = getattr(
            builder, "recommended_filter_population_time_discovery_window", None
        )
        if callable(recommend_window):
            recommended_window = recommend_window()
            if isinstance(
                recommended_window, timedelta
            ) and recommended_window > timedelta(0):
                discovery_window = min(recommended_window, request_end - request_start)
        recommend_windows = getattr(
            builder, "recommended_filter_population_time_discovery_windows", None
        )
        if callable(recommend_windows):
            proposed_windows = recommend_windows()
            if isinstance(proposed_windows, (tuple, list)) and proposed_windows:
                if not all(
                    isinstance(width, timedelta) and width > timedelta(0)
                    for width in proposed_windows
                ):
                    raise ValueError(
                        "population discovery widths must be positive timedeltas"
                    )
                discovery_windows = tuple(
                    min(width, request_end - request_start)
                    for width in proposed_windows
                )
    discovery_kind = (
        "population_time_discovery" if population_discovery else "root_time_discovery"
    )
    discovery_field = (
        "newest_raw_time_us" if population_discovery else "newest_raw_root_us"
    )
    root_discovery_attempts = 0
    root_discovery_started: float | None = None
    # Hydration is the final publication gate for identity-only trace pages.
    # Remember the last committed position *before* this request's first match
    # so a failed hydration can retry that matching classifier batch instead of
    # either skipping its rows or returning the original, non-advancing token.
    pre_match_continuation: (
        tuple[
            datetime | None,
            datetime,
            datetime | None,
            Any,
            bool,
        ]
        | None
    ) = None

    def classifier_flush_is_worth_a_statement() -> bool:
        """Whether the walk should classify its buffer at this boundary.

        The walk used to answer YES at every keyset and slice advance, and pay
        a classifier statement for whatever that one step happened to acquire.
        On a public page that is the wrong unit: the classifier's cost is
        dominated by a fixed per-statement term, so a sparse cursor hop that
        crossed four widening slices to find fifty rows bought four statements
        where one would have answered the same question about the same
        candidates. The buffer exists precisely to amortize that, and the
        per-advance flush was emptying it before it could.

        Three reasons survive, and they are the three the flush was really for.

        * A reader that publishes a page at EACH slice boundary
          (``not fill_bounded_cursor_page_across_slices``) decides there
          whether it has a page, and that decision reads ``matched_by_id``.
          For it the flush is the decision, not an optimisation, so it keeps
          the statement unconditionally.
        * Any reader whose buffered tail could now COMPLETE the public prefix.
          This is the walk's stopping rule: the proof that the page is finished
          can only be taken after a classifier chunk, so a buffer that might
          close the page must be spent or the walk acquires history it does not
          need. It is the same sufficiency test the eager prefix flush already
          applies after a seed batch - written here too because that one fires
          at most once per page unless the builder opts into repeats.
        * An ARMED root-time discovery probe. That probe's gate refuses to run
          while candidates are pending, and it is the mechanism that skips a
          proven-empty tail in one cheap indexed statement instead of seeding
          it slice by slice. Holding the buffer here to save one classifier
          statement would cost several seeds, so this is the one place the
          amortization loses and must not be taken.

        Everything else waits: for the buffer's own ``classify_batch_size``
        flush, for the completion flush after the seed loop, or - on a walk
        that ends without a page - for the progress flush the acquisition
        reserve in ``execute`` keeps affordable.
        """

        if not pending_identity_candidates:
            return False
        if not fill_bounded_cursor_page_across_slices:
            return True
        if root_discovery_enabled and discovery_ready:
            return True
        return len(matched_by_id) + len(pending_identity_candidates) >= prefix_needed

    def continuation_reacquires_buffered_candidates() -> bool:
        """Whether resuming at the CURRENT position re-reads the whole buffer.

        THE RULE, and it is a rule about the resume boundary rather than about
        the rows this request happened to see. A continuation resumes with an
        exclusive upper bound: the signed keyset ``(before_start_time,
        before_id)`` when one exists, and otherwise the open slice's own
        ``slice_end``. Every acquired-but-unclassified candidate in
        ``pending_identity_candidates`` is re-acquired by the next hop exactly
        when its seed key lies strictly below that bound - so a position is
        committable when that holds for ALL of them, and for no other reason.

        Stated the other way round, this is what makes the cheap answer safe:
        a committed position may be older than the scan has actually reached,
        because a continuation that re-reads is exact and one that skips is
        not. It may never be NEWER than a candidate nobody classified.

        The load-bearing invariant is that the buffer's insertion order is
        strictly newest-first: seed slices walk strictly older, the keyset walks
        strictly older inside a slice, and each batch is sorted by
        ``seed_row_key`` descending before it is buffered. So the front of the
        buffer is always its newest end.

        Both existing commit sites satisfy the rule for structural reasons,
        which is why it costs nothing where the old flushes were not needed. The
        classifier commits ``before`` = the last row of the chunk it just
        classified, and ``flush`` always takes the NEWEST entries of the
        buffer, so every survivor is older than that row. The walk's own
        commits instead move ``before`` to the OLDEST row of the seed batch,
        which is below everything the same batch left buffered - those are the
        offers this declines, and declining them is what removes the
        per-advance classifier statement that used to buy them.
        """

        if not pending_identity_candidates:
            return True
        buffered = [
            seed_row_key(entry[0]) for entry in pending_identity_candidates.values()
        ]
        if before_start_time is None:
            return all(key[0] < slice_end for key in buffered)
        bound = (before_start_time, before_id)
        return all(key < bound for key in buffered)

    def checkpoint_continuation() -> None:
        """Commit only a fully classified candidate-prefix scan position.

        ENFORCED HERE, not at the call sites. The keyset walks ahead of the
        classifier whenever a seed batch is buffered rather than classified on
        the spot, and a committed keyset is a promise to the NEXT hop that
        everything newer than it has already been published or rejected.

        There are two ways to keep the promise. The walk used to buy it: flush
        the buffer with a classifier statement at every keyset and slice
        advance, so the position offered was always clean. That is the
        expensive one, because the classifier's cost is dominated by a fixed
        per-statement term - a cursor page that advanced four times paid four
        classifier statements for one page's worth of candidates. The cheap one
        is to DECLINE an offer that ``continuation_reacquires_buffered_candidates``
        refuses: the buffer's own flush at ``classify_batch_size``, the
        classifier's post-chunk commit and the completion flush after the seed
        loop each restore a committable position soon enough.

        The refusal also closes a hole the flushes only papered over: the
        root-time-discovery branch checkpoints WITHOUT a preceding flush, so a
        buffer held across a discovery jump could commit a position past
        unclassified candidates.
        """

        nonlocal safe_slice_end
        nonlocal safe_active_slice_start
        nonlocal safe_before_start_time
        nonlocal safe_before_id
        nonlocal safe_before_key_is_result_comparable
        nonlocal safe_seen_seed_ids
        nonlocal safe_seen_candidate_ids
        nonlocal safe_matched_by_id
        nonlocal continuation_progressed
        if not continuation_reacquires_buffered_candidates():
            return
        safe_slice_end = slice_end
        safe_active_slice_start = active_slice_start
        safe_before_start_time = before_start_time
        safe_before_id = before_id
        safe_before_key_is_result_comparable = before_key_is_result_comparable
        safe_seen_seed_ids = set(seen_seed_ids)
        safe_seen_candidate_ids = set(seen_candidate_ids)
        safe_matched_by_id = dict(matched_by_id)
        continuation_progressed = True

    def committed_publication_boundary() -> tuple[datetime, Any] | None:
        """The floor this page may publish, read off the COMMITTED position.

        Read it, never cache it. Every caller must see the position as it
        stands when it asks, because a failed hydration rolls the committed
        position BACK after the page has already been filtered: a floor
        remembered from before that rollback would sit below the checkpoint the
        page hands out, and the next hop, resuming at the checkpoint but
        bounded by the floor, would classify the rows in between and discard
        every one of them as already published.

        THE INSTANT IS THE UNIT this bound can speak in. A keyset is exclusive,
        so the row at the keyset was consumed and the floor is that keyset -
        when its token can be compared against a published row's token, which
        is a fact about the row the keyset was taken from, not about which
        methods the builder spells. When it cannot, the bound can still say
        WHICH INSTANT, and that is enough: the floor is the whole instant, so
        every match the hop classified there is published now and the next hop
        drops everything ranked at or above it.

        What must NOT happen is holding those rows while the scan resumes below
        them. The keyset is the only position that advances INSIDE an instant,
        so a hop that gives it up to re-read the instant re-reads its own input
        for ever whenever that instant holds more rows than one hop can
        classify - an empty list that never fills.

        An exhausted slice is half-open: everything at or after its end is
        consumed, so the whole boundary instant is publishable and there is no
        keyset to speak of.

        What this gives up, deliberately: at an instant the keyset stopped
        inside, a row the hop has NOT yet seen can rank in that same instant,
        and the next hop drops it along with the ones that were published. That
        costs a row only when two entities' ranks collide within one microsecond
        AND the keyset lands between them, and it is what buys a bound that
        always advances.
        """

        if not (bounded_continuation and not page_complete and continuation_progressed):
            return None
        if safe_before_start_time is not None:
            if safe_before_key_is_result_comparable:
                return safe_before_start_time, safe_before_id
            # A keyset the bound cannot NAME. The page's public boundary is a
            # single value in result order, and inside one instant that order
            # cannot separate the rows this keyset has passed from the rows it
            # has not. Naming the instant claims the unread remainder as
            # published; naming one microsecond above it holds the keyset row
            # nothing will re-read; giving the keyset up to re-read the instant
            # stalls on an instant wider than a hop. So no floor is published
            # here at all: the page keeps every match it classified and the
            # view resumes at its last published row, which is what this reader
            # did before the floor existed and what it still does exactly.
            return None
        if safe_slice_end is not None:
            return safe_slice_end, None
        return None

    def rollback_unhydrated_page() -> None:
        """Restore the honest scan position from before unpublished matches."""

        nonlocal safe_active_slice_start
        nonlocal safe_slice_end
        nonlocal safe_before_start_time
        nonlocal safe_before_id
        nonlocal continuation_progressed
        if pre_match_continuation is None:
            continuation_progressed = False
            return
        (
            safe_active_slice_start,
            safe_slice_end,
            safe_before_start_time,
            safe_before_id,
            continuation_progressed,
        ) = pre_match_continuation

    def abandon_optional_candidate_seed() -> None:
        """Resume finite roots without committing any speculative position."""

        nonlocal seed_page_builder, optional_candidate_seed
        nonlocal slice_width, max_slice_width, slice_start, slice_end
        nonlocal active_slice_start, active_width
        seed_page_builder = ordered_seed_builder
        optional_candidate_seed = False
        slice_width = _INITIAL_SLICE
        max_slice_width = slice_width_ceiling
        # A deep signed keyset already consumed the newer prefix, including
        # same-time IDs above its tie-breaker. Retain that exact key and include
        # its timestamp in the first small half-open fallback slice. Failure
        # here still rolls back to the untouched safe_* checkpoint.
        floor = active_slice_start or request_start
        if before_start_time is not None:
            slice_end = min(slice_end, before_start_time + timedelta(microseconds=1))
        slice_start = max(floor, slice_end - _INITIAL_SLICE)
        active_slice_start = slice_start
        active_width = slice_end - slice_start

    def budgeted_query_count() -> int:
        """Statements charged to ``max_query_count`` so far.

        Every statement is recorded in ``attempts`` - that is what the receipt
        and ``query_count`` report - but density probes are paid for out of
        their own allowance, so they are subtracted here. Keeping the two
        counters apart is what stops a cost question from displacing the
        acquisition statement it exists to size.
        """

        return len(attempts) - seed_density_probe_attempts

    def execute(
        *,
        kind: str,
        query: str,
        params: dict[str, Any],
        active_start: datetime,
        active_end: datetime,
        result_limit: int = _ABSOLUTE_MAX_CANDIDATES,
        timeout_cap_ms: int | None = None,
        max_bytes_to_read_cap: int | None = None,
        use_reserved_query_budget: bool = False,
    ) -> QueryResult:
        nonlocal seed_density_probe_attempts
        # A resumable cursor must leave enough wall time to roll back an
        # in-flight seed batch and publish its last fully classified checkpoint,
        # even when that checkpoint contains zero matches and needs no row
        # hydration. Without this, a sparse scan can admit one final classifier
        # against the full request deadline and cross the API wall while an exact
        # continuation was already available.
        hydration_reserve_is_active = bool(matched_by_id or bounded_continuation)
        active_deadline = (
            deadline
            if use_reserved_query_budget or not hydration_reserve_is_active
            else classification_deadline
        )
        if kind == "hydrate" and hydration_deadline_ms is not None:
            active_deadline = max(deadline, started + hydration_deadline_ms / 1000)
        # THE FIRST-CHECKPOINT RESERVE, and the reason an unfinished hop is
        # never a stopped one. Buffering a candidate instead of classifying it
        # on the spot is a promise to spend one classifier before the request
        # ends: no position may be committed past an unclassified candidate,
        # so a hop that never spends it commits NOTHING - zero rows, four null
        # continuation fields - and the identical retry does the identical
        # empty work. A walk that acquires until its wall or its acquisition
        # budget is gone cannot keep the promise, so while it owes one an
        # ACQUIRING statement runs one statement envelope and one slot short.
        # Nothing here predicts what the classifier will cost; the room is
        # simply held back, exactly as the hydration reserve below holds back
        # the room the public page needs.
        #
        # It is owed only until this hop has committed SOMETHING. Once
        # ``continuation_progressed`` is set the hop already carries a
        # position its next hop can resume from, a stranded buffer costs that
        # hop re-acquisition rather than the whole list, and the walk goes
        # back to spending its full envelope. Classification is what the
        # reserve is FOR, so it spends it, and the reserve evaporates with the
        # buffer, so a page that classifies as it goes never sees it.
        classifier_reserve_is_active = bool(
            bounded_continuation
            and pending_identity_candidates
            and not continuation_progressed
            and not use_reserved_query_budget
            and kind not in {"classify", "prefilter"}
        )
        if classifier_reserve_is_active:
            active_deadline -= _BOUNDED_CONTINUATION_MIN_QUERY_HEADROOM_MS / 1000
        remaining_ms = int((active_deadline - monotonic()) * 1000)
        minimum_query_headroom_ms = (
            _BOUNDED_CONTINUATION_MIN_QUERY_HEADROOM_MS
            if (
                bounded_continuation
                and continuation_progressed
                and not use_reserved_query_budget
            )
            else 25
        )
        if remaining_ms < minimum_query_headroom_ms:
            raise _BudgetExceeded("deadline_exceeded")
        if kind == "seed_density_probe":
            # Probes draw on their own allowance, never on the acquisition
            # budget: a cost question must not displace the statement whose
            # cost it is answering. The allowance is finite and small, and
            # every probe below still passes through the same deadline and
            # per-statement caps as any other read.
            if seed_density_probe_attempts >= seed_density_probe_allowance:
                raise _BudgetExceeded("query_budget_exceeded")
            seed_density_probe_attempts += 1
        else:
            active_query_limit = (
                max_query_count
                if use_reserved_query_budget or not hydration_reserve_is_active
                else max_query_count - reserved_hydration_queries
            ) - (1 if classifier_reserve_is_active else 0)
            if budgeted_query_count() >= active_query_limit:
                raise _BudgetExceeded("query_budget_exceeded")
        attempt_started = monotonic()
        statement_timeout_ms = min(query_timeout_ms, remaining_ms)
        if timeout_cap_ms is not None:
            if timeout_cap_ms <= 0:
                raise ValueError("query timeout cap must be positive")
            statement_timeout_ms = min(statement_timeout_ms, timeout_cap_ms)
        try:
            settings = {
                **_READ_SETTINGS,
                **(read_settings or {}),
                "max_result_rows": result_limit,
            }
            if kind in {"classify", "prefilter"}:
                for (
                    setting_name,
                    setting_cap,
                ) in effective_classify_read_settings.items():
                    settings[setting_name] = min(
                        int(settings.get(setting_name, setting_cap)),
                        setting_cap,
                    )
            if max_bytes_to_read_cap is not None:
                if max_bytes_to_read_cap <= 0:
                    raise ValueError("query byte cap must be positive")
                settings["max_bytes_to_read"] = min(
                    int(settings["max_bytes_to_read"]),
                    max_bytes_to_read_cap,
                )
            if kind == "seed" and active_end - active_start > timedelta(days=1):
                # Mirrors the broad population proof below: a seed over more
                # than one day is CPU work over the granules the value bloom
                # left, so it runs with the wide seed worker budget instead of
                # the single narrow-seed worker. Same rows, same bytes, same
                # result - only the worker count differs. An explicit caller
                # worker budget remains an upper bound.
                seed_workers = _WIDE_SEED_MAX_THREADS
                explicit_workers = (read_settings or {}).get("max_threads")
                if explicit_workers is not None and int(explicit_workers) > 0:
                    seed_workers = min(seed_workers, int(explicit_workers))
                settings["max_threads"] = seed_workers
            if kind == "seed_density_probe":
                # A cost question, never a membership one: one worker, a
                # gibibyte, and never a partial count (a truncated count would
                # under-report density and approve the very slice this probe
                # exists to refuse).
                settings["max_threads"] = min(int(settings["max_threads"]), 1)
                settings["max_memory_usage"] = min(
                    int(settings["max_memory_usage"]),
                    _SEED_DENSITY_PROBE_MAX_BYTES,
                )
                settings.update(
                    read_overflow_mode="throw",
                    result_overflow_mode="throw",
                    timeout_overflow_mode="throw",
                )
            if kind in {"root_time_discovery", "population_time_discovery"}:
                if kind == "population_time_discovery":
                    # Indexed key-presence proofs are CPU work over pruned
                    # granules, not the small root/time-only metadata probes.
                    # The probe owns its worker budget: a caller's page-read
                    # worker setting sizes hydration, not this proof.
                    settings["max_threads"] = _POPULATION_TIME_DISCOVERY_MAX_THREADS
                else:
                    settings["max_threads"] = min(int(settings["max_threads"]), 1)
                if kind == "root_time_discovery":
                    settings["max_memory_usage"] = min(
                        int(settings["max_memory_usage"]),
                        _ROOT_TIME_DISCOVERY_MAX_BYTES,
                    )
                # Never accept partial aggregates as an absence/boundary proof.
                settings.update(
                    read_overflow_mode="throw",
                    result_overflow_mode="throw",
                    timeout_overflow_mode="throw",
                )
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=statement_timeout_ms,
                settings=settings,
            )
        except Exception as exc:
            if is_read_budget_error(exc):
                error_code = "read_budget_exceeded"
            elif (
                kind in {"prefilter", "micro_seed", "zero_probe", "seed_density_probe"}
                and isinstance(exc, (RuntimeError, TimeoutError))
            ) or (
                kind
                in {
                    "candidate_seed",
                    "root_time_discovery",
                    "population_time_discovery",
                }
                and isinstance(exc, TimeoutError)
            ):
                # The witness probe is an optional optimization. Some guarded
                # executors report their own statement timeout/resource cap as
                # a generic RuntimeError, so account and abandon only this
                # speculative read; the unchanged exact classifier still
                # decides membership. Never extend this fallback to required
                # seed/classify/hydration reads, whose unexpected failures must
                # remain visible to callers.
                error_code = "prefilter_unavailable"
            else:
                raise
            cause = clickhouse_read_error_cause(exc)
            attempts.append(
                FilterReadAttempt(
                    kind=kind,
                    slice_start=active_start,
                    slice_end=active_end,
                    elapsed_ms=(monotonic() - attempt_started) * 1000,
                    rows_returned=0,
                    result_payload_bytes=0,
                    error_code=error_code,
                    ch_code=clickhouse_error_code(cause),
                    exc_class=type(cause).__name__,
                    failure_reason=(
                        clickhouse_read_failure_reason(exc)
                        if error_code == "read_budget_exceeded"
                        else None
                    ),
                )
            )
            raise _BudgetExceeded(error_code) from None
        rows = list(result.data or [])
        attempts.append(
            FilterReadAttempt(
                kind=kind,
                slice_start=active_start,
                slice_end=active_end,
                elapsed_ms=(monotonic() - attempt_started) * 1000,
                rows_returned=len(rows),
                result_payload_bytes=_result_payload_bytes(rows),
                read_rows=getattr(result, "read_rows", None),
            )
        )
        return result

    def probe_guarded_width(
        width: timedelta,
        boundary: datetime,
        *,
        newer_neighbour_read_rows: int | None = None,
        policy: FilterSeedWidthPolicy | None = None,
    ) -> timedelta:
        """Refuse to issue a slice wider than the cap without a density proof.

        ``width`` is what the row budget proposes for the slice ending at
        ``boundary``; the return value is what this read is allowed to issue.

        Below the unprobed cap nothing happens - the ordinary 1 h -> 2 h -> 4 h
        schedule is untouched and costs no extra statement. Above it, the
        candidate slice is counted first:

        * estimate within the row budget -> issue the proposed width. This is
          the sparse tail, and it is why the tail is still crossed
          logarithmically (8 h, 16 h, 32 h, 64 h ... each approved by its own
          index read) rather than one cap-width slice at a time, which is the
          regression a bare absolute cap would reintroduce: a 166 h tail at
          4 h a slice is 42 statements and needs several HTTP continuations
          before the first row reaches the user;
        * estimate over budget -> shrink proportionally, never below the
          floor, and then ask ONE more question: the proportional fit assumes
          the candidate's rows are spread evenly and the shape this guard
          exists for is precisely one where they are not, so the sub-slice it
          proposes is costed too, and halved once more if it is still over.
          This is the sparse-tail-meets-dense-region case: the 128 h slice
          whose estimate is tens of millions of rows becomes a few hours, and
          the first dense seed reads about the row budget instead of over
          12 GiB;
        * probe unavailable, failed, timed out, or answering a shape the lane
          cannot read -> the unprobed cap. A lane with no probe hook, and a
          transport that cannot answer one, get the fixed ceiling the row
          budget replaced, which is never worse than the behaviour before the
          budget shipped.

        AT MOST TWO PROBES PER SEED STATEMENT, and structurally so: this is
        the only place a probe is issued, it is called once per seed
        statement, and it asks at most one refinement question. Both estimates
        are cached per interval for the request. Probes are paid for from
        their own allowance rather than from the acquisition budget, so a
        request issues at most ``max_query_count`` acquisition statements plus
        ``2 * max_seed_attempts`` probes, and never more than the read
        contract's absolute ceiling.

        ``newer_neighbour_read_rows`` is the read rows of the last completed
        seed statement, which by construction covered a region NEWER than
        ``boundary`` - slices walk strictly older and never overlap. Zero
        there is the corroboration that lets an EMPTY estimate table be read
        as a genuine zero rather than as an unusable answer; see
        ``probed_slice_rows``.

        Shrinking is always safe. Slices are contiguous and half-open, so a
        narrower slice defers its older part to the next adjacent slice rather
        than skipping it; predicates, ordering, the exact latest-state
        classifier and the signed cursor payload are untouched. A failed probe
        is recorded in ``optional_failed_attempts`` for the same reason the
        other speculative reads are: it supplies acceleration only, and must
        not turn an otherwise exact page into a degraded one.
        """

        policy = policy or seed_width_policy
        if policy is None or not policy.requires_density_probe(width):
            return width
        if not seed_density_probe_enabled:
            return min(width, policy.unprobed_cap)
        empty_estimate_is_zero = newer_neighbour_read_rows == 0
        counted = probed_slice_rows(
            width, boundary, empty_estimate_is_zero=empty_estimate_is_zero
        )
        if counted is None:
            return min(width, policy.unprobed_cap)
        if counted <= policy.target_read_rows:
            # THE PROPOSAL STOOD, so there is nothing left to ask. An estimate
            # inside the budget - zero included - fits the candidate slice as
            # proposed, and a refinement question can only ever NARROW a width
            # the fit already declined to narrow. Asking anyway is what the
            # first cut of this guard did on the sparse tail: two index reads
            # per refused proposal that changed no width at all.
            return width
        fitted = policy.probed_width(width, counted)
        if fitted >= width or fitted <= policy.min_width:
            # Either the proposal stood, or the fit already reached the floor -
            # and nothing a refinement could answer would narrow a floor-width
            # slice, so asking would be a statement with no decision behind it.
            return fitted
        # THE REFUSAL CASE, AND THE SECOND QUESTION. ``probed_width`` divides
        # one estimate by one width, so the sub-slice it proposes is only as
        # good as the assumption that the candidate's rows are spread evenly
        # across it - and on the shape this guard exists for they are not, they
        # are piled at one end. The estimate is index-only, so asking again
        # about the slice actually about to be issued costs another index read
        # rather than another scan, and it is worth it: it is the difference
        # between issuing a fitted slice and issuing a fitted slice that was
        # checked. Exactly two questions per seed statement, never three - the
        # ordinary halving rule corrects whatever is left from the next
        # statement's own read rows.
        refined = probed_slice_rows(
            fitted, boundary, empty_estimate_is_zero=empty_estimate_is_zero
        )
        if refined is None:
            return fitted
        return policy.refined_width(fitted, refined)

    def probed_slice_rows(
        width: timedelta,
        boundary: datetime,
        *,
        empty_estimate_is_zero: bool,
    ) -> int | None:
        """Estimate the rows inside ``[boundary - width, boundary)``, or None.

        ``None`` means unknown - no probe was possible, the statement failed,
        or the lane could not read its result - and every caller answers it the
        same way, by refusing to widen past the unprobed cap.

        AN EMPTY ESTIMATE IS NOT A ZERO ON ITS OWN. A probe that names no part
        is the same answer whether the key condition selected nothing (the
        slice really is empty) or the plan carried no readable step (the
        slice's population is unknown), and those call for opposite widths -
        the widest proposal, or the cap. The lane's reducer therefore refuses
        to pick, and this is where the request's own evidence decides:

        * ``empty_estimate_is_zero`` - a COMPLETED seed statement over a
          region newer than ``boundary`` read zero rows, so this read has
          independently established that history here has run out. An empty
          estimate is then believed and the proposal is approved, which is how
          a sparse tail is still crossed logarithmically;
        * otherwise the answer is unknown and the caller keeps the unprobed
          cap - the same conservative reading the repo's other production
          ``EXPLAIN ESTIMATE`` consumer takes for the identical signal. The
          cost is at most one capped slice at the edge where history stops:
          that slice's own seed then reads zero rows and the next widening is
          corroborated.

        The RAW answer is cached per interval for the request, so a retry and
        the refinement question cannot pay for the same interval twice, and an
        empty answer refused early is re-read (not re-asked) once a later
        statement corroborates it. The clamp to ``request_start`` is the one
        the issued slice gets as well (``active_slice_start`` uses the same
        expression), so the slice this answer approves is always a suffix of
        the interval it describes.
        """

        def resolved(raw: Any) -> int | None:
            if raw is EMPTY_DENSITY_ESTIMATE:
                return 0 if empty_estimate_is_zero else None
            return raw

        if seed_width_policy is None or not seed_density_probe_enabled:
            return None
        probe_start = max(request_start, boundary - width)
        if probe_start >= boundary:
            return None
        probe_key = (probe_start, boundary)
        if probe_key in seed_density_counts:
            return resolved(seed_density_counts[probe_key])
        counted: Any = None
        try:
            probe_query, probe_params = seed_density_probe_builder(
                slice_start=probe_start, slice_end=boundary
            )
            probe_result = execute(
                kind="seed_density_probe",
                query=probe_query,
                params=probe_params,
                active_start=probe_start,
                active_end=boundary,
                result_limit=_SEED_DENSITY_PROBE_MAX_RESULT_ROWS,
                timeout_cap_ms=_SEED_DENSITY_PROBE_TIMEOUT_MS,
                max_bytes_to_read_cap=_SEED_DENSITY_PROBE_MAX_BYTES,
            )
        except _BudgetExceeded as exc:
            if exc.error_code in {"read_budget_exceeded", "prefilter_unavailable"}:
                optional_failed_attempts.add(len(attempts) - 1)
        except (TypeError, ValueError):
            # A builder that cannot shape this probe for this slice is a lane
            # without a probe, not a failed read.
            pass
        else:
            counted = seed_density_estimate(probe_result)
            # Record the estimate on the statement that bought it, so a driver
            # or a receipt can say which number the width came from. It is the
            # number the width was actually chosen from, so an empty estimate
            # this request could not corroborate records None (unknown), not
            # zero - the two led to opposite widths.
            if attempts and attempts[-1].kind == "seed_density_probe":
                attempts[-1] = replace(attempts[-1], probe_rows=resolved(counted))
        seed_density_counts[probe_key] = counted
        return resolved(counted)

    def seed_density_estimate(probe_result: Any) -> Any:
        """Read one density probe's result as an integer upper bound, or None.

        The lane that emitted the statement is the one that knows its result
        shape, so a builder publishing ``filter_seed_density_probe_estimate``
        reduces its own rows - an index-estimate probe returns one row per
        table it would read, not a single labelled scalar. A lane that
        publishes no reducer is answering the older, plainer question and
        returns its count in one ``seed_density_rows`` column.

        Three answers, not two. A reducer may also report
        ``EMPTY_DENSITY_ESTIMATE`` - an estimate table that named no part at
        all - which is passed through UNRESOLVED, because whether that reads
        as zero or as unknown is not a property of the result. Only the
        caller, which knows what else this request has proven, can decide it.
        """

        rows = list(getattr(probe_result, "data", None) or [])
        if callable(seed_density_probe_estimator):
            estimate = seed_density_probe_estimator(
                rows, getattr(probe_result, "columns", None)
            )
        else:
            estimate = rows[0].get("seed_density_rows") if rows else None
        if estimate is EMPTY_DENSITY_ESTIMATE:
            return estimate
        if estimate is None or isinstance(estimate, bool):
            return None
        if not isinstance(estimate, (int, float)):
            return None
        return max(0, int(estimate))

    def row_identity(row: dict[str, Any]) -> Hashable:
        identity_builder = getattr(builder, "bounded_filter_row_identity", None)
        identity: Hashable = (
            identity_builder(row)
            if callable(identity_builder)
            else str(row.get(key_field, ""))
        )
        try:
            hash(identity)
        except TypeError as exc:
            raise ValueError("bounded filter row identity must be hashable") from exc
        return identity

    def result_row_key(row: dict[str, Any]) -> tuple[datetime, Any]:
        value = row.get("start_time")
        start_time = (
            _without_timezone(value) if isinstance(value, datetime) else datetime.min
        )
        order_builder = getattr(builder, "bounded_filter_row_order_token", None)
        order_token = (
            order_builder(row)
            if callable(order_builder)
            else str(row.get(key_field, ""))
        )
        return start_time, order_token

    def seed_identity(row: dict[str, Any]) -> Hashable:
        identity_builder = getattr(builder, "bounded_filter_seed_identity", None)
        identity: Hashable = (
            identity_builder(row) if callable(identity_builder) else row_identity(row)
        )
        try:
            hash(identity)
        except TypeError as exc:
            raise ValueError("bounded filter seed identity must be hashable") from exc
        return identity

    def seed_row_key(row: dict[str, Any]) -> tuple[datetime, Any]:
        value = row.get("start_time")
        start_time = (
            _without_timezone(value) if isinstance(value, datetime) else datetime.min
        )
        order_builder = getattr(builder, "bounded_filter_seed_order_token", None)
        if callable(order_builder):
            return start_time, order_builder(row)
        return result_row_key(row)

    def classify_seed_rows(
        candidate_rows: list[dict[str, Any]],
        *,
        active_start: datetime,
        active_end: datetime,
        stop_on_ordered_prefix: bool = False,
    ) -> bool:
        """Classify finite seeds and report an exact ordered-prefix proof.

        Root-ordered seed rows are an upper bound on the canonical live-root
        order for their trace: latest-state tombstones can move a classified
        result older, but cannot move it ahead of that trace's newest raw live
        root seed.  After each finite classifier chunk, a full public prefix
        whose cutoff is no older than the last classified raw seed therefore
        cannot be displaced by any remaining seed in the same ordered page.

        Callers must leave ``stop_on_ordered_prefix`` false for unordered
        any-span anchors, direct child seeds, and deferred graph acquisition.
        """

        candidate_seed_rows: dict[Hashable, dict[str, Any]] = {}
        for row in candidate_rows:
            public_identity = str(row.get(key_field, ""))
            if not public_identity:
                continue
            candidate_identity = row_identity(row)
            if candidate_identity in seen_candidate_ids:
                continue
            seen_candidate_ids.add(candidate_identity)
            candidate_seed_rows[candidate_identity] = row

        nonlocal candidate_witness_probe_abandoned
        nonlocal candidate_witness_probe_attempt_count
        nonlocal candidate_witness_probe_enabled
        nonlocal candidate_witness_probe_started
        nonlocal before_id
        nonlocal before_start_time
        nonlocal before_key_is_result_comparable
        nonlocal pre_match_continuation
        nonlocal last_classifier_empty

        last_classifier_empty = False

        candidate_identities = list(candidate_seed_rows)
        if defer_classification:
            deferred_candidate_by_id.update(candidate_seed_rows)
            return False
        if not candidate_identities:
            return False

        # A stratified witness probe can require several full-window slices.
        # When the complete candidate set already fits in one bounded exact
        # classifier, that speculation cannot reduce the physical classifier
        # count and is strictly extra failure/latency surface.  Skip it for
        # this batch only; a later, larger seed batch may still benefit from
        # the probe.
        candidate_witness_probe_can_reduce_query_count = not (
            candidate_witness_probe_strata > 1
            and len(candidate_identities) <= candidate_witness_fallback_batch_size
        )
        prefilter_query_reserve = (
            1
            + ceil(len(candidate_identities) / candidate_witness_fallback_batch_size)
            + reserved_hydration_queries
        )
        prefilter_time_reserve_ms = (
            candidate_witness_probe_total_ms
            if candidate_witness_probe_strata > 1
            else candidate_witness_probe_timeout_ms
        ) + _CANDIDATE_WITNESS_EXACT_RESERVE_MS
        if (
            candidate_witness_probe_enabled
            and candidate_witness_probe_can_reduce_query_count
            and (
                candidate_witness_probe_attempt_count + candidate_witness_probe_strata
                > candidate_witness_probe_attempt_limit
                or budgeted_query_count() + prefilter_query_reserve > max_query_count
                or int((classification_deadline - monotonic()) * 1000)
                < prefilter_time_reserve_ms
            )
        ):
            candidate_witness_probe_enabled = False
            candidate_witness_probe_abandoned = True
        if (
            candidate_witness_prefilter_allowed
            and candidate_witness_probe_enabled
            and candidate_witness_probe_can_reduce_query_count
            and callable(candidate_witness_probe_builder)
        ):
            probe_candidates = candidate_identities
            witness_identities: set[Hashable] = set()
            duration = request_end - request_start
            duration_us = (
                duration.days * 86_400_000_000
                + duration.seconds * 1_000_000
                + duration.microseconds
            )
            boundaries = [
                request_start
                + timedelta(
                    microseconds=(duration_us * index) // candidate_witness_probe_strata
                )
                for index in range(candidate_witness_probe_strata + 1)
            ]
            boundaries[0], boundaries[-1] = request_start, request_end
            probe_slices = [
                (slice_start, slice_end, 0)
                for slice_start, slice_end in reversed(
                    list(zip(boundaries[:-1], boundaries[1:], strict=False))
                )
                if slice_start < slice_end
            ]
            probe_complete = bool(probe_slices)
            if candidate_witness_probe_started is None:
                candidate_witness_probe_started = monotonic()

            while probe_slices and len(witness_identities) < len(probe_candidates):
                probe_start, probe_end, probe_depth = probe_slices.pop(0)
                remaining_exact_queries = (
                    ceil(len(probe_candidates) / candidate_witness_fallback_batch_size)
                    + reserved_hydration_queries
                )
                total_probe_elapsed_ms = int(
                    (monotonic() - candidate_witness_probe_started) * 1000
                )
                total_probe_remaining_ms = (
                    candidate_witness_probe_total_ms - total_probe_elapsed_ms
                )
                if (
                    candidate_witness_probe_attempt_count
                    >= candidate_witness_probe_attempt_limit
                    or budgeted_query_count() + 1 + remaining_exact_queries
                    > max_query_count
                    or total_probe_remaining_ms < 25
                ):
                    probe_complete = False
                    break

                remaining_probe_identities = [
                    identity
                    for identity in probe_candidates
                    if identity not in witness_identities
                ]
                probe_rows = [
                    candidate_seed_rows[identity]
                    for identity in remaining_probe_identities
                ]
                if candidate_witness_probe_supports_slices and (
                    candidate_witness_probe_strata > 1 or probe_depth > 0
                ):
                    probe_query, probe_params = candidate_witness_probe_builder(
                        probe_rows,
                        slice_start=probe_start,
                        slice_end=probe_end,
                    )
                else:
                    probe_query, probe_params = candidate_witness_probe_builder(
                        probe_rows
                    )
                if not probe_query:
                    probe_complete = False
                    break

                candidate_witness_probe_attempt_count += 1
                try:
                    probe_result = execute(
                        kind="prefilter",
                        query=probe_query,
                        params=probe_params,
                        active_start=probe_start,
                        active_end=probe_end,
                        result_limit=len(remaining_probe_identities),
                        timeout_cap_ms=min(
                            candidate_witness_probe_timeout_ms,
                            total_probe_remaining_ms,
                        ),
                        max_bytes_to_read_cap=candidate_witness_probe_max_bytes,
                    )
                except _BudgetExceeded as exc:
                    if (
                        optional_candidate_witness
                        and attempts
                        and attempts[-1].kind == "prefilter"
                        and attempts[-1].error_code
                    ):
                        optional_failed_attempts.add(len(attempts) - 1)
                    probe_duration_us = (
                        (probe_end - probe_start).days * 86_400_000_000
                        + (probe_end - probe_start).seconds * 1_000_000
                        + (probe_end - probe_start).microseconds
                    )
                    can_split = bool(
                        exc.error_code
                        in {"read_budget_exceeded", "prefilter_unavailable"}
                        and candidate_witness_probe_supports_slices
                        and probe_depth < 2
                        and probe_duration_us > 1
                        and candidate_witness_probe_attempt_count + 2
                        <= candidate_witness_probe_attempt_limit
                    )
                    if can_split:
                        midpoint = probe_start + timedelta(
                            microseconds=probe_duration_us // 2
                        )
                        # Newest-first is only a latency optimization. Both
                        # half-open children must succeed before raw absence is
                        # allowed to remove an exact-classifier candidate.
                        probe_slices[0:0] = [
                            (midpoint, probe_end, probe_depth + 1),
                            (probe_start, midpoint, probe_depth + 1),
                        ]
                        continue
                    probe_complete = False
                    break

                returned_witness_identities = {
                    row_identity(row) for row in probe_result.data or []
                }
                if not returned_witness_identities.issubset(
                    set(remaining_probe_identities)
                ):
                    # A raw prefilter is allowed to remove candidates, never
                    # invent them. An out-of-batch identity invalidates the
                    # entire optional proof; otherwise an extra identity could
                    # mask one missing candidate and trigger an unsafe early
                    # stop by cardinality alone.
                    probe_complete = False
                    break
                witness_identities.update(returned_witness_identities)

            if probe_complete and (
                not probe_slices or len(witness_identities) == len(probe_candidates)
            ):
                candidate_identities = [
                    identity
                    for identity in probe_candidates
                    if identity in witness_identities
                ]
                # The union covered the entire half-open request window (or
                # every candidate already has a positive witness). Only now is
                # raw absence a valid exact-classifier prefilter.
                # ``candidate_identities`` retains the ordered seed insertion
                # order.  Therefore, after each surviving classifier chunk,
                # every earlier root is resolved: it either failed this
                # necessary prefilter or crossed the full classifier.  The
                # ordinary last-classified-seed cutoff remains a valid exact
                # prefix proof; there is no need to classify every surviving
                # root in a broad 512-row batch before returning 25 rows.
                if len(candidate_identities) * 4 >= len(probe_candidates) * 3:
                    # A broad raw superset cannot amortize another speculative
                    # batch. The exact 20-identity fallback remains bounded.
                    candidate_witness_probe_enabled = False
                    candidate_witness_probe_abandoned = True
            else:
                # Partial temporal coverage proves no negative. Keep every
                # original identity and permanently use the exact fallback.
                candidate_witness_probe_enabled = False
                candidate_witness_probe_abandoned = True

        active_classify_batch_size = (
            candidate_witness_fallback_batch_size
            if (
                candidate_witness_probe_abandoned
                or not candidate_witness_probe_can_reduce_query_count
            )
            else classify_batch_size
        )
        for batch_offset in range(
            0, len(candidate_identities), active_classify_batch_size
        ):
            identity_batch = candidate_identities[
                batch_offset : batch_offset + active_classify_batch_size
            ]
            classified_identity_batch = identity_batch
            candidate_batch = [
                str(candidate_seed_rows[identity].get(key_field, ""))
                for identity in identity_batch
            ]
            seeded_match_builder = (
                identity_match_builder
                if identity_only_classification
                else getattr(
                    builder,
                    "build_filter_match_query_from_seed_rows",
                    None,
                )
            )
            if not identity_batch:
                match_result = None
            elif callable(seeded_match_builder):
                match_query, match_params = seeded_match_builder(
                    [candidate_seed_rows[identity] for identity in identity_batch]
                )
            else:
                match_query, match_params = builder.build_filter_match_query(
                    candidate_batch
                )
            if identity_batch:
                if not match_query:
                    continue
                continuation_before_query = (
                    safe_active_slice_start,
                    safe_slice_end,
                    safe_before_start_time,
                    safe_before_id,
                    continuation_progressed,
                )
                match_result = execute(
                    kind="classify",
                    query=match_query,
                    params=match_params,
                    active_start=active_start,
                    active_end=active_end,
                    result_limit=max_candidates,
                )
                last_classifier_empty = not match_result.data
                had_matches_before_query = bool(matched_by_id)
                for row in match_result.data:
                    identity = row_identity(row)
                    # A classifier can return an updated ordering value different
                    # from its raw seed. Apply the signed result boundary again so
                    # continuation pages remain strictly disjoint.
                    if cursor_key is not None and result_row_key(row) >= cursor_key:
                        continue
                    if str(row.get(key_field, "")):
                        matched_by_id[identity] = row

                if (
                    identity_only_classification
                    and callable(candidate_witness_probe_builder)
                    and callable(candidate_witness_probe_preference)
                    and candidate_witness_probe_preference()
                    and not candidate_witness_probe_abandoned
                    and not match_result.data
                ):
                    # Keep the prefilter enabled after an exact zero-yield
                    # batch only for builders that explicitly prefer it. This
                    # also covers builders that elect to expose a safe probe
                    # only after observing their first batch without
                    # re-enabling a disabled interactive-list optimization.
                    candidate_witness_probe_enabled = True

                if (
                    identity_only_classification
                    and not had_matches_before_query
                    and matched_by_id
                ):
                    if bounded_continuation and pre_match_continuation is None:
                        pre_match_continuation = continuation_before_query
                    if (
                        budgeted_query_count()
                        > max_query_count - reserved_hydration_queries
                    ):
                        raise _BudgetExceeded("query_budget_exceeded")
                    if (
                        hydration_deadline_ms is None
                        and monotonic() > classification_deadline
                    ):
                        raise _BudgetExceeded("deadline_exceeded")

            if bounded_continuation and stop_on_ordered_prefix and identity_batch:
                # Each exact classifier chunk resolves one contiguous prefix
                # of the ordered root seed. A complete witness may have removed
                # earlier candidates, but those negatives are resolved too and
                # the surviving identities retain seed order. Commit through
                # the last classified survivor instead of rolling the whole
                # seed page back when the next chunk has insufficient deadline
                # headroom. This preserves exactness and prevents cursor
                # livelock on a broad-but-not-identical witness result.
                last_classified_seed = candidate_seed_rows[identity_batch[-1]]
                before_start_time, before_id = seed_row_key(last_classified_seed)
                before_key_is_result_comparable = seed_row_key(
                    last_classified_seed
                ) == result_row_key(last_classified_seed)
                checkpoint_continuation()

            if stop_on_ordered_prefix and len(matched_by_id) >= prefix_needed:
                ordered_matches = sorted(
                    matched_by_id.values(), key=result_row_key, reverse=True
                )
                cutoff = result_row_key(ordered_matches[prefix_needed - 1])
                last_classified_seed = candidate_seed_rows[
                    classified_identity_batch[-1]
                ]
                if cutoff >= seed_row_key(last_classified_seed):
                    return True
        return False

    def classify_or_buffer_seed_rows(
        candidate_rows: list[dict[str, Any]],
        *,
        active_start: datetime,
        active_end: datetime,
        stop_on_ordered_prefix: bool = False,
        force: bool = False,
    ) -> bool:
        """Amortize sparse identity classifiers across adjacent seed reads.

        Full-presentation span reads and explicit graph/eval/task identity
        consumers normally retain immediate classification. Normal trace pages
        buffer because they hydrate a final public page separately. A narrowly
        opted-in unhydrated membership selector may share the buffer without
        enabling hydration: while its optional witness prefilter is active it
        accumulates at most ``max_candidates``; after optional-probe fallback it
        flushes only the builder's independently bounded classifier batch. The
        eval-only population proof also buffers so 512-row physical seed pages
        become exact 100-trace witness batches instead of six partial queries.
        Insertion order is newest-first across an ordered seed stream. The
        population proof does not use that order: it accepts only exhaustion or
        a 10k+1 rejection sentinel.
        """

        nonlocal \
            initial_identity_flush_pending, \
            adaptive_identity_start, \
            empty_prefix_seed

        if (
            not identity_only_classification
            and not unhydrated_buffered_identity_classification
            and not seed_proves_population_bound
        ):
            return classify_seed_rows(
                candidate_rows,
                active_start=active_start,
                active_end=active_end,
                stop_on_ordered_prefix=stop_on_ordered_prefix,
            )

        for row in candidate_rows:
            public_identity = str(row.get(key_field, ""))
            if not public_identity:
                continue
            candidate_identity = row_identity(row)
            if (
                candidate_identity in seen_candidate_ids
                or candidate_identity in pending_identity_candidates
            ):
                continue
            pending_identity_candidates[candidate_identity] = (
                row,
                active_start,
                active_end,
            )

        def flush(batch_size: int) -> bool:
            nonlocal identity_refill_limit, classifier_flush_interrupted
            batch_identities = list(pending_identity_candidates)[:batch_size]
            batch_entries = [
                pending_identity_candidates.pop(identity)
                for identity in batch_identities
            ]
            matches_before_flush = len(matched_by_id)
            try:
                prefix_proven = classify_seed_rows(
                    [entry[0] for entry in batch_entries],
                    active_start=min(entry[1] for entry in batch_entries),
                    active_end=max(entry[2] for entry in batch_entries),
                    stop_on_ordered_prefix=stop_on_ordered_prefix,
                )
            except _BudgetExceeded:
                # The chunk was POPPED before it was classified and is already
                # marked seen, so what stays behind is only the older
                # leftovers. Resolving those does not make the buffer empty -
                # it makes it LOOK empty, above a chunk nobody classified and
                # no page published. Record that, so the progress flush after
                # the walk declines this hop and the rollback restores the
                # last position at which the buffer really was empty.
                classifier_flush_interrupted = True
                raise
            if ordered_identity_refill and not pending_identity_candidates:
                gained = len(matched_by_id) - matches_before_flush
                remaining = prefix_needed - len(matched_by_id)
                # Twofold headroom, integer ceiling. A failed read never reaches
                # here; zero yield or an unresolved corrected cutoff restores the
                # existing maximum. No estimate proves exhaustion or advances a key.
                identity_refill_limit = (
                    min(
                        candidate_limit,
                        (2 * remaining * batch_size + gained - 1) // gained,
                    )
                    if stop_on_ordered_prefix
                    and not prefix_proven
                    and 0 < gained
                    and 0 < remaining
                    and batch_size < candidate_limit
                    and min(map(result_row_key, matched_by_id.values()))
                    >= seed_row_key(batch_entries[-1][0])
                    else candidate_limit
                )
            return prefix_proven

        pending_flush_size = (
            max_candidates
            if candidate_witness_probe_enabled
            and callable(candidate_witness_probe_builder)
            else classify_batch_size
        )
        if (
            initial_identity_flush_pending
            and stop_on_ordered_prefix
            and pending_identity_candidates
            and (len(pending_identity_candidates) >= pending_flush_size or force)
        ):
            # Split only the first scheduled batch. Lack of an exact ordered
            # prefix (including corrected root order) resumes baseline sizing.
            adaptive_identity_start = True
            scheduled = min(len(pending_identity_candidates), pending_flush_size)
            first = min(50, scheduled)
            prefix_proven = flush(first)
            initial_identity_flush_pending = False
            if prefix_proven:
                return True
            if (
                deferred_candidate_seed
                and first == 50
                and last_classifier_empty
                and not matched_by_id
            ):
                empty_prefix_seed = True
                return False
            if scheduled > first and flush(scheduled - first):
                return True
        while len(pending_identity_candidates) >= pending_flush_size:
            if flush(pending_flush_size):
                return True
        if force and pending_identity_candidates:
            return flush(len(pending_identity_candidates))
        return False

    try:
        use_seed_loop = True
        # A builder may expose a strict negative proof for a narrowly qualified
        # positive filter conjunction. The query reads only exhaustive raw
        # witnesses: zero rows is therefore conclusive, while any row (or any
        # timeout/resource ceiling) is deliberately inconclusive and restores
        # the ordinary latest-state selector unchanged. Keep one second for
        # that fallback so this optimization can never consume the whole API
        # deadline or turn an uncertain probe into a public empty page.
        exact_zero_probe_builder = getattr(
            builder, "build_filter_exact_zero_probe", None
        )
        exact_zero_probe_support = getattr(
            builder, "supports_filter_exact_zero_probe", None
        )
        exact_zero_timeout_builder = getattr(
            builder, "recommended_filter_exact_zero_probe_timeout_ms", None
        )
        exact_zero_bytes_builder = getattr(
            builder, "recommended_filter_exact_zero_probe_max_bytes", None
        )
        exact_zero_global_scope_builder = getattr(
            builder,
            "filter_exact_zero_probe_proves_global_membership",
            None,
        )
        exact_zero_proves_global_membership = bool(
            exact_zero_global_scope_builder()
            if callable(exact_zero_global_scope_builder)
            else True
        )
        exact_zero_timeout_ms = (
            int(exact_zero_timeout_builder())
            if callable(exact_zero_timeout_builder)
            else _EXACT_ZERO_PROBE_TIMEOUT_MS
        )
        exact_zero_max_bytes = (
            int(exact_zero_bytes_builder())
            if callable(exact_zero_bytes_builder)
            else _EXACT_ZERO_PROBE_MAX_BYTES
        )
        if not 25 <= exact_zero_timeout_ms <= _QUERY_TIMEOUT_MS:
            raise ValueError("exact-zero probe timeout exceeds bounded contract")
        if not 0 < exact_zero_max_bytes <= _READ_SETTINGS["max_bytes_to_read"]:
            raise ValueError("exact-zero probe byte cap exceeds bounded contract")
        exact_zero_can_run = bool(
            probe_limits_enforced
            and not workflow_exact
            # A cursor-mode list can publish a signed exact checkpoint after
            # each finite seed/classify batch. Spending the optional proof's
            # statement budget first only delays that guaranteed progress and
            # can leave no checkpoint when a broad Map witness hits its cap.
            and not bounded_continuation
            and not defer_classification
            and not graph_key_witness_probe
            and not anchor_probe_only
            and page_number == 0
            and cursor_key is None
            and continuation_slice_end is None
            and callable(exact_zero_probe_builder)
            and callable(exact_zero_probe_support)
            and exact_zero_probe_support()
            and exact_zero_proves_global_membership
            and int((classification_deadline - monotonic()) * 1000)
            >= exact_zero_timeout_ms + _EXACT_ZERO_FALLBACK_RESERVE_MS
        )
        if exact_zero_can_run:
            try:
                zero_query, zero_params = exact_zero_probe_builder()
                zero_result = execute(
                    kind="zero_probe",
                    query=zero_query,
                    params=zero_params,
                    active_start=request_start,
                    active_end=request_end,
                    result_limit=1,
                    timeout_cap_ms=exact_zero_timeout_ms,
                    max_bytes_to_read_cap=exact_zero_max_bytes,
                )
                if not list(zero_result.data or []):
                    page_complete = True
                    use_seed_loop = False
            except _BudgetExceeded:
                # Optional proof only. Required seed/classify reads below retain
                # the full fail-closed behavior and never publish probe rows.
                pass

        # Positive call-type/JSON predicates have no skip index, so evaluating
        # them over an adaptive multi-day seed is the broad scan this reader is
        # designed to avoid. Give builders a small fixed-width raw predicate
        # seed in each deterministic temporal stratum. The distributed union
        # finds old as well as new matches without ever parsing JSON over a
        # broad slice. Its rows are only candidates and cross the exact latest-
        # state classifier before entering ``matched_by_id``. Trace order is
        # still proven by the unchanged ordered-root fallback. A span builder
        # may close directly only when the *newest* micro-slice alone contains
        # the complete public prefix sentinel; distributed samples never claim
        # absence or global order. Any resource failure restores pre-probe
        # selector state and continues through the original fail-closed path.
        micro_seed_builder = getattr(
            builder, "build_filter_unindexed_micro_seed_page", None
        )
        micro_width_builder = getattr(
            builder, "recommended_filter_unindexed_micro_seed_width", None
        )
        micro_strata_builder = getattr(
            builder, "recommended_filter_unindexed_micro_seed_strata", None
        )
        micro_order_proof = getattr(
            builder, "filter_unindexed_micro_seed_proves_result_order", None
        )
        micro_width = (
            micro_width_builder()
            if (
                not workflow_exact
                and not graph_key_witness_probe
                and not bounded_continuation
                and callable(micro_width_builder)
                and callable(micro_seed_builder)
            )
            else None
        )
        micro_strata = (
            micro_strata_builder()
            if callable(micro_strata_builder) and micro_width is not None
            else None
        )
        if (
            use_seed_loop
            and isinstance(micro_width, timedelta)
            and micro_width > timedelta(0)
            and type(micro_strata) is int
            and 1 <= micro_strata <= _MAX_OPTIONAL_ANCHOR_STRATA
        ):
            micro_limit = min(candidate_limit, prefix_needed)
            micro_classify_queries = ceil(micro_limit / classify_batch_size)
            micro_reserved_queries = micro_strata + micro_classify_queries
            micro_time_reserve_ms = (
                micro_strata * _UNINDEXED_POSITIVE_MICRO_SEED_TIMEOUT_MS
                + _CANDIDATE_WITNESS_EXACT_RESERVE_MS
            )
            micro_can_run = bool(
                probe_limits_enforced
                and cursor_key is None
                and micro_reserved_queries <= max_query_count
                and not bounded_numbered_page_depth_exceeded(
                    **page_depth_kwargs,
                    reserved_query_count=micro_reserved_queries,
                )
                and int((classification_deadline - monotonic()) * 1000)
                >= micro_time_reserve_ms
            )
            if micro_can_run:
                saved_seen_seed_ids = set(seen_seed_ids)
                saved_seen_candidate_ids = set(seen_candidate_ids)
                saved_matched_by_id = dict(matched_by_id)
                saved_pending_candidates = dict(pending_identity_candidates)
                try:
                    request_duration = request_end - request_start
                    request_duration_us = (
                        request_duration.days * 86_400_000_000
                        + request_duration.seconds * 1_000_000
                        + request_duration.microseconds
                    )
                    micro_boundaries = [
                        request_start
                        + timedelta(
                            microseconds=(request_duration_us * index) // micro_strata
                        )
                        for index in range(micro_strata + 1)
                    ]
                    micro_boundaries[0], micro_boundaries[-1] = (
                        request_start,
                        request_end,
                    )
                    micro_slices = [
                        (max(stratum_start, stratum_end - micro_width), stratum_end)
                        for stratum_start, stratum_end in reversed(
                            list(
                                zip(
                                    micro_boundaries[:-1],
                                    micro_boundaries[1:],
                                    strict=False,
                                )
                            )
                        )
                        if stratum_start < stratum_end
                    ]
                    raw_micro_rows: list[dict[str, Any]] = []
                    newest_micro_saturated = False
                    for micro_index, (micro_start, micro_end) in enumerate(
                        micro_slices
                    ):
                        remaining_limit = micro_limit - len(raw_micro_rows)
                        if remaining_limit <= 0:
                            break
                        micro_query, micro_params = micro_seed_builder(
                            slice_start=micro_start,
                            slice_end=micro_end,
                            limit=remaining_limit,
                        )
                        micro_result = execute(
                            kind="micro_seed",
                            query=micro_query,
                            params=micro_params,
                            active_start=micro_start,
                            active_end=micro_end,
                            result_limit=remaining_limit,
                            timeout_cap_ms=(_UNINDEXED_POSITIVE_MICRO_SEED_TIMEOUT_MS),
                            max_bytes_to_read_cap=(
                                _UNINDEXED_POSITIVE_MICRO_SEED_MAX_BYTES
                            ),
                        )
                        result_rows = list(micro_result.data or [])
                        if micro_index == 0 and len(result_rows) >= remaining_limit:
                            newest_micro_saturated = True
                        raw_micro_rows.extend(result_rows)
                    micro_rows = sorted(
                        raw_micro_rows,
                        key=seed_row_key,
                        reverse=True,
                    )
                    new_micro_rows: list[dict[str, Any]] = []
                    for row in micro_rows:
                        raw_identity = seed_identity(row)
                        if (
                            not str(row.get(key_field, ""))
                            or raw_identity in seen_seed_ids
                        ):
                            continue
                        seen_seed_ids.add(raw_identity)
                        new_micro_rows.append(row)
                    micro_prefix_proven = classify_or_buffer_seed_rows(
                        new_micro_rows,
                        active_start=request_start,
                        active_end=request_end,
                        stop_on_ordered_prefix=(
                            newest_micro_saturated and bool(micro_order_proof())
                            if callable(micro_order_proof)
                            else False
                        ),
                        force=True,
                    )
                    if micro_prefix_proven:
                        page_complete = True
                        use_seed_loop = False
                except _BudgetExceeded:
                    seen_seed_ids.clear()
                    seen_seed_ids.update(saved_seen_seed_ids)
                    seen_candidate_ids.clear()
                    seen_candidate_ids.update(saved_seen_candidate_ids)
                    matched_by_id.clear()
                    matched_by_id.update(saved_matched_by_id)
                    pending_identity_candidates.clear()
                    pending_identity_candidates.update(saved_pending_candidates)

        # Eligible any-span trace filters may first ask a direct key+value
        # predicate for a finite DISTINCT trace-id sentinel. The probe is a
        # positive accelerator unless the builder explicitly proves complete
        # population coverage; a temporal child probe can never prove absence
        # for an in-window root. Long windows may skip that broad sentinel and
        # start with ordered roots. After exhaustion or saturation, canonical
        # root batches plus global finite classification provide the exact
        # result-order proof without materialising a tenant-wide trace-id Set.
        root_seed_builder: Callable[..., tuple[str, dict[str, Any]]] = (
            builder.build_filter_seed_page
        )
        held_identities_capability = getattr(
            builder, "filter_seed_can_skip_held_identities", None
        )
        if (
            not bounded_continuation
            and cursor_key is None
            and before_start_time is None
            and callable(held_identities_capability)
            and held_identities_capability()
        ):
            # A read that starts at the top and publishes no checkpoint holds
            # every identity it seeded until it ends. Seeding one of them again
            # at an older row of the same slice only spends statements.
            root_seed_builder = partial(root_seed_builder, newer_seeds_are_held=True)
        seed_page_builder = (
            candidate_seed_builder if candidate_seed_can_run else root_seed_builder
        )
        if not use_seed_loop:
            pass
        elif cursor_key is not None and not candidate_seed_can_run:
            # Continuations must start from the signed *result* tuple. Trace
            # any-span seeds are ordered by the matching physical child, not
            # by the public root trace, so use the root-ordered fallback when
            # the builder exposes it. Span seeds already share result order.
            if callable(ordered_seed_builder):
                seed_page_builder = ordered_seed_builder
                seed_proves_result_order = True
        elif anchor_can_run:
            try:
                anchor_rows_by_id: dict[Hashable, dict[str, Any]] = {}
                anchor_hit_sentinel = False
                # ``recommended_anchor_timeout_ms`` is an aggregate wall cap
                # for the optional partitioned probe, not four independent
                # allowances.  A sparse value can otherwise spend almost
                # 4 x 300 ms before discovering that the last stratum is
                # common, starving the exact ordered seed/classifier fallback
                # that would have completed inside the request deadline.
                # Explicit graph anchors remain single-query reads and keep
                # their existing statement timeout contract.
                anchor_wall_started: float | None = None
                if recommended_anchor_strata > 1 and not anchor_probe_only:
                    duration = request_end - request_start
                    duration_us = (
                        duration.days * 86_400_000_000
                        + duration.seconds * 1_000_000
                        + duration.microseconds
                    )
                    boundaries = [
                        request_start
                        + timedelta(
                            microseconds=(duration_us * index)
                            // recommended_anchor_strata
                        )
                        for index in range(recommended_anchor_strata + 1)
                    ]
                    boundaries[0], boundaries[-1] = request_start, request_end
                    anchor_slices = list(
                        reversed(
                            list(
                                zip(
                                    boundaries[:-1],
                                    boundaries[1:],
                                    strict=False,
                                )
                            )
                        )
                    )
                else:
                    anchor_slices = [(request_start, request_end)]

                for anchor_start, anchor_end in anchor_slices:
                    remaining_anchor_limit = anchor_limit - len(anchor_rows_by_id)
                    if remaining_anchor_limit <= 0:
                        anchor_hit_sentinel = True
                        break
                    anchor_timeout_cap_ms = recommended_anchor_timeout_ms
                    if (
                        recommended_anchor_strata > 1
                        and not anchor_probe_only
                        and recommended_anchor_timeout_ms is not None
                    ):
                        if anchor_wall_started is None:
                            anchor_wall_started = monotonic()
                        else:
                            anchor_elapsed_ms = int(
                                (monotonic() - anchor_wall_started) * 1000
                            )
                            anchor_remaining_ms = (
                                recommended_anchor_timeout_ms - anchor_elapsed_ms
                            )
                            if anchor_remaining_ms < 25:
                                # The probe has not covered every stratum, so
                                # its partial candidates prove nothing. Discard
                                # them and preserve the ordered exact fallback.
                                anchor_hit_sentinel = True
                                break
                            anchor_timeout_cap_ms = min(
                                recommended_anchor_timeout_ms,
                                anchor_remaining_ms,
                            )
                    if recommended_anchor_strata > 1 and not anchor_probe_only:
                        anchor_query, anchor_params = anchor_builder(
                            limit=remaining_anchor_limit,
                            slice_start=anchor_start,
                            slice_end=anchor_end,
                        )
                    else:
                        anchor_query, anchor_params = anchor_builder(
                            limit=remaining_anchor_limit
                        )
                    anchor_result = execute(
                        kind="anchor",
                        query=anchor_query,
                        params=anchor_params,
                        active_start=anchor_start,
                        active_end=anchor_end,
                        result_limit=remaining_anchor_limit,
                        timeout_cap_ms=anchor_timeout_cap_ms,
                        max_bytes_to_read_cap=(
                            recommended_anchor_max_bytes_to_read
                            if not anchor_probe_only
                            else None
                        ),
                    )
                    stratum_rows = list(anchor_result.data or [])
                    if len(stratum_rows) >= remaining_anchor_limit:
                        anchor_hit_sentinel = True
                        break
                    for row in stratum_rows:
                        anchor_rows_by_id[row_identity(row)] = row

                anchor_rows = [
                    row
                    for _, row in sorted(
                        anchor_rows_by_id.items(),
                        key=lambda item: repr(item[0]),
                    )
                ]
                if not anchor_hit_sentinel:
                    classify_seed_rows(
                        anchor_rows,
                        active_start=request_start,
                        active_end=request_end,
                    )
                    if anchor_probe_proves_complete_population:
                        page_complete = True
                        use_seed_loop = False
                    elif anchor_probe_only:
                        # Trace child anchors are temporal positive samples,
                        # never exact absence proofs.  Preserve any classified
                        # candidates but make incompleteness explicit to the
                        # graph caller instead of publishing a false-empty
                        # exact stratum.
                        degraded_error_code = "sample_limit"
                        use_seed_loop = False
                    elif callable(ordered_seed_builder):
                        # Continue with canonical roots. Their request-window
                        # order plus global finite classification is the first
                        # path that can prove an exact trace page.
                        seed_page_builder = ordered_seed_builder
                        seed_proves_result_order = True
                elif anchor_probe_only:
                    # The sentinel proves only that this value is not sparse.
                    # A partitioned graph probe classifies only this finite
                    # sentinel set and exposes at most the requested page.  It
                    # never falls into the ORDER BY seed loop; the surrounding
                    # stratum protocol supplies bounded temporal coverage and
                    # retains explicit sampled metadata.
                    if anchor_probe_limit is not None:
                        classify_seed_rows(
                            list(anchor_result.data or []),
                            active_start=request_start,
                            active_end=request_end,
                        )
                    degraded_error_code = "sample_limit"
                    use_seed_loop = False
                else:
                    if callable(ordered_seed_builder):
                        seed_page_builder = ordered_seed_builder
                        seed_proves_result_order = True
            except _BudgetExceeded as exc:
                if exc.error_code != "read_budget_exceeded":
                    raise
                if anchor_probe_only:
                    degraded_error_code = exc.error_code
                    use_seed_loop = False
                elif callable(ordered_seed_builder):
                    seed_page_builder = ordered_seed_builder
                    seed_proves_result_order = True
        elif (
            not seed_proves_population_bound
            and callable(ordered_seed_builder)
            and callable(anchor_support)
            and bool(anchor_support())
        ):
            # A caller-imposed working set smaller than the 512+1 sparse/common
            # sentinel cannot safely run the anchor probe. Fall straight back
            # to finite root-ordered batches; their order proof closes page N
            # without an extra full-slice exhaustion read.
            seed_page_builder = ordered_seed_builder
            seed_proves_result_order = True
        elif (
            not seed_proves_population_bound
            and callable(ordered_seed_builder)
            and not seed_proves_result_order
        ):
            # Some any-span predicates (notably structured JSON/call_type)
            # have no selective index. A whole-window anchor probe would be
            # the broad scan this bounded reader exists to avoid, so start
            # directly with finite newest-root batches and classify only those
            # candidate trace IDs.
            seed_page_builder = ordered_seed_builder
            seed_proves_result_order = True

        for seed_index in range(max_seed_attempts if use_seed_loop else 0):
            if slice_end <= request_start:
                page_complete = True
                break

            # Only an unkeyed, fully classified boundary may jump. The probe
            # never consumes IDs or changes an unfinished timestamp tie group.
            # Leave one seed + classifier and the existing hydration reserve;
            # failed probes retain telemetry but cannot move the checkpoint.
            discovery_remaining_ms = (
                query_timeout_ms
                if deferred_root_discovery
                else _ROOT_TIME_DISCOVERY_TIMEOUT_MS
                if discovery_windows or root_discovery_started is None
                else max(
                    0,
                    _ROOT_TIME_DISCOVERY_TIMEOUT_MS
                    - int((monotonic() - root_discovery_started) * 1000),
                )
            )
            if (
                root_discovery_enabled
                and discovery_ready
                and root_discovery_attempts < _ROOT_TIME_DISCOVERY_MAX_ATTEMPTS
                and discovery_remaining_ms >= 25
                and seed_proves_result_order
                and not optional_candidate_seed
                and before_start_time is None
                and not pending_identity_candidates
                and slice_end - request_start > timedelta(hours=1)
                and budgeted_query_count() + 3 + reserved_hydration_queries
                <= max_query_count
                and (classification_deadline - monotonic()) * 1000
                >= min(query_timeout_ms, discovery_remaining_ms)
                + _BOUNDED_CONTINUATION_MIN_QUERY_HEADROOM_MS
            ):
                active_discovery_window = (
                    discovery_windows[
                        min(root_discovery_attempts, len(discovery_windows) - 1)
                    ]
                    if discovery_windows
                    else discovery_window
                )
                if discovery_width_policy is not None:
                    # THE SAME BUDGET, ON THE OTHER WIDE STATEMENT. The proof
                    # about to be issued is linear in the rows of its interval,
                    # so the builder proposes the widest interval that could be
                    # useful and the budget fits it: the first proof of a read
                    # is costed from the primary index, and every later one is
                    # sized from the rows the PREVIOUS proof actually read and
                    # then costed again. A proposal the probe cannot cost is
                    # capped at the unprobed cap, and the next proof's own read
                    # rows widen it back, so an unreadable estimate costs
                    # statements and never history: proofs walk strictly older
                    # over contiguous intervals, and a narrower one leaves the
                    # rest to the next.
                    proposed_discovery_window = min(
                        active_discovery_window,
                        slice_end - request_start,
                        (
                            discovery_width_policy.next_width(
                                last_discovery_width,
                                last_discovery_read_rows,
                                request_width=slice_end - request_start,
                            )
                            if last_discovery_width is not None
                            else active_discovery_window
                        ),
                    )
                    active_discovery_window = probe_guarded_width(
                        proposed_discovery_window,
                        slice_end,
                        newer_neighbour_read_rows=(
                            last_discovery_read_rows
                            if last_discovery_read_rows is not None
                            else last_seed_read_rows
                        ),
                        policy=discovery_width_policy,
                    )
                probe_start = max(request_start, slice_end - active_discovery_window)
                probe_query, probe_params = root_discovery_builder(
                    slice_start=probe_start, slice_end=slice_end
                )
                root_discovery_attempts += 1
                if root_discovery_started is None:
                    root_discovery_started = monotonic()
                try:
                    probe_result = execute(
                        kind=discovery_kind,
                        query=probe_query,
                        params=probe_params,
                        active_start=probe_start,
                        active_end=slice_end,
                        result_limit=1,
                        timeout_cap_ms=None
                        if population_discovery or deferred_root_discovery
                        else discovery_remaining_ms,
                        max_bytes_to_read_cap=None
                        if population_discovery or deferred_root_discovery
                        else _ROOT_TIME_DISCOVERY_MAX_BYTES,
                    )
                except _BudgetExceeded as exc:
                    if exc.error_code not in {
                        "read_budget_exceeded",
                        "prefilter_unavailable",
                    }:
                        raise
                    optional_failed_attempts.add(len(attempts) - 1)
                    root_discovery_enabled = False
                    population_resume_below = None
                else:
                    last_discovery_width = active_discovery_window
                    last_discovery_read_rows = getattr(probe_result, "read_rows", None)
                    probe_rows = list(probe_result.data or [])
                    if len(probe_rows) != 1 or discovery_field not in probe_rows[0]:
                        raise ValueError(
                            "root discovery requires one complete aggregate"
                        )
                    newest_us = probe_rows[0][discovery_field]
                    if monotonic() >= classification_deadline:
                        raise _BudgetExceeded("deadline_exceeded")
                    if newest_us is None:
                        # NULL proves only [probe_start, slice_end), not the
                        # unscanned remainder of a seven-day/year-long request.
                        next_end = probe_start
                        next_start = None
                    else:
                        # A hit is only a temporal superset. Replay its entire
                        # hour before any later discovery. The keyed variant
                        # may restart only BELOW that fully exhausted hour.
                        root_discovery_enabled = False
                        if not isinstance(newest_us, int) or isinstance(
                            newest_us, bool
                        ):
                            raise ValueError(
                                "root discovery timestamp must be integer microseconds"
                            )
                        newest_time = datetime(1970, 1, 1) + timedelta(
                            microseconds=newest_us
                        )
                        if not probe_start <= newest_time < slice_end:
                            raise ValueError(
                                "root discovery timestamp is outside its interval"
                            )
                        hour_start = newest_time.replace(
                            minute=0, second=0, microsecond=0
                        )
                        if discovery_windows:
                            population_resume_below = hour_start
                            discovery_ready = False
                        next_end = min(slice_end, hour_start + timedelta(hours=1))
                        next_start = max(request_start, hour_start)
                        if discovery_reset_width > timedelta(hours=1):
                            # A row-budgeted lane's reset window is its floor,
                            # so extend the replayed hour DOWNWARDS to it. The
                            # hit hour is still replayed whole and the extra
                            # coverage is the next contiguous slice's work
                            # brought forward, so the scan stays exact; without
                            # it the lane would re-enter the budget holding a
                            # one-hour slice it can never widen again.
                            next_start = max(
                                request_start,
                                min(next_start, next_end - discovery_reset_width),
                            )
                    advanced = next_end < slice_end
                    slice_end = next_end
                    active_slice_start = next_start
                    # Discovery narrows the next slice so a hit lands in a small
                    # window: proving where the newest row is only pays if the
                    # slice that follows is cheap. A wall-clock lane's smallest
                    # useful window is an hour, the granularity its primary-key
                    # prefix prunes on; a row-budgeted lane's is the floor it
                    # declared, below which a statement pays the same flat cost
                    # for a fraction of the coverage. Narrow to that, never past
                    # it, and never widen a slice discovery did not widen.
                    slice_width = min(slice_width, discovery_reset_width)
                    if forced_width_cap is not None and next_start is not None:
                        active_slice_start = max(
                            next_start, slice_end - forced_width_cap
                        )
                    if advanced:
                        checkpoint_continuation()
                    if slice_end <= request_start:
                        page_complete = True
                        break
                    if newest_us is None and advanced:
                        # A second cheap absence proof can skip another empty
                        # day instead of fetching each empty hour. The next
                        # iteration rechecks shared wall/query/hydration caps.
                        continue

            remaining_attempts = max_seed_attempts - seed_index
            remaining_window = slice_end - request_start
            scheduled_width = slice_width
            scheduled_coverage = timedelta(0)
            for _ in range(remaining_attempts):
                scheduled_coverage += scheduled_width
                scheduled_width = min(scheduled_width * 2, max_slice_width)
            active_width = retry_slice_width or slice_width
            retry_slice_width = None
            # Cursor-mode scans are intentionally resumable across requests.
            # Do not inflate their first finite slice merely to schedule the
            # entire request window inside this request's attempt count; that
            # turns a configured one-hour root seed into a multi-day read on
            # year-scale projects and can fail before emitting a checkpoint.
            if (
                not bounded_continuation
                and scheduled_coverage < remaining_window
                and not (seed_width_policy is not None and seed_read_rows_signalled)
            ):
                # Numbered pages have no cursor to resume from, so they still
                # schedule the whole remaining window inside this request's
                # attempt count. Once a statement has reported its read rows the
                # row budget is the better estimator and supersedes it; the
                # budget's own doubling reaches a sparse month in ten slices.
                active_width = max(active_width, remaining_window / remaining_attempts)
            if seed_width_policy is not None and not seed_read_rows_signalled:
                active_width = seed_width_policy.unsignalled_width(active_width)
            if forced_width_cap is not None:
                active_width = min(active_width, forced_width_cap)
            scheduled_slice_start = max(request_start, slice_end - active_width)
            slice_start = active_slice_start or scheduled_slice_start
            if active_slice_start is None:
                # Bind every in-slice keyset checkpoint to the exact lower
                # boundary that produced it. Without this assignment page N
                # encoded only the upper boundary + before key and could resume
                # from a newly scheduled wider slice, skipping older rows.
                active_slice_start = slice_start
            active_width = slice_end - slice_start

            seed_before_start_time = before_start_time
            seed_before_id = before_id
            if optional_candidate_seed and (
                optional_seed_attempted
                or not probe_limits_enforced
                or budgeted_query_count() + 3 + reserved_hydration_queries
                > max_query_count
                or (classification_deadline - monotonic()) * 1000
                < _OPTIONAL_CANDIDATE_SEED_TIMEOUT_MS
                + _CANDIDATE_WITNESS_EXACT_RESERVE_MS
            ):
                abandon_optional_candidate_seed()
            using_optional_seed = optional_candidate_seed
            # Exhaustion must be judged using the limit of THIS statement,
            # never a larger working set chosen after observing its yield.
            active_seed_limit = candidate_limit
            if (
                ordered_identity_refill
                and seed_proves_result_order
                and seed_page_builder == ordered_seed_builder
                and not (pending_identity_candidates or candidate_witness_probe_enabled)
            ):
                active_seed_limit = identity_refill_limit
            seed_query, seed_params = seed_page_builder(
                slice_start=slice_start,
                slice_end=slice_end,
                limit=active_seed_limit,
                before_start_time=seed_before_start_time,
                before_id=seed_before_id,
            )
            try:
                optional_seed_attempted = optional_seed_attempted or using_optional_seed
                seed_result = execute(
                    kind="candidate_seed" if using_optional_seed else "seed",
                    query=seed_query,
                    params=seed_params,
                    active_start=slice_start,
                    active_end=slice_end,
                    timeout_cap_ms=(
                        _OPTIONAL_CANDIDATE_SEED_TIMEOUT_MS
                        if using_optional_seed
                        else None
                    ),
                    max_bytes_to_read_cap=(
                        _OPTIONAL_CANDIDATE_SEED_MAX_BYTES
                        if using_optional_seed
                        else None
                    ),
                )
            except _BudgetExceeded as exc:
                if using_optional_seed and exc.error_code in {
                    "read_budget_exceeded",
                    "prefilter_unavailable",
                }:
                    # The global witness was inconclusive. Never narrow and
                    # repeat its all-history Set, consume a seed ID, or infer
                    # exhaustion from its failed/partial result. Only a later
                    # ordinary seed plus exact replay can advance the cursor.
                    optional_failed_attempts.add(len(attempts) - 1)
                    seed_result = None
                    if (
                        windowed_seed_available
                        and budgeted_query_count() + 3 + reserved_hydration_queries
                        <= max_query_count
                        and (classification_deadline - monotonic()) * 1000
                        >= query_timeout_ms + _CANDIDATE_WITNESS_EXACT_RESERVE_MS
                    ):
                        # This is a different necessary superset, not a retry
                        # of the failed global Set. Failure of either read
                        # cannot advance an ordering checkpoint.
                        windowed_seed_available = False
                        window_query, window_params = windowed_seed_builder(
                            slice_start=slice_start,
                            slice_end=slice_end,
                            limit=active_seed_limit,
                            before_start_time=seed_before_start_time,
                            before_id=seed_before_id,
                        )
                        try:
                            seed_result = execute(
                                kind="windowed_candidate_seed",
                                query=window_query,
                                params=window_params,
                                active_start=slice_start,
                                active_end=slice_end,
                            )
                        except _BudgetExceeded as window_error:
                            if window_error.error_code not in {
                                "read_budget_exceeded",
                                "prefilter_unavailable",
                            }:
                                raise
                            optional_failed_attempts.add(len(attempts) - 1)
                    # The failed all-project membership Set and the finite
                    # witness probe are different reads. Retain the latter's
                    # own budget/fallback: checking only the ordered seed IDs
                    # can still avoid replaying hundreds of unrelated roots.
                    # Its failure never removes an unclassified candidate.
                    if seed_result is None:
                        abandon_optional_candidate_seed()
                        seed_query, seed_params = seed_page_builder(
                            slice_start=slice_start,
                            slice_end=slice_end,
                            limit=active_seed_limit,
                            before_start_time=seed_before_start_time,
                            before_id=seed_before_id,
                        )
                        seed_result = execute(
                            kind="seed",
                            query=seed_query,
                            params=seed_params,
                            active_start=slice_start,
                            active_end=slice_end,
                        )
                elif (
                    # Cursor reads can safely retry a failed wide seed at a
                    # narrower adjacent window without changing predicates or
                    # publishing unclassified rows. This prevents a dense
                    # initial slice from repeatedly returning the same token.
                    retry_wide_read_budget
                    and not empty_prefix_seed
                    and exc.error_code == "read_budget_exceeded"
                    and active_width > _INITIAL_SLICE
                ):
                    reduced_width_cap = max(_INITIAL_SLICE, active_width / 2)
                    forced_width_cap = (
                        reduced_width_cap
                        if forced_width_cap is None
                        else min(forced_width_cap, reduced_width_cap)
                    )
                    retry_slice_width = _INITIAL_SLICE
                    active_slice_start = None
                    before_start_time = None
                    before_id = None
                    continue
                else:
                    raise
            last_seed_read_rows = getattr(seed_result, "read_rows", None)
            seed_read_rows_signalled = (
                seed_read_rows_signalled or last_seed_read_rows is not None
            )
            seed_rows = sorted(seed_result.data, key=seed_row_key, reverse=True)
            if (
                population_discovery
                # A partial Boolean prefix can remain buffered across slices.
                # A later gap is not an empty initial seed, even if the first
                # classifier flush has not run yet.
                or (
                    deferred_root_discovery
                    and initial_identity_flush_pending
                    and not seen_seed_ids
                )
                or empty_seed_root_discovery
            ) and not seed_rows:
                discovery_ready = True
            new_candidate_rows: list[dict[str, Any]] = []
            for row in seed_rows:
                public_identity = str(row.get(key_field, ""))
                raw_identity = seed_identity(row)
                if not public_identity or raw_identity in seen_seed_ids:
                    continue
                seen_seed_ids.add(raw_identity)
                new_candidate_rows.append(row)

            matches_before_seed_batch = len(matched_by_id)
            prefix_is_proven = classify_or_buffer_seed_rows(
                new_candidate_rows,
                active_start=slice_start,
                active_end=slice_end,
                stop_on_ordered_prefix=seed_proves_result_order,
                force=active_seed_limit < candidate_limit,
            )
            if (
                seed_proves_population_bound
                and len(matched_by_id) + len(pending_identity_candidates)
                >= prefix_needed
            ):
                # Classify the final sub-100 candidate remainder immediately
                # when it can establish the oversize sentinel. Otherwise a
                # dense 10k+1 set would waste seed reads walking older slices
                # while one unclassified trace already proves rejection.
                classify_or_buffer_seed_rows(
                    [],
                    active_start=slice_start,
                    active_end=slice_end,
                    force=True,
                )
            if seed_proves_population_bound and len(matched_by_id) >= prefix_needed:
                # The caller needs only one of two exact proofs: complete
                # exhaustion at or below its buffer, or one classified
                # sentinel above it. The latter is enough to reject the task
                # before witness replay and before any task row can be written;
                # unordered rows are never exposed as a public list page.
                page_complete = True
                break
            if (
                not prefix_is_proven
                and not empty_prefix_seed
                and seed_proves_result_order
                and pending_identity_candidates
                and (
                    not eager_identity_prefix_flush_used
                    or allow_repeated_eager_identity_prefix_flushes
                )
                and len(matched_by_id) + len(pending_identity_candidates)
                >= prefix_needed
            ):
                # Do not defer a partial classifier batch when it can close
                # the public prefix.  If that batch is rejected by latest
                # state, let the next adjacent slices accumulate another
                # sufficient batch and retry; waiting for the entire request
                # window would make a sparse twelve-month page scan months
                # after its newest exact rows were already available.
                eager_identity_prefix_flush_used = True
                prefix_is_proven = classify_or_buffer_seed_rows(
                    [],
                    active_start=slice_start,
                    active_end=slice_end,
                    stop_on_ordered_prefix=True,
                    force=True,
                )

            if empty_prefix_seed and seed_page_builder is not candidate_seed_builder:
                # Only the first50 are rejected. Release the acquired but
                # unclassified suffix so the new necessary population can
                # reacquire it. Retain the full tie key and the proven upper
                # boundary; explicitly cover/bind every remaining older root.
                seen_seed_ids.difference_update(
                    seed_identity(entry[0])
                    for entry in pending_identity_candidates.values()
                )
                pending_identity_candidates.clear()
                active_slice_start = request_start
                seed_page_builder = candidate_seed_builder
                checkpoint_continuation()
                continue

            if prefix_is_proven:
                page_complete = True
                break

            slice_exhausted = len(seed_rows) < active_seed_limit
            if (
                not pending_identity_candidates
                and seed_proves_result_order
                and len(matched_by_id) >= prefix_needed
            ):
                # A 100k background selection can require hundreds of finite
                # seed pages. Sorting the growing prefix after every page is
                # quadratic work; no cutoff can be proven before the sentinel
                # exists, so sort exactly once when it can affect control flow.
                ordered_matches = sorted(
                    matched_by_id.values(), key=result_row_key, reverse=True
                )
                cutoff = result_row_key(ordered_matches[prefix_needed - 1])
                prefix_is_proven = (
                    cutoff[0] >= slice_start
                    if slice_exhausted
                    else cutoff >= seed_row_key(seed_rows[-1])
                )
                if prefix_is_proven:
                    page_complete = True
                    break

            if not slice_exhausted:
                if not seed_rows:
                    break
                next_start_time, next_id = seed_row_key(seed_rows[-1])
                if (next_start_time, next_id) == (
                    seed_before_start_time,
                    seed_before_id,
                ):
                    break
                if bounded_continuation and classifier_flush_is_worth_a_statement():
                    classify_or_buffer_seed_rows(
                        [],
                        active_start=slice_start,
                        active_end=slice_end,
                        stop_on_ordered_prefix=seed_proves_result_order,
                        force=True,
                    )
                before_start_time, before_id = next_start_time, next_id
                before_key_is_result_comparable = (
                    next_start_time,
                    next_id,
                ) == result_row_key(seed_rows[-1])
                if bounded_continuation:
                    checkpoint_continuation()
                if (
                    adaptive_candidate_limit > candidate_limit
                    and not pending_identity_candidates
                    and len(new_candidate_rows) == len(seed_rows)
                    and (len(matched_by_id) - matches_before_seed_batch) * 4
                    < len(seed_rows)
                ):
                    # Every candidate in this full batch crossed exact latest
                    # classification. Only acquisition size changes; no raw
                    # candidate is published or skipped, and no larger
                    # classifier chunk/memory envelope is introduced.
                    candidate_limit = min(
                        adaptive_candidate_limit, active_seed_limit * 2
                    )
                continue

            if slice_start <= request_start:
                classify_or_buffer_seed_rows(
                    [],
                    active_start=request_start,
                    active_end=request_end,
                    stop_on_ordered_prefix=seed_proves_result_order,
                    force=True,
                )
                page_complete = True
                break
            if bounded_continuation and classifier_flush_is_worth_a_statement():
                classify_or_buffer_seed_rows(
                    [],
                    active_start=slice_start,
                    active_end=slice_end,
                    stop_on_ordered_prefix=seed_proves_result_order,
                    force=True,
                )
            slice_end = slice_start
            if seed_width_policy is not None:
                # The budget replaces the doubling rule, not the contract the
                # builder declared around it: a lane that both declares a
                # policy and recommends a maximum slice keeps that maximum.
                slice_width = probe_guarded_width(
                    min(
                        seed_width_policy.next_width(
                            active_width,
                            last_seed_read_rows,
                            request_width=request_width,
                        ),
                        max_slice_width,
                    ),
                    slice_end,
                    # The statement just completed covered a region newer than
                    # this boundary (slices walk strictly older and never
                    # overlap). Zero rows read there is this request's own
                    # proof that history has run out, and the only evidence
                    # that lets an empty index estimate be read as a zero.
                    newer_neighbour_read_rows=last_seed_read_rows,
                )
            else:
                slice_width = min(active_width * 2, max_slice_width)
            active_slice_start = (
                max(request_start, slice_end - slice_width)
                if carry_continuation_slice_width and slice_end > request_start
                else None
            )
            before_start_time = None
            before_id = None
            if (
                population_resume_below is not None
                and slice_end <= population_resume_below
                # A proof covers a day and puts the next slice back to an hour.
                # While slices may still double up to the window they cross
                # thin history in fewer statements than one proof per hit.
                and not (widen_to_request_window and slice_width > active_width)
            ):
                # This whole hit hour has crossed seed + classification, with
                # no unfinished keyset or pending identities. Older gaps are
                # a NEW proof interval, not a repeat of the same failed value
                # candidate. Restarting here avoids dozens of empty daily
                # queries for a small result set without truncating history.
                root_discovery_enabled = True
                discovery_ready = True
                root_discovery_attempts = 0
                root_discovery_started = None
                population_resume_below = None
            if bounded_continuation:
                checkpoint_continuation()
                if (
                    identity_only_classification
                    and seed_proves_result_order
                    and matched_by_id
                    and len(matched_by_id) < prefix_needed
                    and not fill_bounded_cursor_page_across_slices
                ):
                    # Every root in this half-open slice has crossed the exact
                    # latest-state classifier. Its matches are therefore a
                    # canonical ordered prefix, even when the next older slice
                    # cannot fit in this request. Hydration below remains the
                    # publication gate and the signed checkpoint proves that
                    # the window is not exhausted.
                    break

        if (
            page_complete
            and pending_identity_candidates
            and len(matched_by_id) < prefix_needed
        ):
            # THE COMPLETION FLUSH, and the only one left on a page that fills
            # across slices. A page may claim completeness only once every
            # candidate whose classification could still change it has been
            # classified. The walk no longer flushes at each keyset and slice
            # advance, so that last partial chunk is resolved here, once, on
            # whichever exit declared the walk finished. The classifier window
            # is the request's own - the window the sibling exhaustion flush
            # under ``slice_start <= request_start`` already uses - and every
            # buffered slice lies inside it.
            #
            # The two exclusions are the two ways a buffered candidate cannot
            # matter. A page that already holds a full prefix has proven its
            # cutoff against the last row it classified, and ``flush`` always
            # consumes the NEWEST entries, so every survivor sorts below that
            # cutoff - classifying them could not change a published row. And
            # a page that is NOT complete leaves its buffer alone on purpose:
            # those rows are neither published nor committed past, and the
            # continuation resumes at the last position where the commit rule
            # allowed a checkpoint, which lies before them, so the next hop
            # re-acquires them rather than skipping them.
            classify_or_buffer_seed_rows(
                [],
                active_start=request_start,
                active_end=request_end,
                stop_on_ordered_prefix=seed_proves_result_order,
                force=True,
            )
    except _BudgetExceeded as exc:
        page_complete = False
        degraded_error_code = exc.error_code
        walk_hit_a_budget = True

    if (
        bounded_continuation
        and not page_complete
        and pending_identity_candidates
        and not classifier_flush_interrupted
    ):
        # THE PROGRESS FLUSH, and the reason an unfinished hop is never a
        # STOPPED one. A walk that ends without a page ends holding whatever
        # its last boundary declined to classify, and that buffer is what
        # ``checkpoint_continuation`` refuses to commit past. Refuse for the
        # whole request and the hop commits nothing at all: zero rows, four
        # null continuation fields, and a transport that reads an unfinished
        # list as a finished one because the identical retry does the
        # identical empty work. So spend the statement the deferral was always
        # promising, here, once, on whichever exit ended the walk.
        #
        # Progress is the SCAN position, not the last published row: the
        # explicit checkpoint below commits where the walk actually reached,
        # so a flush that classifies its whole buffer and matches nothing
        # still moves the next hop forward. Only a hop whose every flush RAN
        # to completion earns that - ``classifier_flush_interrupted`` above
        # is the one case where the buffer left behind is incomplete rather
        # than merely smaller, and emptying it would commit past a chunk
        # nobody classified. Such a hop declines and takes the rollback.
        #
        # Nothing here outranks the reserve: this statement is charged to the
        # ordinary acquisition budget and the ordinary classification wall, so
        # a hop with neither left simply declines again and is no worse off
        # than before it asked.
        try:
            classify_or_buffer_seed_rows(
                [],
                active_start=request_start,
                active_end=request_end,
                force=True,
            )
        except _BudgetExceeded as exc:
            degraded_error_code = degraded_error_code or exc.error_code
        else:
            checkpoint_continuation()

    if walk_hit_a_budget and bounded_continuation:
        # A classifier may have completed one sub-batch before the next
        # sub-batch hits a cap. Roll unfinished work back to the last fully
        # classified ordered prefix; the signed continuation resumes after
        # it, so no row can be skipped or published twice.
        seen_seed_ids.clear()
        seen_seed_ids.update(safe_seen_seed_ids)
        seen_candidate_ids.clear()
        seen_candidate_ids.update(safe_seen_candidate_ids)
        matched_by_id.clear()
        matched_by_id.update(safe_matched_by_id)
        pending_identity_candidates.clear()
        slice_end = safe_slice_end
        active_slice_start = safe_active_slice_start
        before_start_time = safe_before_start_time
        before_id = safe_before_id

    # A response may never claim completeness after a required ClickHouse
    # statement failed, even if a later narrower fallback found a sufficient
    # prefix. Exact-zero and explicitly optional scalar accelerators only
    # supply speculation: failures retain their attempt telemetry, but cannot
    # invalidate a prefix subsequently proven by required seed/classify reads.
    # Required seed, classify, and hydration failures remain fatal.
    failed_attempt = next(
        (
            attempt
            for index, attempt in enumerate(attempts)
            if attempt.error_code is not None
            and attempt.kind != "zero_probe"
            and index not in optional_failed_attempts
        ),
        None,
    )
    terminal_failure = None
    if failed_attempt is not None:
        page_complete = False
        degraded_error_code = failed_attempt.error_code
        terminal_failure = failed_attempt

    if adaptive_identity_start and not page_complete and matched_by_id:
        # A corrected first chunk can match without proving global order.
        # Never publish it after a failed/unfinished remainder; reacquire from
        # before unpublished matches using the existing signed checkpoint.
        matched_by_id.clear()
        rollback_unhydrated_page()

    ordered_matches = sorted(matched_by_id.values(), key=result_row_key, reverse=True)

    # THE PUBLICATION FLOOR, and the reason a checkpoint-carrying page is
    # ordered as well as exact.
    #
    # The walk descends in SEED order and publishes in RESULT order, and on
    # several routes those are different axes: a session is DISCOVERED by any
    # of its roots and RANKED by its oldest one, and a trace whose newest raw
    # root was tombstoned is ranked by an older canonical root. The seed key is
    # an upper bound on the rank, never the rank itself. So after the scan has
    # committed position ``P``, what the walk knows is this: every row whose
    # seed key is above ``P`` has been classified, and every row it has still
    # to find ranks at or below ``P``, because a row is reachable by its own
    # rank. Only the matches ranked at or above ``P`` are therefore in their
    # final position; one ranked below it can still be outranked by a row this
    # hop never saw.
    #
    # A complete page proves its whole prefix and needs none of this. An
    # unfinished one publishes the ordered part and holds the rest, which is
    # not loss: a held row's rank IS one of its own seeds, below ``P``, so the
    # descent still reaches it and publishes it in its true position. Nothing
    # is published twice, because "published" is now exactly "ranked at or
    # above ``P``" - the claim a continuation's exclusive bound already makes
    # and, before this floor existed, made falsely. The previous behaviour
    # published the out-of-order row, minted the bound from it, and then
    # discarded every later match that outranked it while advancing the
    # checkpoint past its seeds, so those rows left the list for good.
    #
    # Where seed and result order agree - the span list, every route that
    # keysets on the rows it publishes - every match found is already at or
    # above ``P`` and this filter removes nothing.
    published_order_floor = committed_publication_boundary()
    if published_order_floor is not None:
        floor_time, floor_token = published_order_floor
        ordered_matches = [
            row
            for row in ordered_matches
            if (
                result_row_key(row) >= (floor_time, floor_token)
                if floor_token is not None
                else result_row_key(row)[0] >= floor_time
            )
        ]

    offset = page_number * page_size
    has_more = len(ordered_matches) > offset + page_size
    page_rows = (
        ordered_matches[offset : offset + page_size]
        if page_complete or include_incomplete_rows
        else []
    )

    # The identity classifier deliberately returns only the stable ordering
    # tuple.  Partial cursor pages are publishable too, so hydrate every
    # non-empty publishable identity page rather than only complete pages.
    # Otherwise a bounded continuation can return genuine identities with
    # blank/incorrect presentation fields.
    if identity_only_classification and page_rows:
        attempts_before_hydration = len(attempts)
        try:
            hydration_query, hydration_params = page_hydration_builder(page_rows)
            hydration_result = execute(
                kind="hydrate",
                query=hydration_query,
                params=hydration_params,
                active_start=request_start,
                active_end=request_end,
                result_limit=page_size,
                timeout_cap_ms=(
                    reserved_hydration_ms if hydration_deadline_ms is None else None
                ),
                use_reserved_query_budget=True,
            )
            expected_by_id = {row_identity(row): row for row in page_rows}
            hydrated_by_id = {
                row_identity(row): row for row in hydration_result.data or []
            }
            hydration_is_stable = (
                len(expected_by_id) == len(page_rows)
                and len(hydrated_by_id) == len(hydration_result.data or [])
                and set(hydrated_by_id) == set(expected_by_id)
                and all(
                    result_row_key(hydrated_by_id[identity])
                    == result_row_key(expected_row)
                    and hydration_identity_builder(hydrated_by_id[identity])
                    == hydration_identity_builder(expected_row)
                    for identity, expected_row in expected_by_id.items()
                )
            )
            if not hydration_is_stable:
                page_complete = False
                degraded_error_code = "classification_drift"
                terminal_failure = None
                page_rows = []
                has_more = False
                # The committed scan checkpoint is after these identities.
                # Without a hydrated page we must not hand that checkpoint to
                # the caller or the matching rows would be skipped forever.
                rollback_unhydrated_page()
            else:
                page_rows = sorted(
                    hydrated_by_id.values(), key=result_row_key, reverse=True
                )
        except _BudgetExceeded as exc:
            page_complete = False
            degraded_error_code = exc.error_code
            # A statement refused before it was sent records no attempt.
            terminal_failure = (
                attempts[-1]
                if len(attempts) > attempts_before_hydration
                and attempts[-1].error_code is not None
                else None
            )
            page_rows = []
            has_more = False
            rollback_unhydrated_page()

    error_code = (
        None if page_complete else degraded_error_code or "scan_budget_exceeded"
    )
    # Read the committed position ONE more time, after every rollback above, so
    # the floor and the checkpoint published beside it are the same position.
    # Both rollback sites between the two reads (classification drift, and the
    # hydration budget) must leave page_rows empty and has_more false: a
    # rollback that kept its rows would publish them against the first floor
    # while handing out the second, and every row between the two would be
    # published twice.
    published_floor = committed_publication_boundary()
    # A public boundary only ever descends; the rule and its reasons live in
    # ``_boundary_to_publish``. What this page PUBLISHES is still decided by
    # its own floor above; only the promise it passes on can be held back.
    published_floor = _boundary_to_publish(published_floor, cursor_key)
    publishes_a_checkpoint = (
        bounded_continuation and not page_complete and continuation_progressed
    )
    return BoundedFilterPage(
        # Raw seeds are not latest-state matches. Even graph callers that opt
        # into incomplete rows may expose only the outer union classifier's
        # result, never this acquisition phase.
        rows=[] if defer_classification else page_rows,
        has_more=has_more if page_complete or include_incomplete_rows else False,
        complete=page_complete,
        status="complete" if page_complete else "degraded",
        error_code=error_code,
        total_rows_lower_bound=len(ordered_matches),
        elapsed_ms=(monotonic() - started) * 1000,
        query_count=len(attempts),
        rows_returned=sum(attempt.rows_returned for attempt in attempts),
        result_payload_bytes=sum(attempt.result_payload_bytes for attempt in attempts),
        attempts=tuple(attempts),
        deferred_candidate_rows=tuple(deferred_candidate_by_id.values()),
        classification_deferred=defer_classification,
        continuation_slice_start=(
            safe_active_slice_start if publishes_a_checkpoint else None
        ),
        continuation_slice_end=(safe_slice_end if publishes_a_checkpoint else None),
        continuation_before_start_time=(
            safe_before_start_time if publishes_a_checkpoint else None
        ),
        continuation_before_id=(safe_before_id if publishes_a_checkpoint else None),
        continuation_published_order_floor=published_floor,
        terminal_failure=None if page_complete else terminal_failure,
    )


def read_bounded_filter_neighbors(
    *,
    builder: FilterPageBuilder,
    analytics: QueryExecutor,
    filters: list[dict[str, Any]],
    key_field: str,
    target_id: str,
    deadline_ms: int,
    scan_limit: int,
    page_size: int = 200,
    max_query_count: int = 128,
    require_unique_target: bool = False,
    read_settings: dict[str, Any] | None = None,
) -> BoundedFilterNeighbors:
    """Resolve one target and its exact neighbours from target-anchored seeds.

    Each direction starts at the target's canonical order key.  The builder
    emits root/span seeds in the direction's order and the existing finite
    latest-state classifier applies the complete filter vector.  A side closes
    only after its best classified row crosses the raw seed cutoff or the
    current adjacent time slice is exhausted.  No partial side is published.
    """

    if not key_field or not target_id:
        raise ValueError("navigation key and target must be non-empty")
    if deadline_ms <= 0 or scan_limit <= 0 or page_size <= 0:
        raise ValueError("navigation bounds must be positive")
    if page_size > _ABSOLUTE_MAX_CANDIDATES:
        raise ValueError("navigation page exceeds bounded candidate limit")
    if not 1 <= max_query_count <= _ABSOLUTE_MAX_QUERIES:
        raise ValueError("navigation query count exceeds bounded read contract")

    target_query_builder = getattr(
        builder, "build_filter_navigation_target_query", None
    )
    seed_page_builder = getattr(builder, "build_filter_navigation_seed_page", None)
    match_query_builder = getattr(
        builder, "build_filter_match_query_from_seed_rows", None
    )
    order_token_builder = getattr(builder, "bounded_filter_row_order_token", None)
    seed_order_token_builder = getattr(
        builder, "bounded_filter_seed_order_token", order_token_builder
    )
    row_identity_builder = getattr(builder, "bounded_filter_row_identity", None)
    seed_identity_builder = getattr(
        builder, "bounded_filter_seed_identity", row_identity_builder
    )
    if not all(
        callable(value)
        for value in (
            target_query_builder,
            seed_page_builder,
            match_query_builder,
            order_token_builder,
            seed_order_token_builder,
            row_identity_builder,
            seed_identity_builder,
        )
    ):
        raise ValueError("navigation builder is missing its bounded protocol")

    request_start, request_end = builder.parse_time_range(filters)
    request_start = _without_timezone(request_start)
    request_end = _without_timezone(request_end)
    started = monotonic()
    deadline = started + (deadline_ms / 1000)
    query_count = 0
    rows_scanned = 0
    newer: dict[str, Any] | None = None
    current: dict[str, Any] | None = None
    older: dict[str, Any] | None = None

    def result(*, complete: bool, error_code: str | None) -> BoundedFilterNeighbors:
        return BoundedFilterNeighbors(
            newer=newer,
            current=current,
            older=older,
            complete=complete,
            error_code=error_code,
            query_count=query_count,
            rows_scanned=rows_scanned,
        )

    def execute(
        query: str,
        params: dict[str, Any],
        *,
        result_limit: int,
        active_deadline: float,
        side_query_limit: int | None = None,
        side_query_start: int = 0,
    ) -> QueryResult:
        nonlocal query_count
        remaining_ms = int((min(deadline, active_deadline) - monotonic()) * 1000)
        if remaining_ms < 25:
            raise _BudgetExceeded("deadline_exceeded")
        if query_count >= max_query_count:
            raise _BudgetExceeded("query_budget_exceeded")
        if (
            side_query_limit is not None
            and query_count - side_query_start >= side_query_limit
        ):
            raise _BudgetExceeded("query_budget_exceeded")
        query_count += 1
        settings = {
            **_READ_SETTINGS,
            **(read_settings or {}),
            "max_result_rows": result_limit,
        }
        try:
            return analytics.execute_ch_query(
                query,
                params,
                timeout_ms=min(_QUERY_TIMEOUT_MS, remaining_ms),
                settings=settings,
            )
        except Exception as exc:
            code = (
                "read_budget_exceeded" if is_read_budget_error(exc) else "query_failed"
            )
            raise _BudgetExceeded(code) from None

    try:
        target_query, target_params = target_query_builder(
            target_id=target_id,
            result_limit=2,
        )
        if not target_query:
            return result(complete=False, error_code="target_not_found")
        target_result = execute(
            target_query,
            target_params,
            result_limit=2,
            active_deadline=deadline,
        )
    except _BudgetExceeded as exc:
        return result(complete=False, error_code=exc.error_code)

    target_rows = list(target_result.data or [])
    if not target_rows:
        return result(complete=False, error_code="target_not_found")
    if len(target_rows) > 1 or (require_unique_target and len(target_rows) != 1):
        return result(complete=False, error_code="ambiguous_identity")
    current = target_rows[0]
    if str(current.get(key_field) or "") != target_id:
        return result(complete=False, error_code="classification_drift")
    current_start = current.get("start_time")
    if not isinstance(current_start, datetime):
        return result(complete=False, error_code="invalid_cursor_identity")
    current_key = (
        _without_timezone(current_start),
        order_token_builder(current),
    )
    if not request_start <= current_key[0] < request_end:
        return result(complete=False, error_code="classification_drift")

    recommendation = getattr(builder, "recommended_filter_classify_batch_size", None)
    raw_batch_size = recommendation() if callable(recommendation) else 200
    classify_batch_size = min(page_size, int(raw_batch_size or 200))
    if classify_batch_size <= 0:
        return result(complete=False, error_code="invalid_read_contract")

    def read_side(
        direction: str,
        *,
        side_deadline: float,
        side_query_limit: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        nonlocal rows_scanned
        side_query_start = query_count
        seen_identities: set[Hashable] = set()
        best_row: dict[str, Any] | None = None
        best_key: tuple[datetime, Any] | None = None
        side_rows_scanned = 0
        side_seed_queries = 0
        width = _INITIAL_SLICE
        if direction == "older":
            slice_end = min(request_end, current_key[0] + timedelta(microseconds=1))
            slice_start = max(request_start, slice_end - width)
        else:
            slice_start = max(request_start, current_key[0])
            slice_end = min(request_end, slice_start + width)
        cursor_start_time: datetime | None = current_key[0]
        cursor_order_token: Any = current_key[1]

        def next_coverage_width(remaining_window: timedelta) -> timedelta:
            """Schedule the remaining side inside its finite query envelope.

            The normal two-day slice ceiling is useful for dense windows, but
            would need roughly 183 empty probes to prove a one-year boundary.
            Navigation reserves enough statements to classify one full final
            seed page, then distributes the unvisited time across every seed
            statement still available to this side.  The adaptive width may
            therefore exceed two days while every individual query retains the
            existing time, row, byte, memory, and single-thread limits.
            """

            remaining_queries = max(
                side_query_limit - (query_count - side_query_start),
                1,
            )
            remaining_rows = max(scan_limit - side_rows_scanned, 1)
            next_seed_limit = min(page_size, remaining_rows)
            queries_per_full_page = 1 + ceil(next_seed_limit / classify_batch_size)
            query_page_attempts = max(
                remaining_queries // queries_per_full_page,
                1,
            )
            row_page_attempts = max(ceil(remaining_rows / page_size), 1)
            bounded_seed_attempts = max(
                _MAX_SEED_ATTEMPTS - side_seed_queries,
                1,
            )
            remaining_seed_attempts = min(
                query_page_attempts,
                row_page_attempts,
                bounded_seed_attempts,
            )
            return max(width, remaining_window / remaining_seed_attempts)

        while slice_start < slice_end and side_rows_scanned < scan_limit:
            remaining_rows = scan_limit - side_rows_scanned
            seed_limit = min(page_size, remaining_rows)
            try:
                seed_query, seed_params = seed_page_builder(
                    direction=direction,
                    slice_start=slice_start,
                    slice_end=slice_end,
                    limit=seed_limit,
                    cursor_start_time=cursor_start_time,
                    cursor_order_token=cursor_order_token,
                )
                seed_result = execute(
                    seed_query,
                    seed_params,
                    result_limit=seed_limit,
                    active_deadline=side_deadline,
                    side_query_limit=side_query_limit,
                    side_query_start=side_query_start,
                )
                side_seed_queries += 1
            except _BudgetExceeded as exc:
                return None, exc.error_code

            seed_rows = list(seed_result.data or [])
            if len(seed_rows) > seed_limit:
                return None, "row_limit_exceeded"
            side_rows_scanned += len(seed_rows)
            rows_scanned += len(seed_rows)
            seed_keys: list[tuple[datetime, Any]] = []
            for seed_row in seed_rows:
                seed_start = seed_row.get("start_time")
                if not isinstance(seed_start, datetime):
                    return None, "invalid_cursor_identity"
                seed_keys.append(
                    (
                        _without_timezone(seed_start),
                        seed_order_token_builder(seed_row),
                    )
                )
            if any(
                (left <= right if direction == "older" else left >= right)
                for left, right in zip(seed_keys, seed_keys[1:], strict=False)
            ):
                return None, "seed_order_drift"

            unseen_rows: list[dict[str, Any]] = []
            for seed_row in seed_rows:
                identity = seed_identity_builder(seed_row)
                if identity in seen_identities:
                    continue
                seen_identities.add(identity)
                unseen_rows.append(seed_row)

            for offset in range(0, len(unseen_rows), classify_batch_size):
                batch = unseen_rows[offset : offset + classify_batch_size]
                match_query, match_params = match_query_builder(batch)
                if not match_query:
                    continue
                try:
                    match_result = execute(
                        match_query,
                        match_params,
                        result_limit=len(batch),
                        active_deadline=side_deadline,
                        side_query_limit=side_query_limit,
                        side_query_start=side_query_start,
                    )
                except _BudgetExceeded as exc:
                    return None, exc.error_code
                batch_identities = {seed_identity_builder(row) for row in batch}
                for match_row in match_result.data or []:
                    if row_identity_builder(match_row) not in batch_identities:
                        return None, "classification_drift"
                    match_start = match_row.get("start_time")
                    if not isinstance(match_start, datetime):
                        return None, "classification_drift"
                    match_key = (
                        _without_timezone(match_start),
                        order_token_builder(match_row),
                    )
                    if direction == "older":
                        if not match_key < current_key:
                            continue
                        if best_key is None or match_key > best_key:
                            best_row, best_key = match_row, match_key
                    else:
                        if not match_key > current_key:
                            continue
                        if best_key is None or match_key < best_key:
                            best_row, best_key = match_row, match_key

            slice_exhausted = len(seed_rows) < seed_limit
            cutoff = seed_keys[-1] if seed_keys else None
            cutoff_closes = bool(
                best_key is not None
                and cutoff is not None
                and (best_key >= cutoff if direction == "older" else best_key <= cutoff)
            )
            best_in_active_slice = bool(
                best_key is not None and slice_start <= best_key[0] < slice_end
            )
            if cutoff_closes or (
                slice_exhausted and best_row is not None and best_in_active_slice
            ):
                return best_row, None

            if side_rows_scanned >= scan_limit:
                return None, PAGE_DEPTH_EXCEEDED_CODE

            if not slice_exhausted:
                if not seed_rows:
                    return None, "cursor_stalled"
                cursor_start_time, cursor_order_token = seed_keys[-1]
                continue

            if direction == "older":
                if slice_start <= request_start:
                    return None, None
                slice_end = slice_start
                width = min(width * 2, _MAX_SLICE)
                active_width = next_coverage_width(slice_end - request_start)
                slice_start = max(request_start, slice_end - active_width)
            else:
                if slice_end >= request_end:
                    return None, None
                slice_start = slice_end
                width = min(width * 2, _MAX_SLICE)
                active_width = next_coverage_width(request_end - slice_start)
                slice_end = min(request_end, slice_start + active_width)
            cursor_start_time = None
            cursor_order_token = None

        if side_rows_scanned >= scan_limit:
            return None, PAGE_DEPTH_EXCEEDED_CODE
        return None, None

    remaining_seconds = max(deadline - monotonic(), 0.0)
    side_seconds = remaining_seconds / 2
    side_query_limit = max((max_query_count - query_count) // 2, 1)
    older, older_error = read_side(
        "older",
        side_deadline=min(deadline, monotonic() + side_seconds),
        side_query_limit=side_query_limit,
    )
    if older_error:
        return result(complete=False, error_code=older_error)
    newer, newer_error = read_side(
        "newer",
        side_deadline=deadline,
        # The older side retains its fixed half-budget so the newer side can
        # always start. Once it finishes, every unused statement is safely
        # available to the final side under the unchanged global ceiling.
        side_query_limit=max(max_query_count - query_count, 1),
    )
    if newer_error:
        return result(complete=False, error_code=newer_error)
    return result(complete=True, error_code=None)


__all__ = [
    "BoundedFilterNeighbors",
    "BoundedFilterPage",
    "FilterReadAttempt",
    "PAGE_DEPTH_EXCEEDED_CODE",
    "PAGE_DEPTH_EXCEEDED_MESSAGE",
    "MAX_NUMBERED_PAGE_WORK_ROWS",
    "bounded_numbered_page_depth_exceeded",
    "degraded_bounded_filter_page",
    "numbered_page_depth_exceeded",
    "read_bounded_filter_neighbors",
    "read_bounded_filter_page",
]

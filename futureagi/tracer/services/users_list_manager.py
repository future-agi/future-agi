"""Business logic for the Observe Users list and CSV export.

HTTP-free layer between the request boundary and the response: scope, the page
read, what a row shows beside it, and CSV. ``UsersView`` keeps only
(de)serialization and response building.

A page is one TrajectDB statement that applies every filter
(``session_user_view_helpers.UserPage``), so its rows, their order and the total
are exact. The metrics, attributes and evals a request asks for are then read
for the users of the page only. A read that fails or runs out of time raises:
an unfinished page is never shown as a complete one.
"""

import csv
import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog
from django.conf import settings

from tracer.selectors.user_activity_slice import (
    UserActivitySlice,
    read_user_activity_slice,
)
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.read_deadlines.list_cursor import ListCursor, ListCursorError
from tracer.services.trajectdb.errors import is_read_unavailable_error
from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
    MAX_PAGE_IDS,
    SPAN_DIMENSIONS,
    USER_COLUMNS,
    USER_EVAL_METRICS,
    RequestWindow,
    UnsupportedBoundedUserListQuery,
    UnsupportedFilterShapeError,
    UserPage,
    eval_config_lookup,
    filter_col_type,
    filter_column,
    is_time_filter,
    is_user_output_filter,
    metric_groups,
    read_rows,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader
from tracer.services.user_attribute_contract import unsupported_user_attribute_keys
from tracer.services.users_matching_walk import (
    USER_LIST_MATCHING_CURSOR_ORDER,
    USER_LIST_MATCHING_ORDERING,
    USER_LIST_MATCHING_PROVENANCE,
    read_matching_activity_page,
)
from tracer.utils.skill_files_read import (
    RESERVED_KEY_MESSAGE,
    reserved_keys,
    reserved_value_key,
    stored_file_attributes,
)

logger = structlog.get_logger(__name__)


# (header, source field) — column order is the frontend export contract.
USERS_EXPORT_COLUMNS = [
    ("User ID", "user_id"),
    ("User ID Type", "user_id_type"),
    ("User ID Hash", "user_id_hash"),
    ("First Active", "activated_at"),
    ("Last Active", "last_active"),
    ("No. of Traces", "num_traces"),
    ("No. of Sessions", "num_sessions"),
    ("Avg Session Duration (s)", "avg_session_duration"),
    ("Total Tokens", "total_tokens"),
    ("Total Cost ($)", "total_cost"),
    ("Avg Latency / Trace (ms)", "avg_trace_latency"),
    ("No. of LLM Calls", "num_llm_calls"),
    ("Guardrails Triggered", "num_guardrails_triggered"),
    ("Evals Pass Rate (%)", "bool_eval_pass_rate"),
    ("Input Tokens", "input_tokens"),
    ("Output Tokens", "output_tokens"),
    # Rows are per project + user (one EndUser each), so a user active in two
    # projects exports twice; the project names each row's scope.  Appended
    # so existing column positions stay stable.
    ("Project", "project_name"),
    ("Cost coverage", "cost_coverage.status"),
    ("Known cost subtotal ($)", "cost_coverage.known_subtotal"),
    ("Known cost fact count", "cost_coverage.known_fact_count"),
    ("Unknown cost fact count", "cost_coverage.unknown_fact_count"),
]


# CSV-injection guard: a cell starting with one of these executes as a formula
# in Excel/Sheets, so customer-controlled strings get a leading quote prefixed.
_CSV_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")

# Users CSV is a synchronous bounded page.
USER_EXPORT_PAGE_SIZE = 20
# Version 1 held a position in an order of its own.
USER_LIST_CURSOR_ORDER = "latest_activity_users_v2"
# Everything a cursor page reads, and everything a numbered or exported one does.
USER_LIST_CURSOR_WALL_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
USER_LIST_NUMBERED_CANDIDATE_WALL_MS = int(settings.USER_LIST_NUMBERED_CANDIDATE_WALL_MS)

_EXTRA_METRIC_FIELDS = frozenset(
    {
        "num_sessions",
        "avg_session_duration",
        "avg_trace_latency",
        "num_llm_calls",
        "num_guardrails_triggered",
        "num_active_days",
        "num_traces_with_errors",
    }
)
_EVAL_FIELDS = frozenset(USER_EVAL_METRICS)
# ``requested_columns`` was added after this endpoint had already published all
# built-in metrics, so an omitted projection keeps them and an empty list is the
# opt-out. Custom attributes have no finite list to default to.
_OMITTED_PROJECTION_FIELDS = _EXTRA_METRIC_FIELDS | _EVAL_FIELDS
# Metrics the page statement returns itself; the others have a read of their own.
_PAGE_METRICS = ("num_llm_calls", "num_guardrails_triggered", "num_traces_with_errors")


@dataclass(frozen=True)
class UserCursorRead:
    """One exact bounded Users page plus opaque transport state."""

    payload: dict[str, Any]
    window_start: datetime
    window_end: datetime
    checkpoint_order: tuple[Any, ...] | None
    seen_rows: int
    has_more: bool
    unseen_row_proven: bool


def _log_user_read_failure(event: str, exc: Exception, **context: object) -> None:
    """Log operational reads compactly and programming defects with a stack."""

    if is_read_unavailable_error(exc):
        logger.warning(event, error_type=type(exc).__name__, **context)
        return
    logger.exception(event, error_type=type(exc).__name__, **context)


def _is_native_filter(item: dict[str, Any]) -> bool:
    """A filter on the time, a column of the row, an eval, an annotation or a
    span dimension: anything but a custom attribute."""
    kind = filter_col_type(item)
    if kind == "SPAN_ATTRIBUTE":
        return False
    if kind in {"EVAL_METRIC", "ANNOTATION", "SKILL"}:
        return True
    property_id = str(item.get("property_id") or item.get("propertyId") or "")
    if property_id.startswith("custom_attribute:"):
        return False
    return (
        is_time_filter(item)
        or is_user_output_filter(item)
        or filter_column(item) in SPAN_DIMENSIONS
        or filter_column(item)
        in {"annotator", "has_annotation", "has_eval", "my_annotations"}
    )


class UsersListManager:
    """Owns the Observe Users list + CSV export business logic."""

    def __init__(
        self,
        *,
        organization_id: str,
        allowed_project_ids: list[str],
        project_id: str | None = None,
        search: str | None = None,
        filters: list[dict] | None = None,
        sort_params: list[dict] | None = None,
        requested_columns: list[str] | None = None,
        attribute_keys: list[str] | None = None,
        project_names: dict[str, str] | None = None,
        service: TrajectDbQueryService | None = None,
    ):
        self.organization_id = str(organization_id)
        self.project_id = str(project_id) if project_id else None
        self.search = search
        self.filters = filters or []
        self.sort_params = sort_params or []
        self._service = service or TrajectDbQueryService()
        requested = (
            _OMITTED_PROJECTION_FIELDS if requested_columns is None else requested_columns
        )
        self.requested_columns = frozenset(
            USER_COLUMNS.get(str(column), str(column)) for column in requested if column
        )
        filtered_keys = [
            filter_column(item)
            for item in self.filters
            if filter_column(item) and not _is_native_filter(item)
        ]
        # A filtered attribute is shown too, so a row says why it is there.
        self.attribute_keys = tuple(
            dict.fromkeys([*(str(key) for key in attribute_keys or () if key), *filtered_keys])
        )
        if unsupported := unsupported_user_attribute_keys(self.attribute_keys):
            raise ValueError(
                "Observe Users does not support payload attribute keys: "
                + ", ".join(unsupported)
            )
        # A filter on a container key also matches the evidence stored inside
        # it, so those exact keys are refused for filters.
        if reserved_keys(self.attribute_keys) or any(map(reserved_value_key, filtered_keys)):
            raise ValueError(RESERVED_KEY_MESSAGE)
        self.scoped_project_ids, self.empty_scope = self._resolve_scope(
            self.project_id, allowed_project_ids
        )
        # Display names for row labels, limited to this request's scope.
        # ``None`` (no names supplied) leaves rows unlabelled.
        self.project_names: dict[str, str] | None = (
            None
            if project_names is None
            else {
                str(one): name
                for one, name in project_names.items()
                if str(one) in set(self.scoped_project_ids)
            }
        )
        self._eval_configs = eval_config_lookup(self.scoped_project_ids)

    # -- scope ----------------------------------------------------------------------

    @staticmethod
    def _resolve_scope(
        project_id: str | None, allowed_project_ids: list[str]
    ) -> tuple[list[str], bool]:
        """Intersect the requested project with the caller's allowed projects.

        An out-of-scope project collapses to ``empty_scope`` — never an org-wide
        scan.
        """
        allowed = list(dict.fromkeys(str(one) for one in allowed_project_ids))
        if project_id:
            return ([project_id], False) if project_id in allowed else ([], True)
        return allowed, not allowed

    def _label_project_scope(self, rows: list[dict]) -> None:
        """Name the project each row belongs to.

        A Users row is a user within one project, so one ``user_id`` active in
        two projects is two rows. The names come from the request's own
        authorized projects; a row outside them gets ``None``.
        """
        if self.project_names is None:
            return
        for row in rows:
            project_id = row.get("project_id")
            row["project_name"] = (
                self.project_names.get(str(project_id)) if project_id else None
            )

    def _page(self, window: RequestWindow | None = None) -> UserPage:
        needs_evals = any(
            USER_COLUMNS.get(filter_column(item)) in _EVAL_FIELDS
            for item in [*self.filters, *self.sort_params]
        )
        try:
            return UserPage(
                organization_id=self.organization_id,
                project_ids=self.scoped_project_ids,
                search=self.search,
                filters=self.filters,
                sort_params=self.sort_params,
                window=window,
                eval_configs=self._eval_configs,
                eval_config_ids=(
                    self._eval_configs("")[0]
                    if needs_evals or self.requested_columns & _EVAL_FIELDS
                    else None
                ),
            )
        except UnsupportedFilterShapeError as exc:
            raise UnsupportedBoundedUserListQuery(str(exc)) from exc

    # -- rows ------------------------------------------------------------------------

    @staticmethod
    def _format_row(row: dict[str, Any]) -> dict[str, Any]:
        known = int(row["known_cost_fact_count"] or 0)
        unknown = int(row["unknown_cost_fact_count"] or 0)
        cost = float(row["total_cost"] or 0)

        def moment(value: datetime | None) -> str | None:
            return value.isoformat() if value is not None else None

        return {
            "user_id": row["user_id"],
            "total_cost": round(cost, 6),
            "total_tokens": int(row["total_tokens"] or 0),
            "input_tokens": int(row["input_tokens"] or 0),
            "output_tokens": int(row["output_tokens"] or 0),
            "num_traces": int(row["num_traces"] or 0),
            "num_sessions": 0,
            "avg_session_duration": 0,
            "avg_trace_latency": 0,
            **{name: int(row[name] or 0) for name in _PAGE_METRICS},
            "activated_at": moment(row["activated_at"]),
            "last_active": moment(row["last_active"]),
            "num_active_days": 0,
            "bool_eval_pass_rate": 0,
            "avg_output_float": 0,
            "project_id": row["project_id"],
            "user_id_type": row["user_id_type"] or None,
            "user_id_hash": row["user_id_hash"] or None,
            "end_user_id": row["end_user_id"],
            "cost_coverage": {
                "status": "complete"
                if unknown == 0
                else "partial"
                if known
                else "unknown",
                "known_subtotal": cost,
                "known_fact_count": known,
                "unknown_fact_count": unknown,
            },
        }

    def _rows(
        self, page: UserPage, found: list[dict[str, Any]], deadline: ReadDeadline
    ) -> list[dict[str, Any]]:
        """The rows as the list shows them, with what the request asked for."""
        rows = [self._format_row(row) for row in found]
        wanted = [
            name
            for name in self.requested_columns
            if name in _OMITTED_PROJECTION_FIELDS and name not in _PAGE_METRICS
        ]
        if not rows or not (wanted or self.attribute_keys):
            return rows
        by_id = {row["end_user_id"]: row for row in rows}
        reader = TrajectDbSpanReader(self._service.client, deadline=deadline)
        ids = list(by_id)
        for start in range(0, len(ids), MAX_PAGE_IDS):
            raw_ids = page.raw_ids(reader, ids[start : start + MAX_PAGE_IDS])
            self._add_metrics(page, by_id, raw_ids, wanted, deadline)
            if self.attribute_keys:
                self._add_attributes(page, by_id, raw_ids, deadline)
        return rows

    def _add_metrics(
        self,
        page: UserPage,
        by_id: dict[str, dict[str, Any]],
        raw_ids: list[str],
        wanted: list[str],
        deadline: ReadDeadline,
    ) -> None:
        if _EVAL_FIELDS & set(wanted):
            # No eval of the user is not a pass rate of zero.
            for row in by_id.values():
                row.update(dict.fromkeys(_EVAL_FIELDS))
        for group in metric_groups(wanted):
            for metrics in read_rows(
                self._service, page.page_metrics(group, raw_ids), deadline=deadline
            ):
                row = by_id.get(metrics.pop("end_user_id"))
                if row is None:
                    continue
                for name, value in metrics.items():
                    if name in _EVAL_FIELDS:
                        row[name] = round(value, 2) if value is not None else None
                    elif name in wanted:
                        row[name] = (
                            round(value or 0, 2) if name.startswith("avg_") else value or 0
                        )

    def _add_attributes(
        self,
        page: UserPage,
        by_id: dict[str, dict[str, Any]],
        raw_ids: list[str],
        deadline: ReadDeadline,
    ) -> None:
        """Every distinct value the user's spans have for a key: the value
        itself when there is one, a list of them otherwise. A key that is also
        a column of the row does not replace it."""
        values: dict[tuple[str, str], dict[str, Any]] = {}
        for found in read_rows(
            self._service,
            page.page_attributes(raw_ids, self.attribute_keys),
            deadline=deadline,
        ):
            key = str(found["key"])
            kept = self._served_value(key, found["value_json"])
            if kept is not None:
                canonical = self._canonical_value(kept)
                values.setdefault((found["end_user_id"], key), {})[canonical] = kept
        for (end_user_id, key), distinct in values.items():
            row = by_id.get(end_user_id)
            if row is not None and key not in row:
                ordered = [distinct[one] for one in sorted(distinct)]
                row[key] = ordered[0] if len(ordered) == 1 else ordered

    @staticmethod
    def _served_value(key: str, raw: str) -> Any:
        """One stored value as a row shows it, without skill-file evidence."""
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
        kept = stored_file_attributes({key: value})
        if key not in kept or kept[key] is None:
            return None
        value = kept[key]
        if isinstance(value, bool):
            return str(value).lower()
        if isinstance(value, float) and value.is_integer():
            return int(value)  # every stored number is a float
        if isinstance(value, (dict, list)):
            return json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
        return value

    @staticmethod
    def _canonical_value(value: Any) -> str:
        if isinstance(value, (int, float)):
            number = Decimal(str(value))
            return format(number.normalize(), "f") if number else "0"
        return str(value)

    # -- pages -------------------------------------------------------------------------

    def list_cursor_payload(
        self,
        *,
        page_size: int,
        cursor: ListCursor | None = None,
        page_wall: bool = True,
    ) -> UserCursorRead:
        """One exact page of the cursor order. ``page_wall=False`` (the export)
        may take as long as a numbered page."""
        if type(page_size) is not int or page_size <= 0:
            raise ValueError("user page size must be a positive integer")
        deadline = ReadDeadline.start(
            USER_LIST_CURSOR_WALL_MS if page_wall else USER_LIST_NUMBERED_CANDIDATE_WALL_MS
        )
        try:
            asked = RequestWindow.of(self.filters)
        except UnsupportedFilterShapeError as exc:
            raise UnsupportedBoundedUserListQuery(str(exc)) from exc
        window = asked
        if cursor is not None:
            # The first page fixed what "now" and "30 days ago" are.
            window = RequestWindow(cursor.window_start, cursor.window_end, asked.excluded)
        seen_before = cursor.seen_rows if cursor is not None else 0
        found = UserActivitySlice([], 0, False)
        marker: tuple[Any, ...] = (USER_LIST_CURSOR_ORDER,)
        suffix: tuple[Any, ...] = ()
        rows: list[dict[str, Any]] = []
        try:
            if not self.empty_scope and not window.empty:
                page = self._page(window)
                found, marker, suffix = self._read_cursor_slice(
                    page, page_size, cursor, deadline
                )
                rows = self._rows(page, found.rows, deadline)
        except (UnsupportedBoundedUserListQuery, ListCursorError):
            raise
        except UnsupportedFilterShapeError as exc:
            raise UnsupportedBoundedUserListQuery(str(exc)) from exc
        except Exception as exc:
            self._log_failure(exc)
            raise
        self._label_project_scope(rows)
        checkpoint = None
        if found.has_more:
            last = found.rows[-1]
            checkpoint = (*marker, last["ordered_at"], last["end_user_id"], *suffix)
        total = seen_before + found.remaining
        by_match = marker[0] == USER_LIST_MATCHING_CURSOR_ORDER
        payload = {
            "table": rows,
            "total_count": total,
            "total_pages": (total + page_size - 1) // page_size,
            "count_is_lower_bound": False,
            "has_more": found.has_more,
            "query_complete": True,
            "query_status": "complete",
            "query_exact": True,
            "query_provenance": (
                USER_LIST_MATCHING_PROVENANCE if by_match else "latest_users"
            ),
            "ordering_exact": True,
            "approximate_fields": [],
        }
        if by_match:
            payload["ordering"] = USER_LIST_MATCHING_ORDERING
        return UserCursorRead(
            payload=payload,
            window_start=window.start,
            window_end=window.end,
            checkpoint_order=checkpoint,
            seen_rows=seen_before + len(rows),
            has_more=found.has_more,
            unseen_row_proven=found.has_more,
        )

    def _read_cursor_slice(
        self,
        page: UserPage,
        page_size: int,
        cursor: ListCursor | None,
        deadline: ReadDeadline,
    ) -> tuple[UserActivitySlice, tuple[Any, ...], tuple[Any, ...]]:
        """The slice, and what its cursor has before and after the position."""
        order = tuple(cursor.order) if cursor is not None else None
        if order is None or order[:1] == (USER_LIST_MATCHING_CURSOR_ORDER,):
            matching = read_matching_activity_page(
                page,
                self._service,
                limit=page_size,
                cursor_order=order,
                deadline=deadline,
            )
            if matching is not None:
                found, fingerprint = matching
                return found, (USER_LIST_MATCHING_CURSOR_ORDER,), (fingerprint,)
        before = None
        if order is not None:
            if (
                len(order) != 3
                or order[0] != USER_LIST_CURSOR_ORDER
                or not isinstance(order[1], datetime)
            ):
                raise ListCursorError(
                    "invalid_cursor", "User ordering changed; restart pagination."
                )
            before = (order[1], str(order[2]))
        found = read_user_activity_slice(
            page, self._service, limit=page_size, before=before, deadline=deadline
        )
        return found, (USER_LIST_CURSOR_ORDER,), ()

    def list_payload(self, *, page_size: int, current_page: int) -> dict:
        """One numbered page, sorted or not, with exact totals."""
        rows: list[dict[str, Any]] = []
        count = 0
        deadline = ReadDeadline.start(USER_LIST_NUMBERED_CANDIDATE_WALL_MS)
        try:
            if not self.empty_scope:
                page = self._page()
                if not page.window.empty:
                    offset = max(0, current_page) * page_size
                    found = read_rows(
                        self._service,
                        page.page(limit=page_size, offset=offset),
                        deadline=deadline,
                    )
                    if found:
                        count = int(found[0]["total_count"])
                    elif offset:
                        # A page past the end has no row to carry the total.
                        first = read_rows(
                            self._service, page.page(limit=1), deadline=deadline
                        )
                        count = int(first[0]["total_count"]) if first else 0
                    rows = self._rows(page, found, deadline)
        except UnsupportedBoundedUserListQuery:
            # A shape this list refuses by contract, not a failed read: the
            # HTTP boundary answers it with a typed 422.
            raise
        except UnsupportedFilterShapeError as exc:
            raise UnsupportedBoundedUserListQuery(str(exc)) from exc
        except Exception as exc:
            self._log_failure(exc)
            raise
        self._label_project_scope(rows)
        return {
            "table": rows,
            "total_count": count,
            "total_pages": (count + page_size - 1) // page_size,
        }

    def matching_user_ids(
        self,
        *,
        limit: int,
        after: str | None = None,
        window: RequestWindow | None = None,
        deadline: ReadDeadline | None = None,
    ) -> list[str]:
        """The ids of the users this list has, in id order, from after
        ``after`` on. A shorter answer than ``limit`` is the last one."""
        if self.empty_scope:
            return []
        page = self._page(window)
        if page.window.empty:
            return []
        rows = read_rows(
            self._service, page.ids(limit=limit, after=after), deadline=deadline
        )
        return [str(row["end_user_id"]) for row in rows]

    def _log_failure(self, exc: Exception) -> None:
        # The HTTP boundary emits the sanitized retryable response.
        _log_user_read_failure(
            "users_list_read_failed",
            exc,
            organization_id=self.organization_id,
            project_id=self.project_id,
        )

    # -- CSV ------------------------------------------------------------------------------

    @classmethod
    def _format_export_cell(cls, value: Any):
        if value is None:
            return ""
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, str) and value.startswith(_CSV_FORMULA_TRIGGERS):
            return "'" + value
        return value

    def iter_export_csv(self, *, cursor_read: UserCursorRead) -> Iterator[str]:
        """Serialize one already-materialized bounded Users cursor page.

        The HTTP boundary completes the cursor read before constructing its
        streaming response.  A read timeout can therefore remain a typed 503
        instead of becoming a misleading HTTP 200 containing only a header and
        an in-band failure row.  This method performs no database reads.
        """
        buffer = io.StringIO()
        writer = csv.writer(buffer)

        def _drain() -> str:
            chunk = buffer.getvalue()
            buffer.seek(0)
            buffer.truncate()
            return chunk

        writer.writerow([header for header, _ in USERS_EXPORT_COLUMNS])
        yield _drain()

        payload = cursor_read.payload
        rows = list(payload.get("table") or ())

        for row in rows:
            coverage = row.get("cost_coverage")
            cells = []
            for _, field in USERS_EXPORT_COLUMNS:
                if field.startswith("cost_coverage."):
                    value = (
                        coverage[field.split(".", 1)[1]]
                        if coverage is not None
                        else None
                    )
                elif (
                    field == "total_cost"
                    and coverage is not None
                    and coverage["status"] != "complete"
                ):
                    # Keep the old complete-price column honest; the numeric
                    # compatibility subtotal has its own explicitly named cell.
                    value = None
                else:
                    value = row.get(field)
                cells.append(self._format_export_cell(value))
            writer.writerow(cells)
            yield _drain()

        if payload.get("has_more"):
            writer.writerow(
                [
                    f"# export truncated after {len(rows)} rows; "
                    "refine filters to export a complete bounded page"
                ]
            )
            yield _drain()


__all__ = [
    "USERS_EXPORT_COLUMNS",
    "USER_EXPORT_PAGE_SIZE",
    "UnsupportedBoundedUserListQuery",
    "UserCursorRead",
    "UsersListManager",
]

"""One cursor page of the session list, read in one statement.

The page is the exact ordered prefix of the whole window below the cursor, and
the count beside it is exact too. A page never comes back half read: a read
that runs out of time raises (``trajectdb.errors.is_read_budget_error``) and the
request answers with a retryable 503.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
    SessionPage,
    read_rows,
)


@dataclass(frozen=True)
class SessionCandidateSlicePage:
    """``rows`` in page order. ``remaining_count`` counts every session from
    the start of this page on, and ``has_more`` says some are not on it."""

    rows: list[dict[str, Any]]
    remaining_count: int
    has_more: bool


def read_candidate_slice_page(
    *,
    page: SessionPage,
    service: Any,
    deadline: ReadDeadline,
    query_timeout_ms: int,
    before_start_time: datetime | None = None,
    before_session_id: str | None = None,
) -> SessionCandidateSlicePage:
    """The next page below ``(before_start_time, before_session_id)``, or the
    page's own numbered page without them."""
    if (before_start_time is None) != (before_session_id is None):
        raise ValueError("a session cursor needs both a time and an id")
    before = None
    if before_start_time is not None and before_session_id is not None:
        before = (before_start_time, before_session_id)
    rows = read_rows(
        service, page.page(before=before), deadline=deadline, cap_ms=query_timeout_ms
    )
    remaining = int(rows[0]["total_count"]) if rows else 0
    return SessionCandidateSlicePage(rows, remaining, remaining > len(rows))


__all__ = ["SessionCandidateSlicePage", "read_candidate_slice_page"]

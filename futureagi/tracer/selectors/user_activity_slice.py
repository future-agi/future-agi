"""One page of the Users list, read in one statement.

Every filter is applied before the page is cut, so a page is exact and so is
the number of users that match. A page never comes back half read: a read that
runs out of time raises (``trajectdb.errors.is_read_budget_error``) and the
request answers with a retryable 503.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
    UserPage,
    read_rows,
)


@dataclass(frozen=True)
class UserActivitySlice:
    """``rows`` in page order. ``remaining`` counts every user from the start
    of this page on, and ``has_more`` says some are not on it."""

    rows: list[dict[str, Any]]
    remaining: int
    has_more: bool


def read_user_activity_slice(
    page: UserPage,
    service: Any,
    *,
    limit: int,
    before: tuple[datetime, str] | None = None,
    activity_leaf: int | None = None,
    deadline: ReadDeadline | None = None,
) -> UserActivitySlice:
    """The next ``limit`` users below ``before``, newest activity first."""
    rows = read_rows(
        service,
        page.page(limit=limit, before=before, activity_leaf=activity_leaf),
        deadline=deadline,
    )
    remaining = int(rows[0]["total_count"]) if rows else 0
    return UserActivitySlice(rows, remaining, remaining > len(rows))


__all__ = ["UserActivitySlice", "read_user_activity_slice"]

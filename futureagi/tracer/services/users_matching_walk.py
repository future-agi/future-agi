"""Filtered Users pages, by newest matching activity.

A cursor page with a positive filter on an attribute or a span dimension shows
the users in the order of their newest span that matches it, newest first, ties
by id. Membership and order come from one statement over the whole window, so a
page is exact and nothing is walked.

Cursor: ``(marker, time, id, filter)``. The time is that of the last row in the
page's own order and ``filter`` names the filter that gives the order
(``users_walk_witness``). A cursor that names no filter of the request is
refused instead of being read as another one's.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from tracer.selectors.user_activity_slice import (
    UserActivitySlice,
    read_user_activity_slice,
)
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.read_deadlines.list_cursor import ListCursorError
from tracer.services.users_walk_witness import ordering_filter

if TYPE_CHECKING:
    from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
        UserPage,
    )

# Versions 1 and 2 held the position of a walk over time slices.
USER_LIST_MATCHING_CURSOR_ORDER = "matching_activity_users_v3"
USER_LIST_MATCHING_ORDERING = "latest_matching_activity"
USER_LIST_MATCHING_PROVENANCE = "matching_activity"


def read_matching_activity_page(
    page: UserPage,
    service: Any,
    *,
    limit: int,
    cursor_order: tuple[Any, ...] | None,
    deadline: ReadDeadline | None,
) -> tuple[UserActivitySlice, str] | None:
    """The page and the fingerprint its cursor carries. None for a first page
    whose filters give no such order."""
    before = None
    bound = None
    if cursor_order is not None:
        if (
            len(cursor_order) != 4
            or cursor_order[0] != USER_LIST_MATCHING_CURSOR_ORDER
            or not isinstance(cursor_order[1], datetime)
        ):
            raise ListCursorError(
                "invalid_cursor", "User ordering changed; restart pagination."
            )
        before = (cursor_order[1], str(cursor_order[2]))
        bound = str(cursor_order[3])
    chosen = ordering_filter(page, bound)
    if chosen is None:
        if bound is None:
            return None
        raise ListCursorError(
            "invalid_cursor", "User ordering changed; restart pagination."
        )
    number, fingerprint = chosen
    found = read_user_activity_slice(
        page,
        service,
        limit=limit,
        before=before,
        activity_leaf=number,
        deadline=deadline,
    )
    return found, fingerprint


__all__ = [
    "USER_LIST_MATCHING_CURSOR_ORDER",
    "USER_LIST_MATCHING_ORDERING",
    "USER_LIST_MATCHING_PROVENANCE",
    "read_matching_activity_page",
]

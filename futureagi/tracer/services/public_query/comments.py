"""Read a project's comments for the public API (``.../comments/``).

Comments are the notes people leave on traces, spans and sessions in Observe
(``tracer.models.observe_comment.ObserveComment``). They are read from
Postgres: rows of the project and its organization that are not deleted, in
the half-open ``[from, to)`` window on ``created_at``, oldest first and then by
id, so the order is total. One target (a trace, span or session id) may narrow
the list to that target's comments. The continuation token is the shared
signed list cursor, bound to the caller, the project and the whole query, and
carrying the last row's ``(created_at, id)``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from django.db.models import Q

from tracer.services.public_query.scores import _keyset
from tracer.services.public_query.service import PublicPage, _iso, cursor_scope
from tracer.services.read_deadlines.list_cursor import (
    decode_list_cursor,
    encode_list_cursor,
)

CURSOR_RESOURCE = "public_comments"
DEFAULT_COMMENTS_LIMIT = 50
MAX_COMMENTS_LIMIT = 100

# The public field that names each kind of target.
TARGET_FIELDS = {"trace": "trace_id", "span": "span_id", "session": "session_id"}


def _user(user) -> dict[str, Any] | None:
    # Id and name only: a read-only key often feeds pipelines and warehouses,
    # and being mentioned must not hand them a person's email address.
    if user is None:
        return None
    return {"id": str(user.id), "name": user.name}


def comment_record(comment) -> dict[str, Any]:
    """The public shape of one comment."""
    record = {
        "id": str(comment.id),
        "target_type": comment.target_type,
        **dict.fromkeys(TARGET_FIELDS.values()),
        "body": comment.body,
        "author": _user(comment.author),
        "mentioned_users": [
            _user(user)
            for user in sorted(
                comment.mentioned_users.all(), key=lambda u: (u.name or "", u.email)
            )
        ],
        "created_at": _iso(comment.created_at),
    }
    field = TARGET_FIELDS.get(comment.target_type)
    if field is not None:
        record[field] = str(comment.target_id)
    return record


def list_comments(
    request,
    project,
    *,
    start_time: datetime,
    end_time: datetime,
    target_type: str | None = None,
    target_id: str | None = None,
    limit: int = DEFAULT_COMMENTS_LIMIT,
    cursor: str | None = None,
) -> PublicPage:
    from tracer.models.observe_comment import ObserveComment

    limit = max(1, min(int(limit), MAX_COMMENTS_LIMIT))
    scope = cursor_scope(request, project)
    cursor_query = {
        "project_id": str(project.id),
        "from": start_time,
        "to": end_time,
        "target_type": target_type,
        "target_id": target_id,
    }
    rows = ObserveComment.no_workspace_objects.filter(
        project_id=project.id,
        organization_id=project.organization_id,
        deleted=False,
        created_at__gte=start_time,
        created_at__lt=end_time,
    )
    if target_type:
        rows = rows.filter(target_type=target_type, target_id=target_id)

    seen_rows = 0
    if cursor:
        state = decode_list_cursor(
            cursor,
            resource=CURSOR_RESOURCE,
            scope=scope,
            query=cursor_query,
            page_size=limit,
        )
        after_at, after_id = _keyset(tuple(state.order))
        seen_rows = state.seen_rows
        rows = rows.filter(
            Q(created_at__gt=after_at) | Q(created_at=after_at, id__gt=after_id)
        )

    page = list(
        rows.select_related("author")
        .prefetch_related("mentioned_users")
        .order_by("created_at", "id")[: limit + 1]
    )
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = encode_list_cursor(
            resource=CURSOR_RESOURCE,
            scope=scope,
            query=cursor_query,
            page_size=limit,
            window_start=start_time,
            window_end=end_time,
            order=(last.created_at, str(last.id)),
            seen_rows=seen_rows + len(page),
        )
    return PublicPage(
        data=[comment_record(comment) for comment in page],
        next_cursor=next_cursor,
        has_more=has_more,
    )

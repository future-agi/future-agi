"""Read a project's annotation queues and their items for the public API.

Queues are the project's own live queues (``AnnotationQueue.project``); items
are a queue's live trace, span and session items of that project
(``QueueItem.project``). Both are read from Postgres, oldest first and then by
id, with the shared signed list cursor bound to the caller, the project and the
whole query.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, cast

from django.db.models import Count, Q

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import QueueItemSourceType, QueueItemStatus
from tracer.services.read_deadlines.list_cursor import (
    ListCursorError,
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.public_query.service import PublicPage, _iso, cursor_scope

QUEUE_CURSOR_RESOURCE = "public_annotation_queues"
ITEM_CURSOR_RESOURCE = "public_annotation_queue_items"
# The cursor codec wants a window; these lists have none, so it is fixed.
_WINDOW_START = datetime(2000, 1, 1, tzinfo=UTC)
_WINDOW_END = datetime(2100, 1, 1, tzinfo=UTC)

# Public object type -> (queue source_type, QueueItem id column).
OBJECT_TYPES = {
    "trace": (QueueItemSourceType.TRACE.value, "trace_id"),
    "span": (QueueItemSourceType.OBSERVATION_SPAN.value, "observation_span_id"),
    "session": (QueueItemSourceType.TRACE_SESSION.value, "trace_session_id"),
}
_TYPE_OF_SOURCE = {source: name for name, (source, _) in OBJECT_TYPES.items()}


def project_queue(project, queue_id) -> AnnotationQueue | None:
    """The live queue of this project, or None for anything else."""
    return AnnotationQueue.no_workspace_objects.filter(
        pk=queue_id,
        project_id=project.pk,
        organization_id=project.organization_id,
        deleted=False,
    ).first()


def _keyset(order: tuple) -> tuple[datetime, uuid.UUID]:
    if len(order) != 2 or not isinstance(order[0], datetime):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    try:
        return order[0], uuid.UUID(str(order[1]))
    except ValueError as exc:
        raise ListCursorError(
            "invalid_cursor", "The continuation cursor is invalid."
        ) from exc


def _page(request, project, rows, *, resource, query, limit, cursor, render):
    scope = cursor_scope(request, project)
    seen_rows = 0
    if cursor:
        state = decode_list_cursor(
            cursor, resource=resource, scope=scope, query=query, page_size=limit
        )
        after_at, after_id = _keyset(tuple(state.order))
        seen_rows = state.seen_rows
        rows = rows.filter(
            Q(created_at__gt=after_at) | Q(created_at=after_at, id__gt=after_id)
        )
    page = list(rows.order_by("created_at", "id")[: limit + 1])
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = encode_list_cursor(
            resource=resource,
            scope=scope,
            query=query,
            page_size=limit,
            window_start=_WINDOW_START,
            window_end=_WINDOW_END,
            order=(last.created_at, str(last.id)),
            seen_rows=seen_rows + len(page),
        )
    return PublicPage(
        data=[render(row) for row in page], next_cursor=next_cursor, has_more=has_more
    )


def _queue_record(queue: AnnotationQueue) -> dict[str, Any]:
    return {
        "id": str(queue.id),
        "name": queue.name,
        "description": queue.description,
        "status": queue.status,
        "item_counts": {
            status.value: getattr(queue, f"count_{status.value}")
            for status in QueueItemStatus
        },
        "created_at": _iso(queue.created_at),
    }


def list_queues(request, project, *, limit: int, cursor: str | None) -> PublicPage:
    live = Q(items__deleted=False)
    rows = AnnotationQueue.no_workspace_objects.filter(
        project_id=project.pk,
        organization_id=project.organization_id,
        deleted=False,
    ).annotate(
        **{
            f"count_{status.value}": Count(
                "items", filter=live & Q(items__status=status.value)
            )
            for status in QueueItemStatus
        }
    )
    return cast(
        PublicPage,
        _page(
            request,
            project,
            rows,
            resource=QUEUE_CURSOR_RESOURCE,
            query={"project_id": str(project.pk)},
            limit=limit,
            cursor=cursor,
            render=_queue_record,
        ),
    )


def _item_record(item: QueueItem) -> dict[str, Any]:
    object_type = _TYPE_OF_SOURCE[item.source_type]
    column = OBJECT_TYPES[object_type][1]
    return {
        "id": str(item.id),
        "object_type": object_type,
        "object_id": str(getattr(item, column)),
        "status": item.status,
        "created_at": _iso(item.created_at),
    }


def project_items(project, queue: AnnotationQueue):
    """The queue's live trace, span and session items of this project."""
    return QueueItem.no_workspace_objects.filter(
        queue_id=queue.pk,
        project_id=project.pk,
        organization_id=project.organization_id,
        deleted=False,
    ).filter(
        Q(source_type=OBJECT_TYPES["trace"][0], trace_id__isnull=False)
        | Q(source_type=OBJECT_TYPES["span"][0], observation_span_id__isnull=False)
        | Q(source_type=OBJECT_TYPES["session"][0], trace_session_id__isnull=False)
    )


def list_items(
    request,
    project,
    queue: AnnotationQueue,
    *,
    status: str | None,
    limit: int,
    cursor: str | None,
) -> PublicPage:
    rows = project_items(project, queue)
    if status:
        rows = rows.filter(status=status)
    return cast(
        PublicPage,
        _page(
            request,
            project,
            rows,
            resource=ITEM_CURSOR_RESOURCE,
            query={
                "project_id": str(project.pk),
                "queue_id": str(queue.pk),
                "status": status,
            },
            limit=limit,
            cursor=cursor,
            render=_item_record,
        ),
    )

"""List the projects an API key can read (``GET .../public/v1/projects/``).

The set is whatever ``visible_projects`` returns, and the per-project routes
resolve their project from the same helper, so the list and those routes can
not disagree. Only id, name, trace type and creation time leave the server.
The continuation token is the shared signed list cursor, bound to the caller
and the page size, carrying the last row's ``(created_at, id)``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from django.db.models import Q

from tracer.models.project import Project
from tracer.services.public_query.service import PublicPage, _iso
from tracer.services.read_deadlines.list_cursor import (
    ListCursorError,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
)

CURSOR_RESOURCE = "public_projects"
DEFAULT_PROJECTS_LIMIT = 50
MAX_PROJECTS_LIMIT = 100

# The shared cursor carries a time window; a project list has none.
_WINDOW_START = datetime(1970, 1, 1, tzinfo=UTC)
_WINDOW_END = datetime(9999, 1, 1, tzinfo=UTC)


def visible_projects(request, project_scope_q: Q):
    """Projects of the caller's organization that the caller's key may read.

    ``project_scope_q`` is the workspace scope the public routes use. Managers
    leave out simulation projects; deleted projects are left out here.
    """
    organization = getattr(request, "organization", None) or getattr(
        request.user, "organization", None
    )
    if organization is None:
        return Project.objects.none()
    return Project.objects.filter(
        project_scope_q, organization=organization, deleted=False
    )


def _scope(request) -> dict:
    scope = cursor_scope_for_request(request, project_ids=[])
    api_key = getattr(request, "org_api_key", None)
    scope["api_key_id"] = str(api_key.pk) if api_key is not None else None
    return scope


def _keyset(order: tuple) -> tuple[datetime, uuid.UUID]:
    if len(order) != 2 or not isinstance(order[0], datetime):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    try:
        return order[0], uuid.UUID(str(order[1]))
    except ValueError as exc:
        raise ListCursorError(
            "invalid_cursor", "The continuation cursor is invalid."
        ) from exc


def _record(project: Project) -> dict:
    return {
        "id": str(project.id),
        "name": project.name,
        "trace_type": project.trace_type,
        "created_at": _iso(project.created_at),
    }


def list_projects(
    request,
    projects,
    *,
    limit: int = DEFAULT_PROJECTS_LIMIT,
    cursor: str | None = None,
) -> PublicPage:
    limit = max(1, min(int(limit), MAX_PROJECTS_LIMIT))
    scope = _scope(request)
    cursor_query: dict = {}
    seen_rows = 0
    rows = projects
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
        rows.only("id", "name", "trace_type", "created_at").order_by(
            "created_at", "id"
        )[: limit + 1]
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
            window_start=_WINDOW_START,
            window_end=_WINDOW_END,
            order=(last.created_at, str(last.id)),
            seen_rows=seen_rows + len(page),
        )
    return PublicPage(
        data=[_record(project) for project in page],
        next_cursor=next_cursor,
        has_more=has_more,
    )

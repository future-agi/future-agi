import structlog

logger = structlog.get_logger(__name__)


def _get_navigation_query_data(request, query_data=None):
    if query_data is not None:
        return query_data

    from tracer.serializers.trace_session import TraceSessionRetrieveQuerySerializer

    serializer = TraceSessionRetrieveQuerySerializer(data=request.query_params)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _list_context_navigation(
    request, current_project_id, current_session_id, context, service, deadline
):
    """Opt-in list adjacency; invalid/unsupported context never uses legacy rows."""
    from tracer.models.project import ProjectSourceChoices
    from tracer.serializers.trace_session import SessionNavigationContextSerializer
    from tracer.services.read_deadlines.list_cursor import cursor_scope_for_request
    from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
        SessionPage,
        filter_column,
        filter_config,
        is_time_filter,
    )
    from tracer.views.trace_session import (
        _bounded_session_list_postgres_reads,
        _project_queryset_for_request,
    )

    serializer = SessionNavigationContextSerializer(data=context)
    serializer.is_valid(raise_exception=True)
    context = serializer.validated_data
    scope = cursor_scope_for_request(request, project_ids=[])
    if (
        not scope["organization_id"]
        or str(context["workspace_id"]) != scope["workspace_id"]
    ):
        raise ValueError("Session navigation workspace changed")
    project_id = str(context["project_id"]) if context["project_id"] else None
    with _bounded_session_list_postgres_reads(deadline):
        projects = _project_queryset_for_request(request).exclude(
            source=ProjectSourceChoices.SIMULATOR.value
        )
        projects = (
            projects.filter(id=project_id)
            if project_id
            else projects.filter(trace_type__in=("observe", "experiment"))
        )
        project_ids = [str(value) for value in projects.values_list("id", flat=True)]
    if str(current_project_id) not in project_ids or (
        project_id and project_id != str(current_project_id)
    ):
        return None

    if not any(
        is_time_filter(item) and filter_config(item).get("filter_op") == "between"
        for item in context["filters"]
    ):
        raise ValueError("Session navigation requires the originating date range")
    # Validate the originating sort before even the canonical-ID lookup.
    if not all(
        SessionPage.is_sortable_column(filter_column(item))
        for item in context["sort_params"]
    ):
        raise ValueError("Session navigation has an unknown sort")
    return _relational_list_context_navigation(
        request, current_session_id, context, service, deadline, project_ids
    )


def _relational_list_context_navigation(
    request,
    current_session_id,
    context,
    service,
    deadline,
    project_ids,
):
    import json

    from tracer.serializers.trace_session import TraceSessionListQuerySerializer
    from tracer.services.read_deadlines.list_cursor import (
        list_cursor_boundary_fingerprint,
        normalize_filter_conjunction,
    )
    from tracer.services.filter_principal_context import (
        bind_request_my_annotations_principal,
    )
    from tracer.views.trace_session import (
        SessionPageSelection,
        TraceSessionView,
        _bounded_session_list_postgres_reads,
        _resolve_session_ids_to_canonical,
        _session_page_depth_exceeded,
    )

    project_id = str(context["project_id"]) if context["project_id"] else None
    public_query = {
        "filters": json.dumps(context["filters"]),
        "sort_params": json.dumps(context["sort_params"]),
        "cursor_mode": context["cursor_mode"],
    }
    if project_id:
        public_query["project_id"] = project_id
    if context.get("user_id"):
        public_query["user_id"] = context["user_id"]

    def validate_query(raw):
        serializer = TraceSessionListQuerySerializer(data=raw)
        serializer.is_valid(raise_exception=True)
        query = serializer.validated_data
        # Position is a hint, never a second independent filter/scope payload.
        if (
            str(query.get("project_id") or "") != str(project_id or "")
            or query.get("user_id") != context.get("user_id")
            or query["cursor_mode"] != context["cursor_mode"]
            or query["sort_params"] != context["sort_params"]
            or normalize_filter_conjunction(query["filters"])
            != normalize_filter_conjunction(context["filters"])
            or "bookmarked" in query
        ):
            raise ValueError("Session navigation page context changed")
        query["filters"] = bind_request_my_annotations_principal(
            request, query["filters"]
        )
        if _session_page_depth_exceeded(query):
            raise ValueError("Session navigation page depth exceeded")
        return query

    origin = validate_query(context.get("page_request", public_query))
    previous = context.get("previous_page_request")
    previous = validate_query(previous) if previous is not None else None
    view = TraceSessionView()
    current_session_id = _resolve_session_ids_to_canonical(
        service,
        [str(current_session_id)],
        deadline=deadline,
    ).get(str(current_session_id), str(current_session_id))

    def read(query):
        deadline.remaining_ms()
        with _bounded_session_list_postgres_reads(deadline):
            page = view._select_session_page(
                request,
                project_id,
                None,
                service,
                query,
                org_project_ids=None if project_id else project_ids,
                read_deadline=deadline,
            )
        if not isinstance(page, SessionPageSelection):
            raise ValueError("Session navigation page unavailable")
        return page

    # Order, scope and membership are those of the same list reader.
    page = read(origin)
    newer = None
    if origin.get("cursor"):
        if previous is not None:
            prior = read(previous)
            prior_cursor = prior.cursor(prior.candidate_total_count)[1]
            if not prior_cursor or list_cursor_boundary_fingerprint(
                prior_cursor
            ) != list_cursor_boundary_fingerprint(origin["cursor"]):
                raise ValueError("Session navigation previous page changed")
            if not prior.page_candidates:
                raise ValueError("Session navigation predecessor lacks a row boundary")
            newer = str(prior.page_candidates[-1]["session_id"])
        else:
            # Never claim previous=None merely because a client omitted the
            # predecessor. Reconstruct it through the normal exact forward path.
            origin = {k: v for k, v in origin.items() if k != "cursor"}
            origin["page_number"] = 0
            page = read(origin)
    elif origin["page_number"]:
        prior = read(dict(origin, page_number=origin["page_number"] - 1))
        newer = (
            str(prior.page_candidates[-1]["session_id"])
            if prior.page_candidates
            else None
        )

    query, found, seen_cursors = origin, False, set()
    while True:
        for row in page.page_candidates:
            identity = str(row["session_id"])
            if found:
                return identity, newer
            if identity == str(current_session_id):
                found = True
            else:
                newer = identity
        _, token, _ = page.cursor(page.candidate_total_count)
        if not page.has_more:
            if found:
                return None, newer
            # The target may now lie before the originating page (including
            # repeated Previous clicks). Re-read from the head once.
            if origin.get("cursor") or origin["page_number"]:
                origin = {k: v for k, v in origin.items() if k != "cursor"}
                origin["page_number"] = 0
                query, page, newer = origin, read(origin), None
                seen_cursors.clear()
                continue
            return None
        if token:
            boundary = list_cursor_boundary_fingerprint(token)
            if boundary in seen_cursors:
                raise ValueError("Session navigation cursor did not progress")
            seen_cursors.add(boundary)
            query = dict(query, cursor=token, page_number=0)
        else:
            query = dict(query, page_number=query["page_number"] + 1)
        page = read(query)


# Neighbours are a convenience: the page never waits longer for them.
NAVIGATION_SCAN_CAP_MS = 3_000


def _read_session_navigation(
    request,
    project_id,
    current_session_id,
    query_data=None,
    *,
    deadline=None,
):
    """``(next_session_id, previous_session_id)`` in the order of the list, or
    ``None`` when they are not known: a failed read, or a session the list with
    these filters does not have."""
    from tracer.services.read_deadlines import ReadDeadline
    from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
        read_rows,
    )
    from tracer.services.trajectdb.query_service import TrajectDbQueryService
    from tracer.views.trace_session import (
        _resolve_session_ids_to_canonical,
        _session_page,
    )

    try:
        service = TrajectDbQueryService()
        deadline = deadline or ReadDeadline.start(NAVIGATION_SCAN_CAP_MS)
        query_data = _get_navigation_query_data(request, query_data)
        if "navigation_context" in query_data:
            context = query_data["navigation_context"]
            if query_data.get("user_id") and (
                not isinstance(context, dict)
                or context.get("user_id") != query_data["user_id"]
            ):
                raise ValueError("Session navigation user context changed")
            return _list_context_navigation(
                request, project_id, current_session_id, context, service, deadline
            )
        filters = list(query_data.get("filters") or [])
        user_id = query_data.get("user_id")
        if user_id:
            from tracer.services.trajectdb.end_user_dict_reader import (
                resolve_end_user_ids_by_user_id,
            )
            from tracer.services.trajectdb.span_reader import USER_REMAP, get_reader

            end_user_ids = resolve_end_user_ids_by_user_id(
                user_id,
                project_id=project_id,
                timeout_ms=deadline.remaining_ms(NAVIGATION_SCAN_CAP_MS),
            )
            if not end_user_ids:
                return None
            # As in the list: a merged user is known by the surviving id only.
            with get_reader(deadline) as reader:
                reader.timeout_ms = deadline.remaining_ms(NAVIGATION_SCAN_CAP_MS)
                survivors = reader.remap_groups(USER_REMAP, end_user_ids)
            end_user_ids = list(
                dict.fromkeys(survivors.get(one, one) for one in end_user_ids)
            )
            filters.append(
                {
                    "column_id": "end_user_id",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": end_user_ids,
                    },
                }
            )

        page = _session_page(
            [str(project_id)],
            filters,
            sort_params=query_data.get("sort_params") or [],
        )
        if page.window.empty:
            return None
        asked = str(current_session_id)
        surviving = _resolve_session_ids_to_canonical(
            service, [asked], deadline=deadline
        ).get(asked, asked)
        rows = read_rows(
            service,
            page.neighbours(surviving),
            deadline=deadline,
            cap_ms=NAVIGATION_SCAN_CAP_MS,
        )
        if not rows:
            return None
        return rows[0]["next_id"] or None, rows[0]["previous_id"] or None

    except Exception:
        logger.exception(
            "session_navigation_failed",
            project_id=str(project_id),
        )
        return None


def get_session_navigation(
    request,
    project_id,
    current_session_id,
    query_data=None,
    *,
    deadline=None,
):
    """
    Get previous and next session IDs based on the same ordering as list_sessions.

    Args:
        request: The request object
        project_id: The project ID
        current_session_id: The current session ID

    Returns ``(None, None)`` when they could not be read; callers render the
    page without prev/next arrows in that case.
    """
    found = _read_session_navigation(
        request, project_id, current_session_id, query_data, deadline=deadline
    )
    return found if found is not None else (None, None)

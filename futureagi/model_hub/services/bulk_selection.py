"""Filter-based bulk selection resolvers for annotation queue add-items.

These functions mirror the filter application pipeline of the corresponding
list views (e.g. ``tracer.views.trace.list_traces_of_session`` for traces)
and return the matching row IDs capped at ``cap``, with the deselected-rows
set subtracted. They are the server-side equivalent of "Select all N matching
this filter" in the UI.

Do not add presentation/column logic here — this module returns IDs only.

Scope in this module:

- ``resolve_filtered_trace_ids`` — Phase 1. Mirrors
  ``list_traces_of_session`` filter semantics for ``source_type="trace"``.

Resolvers cover ``trace`` (+voice), ``observation_span``, ``trace_session``,
and ``call_execution``.

Traces, voice calls, spans and sessions are read from TrajectDB only, by the
builder of the grid they come from, so a filter means the same in both. A filter
that a grid cannot state is refused, never left out. When the payload sends no
time bound, an all-history window is used (``_all_history_time_filter``) instead
of the grid's last 30 days. A failed read is raised; it never looks like an empty
selection. Session score-label filters are applied in Postgres, on ``Score``, and
``call_execution`` resolves from the ``simulate`` tables there.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID

import structlog
from django.conf import settings
from django.db.models import Q

from model_hub.models.score import Score
from simulate.models.test_execution import CallExecution
from simulate.utils.persona_filtering import (
    UnsupportedPersonaFilter,
    apply_persona_filter,
    is_persona_filter_column,
)
from tracer.models.project import Project, ProjectSourceChoices
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.read_deadlines.list_cursor import ListCursor, frozen_window_filter
from tracer.services.trajectdb import TrajectDbQueryService, is_read_budget_error
from tracer.services.user_filter_capabilities import is_native_user_id_filter
from tracer.utils.filters import (
    apply_created_at_filters,
    normalize_filter_item,
)
from tracer.utils.helper import (
    get_annotation_labels_for_project,
    get_session_annotation_labels_for_project,
)

logger = structlog.get_logger(__name__)


@dataclass
class ResolveResult:
    """Result of a filter-based ID resolution."""

    ids: list[UUID | str]
    total_matching: int
    truncated: bool
    continuation: ListCursor | None = None


_USER_SCOPED_COLUMN_IDS = {"my_annotations", "annotator"}


class BulkSelectionReadIncomplete(RuntimeError):
    """The list could not be read far enough to know the whole selection."""


class BulkSelectionAmbiguousIdentity(RuntimeError):
    """A bare queue-item ID maps to multiple matching physical entities."""


# -- reading a list in its own order --------------------------------------------

# A list is read this many rows at a time until the selection is known.
_READ_ROWS = 2_000
_MICROSECOND = timedelta(microseconds=1)
# Sorts after every id: a cursor with it goes on at the start of its microsecond.
_AFTER_EVERY_ID = "\U0010ffff"


class _Match(NamedTuple):
    """A row of the list and its place in it: its start, then its id (and, for a
    span, its trace and project)."""

    id: str
    place: tuple[Any, ...]


class _Listed(NamedTuple):
    """The next rows of a list, and whether there are more below them.

    ``resume`` is the place to go on from when the read was cut short: every row
    above it is in ``rows``, or was before.
    """

    rows: list[_Match]
    has_more: bool
    resume: tuple[Any, ...] | None = None


def _select(
    read: Callable[[tuple[Any, ...] | None, ReadDeadline], _Listed],
    *,
    kind: str,
    project_id,
    window: tuple[datetime, datetime],
    cap: int,
    exclude_ids: Iterable,
    cursor: ListCursor | None,
    resumable: bool,
    deadline: ReadDeadline | None,
    keep: Callable[[list[str]], list[str]] | None = None,
) -> ResolveResult:
    """Read the list until ``cap`` ids and one more are selected, or to its end.

    ``read`` returns the rows below a place. ``keep`` narrows the ids by what the
    list itself cannot state. A resumable selection that runs out of time after
    some rows returns those with a cursor; any other one is refused.
    """
    excluded = {str(value) for value in exclude_ids}
    if (
        not 1 <= cap <= settings.BULK_SELECTION_MAX_CAP
        or len(excluded) > settings.BULK_SELECTION_MAX_EXCLUDE_COUNT
    ):
        raise BulkSelectionReadIncomplete("selection_prefix_too_large")
    deadline = deadline or ReadDeadline.start(settings.BULK_SELECTION_DEADLINE_MS)
    begun = place = tuple(cursor.order) if cursor is not None else None
    selected: list[_Match] = []
    listed_ids: set[str] = set()
    more, cut_short = True, False
    while more and not cut_short and len(selected) <= cap:
        try:
            listed = read(place, deadline)
            wanted = [row for row in listed.rows if row.id not in excluded]
            if keep is not None:
                kept = set(keep([row.id for row in wanted]))
                wanted = [row for row in wanted if row.id in kept]
        except Exception as exc:
            stopped = isinstance(exc, BulkSelectionReadIncomplete) or (
                is_read_budget_error(exc)
            )
            if resumable and stopped and place != begun:
                cut_short = True
                break
            # A breadcrumb for alerting; whoever answers the request logs the error.
            logger.warning(
                "bulk_selection_read_failed",
                source_type=kind,
                project_id=str(project_id),
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise
        for row in listed.rows:
            if row.id in listed_ids:
                # A queue item stores the bare id, so two rows with one id would
                # make its target ambiguous.
                raise BulkSelectionAmbiguousIdentity(f"ambiguous_{kind}_identity")
            listed_ids.add(row.id)
        selected.extend(wanted)
        if listed.rows:
            place = listed.rows[-1].place
        if listed.resume is not None:
            place, cut_short = listed.resume, True
        more = listed.has_more
    overflow = len(selected) > cap
    published = selected[:cap]
    if cut_short and not overflow and not resumable:
        raise BulkSelectionReadIncomplete("scan_budget_exceeded")

    ids: list[UUID | str] = [row.id for row in published]
    seen_rows = len(ids) + (cursor.seen_rows if resumable and cursor else 0)
    continuation = None
    if resumable and (overflow or cut_short):
        # Past an overflow the first row left out is read again.
        order = published[-1].place if overflow else place
        assert order is not None
        continuation = ListCursor(
            window_start=cursor.window_start if cursor else window[0],
            window_end=cursor.window_end if cursor else window[1],
            order=order,
            seen_rows=seen_rows,
        )
    logger.info(
        "bulk_selection_resolved",
        source_type=kind,
        project_id=str(project_id),
        exclude_count=len(excluded),
        returned=len(ids),
        truncated=overflow or cut_short,
    )
    return ResolveResult(
        ids=ids,
        total_matching=seen_rows + int(overflow),
        truncated=overflow or cut_short,
        continuation=continuation,
    )


def _view_list_reader(builder, *, id_field: str, token_fields: tuple[str, ...]):
    """``read`` of ``_select`` for a trace, voice or span grid."""
    from tracer.selectors.trace_filter_reads import (
        MAX_NUMBERED_PAGE_WORK_ROWS,
        read_bounded_filter_page,
    )

    # Only the ids are used, so a row is read without the rest of its fields.
    builder.FIELDS = ("name", "version_ns")
    service = TrajectDbQueryService()

    def read(place: tuple[Any, ...] | None, deadline: ReadDeadline) -> _Listed:
        token = None if place is None else tuple(place[1:])
        page = read_bounded_filter_page(
            builder=builder,
            analytics=service,
            filters=builder.filters,
            key_field=id_field,
            page_number=0,
            page_size=max(1, min(_READ_ROWS, MAX_NUMBERED_PAGE_WORK_ROWS // 2)),
            deadline_ms=deadline.remaining_ms(floor_ms=1),
            cursor_start_time=None if place is None else place[0],
            cursor_order_token=token,
            include_incomplete_rows=True,
            bounded_continuation=True,
        )
        rows = [
            _Match(
                str(row[id_field]),
                (row["start_time"], *(str(row[name]) for name in token_fields)),
            )
            for row in page.rows
        ]
        if page.complete:
            return _Listed(rows, page.has_more)
        if page.continuation_slice_end is None:
            raise BulkSelectionReadIncomplete(page.error_code or "scan_budget_exceeded")
        # Everything that starts at this time or later is read.
        resume = (page.continuation_slice_end - _MICROSECOND, _AFTER_EVERY_ID)
        return _Listed(rows, True, resume)

    return read


def _session_list_reader(page):
    """``read`` of ``_select`` for the session grid."""
    from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
        read_rows,
    )

    service = TrajectDbQueryService()

    def read(place: tuple[Any, ...] | None, deadline: ReadDeadline) -> _Listed:
        before = None if place is None else (place[0], str(place[1]))
        rows = read_rows(
            service, page.page(before=before, limit=_READ_ROWS + 1), deadline=deadline
        )
        found = [
            _Match(str(row["session_id"]), (row["session_start"], str(row["session_id"])))
            for row in rows
        ]
        return _Listed(found[:_READ_ROWS], len(found) > _READ_ROWS)

    return read


def _windowed(filters: list[dict], cursor: ListCursor | None) -> list[dict]:
    """``filters`` in the window of the cursor, or over all history when they set
    no time themselves."""
    if cursor is not None:
        return [*filters, frozen_window_filter(cursor)]
    if _has_explicit_time_filter(filters):
        return list(filters)
    return [*filters, _all_history_time_filter()]


def _eval_config_ids(project_id, filters: list[dict]) -> list[str]:
    """The project's eval configs, when a filter asks whether a row has evals."""
    if not any(_filter_column_id(item) == "has_eval" for item in filters):
        return []
    from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
        eval_config_lookup,
    )

    return eval_config_lookup([str(project_id)])("")[0]


# -- filters -----------------------------------------------------------------------


def _filter_column_id(filter_item: dict) -> str:
    return normalize_filter_item(filter_item)["column_id"] or ""


def _filter_config(filter_item: dict) -> dict:
    return normalize_filter_item(filter_item)["filter_config"]


def _has_explicit_time_filter(filters: list[dict] | None) -> bool:
    """Return True only when the saved filter payload includes a real time bound.

    The list builders need a time range and default to the last 30 days
    when the UI did not send one. That is correct for interactive lists,
    but automation rules should not inherit an implicit time window: first run
    means all matching source rows, and later runs rely on QueueItem duplicate
    checks for the delta.
    """
    for filter_item in filters or []:
        column_id = _filter_column_id(filter_item)
        if column_id not in {"created_at", "start_time"}:
            continue
        config = _filter_config(filter_item)
        filter_type = config.get("filter_type")
        if filter_type not in {"datetime", "date"}:
            continue
        value = config.get("filter_value")
        if value not in (None, "", []):
            return True
    return False


def _validate_user_scoped_filters(filters, user):
    """Raise ValueError when filters reference user-scoped columns but no user is provided."""
    if user is not None:
        return
    for f in filters or []:
        col = _filter_column_id(f)
        if col in _USER_SCOPED_COLUMN_IDS:
            raise ValueError(
                f"Filter references user-scoped column {col!r} but user is None"
            )


def _project_matches_workspace(project, workspace):
    if workspace is None:
        return True
    project_workspace_id = getattr(project, "workspace_id", None)
    if project_workspace_id == getattr(workspace, "id", None):
        return True
    return project_workspace_id is None and getattr(workspace, "is_default", False)


def resolve_filtered_trace_ids(
    *,
    project_id,
    filters: list[dict],
    exclude_ids: Iterable | None = None,
    organization,
    workspace=None,
    cap: int = 10_000,
    user=None,
    is_voice_call: bool = False,
    remove_simulation_calls: bool = False,
    cursor: ListCursor | None = None,
    resumable: bool = False,
    deadline: ReadDeadline | None = None,
) -> ResolveResult:
    """Return trace IDs matching ``filters`` in ``project_id``, minus ``exclude_ids``.

    Default path mirrors ``list_traces_of_session`` (regular trace grid).
    When ``is_voice_call=True`` the resolver additionally applies the
    constraints ``list_voice_calls`` uses — root span must be a
    conversation, voice system metrics are honored, and when
    ``remove_simulation_calls`` is also true the VAPI simulator phone
    numbers are excluded — so the resolved set matches the voice grid.

    Args:
        project_id: UUID of the project to search in. Must belong to ``organization``.
        filters: Filter dicts in the same shape the list endpoint accepts.
        exclude_ids: IDs to exclude from the result (e.g. rows the user
            deselected while select-all was active). May be None/empty.
        organization: Requesting user's organization. Required for scoping.
        workspace: Optional workspace scope.
        cap: Maximum number of IDs to return. Default 10_000.
        user: Requesting user. Required when filters reference user-scoped
            columns (``my_annotations``, ``annotator``).
        is_voice_call: When true, apply ``list_voice_calls`` constraints
            on top of the base trace filters. Set by the frontend when
            the selection came from the voice/simulator grid.
        remove_simulation_calls: Only honored when ``is_voice_call=True``.
            Mirrors the voice grid toolbar toggle.

    Returns:
        ``ResolveResult`` with ids (capped, post-exclude), total_matching
        (pre-cap, post-exclude), and truncated flag.

    Raises:
        Project.DoesNotExist: if the project is not in the org.
        ValueError: if filters reference user-scoped columns but user is None.
    """
    _validate_user_scoped_filters(filters or [], user)
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)

    # Verifying the project up front keeps the 404 contract consistent with the
    # enumerated path.
    project = Project.objects.get(id=project_id, organization=organization)
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)
    if not _project_matches_workspace(project, workspace):
        return ResolveResult(ids=[], total_matching=0, truncated=False)

    annotation_labels = get_annotation_labels_for_project(project.id, organization)
    annotation_label_ids = [str(lbl.id) for lbl in annotation_labels]
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)

    from tracer.services.trajectdb.query_builders.trace_view_helpers import (
        ObserveTraceViewListBuilder,
        VoiceViewListBuilder,
    )

    windowed = _windowed(filters or [], cursor)
    request: dict[str, Any] = {
        "project_id": str(project_id),
        "filters": windowed,
        "eval_config_ids": _eval_config_ids(project_id, windowed),
        "annotation_label_ids": annotation_label_ids,
    }
    if is_voice_call:
        builder = VoiceViewListBuilder(
            **request,
            simulation_filter="exclude" if remove_simulation_calls else "include",
        )
    else:
        builder = ObserveTraceViewListBuilder(**request)
    return _select(
        _view_list_reader(builder, id_field="trace_id", token_fields=("trace_id",)),
        kind="trace",
        project_id=project_id,
        window=(builder.start_date, builder.end_date),
        cap=cap,
        exclude_ids=exclude_ids or (),
        cursor=cursor,
        resumable=resumable,
        deadline=deadline,
    )


# --------------------------------------------------------------------------
# Phase 4 — source_type = observation_span
# --------------------------------------------------------------------------


def _all_history_time_filter() -> dict:
    """A ``start_time`` window over all history, up to now.

    The list builders default to the last 30 days when the payload sends no time
    bound, which would silently drop older rows a "select all matching this
    filter" must include.
    """
    return {
        "column_id": "start_time",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["1971-01-01T00:00:00+00:00", datetime.now(UTC).isoformat()],
        },
    }


def resolve_filtered_span_ids(
    *,
    project_id,
    filters: list[dict],
    exclude_ids: Iterable | None = None,
    organization,
    workspace=None,
    cap: int = 10_000,
    user=None,
    cursor: ListCursor | None = None,
    resumable: bool = False,
    deadline: ReadDeadline | None = None,
) -> ResolveResult:
    """Return span IDs matching ``filters`` in ``project_id``, minus ``exclude_ids``.

    Read by the builder of the observe span grid, so a filter means the same in
    both. Shares the ``ResolveResult`` contract and the user-scoped-filter guard
    with :func:`resolve_filtered_trace_ids`.

    Args:
        project_id: UUID of the project to search in. Must belong to ``organization``.
        filters: Filter dicts in the same shape the list endpoint accepts.
        exclude_ids: Span IDs to exclude from the result.
        organization: Requesting user's organization. Required for scoping.
        workspace: Optional workspace scope.
        cap: Maximum number of IDs to return. Default 10_000.
        user: Requesting user. Required when filters reference user-scoped
            columns (``my_annotations``, ``annotator``).

    Returns:
        ``ResolveResult`` with ids (capped, post-exclude), total_matching,
        truncated flag.

    Raises:
        Project.DoesNotExist: if the project is not in the org.
        ValueError: if filters reference user-scoped columns but user is None.
    """
    _validate_user_scoped_filters(filters or [], user)
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)

    project =Project.objects.get(id=project_id, organization=organization)
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)
    if not _project_matches_workspace(project, workspace):
        return ResolveResult(ids=[], total_matching=0, truncated=False)

    annotation_labels = get_annotation_labels_for_project(project.id, organization)
    annotation_label_ids = [str(lbl.id) for lbl in annotation_labels]
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)

    from tracer.services.trajectdb.query_builders.trace_view_helpers import (
        SpanViewListBuilder,
    )

    windowed = _windowed(filters or [], cursor)
    builder = SpanViewListBuilder(
        str(project_id),
        filters=windowed,
        eval_config_ids=_eval_config_ids(project_id, windowed),
        annotation_label_ids=annotation_label_ids,
    )
    return _select(
        _view_list_reader(
            builder, id_field="id", token_fields=("id", "trace_id", "project_id")
        ),
        kind="span",
        project_id=project_id,
        window=(builder.start_date, builder.end_date),
        cap=cap,
        exclude_ids=exclude_ids or (),
        cursor=cursor,
        resumable=resumable,
        deadline=deadline,
    )


# --------------------------------------------------------------------------
# Phase 6 — source_type = trace_session
#
# Sessions are read by the page the live session grid uses. Score-label filters
# are applied in PG against the annotation ``Score`` table, on each page read.
# --------------------------------------------------------------------------


def _session_score_label_ids(project_id) -> set[str]:
    """Project-scoped annotation-label ids — the discriminator that splits a
    score-based session filter (``col_id`` is a label id) from a system-metric
    one, matching ``list_sessions``."""
    return {
        str(lbl.id) for lbl in get_session_annotation_labels_for_project(project_id)
    }


def _split_session_score_filters(
    filters: list[dict], score_label_ids: set[str]
) -> tuple[list[dict], list[dict]]:
    """Partition ``filters`` into (non-score, score) by whether the filter's
    ``col_id`` names a project annotation label. Score filters are applied in PG
    against ``Score`` (which carries ``trace_session_id`` as a soft id);
    everything else is a filter of the session list."""
    non_score: list[dict] = []
    score: list[dict] = []
    for f in filters or []:
        if _filter_column_id(f) in score_label_ids:
            score.append(f)
        else:
            non_score.append(f)
    return non_score, score


def _session_list_filters(
    filters: list[dict], *, project_id, organization, deadline: ReadDeadline | None
) -> list[dict]:
    """``filters`` with each ``user_id`` one as the ``end_user_id`` filter the
    session list has. As in the grid, an unknown user matches no session, and
    leaving one out leaves out none."""
    from tracer.services.trajectdb.end_user_dict_reader import (
        resolve_end_user_ids_by_user_id,
    )
    from tracer.services.trajectdb.query_builders.base import NIL_UUID
    from tracer.services.trajectdb.span_reader import USER_REMAP, get_reader

    prepared: list[dict] = []
    for item in filters:
        if not is_native_user_id_filter(item):
            prepared.append(item)
            continue
        config = _filter_config(item)
        op = config.get("filter_op") or "equals"
        resolved = {"col_type": "SYSTEM_METRIC", "filter_type": "text", "filter_op": op}
        if op not in {"is_null", "is_not_null"}:
            if op not in {"equals", "in", "not_equals", "not_in"}:
                raise ValueError(f"Filter operator {op!r} is not supported for user_id.")
            raw = config.get("filter_value")
            values = raw if isinstance(raw, list) else [raw]
            user_ids = list(dict.fromkeys(str(v) for v in values if v not in (None, "")))
            if not user_ids:
                continue
            ids = [
                found
                for user_id in user_ids
                for found in resolve_end_user_ids_by_user_id(
                    user_id,
                    organization_id=getattr(organization, "id", None),
                    project_id=project_id,
                    timeout_ms=(
                        deadline.remaining_ms(floor_ms=1) if deadline else None
                    ),
                )
            ]
            if ids:
                # As in the list: a merged user is known by the surviving id only.
                with get_reader(deadline) as reader:
                    survivors = reader.remap_groups(USER_REMAP, ids)
                ids = [survivors.get(one, one) for one in ids]
            negated = op in {"not_equals", "not_in"}
            if not ids and negated:
                continue
            resolved["filter_op"] = "not_in" if negated else "in"
            resolved["filter_value"] = list(dict.fromkeys(ids)) or [NIL_UUID]
        prepared.append({"column_id": "end_user_id", "filter_config": resolved})
    return prepared


def _apply_session_score_filters_pg(
    session_ids: list[str],
    score_filters: list[dict],
    *,
    deadline: ReadDeadline | None = None,
) -> list[str]:
    """The ``session_ids`` that meet every annotation ``Score`` filter, in their
    order. ``Score`` names a session by its soft ``trace_session_id``, so a session
    needs no row of its own in Postgres.
    """
    surviving = list(session_ids)
    for sf in score_filters:
        if deadline is not None:
            deadline.remaining_ms(floor_ms=1)
        if not surviving:
            break
        col_id = _filter_column_id(sf)
        fc = _filter_config(sf)
        filter_op = fc.get("filter_op") or "equals"
        filter_val = fc.get("filter_value")

        base_q = Score.objects.filter(
            trace_session_id__in=surviving,
            label_id=col_id,
            deleted=False,
        )
        if filter_op == "is_not_null":
            match_q = base_q
            negate = False
        elif filter_op == "is_null":
            match_q = base_q
            negate = True
        elif filter_op == "equals":
            match_q = base_q.filter(value=filter_val)
            negate = False
        elif filter_op == "not_equals":
            match_q = base_q.filter(value=filter_val)
            negate = True
        elif filter_op == "in" and isinstance(filter_val, list):
            match_q = base_q.filter(value__in=filter_val)
            negate = False
        elif filter_op == "not_in" and isinstance(filter_val, list):
            match_q = base_q.filter(value__in=filter_val)
            negate = True
        elif filter_op == "contains":
            match_q = base_q.filter(value__icontains=filter_val)
            negate = False
        else:
            match_q = base_q
            negate = False

        matched = {
            str(sid) for sid in match_q.values_list("trace_session_id", flat=True)
        }
        if deadline is not None:
            deadline.remaining_ms(floor_ms=1)
        if negate:
            surviving = [s for s in surviving if s not in matched]
        else:
            surviving = [s for s in surviving if s in matched]
    return surviving


def resolve_filtered_session_ids(
    *,
    project_id,
    filters: list[dict],
    exclude_ids: Iterable | None = None,
    organization,
    workspace=None,
    cap: int = 10_000,
    user=None,
    cursor: ListCursor | None = None,
    resumable: bool = False,
    deadline: ReadDeadline | None = None,
) -> ResolveResult:
    """Return session IDs matching ``filters`` in ``project_id``.

    Read by the page of the live session grid, so a filter means the same in both
    and a session stored under several ids is selected once, by the surviving one.
    Score-label filters are applied to the annotation ``Score`` table.

    Raises:
        Project.DoesNotExist: if the project is not in the org.
        ValueError: if filters reference user-scoped columns but user is None.
    """
    _validate_user_scoped_filters(filters or [], user)
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)

    # Resolve + scope-check the project up front (the list keys spans by project_id
    # but does NOT enforce org membership or the SIMULATOR carve-out). Raising
    # Project.DoesNotExist here preserves the caller's 404 mapping.
    project = Project.objects.get(id=project_id, organization=organization)
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)
    if project.source == ProjectSourceChoices.SIMULATOR.value:
        return ResolveResult(ids=[], total_matching=0, truncated=False)
    if workspace is not None and project.workspace_id != getattr(
        workspace, "id", workspace
    ):
        # Workspace mismatch — nothing to resolve.
        return ResolveResult(ids=[], total_matching=0, truncated=False)

    score_label_ids = _session_score_label_ids(project_id)
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)
    non_score_filters, score_filters = _split_session_score_filters(
        filters or [], score_label_ids
    )

    from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
        RequestWindow,
        SessionPage,
        eval_config_lookup,
        skill_trace_lookup,
    )
    from tracer.services.trajectdb.query_builders.trace_view_helpers import (
        verified_skill_identities,
    )

    listed = _windowed(
        _session_list_filters(
            non_score_filters,
            project_id=project_id,
            organization=organization,
            deadline=deadline,
        ),
        cursor,
    )
    projects = [str(project_id)]
    window = RequestWindow.of(listed)
    page = SessionPage(
        project_ids=projects,
        filters=listed,
        window=window,
        eval_configs=eval_config_lookup(projects),
        annotation_labels=sorted(score_label_ids),
        skill_traces=skill_trace_lookup(
            projects, window, listed, lambda: verified_skill_identities(projects[0])
        ),
    )

    def scored(session_ids: list[str]) -> list[str]:
        return _apply_session_score_filters_pg(
            session_ids, score_filters, deadline=deadline
        )

    return _select(
        _session_list_reader(page),
        kind="session",
        project_id=project_id,
        window=(window.start, window.end),
        cap=cap,
        exclude_ids=exclude_ids or (),
        cursor=cursor,
        resumable=resumable,
        deadline=deadline,
        keep=scored if score_filters else None,
    )


# --------------------------------------------------------------------------
# Phase 8 — source_type = call_execution
#
# CallExecution isn't tied to an observe ``Project``. Its scope chain goes
# through test_execution → run_test → organization (+ agent_definition →
# workspace). The selection payload's ``project_id`` slot is reused to
# carry the ``agent_definition_id`` — see Phase 8 PRD.
# --------------------------------------------------------------------------


# UI column id → CallExecution ORM lookup. Mirrors the simulation add-items and
# rule filter fields. Structured persona fields are handled separately because
# call_metadata.row_data.persona may store scalar or list-shaped JSON values.
_CALL_EXECUTION_FIELD_MAP = {
    "status": "status",
    "simulation_call_type": "simulation_call_type",
    "call_type": "simulation_call_type",
    "duration": "duration_seconds",
    "duration_seconds": "duration_seconds",
    "agent_latency": "avg_agent_latency_ms",
    "avg_agent_latency_ms": "avg_agent_latency_ms",
    "total_cost": "cost_cents",
    "cost_cents": "cost_cents",
    "overall_score": "overall_score",
    "agent_definition": "test_execution__agent_definition__agent_name",
}


def _is_call_execution_eval_filter(col, cfg, eval_config_ids):
    return cfg.get("col_type") == "EVAL_METRIC" and col and str(col) in eval_config_ids


def _coerce_eval_number(value):
    numeric = float(value)
    return numeric / 100.0


def _call_execution_json_output_filter(qs, output_field, eval_id, cfg):
    op = cfg.get("filter_op")
    value = cfg.get("filter_value")
    filter_type = cfg.get("filter_type")
    output_path = f"{output_field}__{eval_id}__output"
    has_key = {f"{output_field}__has_key": eval_id}

    if op == "is_null":
        return qs.filter(Q(**{f"{output_path}__isnull": True}) | ~Q(**has_key))
    if op == "is_not_null":
        return qs.filter(**has_key).filter(**{f"{output_path}__isnull": False})

    if value is None:
        return qs

    if filter_type == "number":
        if op in ("between", "not_between"):
            if not isinstance(value, (list, tuple)) or len(value) < 2:
                raise ValueError("invalid numeric range")
            lo = _coerce_eval_number(value[0])
            hi = _coerce_eval_number(value[1])
            if op == "between":
                return qs.filter(
                    **has_key,
                    **{f"{output_path}__gte": lo, f"{output_path}__lte": hi},
                )
            return qs.filter(**has_key).exclude(
                **{f"{output_path}__gte": lo, f"{output_path}__lte": hi}
            )

        numeric_value = _coerce_eval_number(value)
        if op == "greater_than":
            return qs.filter(**has_key, **{f"{output_path}__gt": numeric_value})
        if op == "less_than":
            return qs.filter(**has_key, **{f"{output_path}__lt": numeric_value})
        if op == "greater_than_or_equal":
            return qs.filter(**has_key, **{f"{output_path}__gte": numeric_value})
        if op == "less_than_or_equal":
            return qs.filter(**has_key, **{f"{output_path}__lte": numeric_value})
        if op == "not_equals":
            return qs.filter(**has_key).exclude(**{output_path: numeric_value})
        return qs.filter(**has_key, **{output_path: numeric_value})

    if filter_type == "boolean":
        if isinstance(value, bool):
            bool_value = value
        else:
            bool_value = str(value).lower() in ("true", "1", "yes", "passed")
        if op == "not_equals":
            return qs.filter(**has_key).exclude(**{output_path: bool_value})
        return qs.filter(**has_key, **{output_path: bool_value})

    values = value if isinstance(value, list) else [value]
    values = [str(v) for v in values if v not in (None, "")]
    if not values:
        return qs

    if op in ("in", "equals"):
        if len(values) == 1 and op == "equals":
            return qs.filter(**has_key, **{f"{output_path}__iexact": values[0]})
        return qs.filter(**has_key, **{f"{output_path}__in": values})
    if op in ("not_in", "not_equals"):
        if len(values) == 1 and op == "not_equals":
            return qs.filter(**has_key).exclude(**{f"{output_path}__iexact": values[0]})
        return qs.filter(**has_key).exclude(**{f"{output_path}__in": values})
    if op == "contains":
        condition = Q()
        for item in values:
            condition |= Q(**{f"{output_path}__icontains": item})
        return qs.filter(**has_key).filter(condition)
    if op == "not_contains":
        condition = Q()
        for item in values:
            condition |= Q(**{f"{output_path}__icontains": item})
        return qs.filter(**has_key).exclude(condition)
    if op == "starts_with":
        return qs.filter(**has_key, **{f"{output_path}__istartswith": values[0]})
    if op == "ends_with":
        return qs.filter(**has_key, **{f"{output_path}__iendswith": values[0]})

    raise ValueError("unsupported eval filter operator")


def _apply_call_execution_filters(qs, filters, *, eval_config_ids=None):
    """Translate UI-shaped filters into CallExecution ORM lookups.

    Returns ``(qs, unsupported)`` where ``unsupported`` is the list of
    column ids the resolver couldn't map. Caller is expected to fail
    closed if any are returned.
    """
    unsupported: list[str] = []
    eval_config_ids = {str(item) for item in (eval_config_ids or set())}
    for f in filters:
        col = _filter_column_id(f)
        cfg = _filter_config(f)
        op = cfg.get("filter_op")
        value = cfg.get("filter_value")
        if _is_call_execution_eval_filter(col, cfg, eval_config_ids):
            try:
                qs = _call_execution_json_output_filter(qs, "eval_outputs", col, cfg)
            except (TypeError, ValueError):
                unsupported.append(col or "<unknown>")
            continue

        if is_persona_filter_column(col):
            try:
                qs = apply_persona_filter(
                    qs,
                    col,
                    op,
                    value,
                    cfg.get("filter_type"),
                )
            except UnsupportedPersonaFilter:
                unsupported.append(col or "<unknown>")
            continue

        orm_field = _CALL_EXECUTION_FIELD_MAP.get(col)
        if not orm_field or not op:
            unsupported.append(col or "<unknown>")
            continue

        if op in ("is_null", "is_not_null"):
            qs = (
                qs.filter(**{f"{orm_field}__isnull": True})
                if op == "is_null"
                else qs.filter(**{f"{orm_field}__isnull": False})
            )
            continue

        try:
            if op == "equals":
                values = value if isinstance(value, list) else [value]
                if len(values) == 1:
                    qs = qs.filter(**{orm_field: values[0]})
                else:
                    qs = qs.filter(**{f"{orm_field}__in": values})
            elif op == "not_equals":
                values = value if isinstance(value, list) else [value]
                if len(values) == 1:
                    qs = qs.exclude(**{orm_field: values[0]})
                else:
                    qs = qs.exclude(**{f"{orm_field}__in": values})
            elif op == "in":
                values = value if isinstance(value, list) else [value]
                qs = qs.filter(**{f"{orm_field}__in": values})
            elif op == "not_in":
                values = value if isinstance(value, list) else [value]
                qs = qs.exclude(**{f"{orm_field}__in": values})
            elif op == "contains":
                qs = qs.filter(**{f"{orm_field}__icontains": value})
            elif op == "not_contains":
                qs = qs.exclude(**{f"{orm_field}__icontains": value})
            elif op == "starts_with":
                qs = qs.filter(**{f"{orm_field}__istartswith": value})
            elif op == "ends_with":
                qs = qs.filter(**{f"{orm_field}__iendswith": value})
            elif op == "greater_than":
                qs = qs.filter(**{f"{orm_field}__gt": value})
            elif op == "less_than":
                qs = qs.filter(**{f"{orm_field}__lt": value})
            elif op == "greater_than_or_equal":
                qs = qs.filter(**{f"{orm_field}__gte": value})
            elif op == "less_than_or_equal":
                qs = qs.filter(**{f"{orm_field}__lte": value})
            elif op == "between":
                if isinstance(value, (list, tuple)) and len(value) >= 2:
                    qs = qs.filter(**{f"{orm_field}__range": (value[0], value[1])})
                else:
                    unsupported.append(col)
            elif op == "not_between":
                if isinstance(value, (list, tuple)) and len(value) >= 2:
                    qs = qs.exclude(**{f"{orm_field}__range": (value[0], value[1])})
                else:
                    unsupported.append(col)
            else:
                unsupported.append(col)
        except (TypeError, ValueError):
            unsupported.append(col)
    return qs, unsupported


def resolve_filtered_call_execution_ids(
    *,
    project_id,
    filters: list[dict],
    exclude_ids: Iterable | None = None,
    organization,
    workspace=None,
    cap: int = 10_000,
    user=None,
    cursor: ListCursor | None = None,
    resumable: bool = False,
    deadline: ReadDeadline | None = None,
) -> ResolveResult:
    """Return CallExecution IDs under ``agent_definition_id=project_id``.

    ``project_id`` is reinterpreted here as the agent_definition_id to keep
    the serializer contract uniform across source types. The resolver
    scopes by organization and by the call's workspace, as the per-item add does.

    Supports ``apply_created_at_filters`` in ``filters``; other filter
    shapes are currently ignored — Phase 8 is scoped to the simple case.

    Raises:
        ValueError: if filters reference user-scoped columns but user is None.
    """
    _validate_user_scoped_filters(filters or [], user)
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)

    qs = CallExecution.objects.filter(
        test_execution__agent_definition_id=project_id,
        test_execution__run_test__organization=organization,
        deleted=False,
        test_execution__run_test__deleted=False,
    )
    if workspace is not None:
        from model_hub.utils.annotation_queue_helpers import (
            filter_call_executions_to_workspace,
        )

        qs = filter_call_executions_to_workspace(qs, workspace)

    if filters:
        qs, remaining = apply_created_at_filters(qs, filters)
        if remaining:
            from simulate.models import SimulateEvalConfig

            eval_config_ids = set(
                SimulateEvalConfig.objects.filter(
                    run_test__agent_definition_id=project_id,
                    run_test__organization=organization,
                    run_test__deleted=False,
                    deleted=False,
                ).values_list("id", flat=True)
            )
            if deadline is not None:
                deadline.remaining_ms(floor_ms=1)
            qs, unsupported = _apply_call_execution_filters(
                qs,
                remaining,
                eval_config_ids=eval_config_ids,
            )
            if unsupported:
                # Fail closed: a filter the resolver still can't apply
                # must NOT silently broaden the result to the full
                # agent_definition.
                raise ValueError(
                    "call_execution filter resolver cannot apply: "
                    + ", ".join(unsupported)
                )

    cursor_window: tuple[datetime, datetime] | None = None
    if resumable:
        if cursor is not None:
            if (
                len(cursor.order) != 2
                or not isinstance(cursor.order[0], datetime)
                or not isinstance(cursor.order[1], str)
            ):
                raise ValueError("invalid bulk-selection cursor order")
            cursor_window = cursor.window_start, cursor.window_end
        else:
            cursor_window = (
                datetime(1971, 1, 1, tzinfo=UTC),
                datetime.now(UTC),
            )
        # ``apply_created_at_filters`` above owns the PostgreSQL contract:
        # equals matches a calendar day, between includes its upper endpoint,
        # and complement-only filters retain both sides of the exclusion. Do
        # not reinterpret those predicates as one half-open window.
        # Freeze only the request-time upper fence so rows inserted after page
        # one cannot enter a continuation chain.
        qs = qs.filter(created_at__lte=cursor_window[1])
        if cursor is not None:
            qs = qs.filter(
                Q(created_at__lt=cursor.order[0])
                | Q(created_at=cursor.order[0], id__lt=cursor.order[1])
            )

    if exclude_ids:
        qs = qs.exclude(id__in=list(exclude_ids))

    qs = qs.order_by("-created_at", "-id")

    if resumable:
        capped_rows = list(qs.values("id", "created_at")[: cap + 1])
        if deadline is not None:
            deadline.remaining_ms(floor_ms=1)
        overflow = len(capped_rows) > cap
        published_rows = capped_rows[:cap]
        ids = [row["id"] for row in published_rows]
        seen_rows = (cursor.seen_rows if cursor is not None else 0) + len(ids)
        continuation = None
        if overflow:
            last = published_rows[-1]
            assert cursor_window is not None
            continuation = ListCursor(
                window_start=cursor_window[0],
                window_end=cursor_window[1],
                order=(last["created_at"], str(last["id"])),
                seen_rows=seen_rows,
            )
        total_matching = seen_rows + (1 if overflow else 0)
        return ResolveResult(
            ids=ids,
            total_matching=total_matching,
            truncated=overflow,
            continuation=continuation,
        )

    # See resolve_filtered_trace_ids — cap+1 fetch instead of COUNT(*).
    capped = list(qs.values_list("id", flat=True)[: cap + 1])
    if deadline is not None:
        deadline.remaining_ms(floor_ms=1)
    truncated = len(capped) > cap
    ids = capped[:cap]
    total_matching = len(ids) + (1 if truncated else 0)

    logger.info(
        "bulk_selection_resolve_call_execution",
        agent_definition_id=str(project_id),
        filter_count=len(filters or []),
        exclude_count=len(list(exclude_ids or [])),
        total_matching=total_matching,
        returned=len(ids),
        truncated=truncated,
    )

    return ResolveResult(ids=ids, total_matching=total_matching, truncated=truncated)

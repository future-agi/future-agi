"""Read a project's scores for the public API (``.../scores/``).

Scores are the judgements recorded on traces, spans and sessions, from every
source (human, api, end_user, auto, imported). Machine evaluation results (eval
runs and eval logs) are not scores and live in other routes. Scores are read
from Postgres, where every Score write lands first: rows whose
``tracer_project_id`` is the project (a NULL project never counts) and whose
organization is the project's, on a live label (a score on an archived label
is left out), in a half-open ``[from, to)`` window, oldest first and then by
id, so the order is total.

``window_on`` picks the time the window and the order are on:

- ``created_at`` (the default): live scores by creation time. A later edit or
  delete does not move a score.
- ``updated_at``: scores by the time they last changed, deleted ones included,
  so a client that keeps a copy in sync sees edits and deletes. A
  deleted score carries ``deleted: true`` and never its content: its value and
  comment read as null. Its id, label, source, target ids (trace, span or
  session) and timestamps stay, so the client can find the copy to drop.

Only the score's own writes move ``updated_at``. A score attributed to a
project after the fact (``backfill_score_tracer_project`` stamps
``tracer_project_id`` and leaves ``updated_at``) is listed under the time it
last changed, not the time of the backfill.

The continuation token is the shared signed list cursor, bound to the caller,
the project and the whole query (``window_on`` included), and carrying the last
row's ``(created_at, id)`` or ``(updated_at, id)``.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from django.db.models import Q

from model_hub.models.choices import AnnotationTypeChoices
from tracer.services.clickhouse.list_cursor import (
    ListCursorError,
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.public_query.service import PublicPage, _iso, cursor_scope

if TYPE_CHECKING:
    from model_hub.models.score import Score

CURSOR_RESOURCE = "public_scores"
DEFAULT_SCORES_LIMIT = 50
MAX_SCORES_LIMIT = 100

WINDOW_ON_CREATED = "created_at"
WINDOW_ON_UPDATED = "updated_at"
WINDOW_ON_CHOICES = (WINDOW_ON_CREATED, WINDOW_ON_UPDATED)

THUMBS = AnnotationTypeChoices.THUMBS_UP_DOWN.value
NUMERIC = AnnotationTypeChoices.NUMERIC.value
STAR = AnnotationTypeChoices.STAR.value
CATEGORICAL = AnnotationTypeChoices.CATEGORICAL.value
TEXT = AnnotationTypeChoices.TEXT.value

# Where each label type keeps its answer inside the stored value, first match
# wins (model_hub.constants.ANNOTATION_LABEL_VALUE_KEYS names the first key;
# the others are the shapes older writers and end-user feedback leave).
_ANSWER_KEYS = {
    THUMBS: ("value",),
    NUMERIC: ("value", "rating", "score"),
    STAR: ("rating", "value"),
    CATEGORICAL: ("selected",),
    TEXT: ("text", "value"),
}
_THUMBS_UP = {"up", "true", "1", "yes"}
_THUMBS_DOWN = {"down", "false", "0", "no"}


def _answer(label_type: str, raw: Any) -> Any:
    if not isinstance(raw, dict):
        return raw
    for key in _ANSWER_KEYS.get(label_type, ()):
        if key in raw:
            return raw[key]
    return None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def normalize_score_value(label_type: str, raw: Any) -> Any:
    """The score's answer in its label type's public shape.

    thumbs → bool, numeric or star → number, categorical → list of strings,
    text → string. An answer that does not fit its type is None.
    """
    answer = _answer(label_type, raw)
    if answer is None:
        return None
    if label_type == THUMBS:
        if isinstance(answer, bool):
            return answer
        text = str(answer).strip().lower()
        if text in _THUMBS_UP:
            return True
        if text in _THUMBS_DOWN:
            return False
        return None
    if label_type in (NUMERIC, STAR):
        return _number(answer)
    if label_type == CATEGORICAL:
        if isinstance(answer, str):
            return [answer]
        if isinstance(answer, (list, tuple)):
            return [str(item) for item in answer if item is not None]
        return None
    if label_type == TEXT:
        return answer if isinstance(answer, str) else str(answer)
    return answer


def _record(score: Score) -> dict[str, Any]:
    label = score.label
    label_type = getattr(label, "type", "") or ""
    deleted = bool(score.deleted)
    return {
        "id": str(score.id),
        "name": getattr(label, "name", None),
        "label_id": str(score.label_id),
        "data_type": label_type,
        # A deleted score is listed as a marker only, never with its content.
        "value": None if deleted else normalize_score_value(label_type, score.value),
        "source": str(score.score_source or "").lower(),
        "trace_id": str(score.trace_id) if score.trace_id else None,
        "span_id": str(score.observation_span_id)
        if score.observation_span_id
        else None,
        "session_id": str(score.trace_session_id) if score.trace_session_id else None,
        "comment": None if deleted else score.notes,
        "created_at": _iso(score.created_at),
        "updated_at": _iso(score.updated_at),
        "deleted": deleted,
    }


def _keyset(order: tuple) -> tuple[datetime, uuid.UUID]:
    if len(order) != 2 or not isinstance(order[0], datetime):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    try:
        return order[0], uuid.UUID(str(order[1]))
    except ValueError as exc:
        raise ListCursorError(
            "invalid_cursor", "The continuation cursor is invalid."
        ) from exc


def list_scores(
    request,
    project,
    *,
    start_time: datetime,
    end_time: datetime,
    name: str | None = None,
    source: str | None = None,
    trace_id: uuid.UUID | None = None,
    span_id: str | None = None,
    session_id: uuid.UUID | None = None,
    limit: int = DEFAULT_SCORES_LIMIT,
    cursor: str | None = None,
    window_on: str = WINDOW_ON_CREATED,
) -> PublicPage:
    # Imported here: the model_hub score modules are not needed to load the
    # public query serializers that read this module's limits.
    from tfc.utils.workspace_scope import model_has_workspace_data

    import model_hub.utils.annotation_queue_helpers as _queue_helpers
    from model_hub.models.score import Score
    from tfc.middleware.workspace_context import workspace_scope_is_empty

    scores_in_their_own_organization = cast(
        Any, _queue_helpers
    ).scores_in_their_own_organization

    if window_on not in WINDOW_ON_CHOICES:
        raise ValueError(f"unknown window_on: {window_on!r}")
    by_update = window_on == WINDOW_ON_UPDATED
    limit = max(1, min(int(limit), MAX_SCORES_LIMIT))
    scope = cursor_scope(request, project)
    cursor_query = {
        "project_id": str(project.id),
        "from": start_time,
        "to": end_time,
        "name": name,
        "source": source,
        "trace_id": str(trace_id) if trace_id else None,
        "span_id": span_id or None,
        "session_id": str(session_id) if session_id else None,
    }
    if by_update:
        # Bound only in this mode: a created_at query keeps the digest it had
        # before window_on existed, so its cursors stay valid, and a cursor of
        # one mode is refused in the other (cursor_mismatch).
        cursor_query["window_on"] = WINDOW_ON_UPDATED
        # Deleted scores are listed too, so read past the soft-delete filter of
        # no_workspace_objects, keeping its refusal of a denied request scope.
        if workspace_scope_is_empty() and model_has_workspace_data(Score):
            rows = Score._base_manager.none()
        else:
            rows = Score._base_manager.all()
        rows = rows.filter(
            tracer_project_id=project.id,
            organization_id=project.organization_id,
            label__deleted=False,
            updated_at__gte=start_time,
            updated_at__lt=end_time,
        )
        time_field = "updated_at"
    else:
        rows = Score.no_workspace_objects.filter(
            tracer_project_id=project.id,
            organization_id=project.organization_id,
            deleted=False,
            label__deleted=False,
            created_at__gte=start_time,
            created_at__lt=end_time,
        )
        time_field = "created_at"
    rows = scores_in_their_own_organization(rows)
    if name:
        rows = rows.filter(label__name=name)
    if source:
        rows = rows.filter(score_source__iexact=source)
    if trace_id:
        rows = rows.filter(trace_id=trace_id)
    if span_id:
        rows = rows.filter(observation_span_id=span_id)
    if session_id:
        rows = rows.filter(trace_session_id=session_id)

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
            Q(**{f"{time_field}__gt": after_at})
            | Q(**{time_field: after_at, "id__gt": after_id})
        )

    page = list(rows.select_related("label").order_by(time_field, "id")[: limit + 1])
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
            order=(getattr(last, time_field), str(last.id)),
            seen_rows=seen_rows + len(page),
        )
    return PublicPage(
        data=[_record(score) for score in page],
        next_cursor=next_cursor,
        has_more=has_more,
    )

"""Agent lane: releases recorded as change markers, and releases the spans
name (their ``release`` column, from ``service.version``, ``release`` or
``langfuse.release``) with the hourly ramp they rolled out on.

A release found in the spans that a marker of the same name already records,
landing within ``SAME_RELEASE`` of it, is that release: one change, the
marker's, with the spans' ramp. Markers are read from Postgres; the spans'
releases from ClickHouse, and when that read cannot answer the markers still
do, so the lane never depends on it.
"""

from datetime import timedelta

import structlog

from tracer.models.why import KIND_NOTE, RELEASE, ROLLBACK, ChangeMarker
from tracer.services.trajectdb.errors import is_read_unavailable_error
from tracer.services.trajectdb.query_builders.why_events import (
    release_ramp_query,
    release_ramp_rows,
)
from tracer.services.why import lanes

logger = structlog.get_logger(__name__)

FROM_MARKERS = "from release markers"
FROM_SPANS = "from span attribute service.version"
# A marked release the spans showed rolling out keeps their name for it
# here, which is what a comparison splits traces by.
SPAN_NAME = "span_release"
# A marker and a spans' release of the same name this close are one release.
SAME_RELEASE = timedelta(hours=2)


def _release(row) -> str:
    value = row.get("release")
    return str(value).strip() if value else ""


def _words(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def _notes(metadata) -> dict:
    """A marker's text values, as its release shows them; {} for anything
    else."""
    if not isinstance(metadata, dict):
        return {}
    return {str(k): v for k, v in metadata.items() if isinstance(v, str)}


def is_rollback(event: dict) -> bool:
    """Whether a release was sent as a rollback: its name is then the release
    gone back to, not a new one."""
    metadata = event.get("metadata")
    return isinstance(metadata, dict) and metadata.get(KIND_NOTE) == ROLLBACK


def _span_releases(project, start, end, run) -> tuple[bool, list[tuple]]:
    """Whether any span names a release, and ``(name, first hour, ramp)``
    for each release new in the window. A read that cannot answer is no
    release: the markers stay the lane's answer. With no ``run``, the spans
    are not read."""
    if run is None:
        return False, []
    try:
        rows = release_ramp_rows(
            run(*release_ramp_query(project.id, start - lanes.LOOKBACK, end))
        )
    except Exception as exc:
        if not is_read_unavailable_error(exc):
            raise
        logger.info("why_release_ramp_unavailable", project_id=str(project.id))
        return False, []
    named = any(_release(row) for row in rows)
    if not named:
        return False, []
    return True, lanes.appeared(rows, _release, start)


def collect(project, start, end, run) -> tuple[str, list[dict]]:
    """The lane's origin ("" when the project has neither a release marker
    nor a span that names a release) and its events.

    The lane is connected once any live release marker exists, however old,
    or a span names a release; only releases in ``[start, end)`` are
    events. Changes marked as expected are not releases, so they neither
    connect the lane nor show in it. More than ``lanes.MAX_NEW_KEYS``
    markers, or new releases in the spans, raise ``lanes.TooManyKeys``, so
    the lane reads unavailable rather than showing part of the list.
    """
    markers = ChangeMarker.no_workspace_objects.filter(
        project_id=project.pk, kind=RELEASE
    )
    has_markers = markers.exists()
    rows = []
    if has_markers:
        rows = list(
            markers.filter(at__gte=start, at__lt=end)
            .order_by("at", "id")
            .values("id", "name", "at", "metadata", "source")[: lanes.MAX_NEW_KEYS + 1]
        )
    if len(rows) > lanes.MAX_NEW_KEYS:
        raise lanes.TooManyKeys(f"more than {lanes.MAX_NEW_KEYS} release markers")
    named, found = _span_releases(project, start, end, run)
    if not has_markers and not named:
        return "", []
    # Each release keeps what CI sent with its marker (at most ten short text
    # values, checked when it was recorded): its notes, link and tool lists,
    # which the page shows on the release's row and chip. ``sent`` says how
    # it was recorded: "api" from CI, "ui" by hand in Mark a change.
    events = [
        {
            **lanes.event(
                "agent",
                f"{row['name']}:{str(row['id'])[:8]}",
                row["at"],
                row["name"],
                FROM_MARKERS,
                ref=str(row["id"]),
                ramp=None,
            ),
            "metadata": _notes(row.get("metadata")),
            "sent": str(row.get("source") or ""),
        }
        for row in rows
    ]
    # The releases a marked one says it replaced (its ``previous``, as CI
    # sends it): one ran before that marker, so spans that name it are not a
    # new release, however little of it the lookback holds.
    replaced = {
        _words(row["metadata"].get("previous"))
        for row in rows
        if isinstance(row.get("metadata"), dict)
        and isinstance(row["metadata"].get("previous"), str)
        and row["metadata"]["previous"].strip()
    }
    added = False
    for name, first, ramp in found:
        if _words(name) in replaced:
            continue
        same = next(
            (
                event
                for event in events
                if event["origin"] == FROM_MARKERS
                and _words(event["label"]) == _words(name)
                and abs(lanes.utc(event["at"]) - lanes.utc(first)) <= SAME_RELEASE
            ),
            None,
        )
        if same is not None:
            # The marker's release, rolled out as the spans show it, under
            # the name the spans give it (the match ignores case and spaces).
            same["ramp"] = ramp
            same[SPAN_NAME] = name
            continue
        events.append(
            lanes.event("agent", f"version:{name}", first, name, FROM_SPANS, name, ramp)
        )
        added = True
    if added:
        events.sort(key=lambda event: lanes.utc(event["at"]))
    return (FROM_MARKERS if has_markers else FROM_SPANS), events

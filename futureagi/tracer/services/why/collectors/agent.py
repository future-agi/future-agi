"""Agent lane: releases recorded as change markers."""

from tracer.models.why import RELEASE, ChangeMarker
from tracer.services.why import lanes

FROM_MARKERS = "from release markers"


def collect(project, start, end, run) -> tuple[str, list[dict]]:
    """The lane's origin ("" when the project has no release marker) and its
    events.

    The lane is connected once any live release marker exists, however old;
    only releases in ``[start, end)`` are events. Changes marked as expected
    are not releases, so they neither connect the lane nor show in it. More
    than ``lanes.MAX_NEW_KEYS`` of them raise ``lanes.TooManyKeys``, so the
    lane reads unavailable rather than showing part of the list. ``run`` is
    unused: markers are in Postgres.
    """
    markers = ChangeMarker.no_workspace_objects.filter(
        project_id=project.pk, kind=RELEASE
    )
    if not markers.exists():
        return "", []
    rows = list(
        markers.filter(at__gte=start, at__lt=end)
        .order_by("at", "id")
        .values("id", "name", "at")[: lanes.MAX_NEW_KEYS + 1]
    )
    if len(rows) > lanes.MAX_NEW_KEYS:
        raise lanes.TooManyKeys(f"more than {lanes.MAX_NEW_KEYS} release markers")
    events = [
        lanes.event(
            "agent",
            f"{row['name']}:{str(row['id'])[:8]}",
            row["at"],
            row["name"],
            FROM_MARKERS,
            ref=str(row["id"]),
            ramp=None,
        )
        for row in rows
    ]
    return FROM_MARKERS, events

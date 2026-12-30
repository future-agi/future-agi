"""The units Topics sorts: pages of a scope in hash order, and how many of them
began in a window.

``pick_rows`` pages the same rows in the same order as Instant eval does.
``count_started`` counts a scope by when its sessions began, as Topics counts
them.
"""

from __future__ import annotations

from datetime import datetime

from tracer.services import instant_eval_rows as rows
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import (
    LIVE_SQL,
    SESSION_REMAP,
    TrajectDbSpanReader,
    batches,
    to_ns,
)

# A count made while a page waits for it: past this it is not known.
COUNT_MS = 10_000
_ID_BATCH = 2000


def count_started(
    project_id: object, unit: str, filters: list[dict], start: datetime
) -> int:
    """How many units of the view began at ``start`` or later, for a view of the
    time from ``start`` on. Observe counts a session in every window it is
    active in; a count of the sessions that began in this one leaves out those
    with a turn before it. Raises when it takes longer than COUNT_MS."""
    if unit != "sessions":
        # A trace has the one root, and is in the view of the time it began in.
        return int(rows.count_population(str(project_id), unit, filters).count)
    deadline = rows.view_deadline(COUNT_MS)
    pinned, _, _ = rows._frozen_filters(filters, "sessions")
    view = rows.view_rows(str(project_id), "sessions", pinned)
    active = {one for ids in view.id_batches(deadline=deadline) for one in ids}
    service = TrajectDbQueryService()
    reader = TrajectDbSpanReader(service.client, deadline=deadline)
    # A merged session began with the first span of any of its ids.
    _, survivors = reader.resolve_ids(SESSION_REMAP, active)
    earlier: set[str] = set()
    for batch in batches(sorted(survivors), _ID_BATCH):
        found = service.execute(
            "SELECT session_id, count() AS spans FROM spans "  # noqa: S608 - fixed SQL
            f"WHERE project_id = {{project_id:String}} AND {LIVE_SQL} "
            "AND start_ns < {start_ns:Int64} AND session_id IN {ids:Array(String)} "
            "GROUP BY session_id",
            {"project_id": str(project_id), "start_ns": to_ns(start), "ids": batch},
            deadline=deadline,
        )
        earlier.update(survivors[str(row[0])] for row in found.rows)
    return len(active - earlier)


def pick_rows(
    project_id: object, unit: str, filters: list[dict], *, n: int, after: int | None
) -> list[tuple[str, int]]:
    """Same row ordering and exclusive hash cursor as Instant eval."""
    return rows.pick_rows(str(project_id), unit, filters, n=n, after=after)

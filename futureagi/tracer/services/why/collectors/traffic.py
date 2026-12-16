"""Kinds of requests lane: topics of what users ask for that are new in the
window, as Topics found them.

A "want" topic first seen inside the window is a new kind of request. It is
a change in who comes and what they ask, not in the agent, so it is read as
the traffic lane's change and never compared as a rollout: it fits by timing
only. Topics found the day Topics was switched on were already there, so
they are not new. Postgres only: the topics' own rows, no span is read.

The lane is connected once the project's Topics is on.
"""

from datetime import timedelta

from tracer.services.why import lanes

FROM_TOPICS = "from Topics"
# The lens whose topics are the kinds of requests users make.
REQUESTS_LENS = "want"
LIVE_STATUSES = ("active", "candidate")
# Topics first seen this close to when Topics was switched on were found by
# the first sort, not by new traffic.
FIRST_SORT = timedelta(days=1)
# What a new kind of request reads as in a change's words.
NEW_REQUEST = "new kind of request"


def _config(project):
    from tracer.models.topics import TopicConfig

    if getattr(project, "pk", None) is None:
        return None
    return (
        TopicConfig.no_workspace_objects.filter(project_id=project.pk)
        .only("id", "enabled", "status", "enabled_at", "created_at")
        .first()
    )


def _on(config) -> bool:
    return bool(config and config.enabled and config.status != "off")


def collect(project, start, end, run) -> tuple[str, list[dict]]:
    """The lane's origin ("" while Topics is off for the project) and its
    events: each top-level "want" topic, live or a candidate, first seen in
    ``[start, end)`` and later than the first sort. An event carries the
    topic's id as ``ref`` and ``{topic_id, lens, name}`` as its ``diff``, so
    the page can open the topic. More than ``lanes.MAX_NEW_KEYS`` raise
    ``lanes.TooManyKeys``. ``run`` is unused: topics are in Postgres."""
    from tracer.models.topics import Topic

    config = _config(project)
    if not _on(config):
        return "", []
    since = start
    first_sort = config.enabled_at or config.created_at
    if first_sort is not None:
        since = max(start, lanes.utc(first_sort) + FIRST_SORT)
    if since >= end:
        return FROM_TOPICS, []
    rows = list(
        Topic.no_workspace_objects.filter(
            project_id=project.pk,
            lens=REQUESTS_LENS,
            parent__isnull=True,
            status__in=LIVE_STATUSES,
            first_seen_at__gte=since,
            first_seen_at__lt=end,
            deleted=False,
        )
        .order_by("first_seen_at", "id")
        .values("id", "name", "first_seen_at")[: lanes.MAX_NEW_KEYS + 1]
    )
    if len(rows) > lanes.MAX_NEW_KEYS:
        raise lanes.TooManyKeys(f"more than {lanes.MAX_NEW_KEYS} new topics")
    found = []
    for row in rows:
        topic_id = str(row["id"])
        found.append(
            {
                **lanes.event(
                    "traffic",
                    topic_id,
                    row["first_seen_at"],
                    row["name"],
                    FROM_TOPICS,
                    ref=topic_id,
                    ramp=None,
                ),
                "diff": {
                    "topic_id": topic_id,
                    "lens": REQUESTS_LENS,
                    "name": row["name"],
                    "new": True,
                },
            }
        )
    return FROM_TOPICS, found

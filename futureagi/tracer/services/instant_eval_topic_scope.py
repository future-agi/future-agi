"""A topic as the rows an Ask run reads.

Asking from a topic reads every unit Topics put in it (or in a topic merged
into it) in a date window. The server resolves those units itself, so a run
can read all of them rather than the ids a page could hand over (5,000 at
most). The resolved ids are then read as rows handed over by id: a hash-ordered
sample, Read more and Read all work as they do for any hand-over.

The project is one the caller already scoped to the request; every read here
filters by it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db.models.functions import MD5

from tracer.models.topics import Topic, TopicUnit
from tracer.services.topics import gate, setup_preview, store

SIMULATOR_SOURCE = "simulator"


@dataclass(frozen=True)
class TopicScope:
    """The live topic asked about, and its units in the window: ``count`` of
    them, of which ``unit_ids`` holds up to the limit asked for."""

    topic_id: str
    lens: str
    name: str
    unit_ids: list[str]
    count: int

    def ref(self) -> dict[str, str]:
        """What a run keeps of its topic, and its summary says it asked."""
        return {"lens": self.lens, "topic_id": self.topic_id, "name": self.name}


class TopicScopeError(ValueError):
    """Why a topic can't be asked about: an HTTP status and a code, with the
    message to show."""

    def __init__(self, message: str, *, status: int, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def topics_unit(project: Any, config: Any) -> str:
    """The unit Topics reads for the project: traces for a voice project,
    else the unit its settings saved."""
    if str(getattr(project, "source", "") or "") == SIMULATOR_SOURCE:
        return TopicUnit.TRACES.value
    unit = getattr(config, "unit", None)
    if unit in TopicUnit.values:
        return str(unit)
    return TopicUnit.SESSIONS.value


def counted_unit(project: Any) -> str:
    """The unit the project's Topics counts (see ``topics_unit``)."""
    return topics_unit(project, store.config_for(project))


def _not_found() -> TopicScopeError:
    return TopicScopeError(
        "That topic isn't in this project.", status=404, code="topic_not_found"
    )


def resolve_topic_scope(
    request: Any,
    project: Any,
    unit: str,
    *,
    lens: str,
    topic_id: str,
    window: tuple[datetime, datetime],
    limit: int,
    newest: bool = False,
) -> TopicScope:
    """The topic's units that started in ``window``: how many, and up to
    ``limit`` of their ids (none read when ``limit`` is 0). When the topic
    holds more than ``limit``, the ids kept are the first ``limit`` in order of
    a hash of the unit id, not the newest, so a sample drawn from them spreads
    over the whole window. ``newest`` keeps the newest ``limit`` instead, as
    the Sessions and Trace lists narrow to a topic: a longer window then
    keeps every unit a shorter one ending at the same time keeps, so its
    count is never the smaller.

    Refused with ``TopicScopeError``: 404 while Topics is off for the
    organization or when the topic isn't the project's, 400 when the question
    asks about another unit than the one Topics counts.
    """
    if not gate.topics_enabled(request):
        raise TopicScopeError("Topics isn't on.", status=404, code="topics_off")
    config = store.config_for(project)
    if config is None:
        raise _not_found()
    counted = topics_unit(project, config)
    if counted != unit:
        many = setup_preview.unit_label(project, counted)["many"]
        raise TopicScopeError(
            f"This topic counts {many}; ask about {many}.",
            status=400,
            code="topic_unit_mismatch",
        )
    found = Topic.no_workspace_objects.filter(
        project_id=project.id, id=topic_id, lens=lens
    ).first()
    if found is None:
        raise _not_found()
    # A merged topic is asked about as the topic it went into.
    topic = store.resolve_topic(found)
    if topic.deleted or str(topic.project_id) != str(project.id):
        raise _not_found()
    live_id = str(topic.pk)
    assigned = store.assignments(
        project, lens, window=window, topic_ids=[live_id], include_other=False
    )
    count = assigned.count()
    unit_ids: list[str] = []
    if limit > 0 and count > limit and not newest:
        # More units than a run keeps: keep those first in order of a stable
        # hash of the unit id, which does not follow when a unit started.
        kept = (
            assigned.annotate(order_hash=MD5("unit_id"))
            .order_by("order_hash", "unit_id")
            .values_list("unit_id", flat=True)[:limit]
        )
        unit_ids = [str(unit_id) for unit_id in kept]
    elif limit > 0 and count:
        newest_ids, _more = store.unit_ids_for_topic(
            project, lens, live_id, window=window, limit=limit
        )
        unit_ids = [str(unit_id) for unit_id in newest_ids]
    return TopicScope(
        topic_id=live_id,
        lens=lens,
        name=topic.name,
        unit_ids=unit_ids,
        count=int(count),
    )

"""
A person's changes to a project's topics.

GET    /tracer/topics/edits/?project_id=…&lens=…    the lens's changes, newest first
POST   /tracer/topics/edits/                        change the lens's topics

Every change needs Topics live for the project (409 otherwise) and is
recorded as a topic edit. Renaming, hiding, unhiding, merging, unmerging,
adding, splitting and marking an expected hand-off make the lens's next
taxonomy version; reordering topics and moving sessions keep the current
one. A renamed topic keeps its name through later refits, and a merged topic
points at the topic it went into, so reads show its sessions there.

Adding a topic, splitting one, and removing a topic that was still sorting
queue a re-sort of the lens's sessions (``TopicResortWorkflow``); a build
without it refuses those changes with a 409. Each change can be undone for
24 hours, unless a newer change touched the same topics. An added topic
notes where each session it took was (the ones it was made from and the ones
its sorting moved in); undoing the add, or removing the topic while it
sorts, puts each of them back there, subtopic and placer included.

The hourly alert sweep mutes the alerts of hidden and merged topics. A topic
shown again (unhide, unmerge, or undoing a hide, merge or split) turns those
alerts back on in the same transaction; a mute a person chose stays.

Every view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, and reads only projects in the caller's
organization and workspace. Changes need write access to the workspace.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, cast

import structlog
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicEdit,
    TopicOrigin,
    TopicStatus,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
)
from tracer.serializers.topics import (
    TopicEditsResponseSerializer,
    TopicLensQuerySerializer,
)
from tracer.serializers.topics_edit_tools import (
    MAX_EXAMPLES,
    MAX_UNIT_IDS,
    TopicEditV2RequestSerializer,
    TopicEditV2ResponseSerializer,
)
from tracer.services.topics import alerts as topic_alerts
from tracer.services.topics import night
from tracer.services.topics.gate import topics_gated
from tracer.services.topics.store import TOOK, lock_project
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    OPEN_TOPICS,
    actor,
    current_version,
    edit_conflict,
    lens_ids,
    next_version,
    scoped_project,
    topics_off,
)

start_resort: Callable[[str, str, str, list[str], str], str] | None
try:
    from tfc.temporal.topics.starters import start_resort
except ImportError:
    start_resort = None

logger = structlog.get_logger(__name__)

NEEDS_SORTING = "needs_sorting"
LIST_LENS = "list_lens"
ALREADY_EXISTS = "already_exists"
STILL_SORTING = "still_sorting"
NOT_UNDOABLE = "not_undoable"
UNDO_EXPIRED = "undo_expired"
ALREADY_UNDONE = "already_undone"
UNDO_STALE = "undo_stale"
EDITS_SHOWN = 100
HIDDEN_SHOWN = 100
UNDO_WINDOW = timedelta(hours=24)
SORT_WINDOW = timedelta(days=30)
MAX_SORT_TOTAL = 20000
# Changes that keep the lens's taxonomy version, and their undos.
KEEP_VERSION_OPS = ("reorder", "move_session")
NOT_UNDOABLE_OPS = ("undo", "accept", "ignore")
# Changes that may act on a merged topic.
MERGED_OK_OPS = ("unmerge", "undo")
# Changes whose undo shows their topics again (a split's source among them).
SHOWN_BY_UNDO_OPS = ("hide", "merge", "split")
# A topic first seen this soon after the setup was in the first topic list.
FIRST_LIST_SLACK = timedelta(days=1)
OTHER_TOPIC = "Other"


def _sorting_progress(progress) -> bool:
    """Whether a topic's sort progress says it is sorting now."""
    if not isinstance(progress, dict):
        return False
    return bool(progress.get("started_at")) and not progress.get("finished_at")


def _edit_item(edit: TopicEdit) -> dict:
    # Where a move's sessions were is kept for its undo alone, and can be long.
    payload = {k: v for k, v in (edit.payload or {}).items() if k != TOOK}
    return {
        "id": edit.id,
        "op": edit.op,
        "payload": payload,
        "actor": actor(edit.actor),
        "at": edit.at,
        "taxonomy_version": edit.taxonomy_version,
    }


def _version_at(version: TopicTaxonomyVersion):
    return version.frozen_at or version.created_at


def _list_versions(project, lens: str, current: int) -> dict:
    """When the lens's current taxonomy version was made, and its first
    topic list (the setup version the current list grew from): when Topics
    made it and how many topics it found, for the history's first entry.
    A topic first seen within a day of the setup was found by it; one the
    nightly run found later was not, also where its sessions are older."""
    versions = TopicTaxonomyVersion.objects.filter(project=project, lens=lens)
    newest = versions.filter(version=current).first() if current else None
    setups = versions.filter(source=TopicTaxonomySource.SETUP)
    setup = setups.order_by("-version").first()
    first = None
    if setup is not None:
        at = _version_at(setup)
        found = night.in_sight(
            Topic.objects.filter(
                project=project,
                lens=lens,
                parent__isnull=True,
                origin=TopicOrigin.DISCOVERED,
            )
        ).exclude(name__iexact=OTHER_TOPIC)
        found = found.exclude(created_version__gt=setup.version)
        if at is not None:
            found = found.filter(
                Q(first_seen_at__isnull=True)
                | Q(first_seen_at__lte=at + FIRST_LIST_SLACK)
            )
        config = TopicConfig.objects.filter(project=project).first()
        first = {
            "version": setup.version,
            "at": at,
            "topics": found.count(),
            "units": topic_alerts.unit_words(project, config)[1],
        }
    return {
        "current_at": _version_at(newest) if newest is not None else None,
        "first": first,
    }


def _list_started(project, lens: str):
    """When the lens's current topic list was made: its newest setup
    version's row was written then (its ``frozen_at`` may be set earlier,
    to the day Topics was turned on). None without one."""
    setups = TopicTaxonomyVersion.objects.filter(
        project=project, lens=lens, source=TopicTaxonomySource.SETUP
    )
    setup = setups.order_by("-version").first()
    return setup.created_at if setup is not None else None


class _Refused(Exception):
    def __init__(self, response):
        super().__init__()
        self.response = response


@dataclass
class _Done:
    """What a change did: its edit's payload, the topics it made or acted
    on, the topics to sort again (none when nothing needs sorting), the
    topics shown again, whose alerts a hide or merge muted, and the topics a
    hide or merge takes off the list, whose alerts stop watching now (with
    the reason) rather than reading Healthy until the next sweep."""

    payload: dict
    topic_ids: list[str]
    version: int
    resort_ids: list[str] = field(default_factory=list)
    restore: list[str] = field(default_factory=list)
    mute: list[str] = field(default_factory=list)
    mute_reason: str = ""


def _conflict(gm, message: str, code: str):
    return _Refused(
        gm.custom_error_response(status.HTTP_409_CONFLICT, message, code=code)
    )


def _canonical(unit_id) -> str:
    """A session id as the facts key it (dashed lower-case when it is a
    UUID), else as given."""
    text = str(unit_id or "").strip()
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def _unique(values) -> list[str]:
    seen, out = set(), []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _casefold(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def _ref(topic) -> dict:
    return dict(topic.origin_ref) if isinstance(topic.origin_ref, dict) else {}


def _sorting(topic) -> bool:
    """A topic whose sessions are still being sorted in."""
    progress = topic.sort_progress if isinstance(topic.sort_progress, dict) else {}
    return bool(progress.get("started_at")) and not progress.get("finished_at")


def _unsorted(topic) -> bool:
    """A person's topic whose sort finished with nothing to seed it from, so
    it holds no session ("Couldn't sort", ``analytics._unsorted``)."""
    progress = topic.sort_progress if isinstance(topic.sort_progress, dict) else {}
    person = (topic.origin or TopicOrigin.DISCOVERED) != TopicOrigin.DISCOVERED
    return (
        person
        and bool(progress.get("finished_at"))
        and progress.get("error") == "no_seed"
    )


def _adds(topic) -> bool:
    """A topic a person added (not a part of a split topic): it keeps a note
    of the sessions it took."""
    return topic.origin == TopicOrigin.USER and not _ref(topic).get("split_from")


def _names(topics) -> dict[str, str]:
    return {str(topic.id): topic.name for topic in topics}


def _count(rows) -> int:
    if hasattr(rows, "filter") and hasattr(rows, "count"):
        count: int = rows.count()
        return count
    return len(list(rows))


def _lens_mode(config, lens: str) -> str:
    for entry in (config.lenses if config else None) or []:
        if isinstance(entry, dict) and str(entry.get("id")) == lens:
            return entry.get("mode") or "auto"
    return "auto"


def _touched(payload: dict) -> set[str]:
    """The topics an edit's payload names."""
    payload = payload if isinstance(payload, dict) else {}
    ids = set(payload.get("topic_ids") or [])
    if isinstance(payload.get("into"), str):
        ids.add(payload["into"])
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            ids.add(part.get("topic_id"))
    moved = payload.get("moved")
    if isinstance(moved, dict):
        ids.add(moved.get("topic_id"))
    before = payload.get("from")
    if isinstance(before, dict):
        ids.update(value for value in before.values() if isinstance(value, str))
    for target in (payload.get("into_by") or {}).values():
        ids.add(target)
    return {str(value) for value in ids if value}


class _Change:
    """One change to one lens's topics, made inside a transaction. Each op's
    method returns a _Done or raises _Refused."""

    def __init__(self, gm, request, project, config, data):
        self.gm = gm
        self.user = request.user
        self.project = project
        self.config = config
        self.data = data
        self.lens = data["lens"]
        self.now = timezone.now()
        self._next = None
        self._moved_ids: list[str] = []

    def read_first(self) -> None:
        """What a change reads before its transaction locks the project: the
        units a move names. Dots picked on the map (``map_end``, the end of
        the map's window) each move every unit they stand for, not only their
        own, and finding those can build the whole map."""
        if self.data["op"] != "move_session":
            return
        raw = (
            [self.data["session_id"]]
            if (self.data.get("session_id") or "").strip()
            else self.data.get("unit_ids") or []
        )
        self._moved_ids = _unique(_canonical(u) for u in raw)
        map_end = self.data.get("map_end")
        if map_end is not None and self._moved_ids:
            from tracer.services.topics import map_read

            self._moved_ids = map_read.represented_units(
                self.project, self.lens, self._moved_ids, end=map_end
            )

    # ── shared ────────────────────────────────────────────────────────────
    def next_version(self) -> int:
        if self._next is None:
            self._next = next_version(self.project, self.lens)
        return self._next

    def current_version(self) -> int:
        return current_version(self.project, self.lens)

    def _lens_topics(self):
        return Topic.objects.select_for_update(of=("self",)).filter(
            project=self.project, lens=self.lens
        )

    def lock(self, ids, *, merged_ok: bool = False) -> list[Topic]:
        wanted = {str(topic_id) for topic_id in ids}
        topics = list(self._lens_topics().filter(id__in=wanted).order_by("id"))
        if len(topics) != len(wanted):
            raise _Refused(self.gm.not_found("Topic not found"))
        if not merged_ok and any(t.status == TopicStatus.MERGED for t in topics):
            raise _Refused(self.gm.bad_request("A merged topic can't be changed."))
        return topics

    def shown(self, ids) -> list[str]:
        """Of ``ids``, the lens's topics shown now, read after this change
        saved them: only those may have their alerts back."""
        wanted = {str(topic_id) for topic_id in ids or [] if topic_id}
        if not wanted:
            return []
        rows = Topic.objects.filter(
            project=self.project,
            lens=self.lens,
            id__in=wanted,
            status__in=OPEN_TOPICS,
        ).values_list("id", flat=True)
        return sorted(str(topic_id) for topic_id in rows)

    def open_target(self, topic_id, message: str) -> Topic:
        target: Topic | None = (
            self._lens_topics().filter(id=topic_id, status__in=OPEN_TOPICS).first()
        )
        if target is None:
            raise _Refused(self.gm.bad_request(message))
        return target

    def refuse_list_lens(self) -> None:
        if _lens_mode(self.config, self.lens) == "list":
            raise _conflict(
                self.gm, "Topics in this grouping come from its list.", LIST_LENS
            )

    def sort_progress(self, held_by=None) -> dict:
        """A new topic's progress: nothing sorted yet of the lens's last 30
        days, or of what the topic ``held_by`` holds of them (a split's
        parts sort only the units of the topic split into them)."""
        from tracer.services.topics import store

        window = (self.now - SORT_WINDOW, self.now)
        if held_by is not None:
            rows = store.assignments(
                self.project, self.lens, window=window, topic_ids=[str(held_by.id)]
            )
            total = max(_count(rows), 1)
        else:
            unit = getattr(self.config, "unit", None) or "sessions"
            total = _count(store.facts(self.project, unit=unit, window=window))
        return {
            "done": 0,
            "total": min(total, MAX_SORT_TOTAL),
            "started_at": self.now.isoformat(),
            "finished_at": None,
        }

    def facts(self, unit_ids) -> list:
        """The units' readings, with only what placing them needs: they are
        read while the project is locked, and a move from the map can carry
        thousands, each reading with its text and a vector per lens."""
        from tracer.services.topics import store

        unit = getattr(self.config, "unit", None) or "sessions"
        rows = store.facts(self.project, unit=unit, unit_ids=set(unit_ids))
        return list(rows.only("project_id", "unit_id", "started_at", "deleted"))

    def place(self, facts, topic_id, version: int) -> None:
        """A person's placement of ``facts`` in a topic (None for Other), in
        one write however many there are (a move from the map can carry
        thousands)."""
        from tracer.services.topics import store

        store.assign_many(
            self.project,
            self.lens,
            facts,
            str(topic_id) if topic_id else None,
            assigned_by="human",
            taxonomy_version=version,
        )

    def places_of(self, unit_ids, rows) -> dict[str, tuple]:
        """Where each of ``unit_ids`` is by its assignment in ``rows``, as
        ``store.note_took`` notes it (UNPLACED: it has none)."""
        from tracer.services.topics import store

        placed = store.placed_now(rows)
        unplaced = (None, None, store.UNPLACED, None)
        return {unit_id: placed.get(unit_id, unplaced) for unit_id in unit_ids}

    def seed(self, topic, unit_ids, version: int) -> int:
        """Places the sessions ``unit_ids`` in an added ``topic`` as a
        person's, and notes where each was, so undoing the add or removing
        the topic gives it back. Returns how many sessions were found."""
        from tracer.services.topics import store

        facts = self.facts(unit_ids) if unit_ids else []
        if not facts:
            return 0
        found = [str(fact.unit_id) for fact in facts]
        moves = self.places_of(
            found, store.assignments(self.project, self.lens, unit_ids=set(found))
        )
        self.place(facts, topic.id, version)
        topic.origin_ref = store.note_took(topic.origin_ref, moves, self.now)
        self._save(topic, "origin_ref")
        return len(facts)

    def give_back(self, topics) -> int:
        """Puts every session an added topic still holds of those it took
        back where it was (its topic, subtopic, placer and distance), and
        drops the topic's note of them. Returns how many."""
        from tracer.services.topics import store

        returned = 0
        for topic in topics:
            ref = _ref(topic)
            note = ref.pop(store.TOOK, None)
            if not isinstance(note, dict):
                continue
            returned += store.give_back(
                self.project, self.lens, topic.id, note, self.next_version(), self.now
            )
            topic.origin_ref = ref
            self._save(topic, "origin_ref")
        return returned

    def refill(self, topics, removed) -> None:
        """An added topic removed while it sorted comes back sorting again,
        with the sessions it was made from (its sessions went back when it
        was removed)."""
        for topic in topics:
            ref = _ref(topic)
            if str(topic.id) not in removed or not _adds(topic):
                continue
            seed = ref.get("seed")
            if not isinstance(seed, dict):
                seed = {}
            self.seed(topic, seed.get("unit_ids") or [], self.next_version())
            topic.sort_progress = self.sort_progress()
            self._save(topic, "sort_progress")

    def new_topic(self, **fields) -> Topic:
        return Topic.objects.create(
            project=self.project,
            lens=self.lens,
            status=TopicStatus.CANDIDATE,
            origin=TopicOrigin.USER,
            human_locked=True,
            named_by="human",
            first_seen_at=self.now,
            **fields,
        )

    def _save(self, topic, *fields) -> None:
        topic.save(update_fields=[*fields, "updated_at"])

    # ── ops ───────────────────────────────────────────────────────────────
    def rename(self) -> _Done:
        (topic,) = self.lock(self.data["topic_ids"])
        name = self.data["name"].strip()
        payload = {"topic_ids": [str(topic.id)], "from": topic.name, "name": name}
        fields = ["name", "human_locked", "named_by"]
        if self.data.get("description") is not None:
            payload["description"] = self.data["description"].strip()
            payload["description_from"] = topic.description
            topic.description = payload["description"]
            fields.append("description")
        topic.name = name
        topic.human_locked = True
        topic.named_by = "human"
        self._save(topic, *fields)
        topic_alerts.rename_for_topic(self.project, topic)
        return _Done(payload, [str(topic.id)], self.next_version())

    def hide(self) -> _Done:
        topics = self.lock(self.data["topic_ids"])
        # A topic still sorting in was never filled, and one a person added
        # is theirs to take back, sorted or not: hiding removes it, and the
        # sessions it holds go back to their topics, to be sorted again. A
        # person's topic that finished with nothing to seed it ("Couldn't
        # sort") holds nothing: hiding removes it too, with nothing to give
        # back or sort again.
        unsorted = {str(t.id) for t in topics if _unsorted(t)}
        removed = [
            str(t.id)
            for t in topics
            if _sorting(t) or _adds(t) or str(t.id) in unsorted
        ]
        resort = [tid for tid in removed if tid not in unsorted]
        self.give_back([t for t in topics if str(t.id) in removed])
        payload: dict[str, Any] = {
            "topic_ids": [str(t.id) for t in topics],
            "names": _names(topics),
            "from_status": {str(t.id): t.status for t in topics},
            "removed": removed,
        }
        for topic in topics:
            topic.status = TopicStatus.HIDDEN
            if str(topic.id) in removed:
                topic.origin_ref = {**_ref(topic), "removed": True}
            self._save(topic, "status", "origin_ref")
        return _Done(
            payload,
            payload["topic_ids"],
            self.next_version(),
            resort,
            mute=list(payload["topic_ids"]),
            mute_reason="topic_hidden",
        )

    def unhide(self) -> _Done:
        topics = self.lock(self.data["topic_ids"])
        if any(topic.status != TopicStatus.HIDDEN for topic in topics):
            raise _Refused(
                self.gm.bad_request("Only hidden topics can be shown again.")
            )
        removed = [str(t.id) for t in topics if _ref(t).get("removed")]
        for topic in topics:
            ref = _ref(topic)
            ref.pop("removed", None)
            topic.status = TopicStatus.ACTIVE
            topic.origin_ref = ref
            self._save(topic, "status", "origin_ref")
        self.refill(topics, removed)
        payload: dict[str, Any] = {
            "topic_ids": [str(t.id) for t in topics],
            "names": _names(topics),
            "removed": removed,
        }
        return _Done(
            payload,
            payload["topic_ids"],
            self.next_version(),
            removed,
            restore=list(payload["topic_ids"]),
        )

    def merge(self) -> _Done:
        topics = self.lock(self.data["topic_ids"])
        target = self.open_target(
            self.data["into"], "Choose a topic of the same lens to merge into."
        )
        payload = {
            "topic_ids": [str(t.id) for t in topics],
            "into": str(target.id),
            "names": _names(topics),
            "into_name": target.name,
            "from_status": {str(t.id): t.status for t in topics},
        }
        for topic in topics:
            topic.status = TopicStatus.MERGED
            topic.merged_into = target
            self._save(topic, "status", "merged_into")
        affected = [*payload["topic_ids"], str(target.id)]
        return _Done(
            payload,
            affected,
            self.next_version(),
            mute=list(payload["topic_ids"]),
            mute_reason="topic_merged",
        )

    def _status_before_merge(self, topic_id: str) -> str:
        merge = (
            TopicEdit.objects.filter(
                project=self.project,
                lens=self.lens,
                op="merge",
                payload__topic_ids__contains=[topic_id],
            )
            .order_by("-at")
            .first()
        )
        before = (merge.payload.get("from_status") or {}) if merge else {}
        status_before = before.get(topic_id)
        if status_before in (*OPEN_TOPICS, TopicStatus.HIDDEN):
            return cast(str, status_before)
        return TopicStatus.ACTIVE

    def unmerge(self) -> _Done:
        topics = self.lock(self.data["topic_ids"], merged_ok=True)
        if any(topic.status != TopicStatus.MERGED for topic in topics):
            raise _Refused(self.gm.bad_request("Only merged topics can be unmerged."))
        into_by = {str(t.id): str(t.merged_into_id) for t in topics}
        targets = _names(Topic.objects.filter(id__in=set(into_by.values())))
        first = into_by[str(topics[0].id)]
        for topic in topics:
            topic.status = self._status_before_merge(str(topic.id))
            topic.merged_into = None
            self._save(topic, "status", "merged_into")
        payload: dict[str, Any] = {
            "topic_ids": [str(t.id) for t in topics],
            "names": _names(topics),
            "into": first,
            "into_name": targets.get(first, ""),
            "into_by": into_by,
        }
        # A topic hidden before its merge goes back to hidden, so its alerts
        # stay off.
        return _Done(
            payload,
            payload["topic_ids"],
            self.next_version(),
            restore=self.shown(payload["topic_ids"]),
        )

    def add(self) -> _Done:
        if self.lens not in lens_ids(self.config):
            raise _Refused(self.gm.bad_request("Choose a grouping."))
        self.refuse_list_lens()
        name = " ".join(self.data["name"].split())
        taken = self._lens_topics().filter(status__in=OPEN_TOPICS)
        names = taken.values_list("name", flat=True)
        if any(_casefold(other) == _casefold(name) for other in names):
            raise _conflict(
                self.gm, f'A topic named "{name}" already exists.', ALREADY_EXISTS
            )
        examples = list(self.data.get("examples") or [])[:MAX_EXAMPLES]
        description = (self.data.get("description") or "").strip()
        if not description and examples:
            quoted = ", ".join(f'"{example}"' for example in examples)
            description = f"Matches phrases like {quoted}."
        description = description or f"{name}."
        unit_ids = _unique(_canonical(u) for u in self.data.get("unit_ids") or [])
        unit_ids = unit_ids[:MAX_UNIT_IDS]
        version = self.next_version()
        topic = self.new_topic(
            name=name,
            description=description,
            examples=examples,
            created_version=version,
            origin_ref={"seed": {"unit_ids": unit_ids}} if unit_ids else {},
            sort_progress=self.sort_progress(),
        )
        payload = {
            "topic_ids": [str(topic.id)],
            "names": {str(topic.id): topic.name},
            "unit_ids_count": self.seed(topic, unit_ids, version),
        }
        return _Done(payload, [str(topic.id)], version, [str(topic.id)])

    def split(self) -> _Done:
        (source,) = self.lock(self.data["topic_ids"])
        if source.status not in OPEN_TOPICS:
            raise _Refused(self.gm.bad_request("Only a shown topic can be split."))
        if _sorting(source):
            raise _conflict(self.gm, "This topic is still sorting.", STILL_SORTING)
        self.refuse_list_lens()
        parts = self.data["parts"]
        if any(_casefold(part["name"]) == _casefold(source.name) for part in parts):
            raise _Refused(self.gm.bad_request("Each new topic needs its own name."))
        children = {
            _casefold(child.name): child
            for child in Topic.objects.filter(
                project=self.project, lens=self.lens, parent=source
            )
        }
        lens_topic_ids = None
        version = self.next_version()
        # The parts sort only what the source holds: that is the progress
        # denominator from the first write, as the re-sort counts it.
        progress = self.sort_progress(held_by=source)
        made, shown = [], []
        for part in parts:
            name = " ".join(part["name"].split())
            sub_topic_id = part.get("sub_topic_id")
            if sub_topic_id:
                if lens_topic_ids is None:
                    lens_topic_ids = {
                        str(topic_id)
                        for topic_id in Topic.objects.filter(
                            project=self.project, lens=self.lens
                        ).values_list("id", flat=True)
                    }
                if str(sub_topic_id) not in lens_topic_ids:
                    raise _Refused(
                        self.gm.bad_request("Choose a subtopic of this topic.")
                    )
            elif _casefold(name) in children:
                sub_topic_id = children[_casefold(name)].id
            units = _unique(_canonical(u) for u in part.get("unit_ids") or [])
            units = units[:MAX_UNIT_IDS]
            seed: dict[str, object] = (
                {"sub_topic_id": str(sub_topic_id)}
                if sub_topic_id
                else {"unit_ids": units}
            )
            topic = self.new_topic(
                name=name,
                description=f"Split from {source.name}.",
                parent=source.parent,
                created_version=version,
                origin_ref={"split_from": str(source.id), "seed": seed},
                sort_progress=progress,
            )
            made.append(topic)
            shown.append(
                {
                    "topic_id": str(topic.id),
                    "name": name,
                    "sub_topic_id": str(sub_topic_id) if sub_topic_id else None,
                    "seed_units": 0 if sub_topic_id else len(units),
                }
            )
        payload = {
            "topic_ids": [str(source.id)],
            "names": {**_names([source]), **_names(made)},
            "from_status": {str(source.id): source.status},
            "parts": shown,
        }
        # The source stays on the list, sorting, while its sessions sort into
        # the parts; the re-sort hides it once every part has finished.
        source.sort_progress = dict(progress)
        source.origin_ref = {**_ref(source), "split_into": [str(t.id) for t in made]}
        self._save(source, "sort_progress", "origin_ref")
        made_ids = [str(t.id) for t in made]
        return _Done(payload, made_ids, version, [*made_ids, str(source.id)])

    def move_session(self) -> _Done:
        unit_ids = self._moved_ids
        into = self.data.get("into")
        target = None
        if into:
            target = self.open_target(into, "Choose a topic of this grouping.")
        # Read again under the lock: a unit removed since is left out.
        facts = self.facts(unit_ids)
        if not facts:
            raise _Refused(self.gm.not_found("These sessions aren't sorted yet."))
        from tracer.services.topics import store

        found = [str(fact.unit_id) for fact in facts]
        rows = list(store.assignments(self.project, self.lens, unit_ids=set(found)))
        held = {
            str(row.unit_id): (str(row.topic_id) if row.topic_id else None)
            for row in rows
        }
        # The whole place of each, with its subtopic, placer and distance, so
        # Undo gives it back as it was, not as a person's.
        was = self.places_of(found, rows)
        version = self.current_version()
        self.place(facts, target.id if target else None, version)
        placed = set(found)
        payload: dict[str, Any] = {
            "unit_ids": found,
            "into": str(target.id) if target else None,
            "into_name": target.name if target else None,
            "from": {unit_id: held.get(unit_id) for unit_id in found},
            "skipped": [u for u in unit_ids if u not in placed],
            **store.note_took({}, was, self.now, at_most=len(was)),
        }
        affected = _unique([payload["into"], *payload["from"].values()])
        return _Done(payload, affected, version)

    def reorder(self) -> _Done:
        order = _unique(str(topic_id) for topic_id in self.data["order"])
        topics = {str(t.id): t for t in self.lock(order)}
        moved_ids = [str(topic_id) for topic_id in self.data.get("topic_ids") or []]
        if moved_ids and moved_ids[0] not in topics:
            raise _Refused(self.gm.bad_request("Choose a topic in the new order."))
        others = list(self._lens_topics().exclude(id__in=order))
        before = {
            str(t.id): t.position
            for t in [*topics.values(), *others]
            if t.position is not None or str(t.id) in topics
        }
        for index, topic_id in enumerate(order):
            topics[topic_id].position = index
            self._save(topics[topic_id], "position")
        for topic in others:
            if topic.position is not None:
                topic.position = None
                self._save(topic, "position")
        moved = None
        if moved_ids:
            moved_id = moved_ids[0]
            moved = {
                "topic_id": moved_id,
                "name": topics[moved_id].name,
                # Counted from 1, as the list shows it.
                "position": order.index(moved_id) + 1,
            }
        payload = {"order": order, "from_positions": before, "moved": moved}
        return _Done(payload, moved_ids or order, self.current_version())

    def mark_handoff(self) -> _Done:
        topics = self.lock(self.data["topic_ids"])
        if any(topic.status not in OPEN_TOPICS for topic in topics):
            raise _Refused(self.gm.bad_request("Only shown topics can be marked."))
        payload: dict[str, Any] = {
            "topic_ids": [str(t.id) for t in topics],
            "names": _names(topics),
            "from": {str(t.id): bool(t.expected_handoff) for t in topics},
        }
        for topic in topics:
            topic.expected_handoff = True
            self._save(topic, "expected_handoff")
        return _Done(payload, payload["topic_ids"], self.next_version())

    # ── undo ──────────────────────────────────────────────────────────────
    def _undo_target(self) -> TopicEdit:
        target = TopicEdit.objects.filter(
            id=self.data["edit_id"], project=self.project, lens=self.lens
        ).first()
        if target is None:
            raise _Refused(self.gm.not_found("Change not found"))
        if target.op in NOT_UNDOABLE_OPS:
            raise _conflict(self.gm, "That change can't be undone here.", NOT_UNDOABLE)
        if target.at < self.now - UNDO_WINDOW:
            raise _conflict(
                self.gm, "Changes can be undone for 24 hours.", UNDO_EXPIRED
            )
        edits = TopicEdit.objects.filter(project=self.project, lens=self.lens)
        undos = list(edits.filter(op="undo", at__gte=target.at))
        undone = {str((undo.payload or {}).get("edit_id")) for undo in undos}
        if str(target.id) in undone:
            raise _conflict(self.gm, "That change was already undone.", ALREADY_UNDONE)
        mine = _touched(target.payload)
        my_units = set((target.payload or {}).get("unit_ids") or [])
        later = edits.filter(at__gt=target.at).exclude(op="undo")
        for edit in later.exclude(id=target.id):
            if str(edit.id) in undone:
                continue
            payload = edit.payload or {}
            stale = (
                (target.op == "reorder" and edit.op == "reorder")
                or bool(mine & _touched(payload))
                or (
                    target.op == edit.op == "move_session"
                    and bool(my_units & set(payload.get("unit_ids") or []))
                )
            )
            if stale:
                raise _conflict(
                    self.gm,
                    "This topic changed after that. Undo the newer change first.",
                    UNDO_STALE,
                )
        return target

    def undo(self) -> _Done:
        target = self._undo_target()
        payload = target.payload or {}
        inverse = getattr(self, f"_undo_{target.op}")
        applied, resort_ids = inverse(payload)
        kept = self._undoes_newest(target, resort_ids)
        version = (
            self.current_version()
            if target.op in KEEP_VERSION_OPS or kept
            else self.next_version()
        )
        if kept:
            # A split suggestion is kept per topic and version: one read
            # since the change no longer fits the list the undo restored.
            from django.core.cache import cache

            from tracer.views.topics.edit_tools import split_cache_key

            cache.delete_many(
                [split_cache_key(key, version) for key in _touched(payload)]
            )
        record = {"edit_id": str(target.id), "op": target.op, "applied": applied}
        # Undoing a hide, merge or split shows its topics again (a split's
        # source); those back on the list get their alerts back.
        restore = (
            self.shown(payload.get("topic_ids") or [])
            if target.op in SHOWN_BY_UNDO_OPS
            else []
        )
        return _Done(
            record, sorted(_touched(payload)), version, resort_ids, restore=restore
        )

    def _undoes_newest(self, target: TopicEdit, resort_ids) -> bool:
        """Whether undoing ``target`` keeps the lens's version: the change
        made the newest version, its undo sorts nothing again, and no topic
        of the lens is sorting. The list is then back as it was, so a
        change and its undo count as one version rather than two. A
        re-sort stops when the version moves under it, so an undo that a
        running or new re-sort must notice still makes a new one."""
        if resort_ids or not target.taxonomy_version:
            return False
        if target.taxonomy_version != self.current_version():
            return False
        # Only topics on the list count: a hidden or removed one (the parts
        # of an undone split) is sorted by nothing the version could stop.
        topics = Topic.objects.filter(
            project=self.project, lens=self.lens, status__in=OPEN_TOPICS
        )
        progress = topics.values_list("sort_progress", flat=True)
        return not any(_sorting_progress(p) for p in progress)

    def _undo_rename(self, payload):
        (topic,) = self.lock(payload.get("topic_ids") or [])
        topic.name = payload.get("from") or topic.name
        fields = ["name"]
        if "description_from" in payload:
            topic.description = payload.get("description_from") or ""
            fields.append("description")
        self._save(topic, *fields)
        topic_alerts.rename_for_topic(self.project, topic)
        return {"topic_ids": [str(topic.id)], "name": topic.name}, []

    def _undo_hide(self, payload):
        topics = self.lock(payload.get("topic_ids") or [])
        before = payload.get("from_status") or {}
        removed = [str(i) for i in payload.get("removed") or []]
        for topic in topics:
            ref = _ref(topic)
            ref.pop("removed", None)
            topic.status = before.get(str(topic.id)) or TopicStatus.ACTIVE
            topic.origin_ref = ref
            self._save(topic, "status", "origin_ref")
        self.refill(topics, removed)
        return {"topic_ids": [str(t.id) for t in topics], "status": before}, removed

    def _undo_unhide(self, payload):
        topics = self.lock(payload.get("topic_ids") or [])
        removed = [str(i) for i in payload.get("removed") or []]
        self.give_back([t for t in topics if str(t.id) in removed])
        for topic in topics:
            topic.status = TopicStatus.HIDDEN
            if str(topic.id) in removed:
                topic.origin_ref = {**_ref(topic), "removed": True}
            self._save(topic, "status", "origin_ref")
        return {"topic_ids": [str(t.id) for t in topics], "status": "hidden"}, removed

    def _undo_merge(self, payload):
        topics = self.lock(payload.get("topic_ids") or [], merged_ok=True)
        before = payload.get("from_status") or {}
        for topic in topics:
            topic.status = before.get(str(topic.id)) or TopicStatus.ACTIVE
            topic.merged_into = None
            self._save(topic, "status", "merged_into")
        return {"topic_ids": [str(t.id) for t in topics], "merged_into": None}, []

    def _undo_unmerge(self, payload):
        topics = self.lock(payload.get("topic_ids") or [], merged_ok=True)
        into_by = payload.get("into_by") or {}
        targets = {
            str(t.id): t
            for t in self._lens_topics().filter(
                id__in={into_by.get(str(t.id)) or payload.get("into") for t in topics}
            )
        }
        for topic in topics:
            target = targets.get(into_by.get(str(topic.id)) or payload.get("into"))
            if target is None:
                raise _Refused(self.gm.not_found("Topic not found"))
            topic.status = TopicStatus.MERGED
            topic.merged_into = target
            self._save(topic, "status", "merged_into")
        return {"topic_ids": [str(t.id) for t in topics], "merged": True}, []

    def _remove(self, topics) -> list[str]:
        for topic in topics:
            topic.status = TopicStatus.HIDDEN
            topic.origin_ref = {**_ref(topic), "removed": True}
            fields = ["status", "origin_ref"]
            # A removed topic sorts nothing more: its sort ends here, so it
            # never reads as sorting.
            if _sorting(topic):
                topic.sort_progress = {
                    **topic.sort_progress,
                    "finished_at": self.now.isoformat(),
                }
                fields.append("sort_progress")
            self._save(topic, *fields)
        return [str(t.id) for t in topics]

    def _undo_add(self, payload):
        topics = self.lock(payload.get("topic_ids") or [])
        # Every session the topic took goes straight back where it was. The
        # re-sort only drops the topic's centroid and sends a session it took
        # with no note (an add from before notes were kept) to the nearest
        # kept topic.
        returned = self.give_back(topics)
        removed = self._remove(topics)
        return {"removed": removed, "returned": returned}, removed

    def _undo_split(self, payload):
        (source,) = self.lock(payload.get("topic_ids") or [])
        parts = [
            part.get("topic_id")
            for part in payload.get("parts") or []
            if isinstance(part, dict) and part.get("topic_id")
        ]
        # The parts' sessions go straight back to the source, rather than
        # through a re-sort of the whole lens, which could not seed a source
        # without a centroid and left every topic sorting.
        returned = self._return_to(source, parts) if parts else 0
        removed = self._remove(self.lock(parts)) if parts else []
        ref = _ref(source)
        ref.pop("split_into", None)
        before = payload.get("from_status") or {}
        source.status = before.get(str(source.id)) or TopicStatus.ACTIVE
        source.origin_ref = ref
        progress = (
            source.sort_progress if isinstance(source.sort_progress, dict) else {}
        )
        fields = ["status", "origin_ref"]
        if progress.get("started_at") and not progress.get("finished_at"):
            source.sort_progress = {**progress, "finished_at": self.now.isoformat()}
            fields.append("sort_progress")
        self._save(source, *fields)
        applied = {
            "topic_ids": [str(source.id)],
            "removed": removed,
            "returned": returned,
        }
        # Re-sorting drops the removed parts' centroids; the source keeps its
        # sessions and its centroid, so it is not sorted again.
        return applied, removed

    def _return_to(self, source, part_ids) -> int:
        """Puts every session the split's parts hold back in ``source``, with
        the sub-topic it had there (a part keeps it), and a person's own
        placements as theirs. Returns how many."""
        from tracer.models.topics import TopicAssignment

        rows = TopicAssignment.no_workspace_objects.filter(
            project=self.project, lens=self.lens, topic_id__in=part_ids
        )
        return rows.update(
            topic_id=source.id,
            taxonomy_version=self.current_version(),
            updated_at=self.now,
        )

    def _undo_move_session(self, payload):
        from tracer.services.topics import store

        before = payload.get("from") or {}
        facts = self.facts(list(before))
        version = self.current_version()
        note = store.took_note(payload)
        if note is not None:
            into = payload.get("into")
            if into:
                # A session moved into a topic whose night has not ended waits
                # for it (``night.spot``): put in it, it is given back as well.
                rows = store.assignments(self.project, self.lens, unit_ids=set(before))
                waiting = rows.filter(topic=None, sub_topic_id=into)
                waiting.update(topic_id=into, sub_topic_id=None)
            store.give_back(self.project, self.lens, into, note, version, self.now)
        else:
            # A move from before the whole place was noted knows the topic
            # alone, so it is given back as a person's.
            by_topic: dict = {}
            for fact in facts:
                by_topic.setdefault(before.get(str(fact.unit_id)), []).append(fact)
            for topic_id, group in by_topic.items():
                self.place(group, topic_id, version)
        return {"unit_ids": [str(fact.unit_id) for fact in facts]}, []

    def _undo_reorder(self, payload):
        before = payload.get("from_positions") or {}
        for topic in self._lens_topics():
            position = before.get(str(topic.id))
            if topic.position != position:
                topic.position = position
                self._save(topic, "position")
        return {"positions": before}, []

    def _undo_mark_handoff(self, payload):
        topics = self.lock(payload.get("topic_ids") or [])
        before = payload.get("from") or {}
        for topic in topics:
            topic.expected_handoff = bool(before.get(str(topic.id)))
            self._save(topic, "expected_handoff")
        return {"topic_ids": [str(t.id) for t in topics]}, []


class TopicEditsView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicLensQuerySerializer,
        responses={200: TopicEditsResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """A lens's newest taxonomy version and its last changes, newest
        first."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        lens = data["lens"]
        version = current_version(project, lens)
        listed = _list_versions(project, lens, version)
        edits = TopicEdit.objects.filter(project=project, lens=lens)
        started = _list_started(project, lens)
        if started is not None:
            # Only the current list's changes: a list made again (a reseed)
            # starts over, and its older changes would fill the window.
            edits = edits.filter(at__gte=started)
        edits = edits.select_related("actor").order_by("-at", "-id")[:EDITS_SHOWN]
        # Hidden topics are found again here (Edit topics), each with Show it.
        # A removed one (a topic a person added) is gone: Undo in its toast
        # brings it back. Containment keeps rows with no "removed" key.
        hidden = (
            Topic.objects.filter(
                project=project,
                lens=lens,
                status=TopicStatus.HIDDEN,
                parent__isnull=True,
            )
            .exclude(origin_ref__contains={"removed": True})
            .order_by("name")[:HIDDEN_SHOWN]
        )
        return self._gm.success_response(
            {
                "version": version,
                **listed,
                "edits": [_edit_item(edit) for edit in edits],
                "hidden": [{"id": str(t.id), "name": t.name} for t in hidden],
            }
        )

    def _needs_sorting(self):
        return self._gm.custom_error_response(
            status.HTTP_409_CONFLICT,
            "Sorting isn't available in this build.",
            code=NEEDS_SORTING,
        )

    @topics_gated
    @validated_request(
        request_serializer=TopicEditV2RequestSerializer,
        responses={
            200: TopicEditV2ResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Change one lens's topics: rename, hide, unhide, merge, unmerge,
        split, add, move sessions, reorder, mark an expected hand-off, or
        undo an earlier change. Returns the recorded edit, the taxonomy
        version it made or kept, whether sessions are sorted again, and how
        to undo it."""
        data = request.validated_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        off = topics_off(self._gm, config)
        if off:
            return off
        op = data["op"]
        if op in ("add", "split") and start_resort is None:
            return self._needs_sorting()
        change = _Change(self._gm, request, project, config, data)
        change.read_first()
        try:
            with transaction.atomic():
                # As a source delete takes it, before the topics and the units
                # this change locks: neither waits on what the other holds.
                lock_project(project)
                done = getattr(change, op)()
                if done.resort_ids and start_resort is None:
                    raise _Refused(self._needs_sorting())
                if done.restore:
                    # Only mutes the sweep made for a hidden or merged topic
                    # are lifted; a mute a person chose stays.
                    topic_alerts.restore_for_topics(project, done.restore)
                if done.mute:
                    # A hidden or merged topic's alerts stop watching now,
                    # and Show it or Unmerge turns them back on.
                    topic_alerts.disable_for_topics(
                        project, done.mute, done.mute_reason, skip_muted=True
                    )
                edit = TopicEdit.objects.create(
                    project=project,
                    lens=change.lens,
                    op=op,
                    payload=done.payload,
                    actor=request.user,
                    taxonomy_version=done.version or None,
                )
        except _Refused as refused:
            return refused.response
        except IntegrityError:
            return edit_conflict(self._gm)
        if done.resort_ids:
            # Refused above when the build has no starter.
            assert start_resort is not None
            # After the commit, so the workflow reads the change. A start
            # that fails leaves the topics sorting until the next re-sort of
            # the lens picks them up.
            try:
                start_resort(
                    str(project.id),
                    str(project.organization_id),
                    change.lens,
                    done.resort_ids,
                    str(edit.id),
                )
            except Exception:  # noqa: BLE001 - the change is saved either way
                logger.exception(
                    "topics_resort_start_failed",
                    project_id=str(project.id),
                    lens=change.lens,
                    edit_id=str(edit.id),
                )
        return self._gm.success_response(
            {
                "edit_id": edit.id,
                "taxonomy_version": done.version,
                "resort": "queued" if done.resort_ids else "none",
                "topic_ids": done.topic_ids,
                "undo": None if op == "undo" else {"op": "undo", "edit_id": edit.id},
                # How many units a move placed (a dot from the map moves
                # every unit it stands for).
                "moved": (
                    len(done.payload.get("unit_ids") or [])
                    if op == "move_session"
                    else None
                ),
            }
        )

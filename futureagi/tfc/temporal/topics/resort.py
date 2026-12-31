"""Sort a lens's sessions again after a person changed its topics.

Adding a topic, splitting one, removing a topic that was still sorting, and
accepting or tracking a topic all start ``TopicResortWorkflow`` for the lens
(one per project and lens; a start while one runs joins it). Its one
activity recomputes from the database, so a change that lands mid-run is
picked up by another pass:

1. Every topic of the lens keeps the centroid it has, hidden and merged ones
   too, so their sessions stay put and read as Other or as the target. A
   topic removed, or split into others, loses its centroid.
2. The topics sorted are the ones a change asked for or left sorting (an
   added, accepted, tracked or split-off topic), never one the pipeline
   found that nobody touched. Each is seeded: from its last centroid (an
   undo), the vector it was given, its review item's centroid, the sessions
   of the subtopic it came from, the sessions it was made from, or else its
   name, description and example phrases embedded the way the lens's
   sessions were. One nothing can seed finishes at once, with the reason.
3. Sessions move only towards what changed; every other session stays where
   it is:
   - a topic being sorted takes the sessions that belong in it more than in
     any other topic: by the model's word, else those nearer to it than to
     the topic that holds them (any session of a topic with no centroid, and
     any in Other, when close enough);
   - a topic split into others gives its sessions only to its parts: a part
     made from a subtopic takes exactly that subtopic's sessions (with or
     without vectors), any other part the ones nearest it; the rest stay
     with the split topic and read as Other once it is hidden;
   - the sessions of a part removed again (an undone split) go back to the
     topic it was split from, and a removed topic's other sessions go to
     the nearest kept topic, else Other;
   - a person's own placements are never replaced.
   A topic a person added notes where each session it takes was, in the
   batch that moves it, with the topics being sorted locked for the batch;
   undoing the add (or removing the topic) puts each one back there, and a
   batch that finds its topic removed gives back what it just moved.
   The last 30 days are sorted 50 at a time; each sorting topic's progress
   counts up as it goes. A pass that finds the lens changed under it stops
   and the next pass starts over, and a pass that fails marks its topics
   finished with an error rather than leaving them sorting.
4. A topic split into others stays on the list, sorting, until every part
   has finished; then it is hidden. When a part could not sort it stays
   shown, and when every part was removed it is whole again.

Which of the sessions a change may move belong to what changed is asked of the
fast model (``ee.agenthub.topics.claim``) for a project read with a model, and
goes by their vectors otherwise, or where the model can't be reached. Its cost
is not billed: Topics bills per unit read. Topics' licence and switch are
checked again first.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

# The workflow sandbox re-imports this module; what only the activity uses
# passes through. Django is imported inside the functions that read it.
with workflow.unsafe.imports_passed_through():
    import numpy as np
    import structlog

    # _in_thread heartbeats (activities._heartbeating) while the work runs.
    from tfc.temporal.topics.activities import _in_thread

logger = structlog.get_logger(__name__)

WINDOW_DAYS = 30
# A re-sort moves the sessions of suggestions merged in the last day (the
# nightly refit, of the last 90).
MERGED_DAYS = 1
MAX_FACTS = 20000
# Sessions placed in one transaction, which holds the project: a drain, a
# delete, an edit or a trace's arrival waits for it. As many as a drain takes.
BATCH = 50
MAX_PASSES = 3
MAX_SEED_UNITS = 500
DEFAULT_MIN_SIM = 0.55
IMPORT_FAILED = "Topics couldn't load in this build."
OPEN_STATUSES = ("active", "candidate")
RESORTING_STATUSES = ("live", "backfilling")
DISCOVERED = "discovered"
USER = "user"
HUMAN = "human"
# Why a topic finished without its sessions: nothing could seed it, its
# pass failed, or (a split topic) a part could not sort.
NO_SEED = "no_seed"
FAILED = "failed"
SPLIT_INCOMPLETE = "split_incomplete"

RESORT_TIMEOUT = timedelta(minutes=60)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
RESORT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=3,
)
# The activity's input (CONTRACT §2.3); the organization is read from the
# project.
ACTIVITY_KEYS = ("project_id", "lens", "topic_ids", "edit_id")


# ─── Workflow ────────────────────────────────────────────────────────────────
@workflow.defn
class TopicResortWorkflow:
    @workflow.run
    async def run(self, input: dict) -> dict:
        payload = {key: input.get(key) for key in ACTIVITY_KEYS}
        moved: dict = await workflow.execute_activity(
            "topics_resort_lens",
            payload,
            start_to_close_timeout=RESORT_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RESORT_RETRY,
        )
        return moved


# ─── Activity ────────────────────────────────────────────────────────────────
def _require_license(organization_id: str) -> None:
    """Refuse for good when the organization may not use Topics; retry
    entitlement outages."""
    from tfc.ee_gating import (
        ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )

    try:
        check_ee_feature(EEFeature.TOPICS, org_id=str(organization_id))
    except FeatureUnavailable as exc:
        if entitlements_unavailable(exc):
            raise ApplicationError(
                ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
                type="CapabilityUnavailable",
            ) from None
        raise ApplicationError(
            "Topics isn't available to this organization.",
            "license",
            type="CapabilityDenied",
            non_retryable=True,
        ) from None


def _ee_modules():
    try:
        from ee.agenthub.topics import assign, embed
    except ImportError as exc:
        raise ApplicationError(
            IMPORT_FAILED, type="TopicsImportError", non_retryable=True
        ) from exc
    return assign, embed


def run_resort_input(input: dict) -> dict:
    """The activity's work, in a database thread: the licence, the switch
    and the project's Topics status, then ``run_resort``."""
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig
    from tracer.services.topics import gate

    projects = Project.no_workspace_objects.filter(id=input["project_id"])
    if input.get("organization_id"):
        projects = projects.filter(organization_id=input["organization_id"])
    project = projects.select_related("organization").first()
    if project is None:
        return {"moved": 0}
    _require_license(str(project.organization_id))
    if not gate.enabled_for(project.organization):
        return {"moved": 0}
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    if config is None or config.status not in RESORTING_STATUSES:
        return {"moved": 0}
    _ee_modules()
    return run_resort(
        str(project.id),
        input["lens"],
        topic_ids=list(input.get("topic_ids") or []),
        edit_id=input.get("edit_id"),
    )


@activity.defn
async def topics_resort_lens(input: dict) -> dict:
    moved: dict = await _in_thread(run_resort_input, input)
    return moved


# ─── The re-sort itself ──────────────────────────────────────────────────────
def _now():
    from django.utils import timezone

    return timezone.now()


def _current_version(project, lens: str) -> int:
    from tracer.views.topics._common import current_version

    return current_version(project, lens)


def _unit(vector) -> np.ndarray | None:
    from tracer.services.topics.add_preview import unit_vector

    return unit_vector(vector)


def _mean(vectors: list) -> np.ndarray | None:
    rows = [row for row in vectors if row is not None]
    if not rows:
        return None
    width = Counter(len(row) for row in rows).most_common(1)[0][0]
    rows = [row for row in rows if len(row) == width]
    return _unit(np.mean(np.asarray(rows, dtype=float), axis=0))


def _ref(topic) -> dict:
    return topic.origin_ref if isinstance(topic.origin_ref, dict) else {}


def _excluded(topic) -> bool:
    """A topic whose sessions must go elsewhere: deleted, removed, or split
    into other topics."""
    from tracer.services.topics.add_preview import excluded

    return excluded(topic)


def _progress(topic) -> dict:
    progress = getattr(topic, "sort_progress", None)
    return progress if isinstance(progress, dict) else {}


def _sorting(topic) -> bool:
    progress = _progress(topic)
    return bool(progress.get("started_at")) and not progress.get("finished_at")


def _pending(topic, requested: set, with_centroid: set) -> bool:
    """Whether a pass picks the topic up: one still sorting, a requested
    topic that has never sorted, or a person's topic with no centroid that
    has never sorted (an accepted suggestion whose sorting never started).
    A topic that finished sorting, and one the pipeline found, are not."""
    if _excluded(topic):
        return False
    key = str(topic.id)
    if _sorting(topic):
        return key in requested or topic.status in OPEN_STATUSES
    if _progress(topic):
        return False
    return key in requested or (
        topic.status in OPEN_STATUSES
        and (topic.origin or DISCOVERED) != DISCOVERED
        and key not in with_centroid
    )


def _sub_parts(topics) -> dict[str, tuple[str, str]]:
    """{part id: (source id, subtopic id)} of the parts made from a subtopic
    of a topic that is split into them now."""
    by_id = {str(topic.id): topic for topic in topics}
    found = {}
    for source in topics:
        for part_id in _split_parts(source):
            part = by_id.get(part_id)
            if part is None or _excluded(part):
                continue
            seed = _ref(part).get("seed") or {}
            sub = seed.get("sub_topic_id") if isinstance(seed, dict) else None
            if sub and str(_ref(part).get("split_from") or "") == str(source.id):
                found[part_id] = (str(source.id), str(sub))
    return found


def _fact_vector(fact, lens: str):
    vector = getattr(fact, "vec", None)
    if vector is None:
        vector = (getattr(fact, "embeddings", None) or {}).get(lens)
    return vector if isinstance(vector, list | tuple) and vector else None


def _count(facts) -> int:
    if hasattr(facts, "filter") and hasattr(facts, "count"):
        counted: int = facts.count()
        return counted
    return len(list(facts))


def _lens_facts(store, project, unit: str, lens: str, model: str, window) -> list:
    """The window's units with a vector for ``lens`` from ``model`` (``vec``)
    and their answer in it (``said``), newest first, at most MAX_FACTS."""
    facts = store.facts(project, unit=unit, window=window)
    if hasattr(facts, "filter"):
        from django.db.models.fields.json import KeyTransform

        facts = (
            facts.filter(embed_model=model, embeddings__has_key=lens)
            .defer("embeddings", "lens_readings", "quotes", "attrs", "evals")
            .annotate(
                vec=KeyTransform(lens, "embeddings"),
                said=KeyTransform(lens, "lens_readings"),
            )
            .order_by("-started_at")
        )
        return list(facts[:MAX_FACTS])
    kept = [
        fact
        for fact in facts
        if (fact.embed_model or "") == model and _fact_vector(fact, lens) is not None
    ]
    kept.sort(key=lambda fact: fact.started_at, reverse=True)
    return kept[:MAX_FACTS]


def _vectors_of(store, project, unit_ids, lens: str, model: str) -> list:
    if not unit_ids:
        return []
    facts = store.facts(project, unit_ids=set(unit_ids))
    return [
        _fact_vector(fact, lens)
        for fact in facts
        if (getattr(fact, "embed_model", "") or "") == model
    ]


class _Seeds:
    """Where a topic without a centroid gets its first one."""

    def __init__(self, store, project, config, lens, model, window):
        self.store = store
        self.project = project
        self.config = config
        self.lens = lens
        self.model = model
        self.window = window
        self._sample = None

    def _given(self, topic):
        seed = _ref(topic).get("seed") or {}
        vector = seed.get("vector") if isinstance(seed, dict) else None
        if not vector:
            return None
        if seed.get("embed_model") and seed.get("embed_model") != self.model:
            return None
        return _unit(vector)

    def _review(self, topic):
        from tracer.models.topics import TopicReviewItem

        review_id = _ref(topic).get("review_id")
        if not review_id:
            return None
        item = TopicReviewItem.no_workspace_objects.filter(
            id=review_id, project=self.project
        ).first()
        if item is None or (item.embed_model or "") != self.model:
            return None
        return _unit(item.centroid) if item.centroid else None

    def _subtopic(self, topic):
        seed = _ref(topic).get("seed") or {}
        sub_topic_id = seed.get("sub_topic_id") if isinstance(seed, dict) else None
        if not sub_topic_id:
            return None
        source = _ref(topic).get("split_from")
        rows = self.store.assignments(
            self.project,
            self.lens,
            window=self.window,
            topic_ids=[str(source)] if source else None,
        )
        if hasattr(rows, "filter"):
            rows = rows.filter(sub_topic_id=sub_topic_id)
        unit_ids = [
            str(row.unit_id)
            for row in rows
            if str(getattr(row, "sub_topic_id", "") or "") == str(sub_topic_id)
        ][:MAX_SEED_UNITS]
        return self._mean_of(unit_ids)

    def _units(self, topic):
        seed = _ref(topic).get("seed") or {}
        unit_ids = seed.get("unit_ids") if isinstance(seed, dict) else None
        if not unit_ids:
            return None
        return self._mean_of([str(unit_id) for unit_id in unit_ids][:MAX_SEED_UNITS])

    def _mean_of(self, unit_ids):
        vectors = _vectors_of(self.store, self.project, unit_ids, self.lens, self.model)
        return _mean(vectors)

    def _text(self, topic):
        from tracer.services.topics import add_preview

        texts = add_preview.seed_texts(
            topic.name, topic.description, getattr(topic, "examples", None) or []
        )
        if not texts:
            return None
        if self._sample is None:
            self._sample = add_preview.lens_sample(
                self.project, self.config, self.lens, window=self.window
            )
        if self._sample.embed_model != self.model:
            return None
        try:
            seed = add_preview.text_seed(texts, self._sample)
        except add_preview.PreviewUnavailable:
            return None
        return _unit(seed) if seed is not None else None

    def first(self, topic):
        """A seed for a topic with no centroid of the model in any version
        (``lens_centroids`` already restored a topic's last one): the vector
        it was given, its review item's centroid, its subtopic's sessions,
        the sessions it was made from, else its own words. None when none of
        them can be compared with the lens's sessions."""
        steps = (self._given, self._review, self._subtopic, self._units, self._text)
        for step in steps:
            vector = step(topic)
            if vector is not None:
                return vector
        return None


def _set_progress(topic, progress: dict) -> None:
    from tracer.models.topics import Topic

    topic.sort_progress = progress
    Topic.no_workspace_objects.filter(id=topic.id).update(sort_progress=progress)


def _one_pass(
    store, assign, embed, project, config, lens, requested, version, now, final=True
):
    """One re-sort of the lens at ``version``; returns how many units moved
    to another topic. Unless it is the ``final`` pass, it stops before it
    writes a centroid when the lens's version has moved: the next pass starts
    from the lens as it is then."""
    from tracer.models.topics import Topic, TopicCentroid

    unit = getattr(config, "unit", None) or "sessions"
    window = (now - timedelta(days=WINDOW_DAYS), now)
    returned = _return_stranded(project, lens, version, now)
    topics = list(Topic.no_workspace_objects.filter(project=project, lens=lens))
    _drop_expired_notes(store, topics, now)
    with_centroid = {
        str(topic_id)
        for topic_id in TopicCentroid.no_workspace_objects.filter(
            project=project, lens=lens
        ).values_list("topic_id", flat=True)
    }

    _, active = store.active_centroids(project, lens)
    models = Counter(row.embed_model or "" for row in active if row.embed_model)
    model = (
        models.most_common(1)[0][0]
        if models
        else (getattr(config, "embed_model", "") or "")
    )
    if not model:
        from tracer.services.topics import add_preview

        sample = add_preview.lens_sample(project, config, lens, window=window)
        model = sample.embed_model
    pending = [topic for topic in topics if _pending(topic, requested, with_centroid)]
    # A topic the pipeline found is sorted only when a change asks for it;
    # one an earlier pass left sorting is finished here, where it is, with
    # the reason (it would read "Sorting" for good).
    tracked = [
        topic
        for topic in pending
        if str(topic.id) in requested or (topic.origin or DISCOVERED) != DISCOVERED
    ]
    stuck_at = now.isoformat()
    for topic in pending:
        if topic not in tracked:
            _set_progress(
                topic, {**_progress(topic), "error": NO_SEED, "finished_at": stuck_at}
            )

    # The centroid set: every kept topic's own (its newest when the active
    # set lacks it, which also restores a topic after an undo), then seeds
    # for the topics being sorted.
    from tracer.services.topics.add_preview import lens_centroids

    vectors = lens_centroids(project, lens, model, active=active) if model else {}
    seeds = _Seeds(store, project, config, lens, model, window)
    for topic in tracked if model else []:
        key = str(topic.id)
        if key in vectors:
            continue
        vector = seeds.first(topic)
        if vector is not None:
            vectors[key] = vector
    sizes = Counter(len(vector) for vector in vectors.values()).most_common(1)
    if sizes:
        size = sizes[0][0]
        vectors = {key: vec for key, vec in vectors.items() if len(vec) == size}
    # A part made from a subtopic sorts by its subtopic, vector or not. Any
    # other topic nothing can seed (a seed of another model or size can't be
    # compared) finishes at once, with the reason, rather than reading
    # "Sorting" for good.
    by_sub = _sub_parts(topics)
    unseeded = {
        str(topic.id)
        for topic in tracked
        if str(topic.id) not in vectors and str(topic.id) not in by_sub
    }
    total = min(_count(store.facts(project, unit=unit, window=window)), MAX_FACTS)
    # A pass that only fills split parts (with the topics split into them)
    # counts what the split topics hold from its first write, as its sort
    # pass does, not every unit of the lens (the rows read 4,426 before
    # turning to 512).
    if tracked and all(
        _ref(topic).get("split_from") or _split_parts(topic) for topic in tracked
    ):
        scope = {str(topic.id) for topic in tracked}
        scope |= {
            str(_ref(topic)["split_from"])
            for topic in tracked
            if _ref(topic).get("split_from")
        }
        total = _held_count(store, project, lens, window, scope)
    started = now.isoformat()
    for topic in tracked:
        if _sorting(topic):
            progress = {**_progress(topic), "done": 0, "total": total}
        else:
            progress = {
                "done": 0,
                "total": total,
                "started_at": started,
                "finished_at": None,
            }
        progress.pop("error", None)
        if str(topic.id) in unseeded:
            progress.update(error=NO_SEED, finished_at=stuck_at)
        _set_progress(topic, progress)
    sorting = [topic for topic in tracked if str(topic.id) not in unseeded]
    sorting_ids = {str(topic.id) for topic in sorting}
    # A split topic's progress follows its parts'.
    waiting = [
        topic
        for topic in topics
        if _sorting(topic) and any(part in sorting_ids for part in _split_parts(topic))
    ]
    try:
        moved = returned + _claim_subs(project, lens, by_sub, window, version, now)
        moved += _claim_members(store, project, lens, tracked, window, version, now)
        return moved + _assign_pass(
            store,
            assign,
            embed,
            project,
            config,
            lens,
            _Pass(
                topics=topics,
                vectors=vectors,
                sorting=sorting,
                waiting=waiting,
                by_sub=by_sub,
                version=version,
                window=window,
                model=model,
                total=total,
                now=now,
                final=final,
            ),
        )
    except Exception:
        # A pass that fails after marking its topics sorting must not leave
        # them sorting for good: they (and a split source waiting on them)
        # read as finished with an error, and a retry or a later change sorts
        # them again.
        failed = _now().isoformat()
        for topic in [*sorting, *waiting]:
            _set_progress(
                topic, {**_progress(topic), "error": FAILED, "finished_at": failed}
            )
        raise


def _split_parts(topic) -> list:
    return [str(part) for part in _ref(topic).get("split_into") or []]


def _return_stranded(project, lens: str, version: int, now) -> int:
    """Puts the sessions a removed part of a split still holds back in the
    topic it was split from (an undo returns them at once; these are the
    ones a pass running meanwhile placed there, or a part hidden while it
    sorted). Returns how many."""
    from django.db import transaction

    from tracer.models.topics import Topic, TopicAssignment
    from tracer.services.topics import store

    topics = list(Topic.no_workspace_objects.filter(project=project, lens=lens))
    by_id = {str(topic.id): topic for topic in topics}
    returned = 0
    for topic in topics:
        ref = _ref(topic)
        source = by_id.get(str(ref.get("split_from") or ""))
        if not ref.get("removed") or source is None or source.deleted:
            continue
        rows = TopicAssignment.no_workspace_objects.filter(
            project=project, lens=lens, topic_id=topic.id
        )
        with transaction.atomic():
            store.lock_project(project)
            returned += rows.update(
                topic_id=source.id, taxonomy_version=version, updated_at=now
            )
    return returned


def _claim_subs(project, lens: str, by_sub: dict, window, version: int, now) -> int:
    """Each part made from a subtopic takes every session of that subtopic
    its split topic holds over the window, with or without a vector, and
    keeps the subtopic (so an undo puts it back as it was); a person's own
    placements stay. Under the two topics' locks, re-read, so an undo that
    lands meanwhile is never overwritten. Returns how many moved."""
    from django.db import transaction

    from tracer.models.topics import Topic, TopicAssignment
    from tracer.services.topics import store

    moved = 0
    for part_id, (source_id, sub_id) in by_sub.items():
        with transaction.atomic():
            store.lock_project(project)
            pair = Topic.no_workspace_objects.select_for_update().filter(
                id__in=[source_id, part_id]
            )
            locked = {str(topic.id): topic for topic in pair.order_by("id")}
            source, part = locked.get(source_id), locked.get(part_id)
            if (
                source is None
                or part is None
                or _excluded(part)
                or part_id not in _split_parts(source)
            ):
                continue
            rows = TopicAssignment.no_workspace_objects.filter(
                project=project,
                lens=lens,
                topic_id=source_id,
                sub_topic_id=sub_id,
                started_at__gte=window[0],
                started_at__lte=window[1],
            ).exclude(assigned_by=HUMAN)
            moved += rows.update(
                topic_id=part_id, taxonomy_version=version, updated_at=now
            )
    return moved


def _claim_members(store, project, lens: str, sorting, window, version, now) -> int:
    """A suggestion added as a topic takes every session it was found in
    (the units the nightly run grouped into it, marked on their reading by
    ``store.mark_suggestion``) that is still in Other, with or without a
    vector: the island the map drew for it. Under the topic's lock, re-read,
    so an undo that lands meanwhile is never overwritten. A person's own
    placements stay. Returns how many moved."""
    from django.db import transaction

    from tracer.models.topics import Topic

    moved = 0
    for topic in sorting:
        review_id = _ref(topic).get("review_id")
        if not review_id:
            continue
        # Finding them looks at every reading in Other, so before the lock;
        # under it, only those found and still there are moved: not those that
        # a nightly run has put aside since, for a topic it has made since.
        members = store.suggestion_units(project, lens, review_id, window=window)
        found = list(members.values_list("pk", flat=True))
        if not found:
            continue
        with transaction.atomic():
            store.lock_project(project)
            locked = (
                Topic.no_workspace_objects.select_for_update()
                .filter(id=topic.id)
                .first()
            )
            if locked is None or _excluded(locked):
                continue
            members = store.suggestion_units(project, lens, review_id, window=window)
            moved += members.filter(pk__in=found).update(
                topic_id=topic.id,
                sub_topic_id=None,
                distance=None,
                assigned_by="centroid",
                taxonomy_version=version,
                updated_at=now,
            )
    return moved


def _absorb_merged(project, lens: str, config, now) -> int:
    """The sessions of suggestions merged into a topic lately go into it now
    (``refit.absorb_merged``), not only at the nightly refit: a merge starts
    a re-sort that asks for no topic."""
    try:
        from ee.agenthub.topics import refit
    except ImportError:
        return 0
    model = getattr(config, "embed_model", "") or ""
    return int(refit.absorb_merged(project, lens, now, model, days=MERGED_DAYS) or 0)


@dataclass
class _Pass:
    """What one pass sorts with."""

    topics: list
    vectors: dict
    sorting: list
    waiting: list
    by_sub: dict
    version: int
    window: tuple
    model: str
    total: int
    now: object
    final: bool = True


class _Rules:
    """Which topics may take a session, by the topic that holds it. Only a
    change moves sessions: a topic being sorted takes the ones nearer to it
    than to their own topic, a split topic gives its own to its parts, and a
    removed topic's go to the nearest kept topic. Everything else stays."""

    def __init__(self, topics, rows, sorting, by_sub):
        self.row_of = {str(row.topic_id): row for row in rows}
        by_id = {str(topic.id): topic for topic in topics}
        self.excluded = {str(t.id) for t in topics if _excluded(t)}
        self.sources: set[str] = set()
        self.part_of: dict[str, str] = {}
        self.parts: dict[str, list] = {}
        for topic in topics:
            key = str(topic.id)
            for part_id in _split_parts(topic):
                self.sources.add(key)
                part = by_id.get(part_id)
                if part is None or _excluded(part):
                    continue
                self.part_of[part_id] = key
                # A part made from a subtopic took its sessions already.
                if part_id in self.row_of and part_id not in by_sub:
                    self.parts.setdefault(key, []).append(self.row_of[part_id])
        self.free = [
            self.row_of[str(topic.id)]
            for topic in sorting
            if str(topic.id) in self.row_of and str(topic.id) not in self.part_of
        ]
        self.free_ids = {str(row.topic_id) for row in self.free}
        kept = [
            row
            for key, row in self.row_of.items()
            if key not in self.excluded
            and key not in self.part_of
            and key not in self.free_ids
        ]
        self.rehome = [*kept, *self.free]

    def claimers(self, held: str | None) -> list:
        """The centroids that may take a session ``held`` holds (None is
        Other); the one it reaches first takes it, else it stays."""
        if held in self.part_of:
            return []
        if held in self.sources:
            return self.parts.get(held, [])
        if held in self.excluded:
            return self.rehome
        own = self.row_of.get(held) if held else None
        if own is None or held in self.free_ids:
            return self.free
        return [*self.free, own] if self.free else []


def _split_scope(rules: _Rules, sorting) -> set[str] | None:
    """The topics a pass that only fills split parts moves units between:
    each part and the topic split into it. None when any other topic sorts
    too, since then any unit of the lens may move."""
    ids = [str(topic.id) for topic in sorting]
    if not ids or any(key not in rules.part_of for key in ids):
        return None
    return {*ids, *(rules.part_of[key] for key in ids)}


def _held_count(store, project, lens: str, window, topic_ids) -> int:
    """How many of the window's units the given topics hold, at least 1."""
    rows = store.assignments(project, lens, window=window, topic_ids=sorted(topic_ids))
    if hasattr(rows, "filter") and hasattr(rows, "count"):
        return max(int(rows.count()), 1)
    return max(len(list(rows)), 1)


def _placed(store, project, lens: str, facts) -> dict[str, tuple]:
    """{unit id: (the topic that holds it, who put it there)} of the facts
    that are sorted, BATCH at a time: the lens may hold many times the
    sessions a pass looks at."""
    found = {}
    for start in range(0, len(facts), BATCH):
        unit_ids = {str(fact.unit_id) for fact in facts[start : start + BATCH]}
        rows = store.assignments(project, lens, unit_ids=unit_ids)
        if hasattr(rows, "only"):
            rows = rows.only("unit_id", "topic_id", "assigned_by")
        for row in rows:
            held = str(row.topic_id) if row.topic_id else None
            found[str(row.unit_id)] = (held, row.assigned_by)
    return found


def _claims(store, project, config, lens: str, facts, rules: _Rules, p: _Pass) -> dict:
    """{unit id: the topic the model says takes it, None when it stays}
    (``ee.agenthub.topics.claim``) of the sessions the change may move. {}
    where the project reads without a model, or it can't be asked; a session
    left out goes by its vector."""
    from ee.agenthub.insights.llm import Spend
    from ee.agenthub.topics import assign, choose, claim, drain, summarise

    if config.basic_only or drain._gate_denied(project.organization_id):
        return {}
    lenses = summarise.resolve_lenses(drain.lens_specs(config.lenses, [lens]))
    if not lenses or lenses[0]["mode"] == "list":
        return {}
    placed = _placed(store, project, lens, facts)
    offered: dict[str | None, tuple[frozenset, np.ndarray]] = {}
    sessions = []
    for fact in facts:
        reading = getattr(fact, "said", None)
        held, by = placed.get(str(fact.unit_id), (None, ""))
        if not isinstance(reading, dict) or by == HUMAN:
            continue
        if held not in offered:
            takers = [r for r in rules.claimers(held) if str(r.topic_id) != held]
            offered[held] = (
                frozenset(str(r.topic_id) for r in takers),
                np.asarray([r.vector for r in takers], dtype=float),
            )
        ids, vectors = offered[held]
        answer = str(reading.get("answer") or "")
        vector = _unit(_fact_vector(fact, lens))
        if (
            not ids
            or vector is None
            or not assign.takes_part(lens, answer, fact.failure_present)
        ):
            continue
        sessions.append(
            claim.Session(
                unit_id=str(fact.unit_id),
                statement=choose.statement(reading),
                takers=ids,
                nearness=float((vectors @ vector).max()),
                may_stay=held not in rules.sources and held not in rules.excluded,
            )
        )
    if not sessions:
        return {}
    from ee.agenthub.topics import billing

    try:
        if billing.cap_reached(
            project.organization, project, n_units=min(len(sessions), BATCH)
        ):
            return {}
    except billing.CreditCheckUnavailable:
        logger.warning(
            "topics_resort_credit_check_unavailable", project_id=str(project.pk)
        )
        return {}
    spend = Spend()
    claimed: dict = claim.claims(
        choose.question_of(lenses[0]),
        assign.topic_choices(project, lens),
        assign._parents(project, lens),
        sessions,
        spend=spend,
        going=lambda: p.final or _current_version(project, lens) == p.version,
    )
    logger.info(
        "topics_resort_asked",
        project_id=str(project.pk),
        lens=lens,
        sessions=len(sessions),
        cost_usd=round(spend.cost_usd, 6),
    )
    billing.charge_units(
        project.organization,
        project,
        min(len(sessions), BATCH),
        spend,
        f"resort:{project.id}:{lens}:{p.version}",
    )
    return claimed


def _assign_pass(store, assign, embed, project, config, lens, p: _Pass) -> int:
    """Writes the centroids and moves the window's units the change asks to
    move (``_Rules``); returns how many moved to another topic.

    A unit keeps its subtopic where it stays and when a part of its split
    topic takes it, so undoing the split gives back exactly what it took.
    Unless it is the final pass, it stops when the lens's version moves
    under it, leaving its topics sorting for the next pass."""
    from django.db import transaction

    from tracer.models.topics import Topic, TopicCentroid
    from tracer.services.topics import night

    unit = getattr(config, "unit", None) or "sessions"
    version, total = p.version, p.total

    # Write the centroids under the current version; drop excluded ones. The
    # project is held for it, as a refit holds it to write a version: whichever
    # comes second sees what the first one wrote. Everyone waits for it
    # meanwhile, so a version's centroids are written in one statement.
    excluded = [str(topic.id) for topic in p.topics if _excluded(topic)]
    of_lens = TopicCentroid.no_workspace_objects.filter(project=project, lens=lens)
    values = [
        {
            "topic_id": topic_id,
            "vector": [float(x) for x in vector],
            "member_count": 0,
            "embed_model": p.model,
            "frozen_at": p.now,
        }
        for topic_id, vector in p.vectors.items()
    ]

    def centroids_in(taxonomy_version: int) -> list[TopicCentroid]:
        return [
            TopicCentroid(
                project=project, lens=lens, taxonomy_version=taxonomy_version, **fields
            )
            for fields in values
        ]

    with transaction.atomic():
        store.lock_project(project)
        if not p.final and _current_version(project, lens) != version:
            return 0
        of_lens.filter(taxonomy_version=version, topic_id__in=excluded).delete()
        TopicCentroid.no_workspace_objects.bulk_create(
            centroids_in(version),
            update_conflicts=True,
            unique_fields=["project", "lens", "taxonomy_version", "topic"],
            update_fields=[
                "vector",
                "member_count",
                "embed_model",
                "frozen_at",
                "updated_at",
            ],
        )
        # New units go by the newest centroids. When a refit has written those
        # since the final pass read the lens, they lack the topics it had not
        # seen: only those are added, the rest stay as the refit made them.
        newest, _ = store.active_centroids(project, lens)
        if newest > version:
            TopicCentroid.no_workspace_objects.bulk_create(
                centroids_in(newest), ignore_conflicts=True
            )
    rows = list(
        TopicCentroid.no_workspace_objects.filter(
            project=project,
            lens=lens,
            taxonomy_version=version,
            topic_id__in=list(p.vectors),
        )
    )

    thresholds = getattr(embed, "ASSIGN_MIN_SIM", None) or {}
    sim = float(thresholds.get(p.model, thresholds.get("*", DEFAULT_MIN_SIM)))
    facts = (
        _lens_facts(store, project, unit, lens, p.model, p.window)
        if rows and p.model
        else []
    )
    rules = _Rules(p.topics, rows, p.sorting, p.by_sub)
    parent_of = {str(t.id): str(t.parent_id) for t in p.topics if t.parent_id}
    claimed = _claims(store, project, config, lens, facts, rules, p)
    noting = {str(topic.id) for topic in p.sorting if _adds(topic)}
    sorting_ids = sorted(str(topic.id) for topic in p.sorting)
    moved = 0
    members: Counter = Counter()
    done = 0
    # A split moves only what the split topic holds: its progress counts
    # those units, not every unit of the lens the pass reads.
    scope = _split_scope(rules, p.sorting)
    if scope is not None:
        total = _held_count(store, project, lens, p.window, scope)
    scoped = 0
    for start in range(0, len(facts), BATCH):
        if not p.final and _current_version(project, lens) != version:
            return moved
        batch = facts[start : start + BATCH]
        matrix = np.asarray([_fact_vector(fact, lens) for fact in batch], dtype=float)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        matrix = matrix / np.where(norms == 0, 1, norms)
        with transaction.atomic():
            # The project before the units and their topics, as a person's
            # change takes them: neither waits for what the other holds.
            store.lock_project(project)
            # The topics being sorted stay locked for the batch: an undo or a
            # removal waits for it, and one that landed before it takes
            # nothing more. What an added topic takes is noted in the same
            # transaction, so undoing the add gives every session back.
            gone = _lock_gone(sorting_ids)
            # An added topic takes only what its note can name, so undoing
            # the add gives back every session it took.
            room = _note_room(store, noting)
            existing = {
                str(row.unit_id): row
                for row in store.assignments(
                    project, lens, unit_ids={str(fact.unit_id) for fact in batch}
                )
            }
            held_by = []
            waits_at: dict[int, str] = {}
            for i, fact in enumerate(batch):
                current = existing.get(str(fact.unit_id))
                held = getattr(current, "topic_id", None)
                held_by.append(str(held) if held else None)
                sub_id = getattr(current, "sub_topic_id", None)
                if sub_id and not held:
                    waits_at[i] = str(sub_id)
            # Those a nightly run under way has sorted, and into which topic.
            homes = night.homes(waits_at.values())
            goals = {i: homes[at][0] for i, at in waits_at.items() if at in homes}
            found: dict[int, tuple] = {}
            for held in set(held_by):
                claimers = [
                    row for row in rules.claimers(held) if str(row.topic_id) not in gone
                ]
                if not claimers:
                    continue
                index = []
                for i, h in enumerate(held_by):
                    if h != held:
                        continue
                    unit_id = str(batch[i].unit_id)
                    if unit_id not in claimed:
                        index.append(i)
                        continue
                    # What the model said; a topic gone since takes nothing.
                    taker = claimed[unit_id]
                    row = rules.row_of.get(taker or "")
                    if taker and not {taker, parent_of.get(taker)} & gone:
                        near = (
                            round(1.0 - float(matrix[i] @ np.asarray(row.vector)), 6)
                            if row is not None and len(row.vector) == matrix.shape[1]
                            else None
                        )
                        found[i] = (taker, near)
                if not index:
                    continue
                for i, hit in zip(
                    index, assign.nearest(matrix[index], claimers, sim), strict=True
                ):
                    if not _waits_nearer(rules, goals.get(i), matrix[i], hit[1]):
                        found[i] = hit
            took: dict[str, dict] = {}
            for i, fact in enumerate(batch):
                current = existing.get(str(fact.unit_id))
                held = held_by[i]
                # A person's own placement stays; the store refuses it anyway.
                if getattr(current, "assigned_by", "") == HUMAN:
                    members[held] += 1
                    continue
                hit, distance = found.get(i, (None, None))
                # A session is in a topic, and in one of its subtopics.
                hit_sub = str(hit) if hit and str(hit) in parent_of else None
                hit = parent_of[hit_sub] if hit_sub else hit
                if hit and str(hit) != held and room.get(str(hit), 1) <= 0:
                    hit = hit_sub = None
                topic_id = str(hit) if hit else held
                if topic_id == held and not hit:
                    distance = getattr(current, "distance", None)
                members[topic_id] += 1
                unchanged = current is not None and held == topic_id
                written = getattr(current, "taxonomy_version", 0) or 0
                stale = current is None or written < version
                if unchanged and not stale:
                    continue
                # One that waits for a nightly run's end names no topic: where
                # it waits is not a subtopic to keep in the one that takes it.
                keeps_sub = unchanged or (
                    held is not None and rules.part_of.get(topic_id or "") == held
                )
                placed = store.assign(
                    project,
                    lens,
                    fact,
                    topic_id,
                    sub_topic_id=(
                        str(current.sub_topic_id)
                        if keeps_sub
                        and current is not None
                        and getattr(current, "sub_topic_id", None)
                        else hit_sub
                    ),
                    distance=distance,
                    assigned_by="centroid",
                    taxonomy_version=version,
                )
                if placed is None:
                    # Removed since the pass read it: no topic holds it.
                    members[topic_id] -= 1
                    continue
                if not unchanged:
                    moved += 1
                    if topic_id in noting:
                        room[topic_id] = room.get(topic_id, 0) - 1
                        moves = took.setdefault(topic_id, {})
                        moves[str(fact.unit_id)] = _placed_before(store, current)
            _keep_notes(store, project, lens, took, p.now)
        done += len(batch)
        if scope is not None:
            scoped += sum(1 for held in held_by if held in scope)
        counted = scoped if scope is not None else done
        progress = {"done": min(counted, total), "total": total}
        for topic in [*p.sorting, *p.waiting]:
            _set_progress(topic, {**_progress(topic), **progress})

    for row in rows:
        TopicCentroid.no_workspace_objects.filter(id=row.id).update(
            member_count=members.get(str(row.topic_id), 0)
        )

    finished = _now().isoformat()
    for topic in p.sorting:
        ended = {"done": total, "total": total, "finished_at": finished}
        _set_progress(topic, {**_progress(topic), **ended})
        if topic.status == "candidate" and topic.origin == "user":
            Topic.no_workspace_objects.filter(id=topic.id, status="candidate").update(
                status="active"
            )
    _finish_splits(project, lens, finished)
    if p.model and not getattr(config, "embed_model", None):
        config.embed_model = p.model
        type(config).no_workspace_objects.filter(id=config.id).update(
            embed_model=p.model
        )
    return moved


def _adds(topic) -> bool:
    """A topic a person added (not a part of a split topic): it notes where
    each session it takes was, so undoing the add gives it back."""
    return (topic.origin or DISCOVERED) == USER and not _ref(topic).get("split_from")


def _lock_gone(topic_ids: list[str]) -> set[str]:
    """Locks the topics being sorted (in id order, as the edits do) for the
    caller's transaction; returns those removed, split or deleted since the
    pass began, which take nothing more."""
    from tracer.models.topics import Topic

    if not topic_ids:
        return set()
    rows = (
        Topic.no_workspace_objects.select_for_update(no_key=True)
        .filter(id__in=topic_ids)
        .order_by("id")
    )
    kept = {str(topic.id) for topic in rows if not _excluded(topic)}
    return set(topic_ids) - kept


def _note_room(store, noting: set[str]) -> dict[str, int]:
    """{added topic id: sessions its note can still name}, read under the
    batch's lock."""
    from tracer.models.topics import Topic

    if not noting:
        return {}
    room = {}
    for topic in Topic.no_workspace_objects.filter(id__in=list(noting)):
        note = store.took_note(topic.origin_ref) or {}
        noted = sum(
            len(group.get("units") or [])
            for group in note.get("from") or []
            if isinstance(group, dict)
        )
        room[str(topic.id)] = store.MAX_NOTED - noted
    return room


def _waits_nearer(
    rules: _Rules, goal: str | None, vector, distance: float | None
) -> bool:
    """Whether a session is nearer than ``distance`` to the topic ``goal`` it
    goes to at a nightly run's end: it waits on, as one that is in the topic
    stays there."""
    own = rules.row_of.get(goal) if goal else None
    if own is None or distance is None or len(own.vector) != len(vector):
        return False
    return 1.0 - float(vector @ np.asarray(own.vector)) < distance


def _placed_before(store, current) -> tuple:
    """Where a session was before a topic took it: (topic id, sub-topic id,
    placed by, distance); no place when it had no assignment."""
    if current is None:
        return (None, None, store.UNPLACED, None)
    placed: tuple = store.placed_now([current])[str(current.unit_id)]
    return placed


def _keep_notes(store, project, lens: str, took: dict, now) -> None:
    """Adds what each added topic took in this batch to its note, under the
    batch's lock. A topic removed meanwhile (an undo that landed during the
    batch) gives those sessions straight back."""
    from tracer.models.topics import Topic

    if not took:
        return
    for topic in Topic.no_workspace_objects.filter(id__in=list(took)).order_by("id"):
        moves = took[str(topic.id)]
        if _excluded(topic):
            note = store.note_took({}, moves, now)[store.TOOK]
            store.give_back(
                project, lens, topic.id, note, _current_version(project, lens), now
            )
            continue
        Topic.no_workspace_objects.filter(id=topic.id).update(
            origin_ref=store.note_took(topic.origin_ref, moves, now)
        )


def _drop_expired_notes(store, topics, now) -> None:
    """Drops the notes of what added topics took once the add can no longer
    be undone."""
    from django.db import transaction

    from tracer.models.topics import Topic

    expired = [str(t.id) for t in topics if store.note_expired(t.origin_ref, now)]
    for topic_id in expired:
        with transaction.atomic():
            row = (
                Topic.no_workspace_objects.select_for_update(no_key=True)
                .filter(id=topic_id)
                .first()
            )
            if row is None or not store.note_expired(row.origin_ref, now):
                continue
            ref = dict(_ref(row))
            ref.pop(store.TOOK, None)
            Topic.no_workspace_objects.filter(id=topic_id).update(origin_ref=ref)


def _finish_splits(project, lens: str, finished: str) -> None:
    """A split topic stays on the list, sorting, until every part it was split
    into has finished sorting; then it is hidden. When a part could not sort
    it stays shown, finished with the reason; when every part was removed it
    is whole again. Read again under the topics' locks, so an undo that lands
    meanwhile wins."""
    from django.db import transaction

    from tracer.models.topics import Topic

    with transaction.atomic():
        topics = list(Topic.no_workspace_objects.filter(project=project, lens=lens))
        split = [str(t.id) for t in topics if _split_parts(t)]
        if not split:
            return
        by_id = {str(topic.id): topic for topic in topics}
        locked = Topic.no_workspace_objects.select_for_update().filter(id__in=split)
        for source in locked.order_by("id"):
            parts = [by_id.get(part) for part in _split_parts(source)]
            if source.status not in OPEN_STATUSES or not parts:
                continue
            live = [part for part in parts if part is not None and not _excluded(part)]
            if any(_sorting(part) for part in live):
                continue
            progress = {**_progress(source), "finished_at": finished}
            progress.pop("error", None)
            fields: dict = {"sort_progress": progress}
            if not live:
                ref = dict(_ref(source))
                ref.pop("split_into", None)
                fields["origin_ref"] = ref
            elif any(_progress(part).get("error") for part in live):
                progress["error"] = SPLIT_INCOMPLETE
            else:
                fields["status"] = "hidden"
            Topic.no_workspace_objects.filter(id=source.id).update(**fields)


def run_resort(project_id, lens: str, *, topic_ids, edit_id=None, now=None) -> dict:
    """Sort the lens's last 30 days again around its topics as they are now,
    up to MAX_PASSES times while edits keep landing (only the last pass runs
    to the end whatever lands). Returns {"moved": n}."""
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig
    from tracer.services.topics import analytics, store

    project = Project.no_workspace_objects.filter(id=project_id).first()
    if project is None:
        return {"moved": 0}
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    if config is None:
        return {"moved": 0}
    assign, embed = _ee_modules()
    requested = {str(topic_id) for topic_id in topic_ids or []}
    moved = _absorb_merged(project, lens, config, now or _now())
    passes = 0
    while passes < MAX_PASSES:
        passes += 1
        version = _current_version(project, lens)
        moved += _one_pass(
            store,
            assign,
            embed,
            project,
            config,
            lens,
            requested,
            version,
            now or _now(),
            final=passes == MAX_PASSES,
        )
        if _current_version(project, lens) == version:
            break
    # An undo that landed during the last pass finds its sessions back too.
    moved += _return_stranded(
        project, lens, _current_version(project, lens), now or _now()
    )
    if moved:
        # The last of them may have moved after the topics' progress was
        # written, which is what drops the reads' copies.
        analytics.note_moved(project)
    logger.info(
        "topics_resorted",
        project_id=str(project_id),
        lens=lens,
        moved=moved,
        passes=passes,
        edit_id=str(edit_id) if edit_id else None,
    )
    return {"moved": moved}

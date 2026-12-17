"""Sort a lens's sessions again after a person changed its topics.

Adding a topic, splitting one, removing a topic that was still sorting, and
accepting or tracking a topic all start ``TopicResortWorkflow`` for the lens
(one per project and lens; a start while one runs joins it). Its one
activity recomputes from the database, so a change that lands mid-run is
picked up by another pass:

1. Every topic of the lens keeps the centroid it has, hidden and merged ones
   too, so their sessions stay put and read as Other or as the target. A
   topic removed, or split into others, loses its centroid.
2. A topic still sorting, or one with no centroid yet, is seeded: from its
   last centroid (an undo), the vector it was given, its review item's
   centroid, the sessions of the subtopic it came from, the sessions it was
   made from, or else its name, description and example phrases embedded the
   way the lens's sessions were.
3. The last 30 days of the lens's sessions are assigned to their nearest
   centroid again, 500 at a time. A person's own placements are never
   replaced. A session in a kept topic that has no centroid stays there
   unless a topic being sorted claims it, so a lens sorted before centroids
   were kept never loses its sessions. Each sorting topic's progress counts
   up as it goes; a topic nobody asked to sort is only marked sorting when
   it can be seeded, and a pass that fails marks its topics finished with an
   error rather than leaving them sorting.
4. A topic split into others stays on the list, sorting, until every part
   has finished; then it is hidden.

Nothing here calls a model, so there is no model gate; Topics' licence and
switch are checked again first.
"""

from __future__ import annotations

from collections import Counter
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
MAX_FACTS = 20000
BATCH = 500
MAX_PASSES = 3
MAX_SEED_UNITS = 500
DEFAULT_MIN_SIM = 0.55
IMPORT_FAILED = "Topics couldn't load in this build."
OPEN_STATUSES = ("active", "candidate")
RESORTING_STATUSES = ("live", "backfilling")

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


def _sorting(topic) -> bool:
    progress = topic.sort_progress if isinstance(topic.sort_progress, dict) else {}
    return bool(progress.get("started_at")) and not progress.get("finished_at")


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
    """The window's units with a vector for ``lens`` from ``model``, newest
    first, at most MAX_FACTS."""
    facts = store.facts(project, unit=unit, window=window)
    if hasattr(facts, "filter"):
        from django.db.models.fields.json import KeyTransform

        facts = (
            facts.filter(embed_model=model, embeddings__has_key=lens)
            .defer("embeddings", "lens_readings", "quotes", "attrs", "evals")
            .annotate(vec=KeyTransform(lens, "embeddings"))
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


def _one_pass(store, assign, embed, project, config, lens, requested, version, now):
    """One re-sort of the lens at ``version``; returns how many units moved
    to another topic."""
    from tracer.models.topics import Topic, TopicCentroid

    unit = getattr(config, "unit", None) or "sessions"
    window = (now - timedelta(days=WINDOW_DAYS), now)
    topics = list(Topic.no_workspace_objects.filter(project=project, lens=lens))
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
    if not model:
        return 0

    pending = [
        topic
        for topic in topics
        if not _excluded(topic)
        and (
            str(topic.id) in requested
            or (
                topic.status in OPEN_STATUSES
                and (_sorting(topic) or str(topic.id) not in with_centroid)
            )
        )
    ]
    pending_ids = {str(topic.id) for topic in pending}

    # The centroid set: every kept topic's own (its newest when the active
    # set lacks it, which also restores a topic after an undo), then seeds
    # for the topics still waiting for one.
    from tracer.services.topics.add_preview import lens_centroids

    vectors = lens_centroids(project, lens, model, active=active)
    seeds = _Seeds(store, project, config, lens, model, window)
    for topic in pending:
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
    # A seed of another model never reaches here; one of another size can't
    # be compared either: the topic waits for a later re-sort.
    unseeded = {key for key in pending_ids if key not in vectors}

    # The topics that show as sorting: the ones the change asked for, and any
    # other that now has a seed. A topic nobody asked to sort that nothing
    # can seed is never marked sorting (it would read "Sorting" for good);
    # one an earlier pass left sorting that way is finished here, with the
    # reason.
    tracked = [
        topic
        for topic in pending
        if str(topic.id) in requested or str(topic.id) not in unseeded
    ]
    stuck_at = now.isoformat()
    for topic in pending:
        if topic not in tracked and _sorting(topic):
            _set_progress(
                topic,
                {**topic.sort_progress, "error": "no_seed", "finished_at": stuck_at},
            )
    total = min(_count(store.facts(project, unit=unit, window=window)), MAX_FACTS)
    started = now.isoformat()
    for topic in tracked:
        if _sorting(topic):
            progress = {**topic.sort_progress, "done": 0, "total": total}
        else:
            progress = {
                "done": 0,
                "total": total,
                "started_at": started,
                "finished_at": None,
            }
        progress.pop("error", None)
        if str(topic.id) in unseeded:
            progress["error"] = "no_seed"
        _set_progress(topic, progress)
    sorting = [topic for topic in tracked if str(topic.id) not in unseeded]
    try:
        return _assign_pass(
            store,
            assign,
            embed,
            project,
            config,
            lens,
            topics,
            vectors,
            sorting,
            version,
            window,
            model,
            total,
            now,
            with_centroid,
        )
    except Exception:
        # A pass that fails after marking its topics sorting must not leave
        # them sorting for good: they (and a split source waiting on them)
        # read as finished with an error, and a retry or a later change sorts
        # them again.
        failed = _now().isoformat()
        sorting_ids = {str(topic.id) for topic in sorting}
        waiting = [
            topic
            for topic in topics
            if _sorting(topic)
            and any(str(part) in sorting_ids for part in _split_parts(topic))
        ]
        for topic in [*sorting, *waiting]:
            _set_progress(
                topic,
                {**topic.sort_progress, "error": "failed", "finished_at": failed},
            )
        raise


def _split_parts(topic) -> list:
    return [str(part) for part in _ref(topic).get("split_into") or []]


def _assign_pass(
    store,
    assign,
    embed,
    project,
    config,
    lens,
    topics,
    vectors,
    sorting,
    version,
    window,
    model,
    total,
    now,
    with_centroid,
):
    """Writes the centroids and assigns the window's units to them; returns
    how many units moved to another topic.

    A unit in a topic that has never had a centroid can't be compared with
    it, so it stays there unless a topic being sorted claims it: a lens
    sorted before centroids were kept never loses its sessions. The parts of
    such a topic split into others claim only that topic's units, and keep
    their sub-topic, so undoing the split gives back exactly what it took;
    the units no part claims stay with the split topic, which reads as Other
    once it is hidden."""
    from tracer.models.topics import Topic, TopicCentroid

    unit = getattr(config, "unit", None) or "sessions"

    # Write the centroids under the current version; drop excluded ones.
    excluded = [str(topic.id) for topic in topics if _excluded(topic)]
    TopicCentroid.no_workspace_objects.filter(
        project=project, lens=lens, taxonomy_version=version, topic_id__in=excluded
    ).delete()
    for topic_id, vector in vectors.items():
        TopicCentroid.no_workspace_objects.update_or_create(
            project=project,
            lens=lens,
            taxonomy_version=version,
            topic_id=topic_id,
            defaults={
                "vector": [float(x) for x in vector],
                "member_count": 0,
                "embed_model": model,
                "frozen_at": now,
            },
        )
    rows = list(
        TopicCentroid.no_workspace_objects.filter(
            project=project,
            lens=lens,
            taxonomy_version=version,
            topic_id__in=list(vectors),
        )
    )

    thresholds = getattr(embed, "ASSIGN_MIN_SIM", None) or {}
    sim = float(thresholds.get(model, thresholds.get("*", DEFAULT_MIN_SIM)))
    facts = _lens_facts(store, project, unit, lens, model, window) if rows else []
    # Topics that never had a centroid: their units can't be compared with
    # them, so only a topic being sorted may take them.
    blind = {
        str(topic.id)
        for topic in topics
        if str(topic.id) not in vectors and str(topic.id) not in with_centroid
    }
    # The parts of a split topic that never had a centroid: they take only
    # that topic's units.
    source_of = {
        part: str(topic.id)
        for topic in topics
        if str(topic.id) in blind
        for part in _split_parts(topic)
    }
    sorting_ids = {str(topic.id) for topic in sorting}
    open_rows = [row for row in rows if str(row.topic_id) not in source_of]
    free_claims = [
        row
        for row in rows
        if str(row.topic_id) in sorting_ids and str(row.topic_id) not in source_of
    ]
    parts_of: dict[str, list] = {}
    for row in rows:
        source = source_of.get(str(row.topic_id))
        if source is not None:
            parts_of.setdefault(source, []).append(row)
    moved = 0
    members: Counter = Counter()
    done = 0
    for start in range(0, len(facts), BATCH):
        batch = facts[start : start + BATCH]
        matrix = np.asarray([_fact_vector(fact, lens) for fact in batch], dtype=float)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        matrix = matrix / np.where(norms == 0, 1, norms)
        nearest = (
            assign.nearest(matrix, open_rows, sim)
            if open_rows
            else [(None, None)] * len(batch)
        )
        existing = {
            str(row.unit_id): row
            for row in store.assignments(
                project, lens, unit_ids={str(fact.unit_id) for fact in batch}
            )
        }
        held_by = []
        for fact in batch:
            current = existing.get(str(fact.unit_id))
            held = getattr(current, "topic_id", None)
            held_by.append(str(held) if held else None)
        # What may claim a unit of a blind topic: the free sorting topics,
        # and that topic's own parts.
        claims: dict[int, tuple] = {}
        for held in {h for h in held_by if h in blind}:
            claimers = free_claims + parts_of.get(held, [])
            if not claimers:
                continue
            index = [i for i, h in enumerate(held_by) if h == held]
            for i, found in zip(
                index, assign.nearest(matrix[index], claimers, sim), strict=True
            ):
                claims[i] = found
        for i, (fact, (topic_id, distance)) in enumerate(
            zip(batch, nearest, strict=True)
        ):
            topic_id = str(topic_id) if topic_id else None
            current = existing.get(str(fact.unit_id))
            held = held_by[i]
            # A person's own placement stays; the store refuses it anyway.
            if getattr(current, "assigned_by", "") == "human":
                members[held] += 1
                continue
            if held in blind:
                claim, claimed_at = claims.get(i, (None, None))
                topic_id, distance = (
                    (str(claim), claimed_at)
                    if claim
                    else (held, getattr(current, "distance", None))
                )
            members[topic_id] += 1
            unchanged = current is not None and held == topic_id
            written = getattr(current, "taxonomy_version", 0) or 0
            stale = current is None or written < version
            if unchanged and not stale:
                continue
            # A unit keeps its sub-topic where it stays, and when a part of
            # its split topic takes it (so an undo puts it back as it was).
            keeps_sub = unchanged or source_of.get(topic_id or "") == held
            store.assign(
                project,
                lens,
                fact,
                topic_id,
                sub_topic_id=(
                    str(current.sub_topic_id)
                    if keeps_sub
                    and current is not None
                    and getattr(current, "sub_topic_id", None)
                    else None
                ),
                distance=distance,
                assigned_by="centroid",
                taxonomy_version=version,
            )
            if not unchanged:
                moved += 1
        done += len(batch)
        for topic in sorting:
            _set_progress(topic, {**topic.sort_progress, "done": min(done, total)})

    for row in rows:
        TopicCentroid.no_workspace_objects.filter(id=row.id).update(
            member_count=members.get(str(row.topic_id), 0)
        )

    finished = _now().isoformat()
    for topic in sorting:
        _set_progress(
            topic, {**topic.sort_progress, "done": total, "finished_at": finished}
        )
        if topic.status == "candidate" and topic.origin == "user":
            Topic.no_workspace_objects.filter(id=topic.id, status="candidate").update(
                status="active"
            )
    _finish_splits(topics, finished)
    if not getattr(config, "embed_model", None):
        config.embed_model = model
        type(config).no_workspace_objects.filter(id=config.id).update(embed_model=model)
    return moved


def _finish_splits(topics, finished: str) -> None:
    """A split topic stays on the list, sorting, until every part it was split
    into has finished sorting; then it is hidden (a retry after a failed pass
    hides it too). Parts that failed or could not be seeded leave it shown."""
    from tracer.models.topics import Topic

    by_id = {str(topic.id): topic for topic in topics}
    for topic in topics:
        parts = [by_id.get(part) for part in _split_parts(topic)]
        if not parts or topic.status not in OPEN_STATUSES:
            continue
        if any(
            part is None
            or _sorting(part)
            or (part.sort_progress or {}).get("error")
            for part in parts
        ):
            continue
        progress = topic.sort_progress if isinstance(topic.sort_progress, dict) else {}
        progress = {**progress, "finished_at": finished}
        progress.pop("error", None)
        _set_progress(topic, progress)
        topic.status = "hidden"
        Topic.no_workspace_objects.filter(id=topic.id).update(status="hidden")


def run_resort(project_id, lens: str, *, topic_ids, edit_id=None, now=None) -> dict:
    """Sort the lens's last 30 days again around its topics as they are now,
    up to MAX_PASSES times while edits keep landing. Returns {"moved": n}."""
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig
    from tracer.services.topics import store

    project = Project.no_workspace_objects.filter(id=project_id).first()
    if project is None:
        return {"moved": 0}
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    if config is None:
        return {"moved": 0}
    assign, embed = _ee_modules()
    requested = {str(topic_id) for topic_id in topic_ids or []}
    moved = passes = 0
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
        )
        if _current_version(project, lens) == version:
            break
    logger.info(
        "topics_resorted",
        project_id=str(project_id),
        lens=lens,
        moved=moved,
        passes=passes,
        edit_id=str(edit_id) if edit_id else None,
    )
    return {"moved": moved}

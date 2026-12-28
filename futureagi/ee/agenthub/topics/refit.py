"""The nightly refit of one lens's topics (C5).

Each active topic's centroid is moved to the mean of the units the drain
sorted into it over the last 30 days. A new taxonomy version is written only
when the topics drifted (mean cosine drift above 0.05) or the embedding
model changed, in which case every centroid is rebuilt from its members'
texts. Topic ids never change, and a topic a person edited
(``human_locked``) keeps its vector.

Two more steps ride on the refit:

- ``absorb_merged`` moves unsorted (Other) units that sit near a possible
  new topic a person merged into an existing one into that topic. Rows are
  written ``assigned_by="refit"`` under the merge's own taxonomy version, so
  reopening the merge (E24 ``reopen``) can send exactly them back.
- ``mark_handoffs`` marks a topic as an expected hand-over when most of its
  units end escalated and its name says so. In the nightly run that is done
  at its end (``tracer.services.topics.night``).

Reads are bounded: at most 5,000 members per topic and a 20,000-unit Other
pool. No model is called except the embedding model.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import numpy as np
import structlog
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from ee.agenthub.topics import embed
from tracer.services.topics import analytics, night, store

logger = structlog.get_logger(__name__)

WINDOW_DAYS = 30
DRIFT_THRESHOLD = 0.05
MIN_MEMBERS = 5
MAX_MEMBERS = 5000
REEMBED_TEXTS = 200
OTHER_POOL = 20_000
MERGED_DAYS = 90
HANDOFF_MIN_UNITS = 30
HANDOFF_SHARE = 0.6
PROBE = "topics refit probe"
OPEN_STATUSES = ("active", "candidate")
CENTROID_ASSIGNED = "centroid"
REFIT_ASSIGNED = "refit"
HUMAN_ASSIGNED = "human"
ESCALATED = "escalated"
CHANGED = "changed"
HANDOFF = re.compile(
    r"\b(human|person|someone|representative|operator|staff|live chat|"
    r"transfer\w*|hand[\s-]?(over|off)|escalat\w*|call[\s-]?back)\b",
    re.I,
)


def _unit(vector) -> np.ndarray | None:
    """``vector`` as a unit-length float array, or None when it has none."""
    if vector is None:
        return None
    array = np.asarray(vector, dtype=float)
    if array.ndim != 1 or array.size == 0 or not np.all(np.isfinite(array)):
        return None
    length = float(np.linalg.norm(array))
    if length == 0:
        return None
    return array / length


def _min_sim(model: str) -> float:
    table = getattr(embed, "ASSIGN_MIN_SIM", {"hash-v1": 0.30, "*": 0.55})
    return float(table.get(model, table.get("*", 0.55)))


def _window(now):
    return now - timedelta(days=WINDOW_DAYS), now


def _project(project_id):
    from tracer.models.project import Project

    return Project.no_workspace_objects.get(id=project_id)


def _lens_vector(fact, lens: str, model: str) -> np.ndarray | None:
    if fact is None or (fact.embed_model or "") != model:
        return None
    return _unit((fact.embeddings or {}).get(lens))


def _member_text(fact, lens: str) -> str:
    reading = (fact.lens_readings or {}).get(lens) or {}
    label = str(reading.get("label") or "").strip()
    answer = str(reading.get("answer") or "").strip()
    if label and answer:
        return f"{label}. {answer}"
    return label or answer or str(fact.summary or "").strip()


def _members(project, lens: str, topic_id: str, window):
    """The topic's units, also those that wait to go to one of a nightly run
    under way (``night.spot``)."""
    return (
        store.assignments(project, lens, window=window, topic_ids=[topic_id])
        .select_related("fact")
        .order_by("-started_at")
    )


def _rebuilt_vector(
    project, lens: str, topic, window, *, basic=False
) -> tuple[np.ndarray | None, int]:
    """A topic's centroid in the current embedding model: the mean of its
    newest members' texts re-embedded, else its own name and description."""
    texts = [
        text
        for row in _members(project, lens, str(topic.id), window)[:REEMBED_TEXTS]
        if (text := _member_text(row.fact, lens))
    ]
    seed = not texts
    if seed:
        texts = [" ".join(f"{topic.name}. {topic.description or ''}".split())]
    options: dict[str, Any] = {"local_only": True} if basic else {}
    vectors, _ = embed.embed_texts(texts, **options)
    centre = _unit(np.asarray(vectors, dtype=float).mean(axis=0))
    return centre, 0 if seed else len(texts)


def _refreshed_vector(
    project, lens: str, topic_id: str, old: np.ndarray, model: str, window
) -> tuple[np.ndarray | None, int]:
    """The mean of the topic's centroid-sorted members' vectors, newest
    first and bounded, or None when fewer than 5 have a comparable one."""
    rows = _members(project, lens, topic_id, window).filter(
        assigned_by=CENTROID_ASSIGNED
    )[:MAX_MEMBERS]
    vectors = []
    for row in rows:
        vector = _lens_vector(row.fact, lens, model)
        if vector is not None and vector.shape == old.shape:
            vectors.append(vector)
    if len(vectors) < MIN_MEMBERS:
        return None, len(vectors)
    return _unit(np.mean(vectors, axis=0)), len(vectors)


def _vectors(centroids) -> dict:
    return {row.topic_id: row.vector for row in centroids}


def _next_version(project, lens: str, now, count: int) -> int:
    """Records the lens's next taxonomy version as a refit; one retry when a
    person's edit took the number first."""
    from tracer.models.topics import TopicTaxonomySource, TopicTaxonomyVersion

    for attempt in range(2):
        latest = TopicTaxonomyVersion._base_manager.filter(
            project=project, lens=lens
        ).aggregate(latest=Max("version"))["latest"]
        version = (latest or 0) + 1
        try:
            with transaction.atomic():
                TopicTaxonomyVersion.objects.create(
                    project=project,
                    lens=lens,
                    version=version,
                    source=TopicTaxonomySource.REFIT,
                    frozen_at=now,
                    centroid_count=count,
                )
            return version
        except IntegrityError:
            if attempt:
                raise
    raise AssertionError("unreachable")


def refit(project_id, lens: str) -> dict:
    """C5 for one lens: ``{"version", "drifted", "topics"}``, and ``"skipped"``
    when its topics changed meanwhile and no version was written."""
    from tracer.models.topics import TopicCentroid, TopicConfig

    project = _project(project_id)
    now = timezone.now()
    window = _window(now)
    version, centroids = store.active_centroids(project, lens)
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    basic = bool(getattr(config, "basic_only", False))
    options: dict[str, Any] = {"local_only": True} if basic else {}
    _, model = embed.embed_texts([PROBE], **options)
    open_centroids = [
        row
        for row in centroids
        if row.topic is not None and night.is_sorted_into(row.topic)
    ]
    rebuilt = any((row.embed_model or "") != model for row in open_centroids)

    planned = []  # (topic, vector, member_count)
    drifts = []
    for row in open_centroids:
        topic = row.topic
        old = _unit(row.vector)
        if rebuilt:
            vector, count = _rebuilt_vector(project, lens, topic, window, basic=basic)
            planned.append((topic, vector if vector is not None else old, count))
            continue
        if old is None or topic.human_locked:
            planned.append((topic, old, row.member_count))
            continue
        vector, count = _refreshed_vector(
            project, lens, str(topic.id), old, model, window
        )
        if vector is None:
            planned.append((topic, old, row.member_count))
            continue
        drifts.append(1.0 - float(np.dot(old, vector)))
        planned.append((topic, vector, count))
    drift = float(np.mean(drifts)) if drifts else 0.0
    drifted = bool(planned) and (rebuilt or drift > DRIFT_THRESHOLD)

    changed = False
    if drifted:
        kept = [(t, v, n) for t, v, n in planned if v is not None]
        with transaction.atomic():
            # As a person's change takes it before the version it makes: the
            # two take the next number in turn, never the same one.
            store.lock_project(project)
            # Topics added or sorted again since they were read are not in the
            # plan, and its version would hide them: the next refit starts
            # from what is there now.
            active, current = store.active_centroids(project, lens)
            changed = (active, _vectors(current)) != (version, _vectors(centroids))
            if changed:
                version, kept = active, []
            else:
                version = _next_version(project, lens, now, len(kept))
            TopicCentroid.objects.bulk_create(
                [
                    TopicCentroid(
                        project=project,
                        lens=lens,
                        taxonomy_version=version,
                        topic=topic,
                        vector=[float(x) for x in vector],
                        member_count=int(count or 0),
                        embed_model=model,
                        frozen_at=now,
                    )
                    for topic, vector, count in kept
                ]
            )
    absorbed = absorb_merged(project, lens, now, model, tonight=True)
    # A mark changes every page of the lens: the nightly run makes them at its
    # end, however long it takes (``handoffs_of``).
    marked = 0 if night.mark_of(project) else mark_handoffs(project, lens, now)
    if (
        config is not None
        and not changed
        and (rebuilt or not (config.embed_model or ""))
    ):
        TopicConfig.no_workspace_objects.filter(id=config.id).update(embed_model=model)
    logger.info(
        "topics_refit",
        project_id=str(project.id),
        lens=lens,
        version=version,
        drifted=drifted,
        changed=changed,
        rebuilt=rebuilt,
        drift=round(drift, 4),
        absorbed=absorbed,
        handoffs=marked,
    )
    done = {"version": version, "drifted": drifted, "topics": len(planned)}
    return {**done, "skipped": CHANGED} if changed else done


def _merge_edit(project, lens: str, item_id):
    from tracer.models.topics import TopicEdit

    return (
        TopicEdit.no_workspace_objects.filter(
            project=project,
            lens=lens,
            op="accept",
            payload__review_id=str(item_id),
            payload__action="merge",
        )
        .order_by("-at")
        .first()
    )


def absorb_merged(
    project,
    lens: str,
    now,
    model: str,
    *,
    days: int = MERGED_DAYS,
    tonight: bool = False,
) -> int:
    """Moves the units of suggestions merged lately into their merge
    targets: first every unit the nightly run grouped into the suggestion
    (``store.mark_suggestion``), with or without a vector, then the unsorted
    units near its centroid. Units in a catch-all "Other" topic count as
    unsorted. Returns how many moved. A person's rows are never touched.
    ``tonight`` is the nightly run's own call, whose moves are seen at its end
    (``night.place``); those that follow a person's merge are seen at once."""
    from django.db.models import Q

    from tracer.models.topics import Topic, TopicReviewItem, TopicReviewState

    items = TopicReviewItem.no_workspace_objects.filter(
        project=project,
        lens=lens,
        state=TopicReviewState.MERGED,
        decided_at__gte=now - timedelta(days=days),
    )
    window = _window(now)
    moved = 0

    def spot(topic_id: str) -> tuple[str | None, str | None]:
        """What the rows of a target's units name, as topic and subtopic: asked
        for while the project is held."""
        if tonight:
            return night.place(project, lens, topic_id)
        return night.spot(topic_id)

    targets = []  # (centroid, target id, merge version)
    for item in items:
        merge = _merge_edit(project, lens, item.id)
        if merge is None or not merge.taxonomy_version:
            continue
        topic_id = (merge.payload or {}).get("topic_id")
        if topic_id is None:
            continue
        target = Topic.no_workspace_objects.filter(
            id=topic_id, project=project, lens=lens
        ).first()
        target = store.resolve_topic(target) if target is not None else None
        if target is None or target.status not in OPEN_STATUSES:
            continue
        version = int(merge.taxonomy_version)
        members = store.suggestion_units(project, lens, item.id, window=window)
        # Finding them looks at every reading in Other, so before the lock;
        # under it, only those found and still there are moved.
        found = list(members.values_list("pk", flat=True))
        if found:
            with transaction.atomic():
                store.lock_project(project)
                goal_id, goal_sub = spot(str(target.id))
                moved += members.filter(pk__in=found).update(
                    topic_id=goal_id,
                    sub_topic_id=goal_sub,
                    distance=None,
                    assigned_by=REFIT_ASSIGNED,
                    taxonomy_version=version,
                    updated_at=now,
                )
        centre = _unit(item.centroid or None)
        if centre is not None and (item.embed_model or "") == model:
            targets.append((centre, str(target.id), version))
    if not targets:
        return _noted(project, moved, tonight)
    floor = _min_sim(model)
    matrix = np.stack([centre for centre, _, _ in targets])
    catch_all = store.catch_all_ids(project, lens)
    unsorted = night.unsorted(project, lens) | Q(topic_id__in=catch_all)
    pool = (
        store.assignments(project, lens, window=window)
        .filter(unsorted, fact__embed_model=model)
        .exclude(assigned_by=HUMAN_ASSIGNED)
        .select_related("fact")
        .order_by("-started_at")[:OTHER_POOL]
    )
    for row in pool.iterator(chunk_size=500):
        vector = _lens_vector(row.fact, lens, model)
        if vector is None or vector.shape[0] != matrix.shape[1]:
            continue
        sims = matrix @ vector
        best = int(np.argmax(sims))
        similarity = float(sims[best])
        if similarity < floor:
            continue
        _, target_id, merge_version = targets[best]
        with transaction.atomic():
            # The project before the unit and its topic, as a person's change
            # takes them: neither waits for what the other holds.
            store.lock_project(project)
            goal_id, goal_sub = spot(target_id)
            placed = store.assign(
                project,
                lens,
                row.fact,
                goal_id,
                sub_topic_id=goal_sub,
                distance=1.0 - similarity,
                assigned_by=REFIT_ASSIGNED,
                taxonomy_version=merge_version,
            )
        if placed is not None:
            moved += 1
    return _noted(project, moved, tonight)


def _noted(project, moved: int, tonight: bool) -> int:
    """``moved``, said to the reads that keep copies: these moves touch no
    topic and make no edit, which is what a copy is otherwise dropped on. The
    nightly run says it at its end (``night``)."""
    if moved:
        (night if tonight else analytics).note_moved(project)
    return moved


def mark_handoffs(project, lens: str, now) -> int:
    """Marks the lens's ``handoffs`` as expected hand-overs; returns how many
    were marked. A mark is never taken back here."""
    from tracer.models.topics import Topic

    found = Topic.no_workspace_objects.filter(id__in=handoffs(project, lens, now))
    marked: int = found.update(expected_handoff=True)
    return marked


def handoffs_of(project_id, lenses) -> list[str]:
    """``handoffs`` of several lenses, for the end of a nightly run."""
    project, now = _project(project_id), timezone.now()
    return [topic_id for lens in lenses for topic_id in handoffs(project, lens, now)]


def handoffs(project, lens: str, now) -> list[str]:
    """The ids of the lens's topics that hand over, by their name and by most
    of their units ending escalated, and are not marked so yet."""
    from tracer.models.topics import Topic

    found = []
    window = _window(now)
    topics = Topic.no_workspace_objects.filter(
        project=project, lens=lens, status="active", expected_handoff=False
    )
    for topic in topics:
        if not HANDOFF.search(f"{topic.name} {topic.description or ''}"):
            continue
        rows = store.assignments(
            project, lens, window=window, topic_ids=[str(topic.id)], include_other=False
        )
        total = rows.count()
        if total < HANDOFF_MIN_UNITS:
            continue
        escalated = rows.filter(fact__outcome=ESCALATED).count()
        if escalated / total >= HANDOFF_SHARE:
            found.append(str(topic.id))
    return found

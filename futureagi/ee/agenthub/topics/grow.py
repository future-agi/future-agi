"""More topics while a large part of a lens's sessions is in none.

A lens's first topics come from a sample of what there was when Topics was
turned on: on a project that had few sessions then, or whose traffic changed
since, most sessions may fit none of them. The nightly suggestions
(``emerging``) propose a group that grows, one at a time, for a person to
accept; they are no answer to a lens that leaves a good part of its sessions
out.

So once a night, while more than MIN_SHARE of the lens's answers of the last
DAYS days (and at least MIN_UNITS) is in no topic, the unsorted answers are
put to the topics there are again, and new topics are designed for what fits
none of them (``design``, ``choose``: the models and rules the first topics
were found with). Topics there are keep their ids, names and sessions; a
person's placements are never touched. New topics and the sessions they take
are written under a taxonomy version of their own.

What no topic could be made for is not put to the model night after night:
the lens is tried again once its unsorted answers have grown by a quarter, or
TRIED_FOR later.

Its spend is logged, never billed: Topics bills per unit read. Without a
model nothing grows, and a night when either model does not answer changes
nothing: the next one starts from the same answers.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import timedelta

import numpy as np
import structlog
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from ee.agenthub.insights.llm import InsightModelError, Spend
from ee.agenthub.topics import assign, choose, design, discover, drain, summarise
from ee.agenthub.topics.refit import _next_version, _unit
from tracer.services.topics import store

logger = structlog.get_logger(__name__)

DAYS = 30
MIN_SHARE = 0.2
MIN_UNITS = 50
# Unsorted answers looked at in one night, picked by a stable hash.
MAX_UNITS = 5000
# How long a night's leftovers are remembered, and how many times as many
# there must be before they are looked at again.
TRIED_FOR = timedelta(days=14)
GROWN = 1.25
GROWING_STATUSES = ("live", "backfilling")
NEW = "new:"


def _lens(config, lens_id: str) -> dict | None:
    """The lens as readings answer it, None for one sorted by its labels."""
    specs = drain.lens_specs(config.lenses, [lens_id])
    resolved = summarise.resolve_lenses(specs)
    return resolved[0] if resolved and resolved[0]["mode"] != "list" else None


def _tried_key(project, lens_id: str) -> str:
    return f"topics_grow_tried:{project.pk}:{lens_id}"


def _unsorted(project, lens_id: str, window) -> tuple[list, float, float]:
    """(the facts whose answer is in no topic, at most MAX_UNITS; about how
    many there are; the share of the lens's answers that is)."""
    from django.db.models.functions import MD5

    rows = store.assignments(project, lens_id, window=window).exclude(
        assigned_by=store.HUMAN
    )
    total = rows.count()
    left = rows.filter(topic__isnull=True)
    count = left.count()
    if count < MIN_UNITS:
        return [], 0.0, 0.0
    picked = (
        left.select_related("fact")
        .annotate(order_hash=MD5("unit_id"))
        .order_by("order_hash", "unit_id")[:MAX_UNITS]
    )
    seen = 0
    facts = []
    for row in picked.iterator(chunk_size=500):
        seen += 1
        fact = row.fact
        reading = (fact.lens_readings or {}).get(lens_id) or {}
        answer = str(reading.get("answer") or "")
        if assign.takes_part(lens_id, answer, bool(fact.failure_present)):
            facts.append(fact)
    without = count * len(facts) / max(1, seen)
    return facts, without, without / max(1.0, total - count + without)


def _context(project, config, lens: dict, facts: list) -> str:
    language = str(config.naming_language or "").strip()
    if not language:
        spoken = Counter(f.language for f in facts if str(f.language or "").strip())
        language = spoken.most_common(1)[0][0] if spoken else ""
    agent = str(getattr(project, "description", "") or "")
    return discover._context(lens, agent, language)


def grow(project_id, lens_id: str, *, model_allowed: bool = True) -> int:
    """Adds the topics a lens lacks (see the module); returns how many."""
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig

    project = Project.no_workspace_objects.get(id=project_id)
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    if (
        not model_allowed
        or config is None
        or config.basic_only
        or config.status not in GROWING_STATUSES
    ):
        return 0
    lens = _lens(config, lens_id)
    if lens is None:
        return 0
    now = timezone.now()
    window = (now - timedelta(days=DAYS), now)
    facts, without, share = _unsorted(project, lens_id, window)
    if len(facts) < MIN_UNITS or share <= MIN_SHARE:
        return 0
    tried = cache.get(_tried_key(project, lens_id))
    if tried is not None and without < tried * GROWN:
        return 0
    texts = {
        str(fact.id): choose.statement((fact.lens_readings or {}).get(lens_id))
        for fact in facts
    }
    question = choose.question_of(lens)
    open_topics = assign.topic_choices(project, lens_id)
    spend = Spend()
    chosen: dict[str, str | None] = dict.fromkeys(texts.values())
    try:
        if open_topics:
            chosen = choose.answers(question, open_topics, texts.values(), spend)
        # The model said that no topic covers these. What it left out is put
        # to it once more, with the new topics.
        left = [text for text in texts.values() if chosen.get(text, "") is None]
        drafts = design.design(
            left[: discover.SAMPLE_SIZE],
            context=_context(project, config, lens, facts),
            spend=spend,
            existing=[
                design.Draft(choice.name, choice.description)
                for choice in open_topics
                if not choice.under
            ],
        )
        if drafts:
            new = [
                replace(choice, key=f"{NEW}{choice.key}")
                for choice in discover.choices_of(drafts)
            ]
            rest = [text for text in texts.values() if chosen.get(text) is None]
            every = [*open_topics, *new]
            chosen.update(choose.answers(question, every, rest, spend))
    except InsightModelError:
        logger.warning("topics_grow_model_unavailable", project_id=str(project.id))
        return 0
    held: dict[str, list] = {}
    for fact in facts:
        key = chosen.get(texts[str(fact.id)])
        if key:
            held.setdefault(key, []).append(fact)
    fresh = {
        key[len(NEW) :]: members for key, members in held.items() if key.startswith(NEW)
    }
    found = discover.folded(drafts, fresh, design.least(len(left)))
    old = {key: members for key, members in held.items() if not key.startswith(NEW)}
    added = _write(project, config, lens_id, found, old, now)
    placed = sum(len(members) for members in old.values())
    placed += sum(len(members) for _, members, _ in found)
    cache.set(
        _tried_key(project, lens_id),
        max(without - placed, 1.0),
        timeout=int(TRIED_FOR.total_seconds()),
    )
    logger.info(
        "topics_grown",
        project_id=str(project.id),
        lens=lens_id,
        unsorted=len(facts),
        share=round(share, 3),
        added=added,
        placed=placed,
        cost_usd=round(spend.cost_usd, 6),
    )
    return added


def _write(project, config, lens_id: str, found, old: dict, now) -> int:
    """The new topics with their centroids and sessions, and the sessions
    that fit a topic there was, in one transaction. Every centroid the lens
    sorts against is carried into the new version (``refit``)."""
    from tracer.models.topics import Topic, TopicCentroid, TopicOrigin

    model = config.embed_model or ""
    with transaction.atomic():
        store.lock_for_write(project, config)
        version, kept = store.active_centroids(project, lens_id)
        parents = assign._parents(project, lens_id)
        if found:
            version = _next_version(project, lens_id, now, 0)
        rows = [(c.topic, c.vector, c.member_count, c.embed_model) for c in kept]
        spots: list[tuple] = []

        def add(draft, members, parent=None):
            topic = Topic.objects.create(
                project=project,
                lens=lens_id,
                parent=parent,
                name=draft.name,
                description=draft.description,
                origin=TopicOrigin.DISCOVERED,
                named_by="model",
                created_version=version,
                first_seen_at=min(fact.started_at for fact in members),
            )
            vectors = [
                vector
                for fact in members
                if (fact.embed_model or "") == model
                and (vector := _unit((fact.embeddings or {}).get(lens_id))) is not None
            ]
            centre = _unit(np.mean(vectors, axis=0)) if vectors else None
            if centre is not None:
                rows.append((topic, [float(x) for x in centre], len(members), model))
            return topic

        for draft, members, subs in found:
            top = add(draft, members)
            in_subs = set()
            for sub_draft, mine in subs:
                sub = add(sub_draft, mine, parent=top)
                spots.append((str(top.id), str(sub.id), mine))
                in_subs |= {fact.id for fact in mine}
            spots.append(
                (str(top.id), None, [f for f in members if f.id not in in_subs])
            )
        for key, members in old.items():
            if key in parents:
                parent = parents[key]
                spots.append((parent or key, key if parent else None, members))
        if found:
            TopicCentroid.objects.bulk_create(
                [
                    TopicCentroid(
                        project=project,
                        lens=lens_id,
                        taxonomy_version=version,
                        topic=topic,
                        vector=vector,
                        member_count=int(count or 0),
                        embed_model=embed_model or "",
                        frozen_at=now,
                    )
                    for topic, vector, count, embed_model in rows
                ]
            )
            _count_centroids(project, lens_id, version, len(rows))
        for topic_id, sub_id, members in spots:
            _place(project, lens_id, topic_id, sub_id, members, version, now)
    return sum(1 + len(subs) for _, _, subs in found)


def _count_centroids(project, lens_id: str, version: int, count: int) -> None:
    from tracer.models.topics import TopicTaxonomyVersion

    TopicTaxonomyVersion._base_manager.filter(
        project=project, lens=lens_id, version=version
    ).update(centroid_count=count)


def _place(project, lens_id, topic_id, sub_id, members, version, now) -> None:
    """Moves the members' rows that are still in no topic."""
    from tracer.models.topics import TopicAssignment

    TopicAssignment.no_workspace_objects.filter(
        project=project,
        lens=lens_id,
        topic__isnull=True,
        fact_id__in=[fact.id for fact in members],
    ).exclude(assigned_by=store.HUMAN).update(
        topic_id=topic_id,
        sub_topic_id=sub_id,
        distance=None,
        assigned_by=assign.CENTROID,
        taxonomy_version=version,
        updated_at=now,
    )

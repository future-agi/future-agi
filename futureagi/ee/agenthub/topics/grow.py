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
are written under a taxonomy version of their own. A theme a person turned
away, or has a suggestion open for, never comes back this way
(``_turned_away``): what fits it stays in no topic.

MAX_UNITS answers are looked at in one step, at most STEPS steps in a night;
the next night goes on where the last one stopped, until every unsorted
answer was looked at. An answer that got a topic takes every other unsorted
session that gave the same one with it, looked at or not.

What no topic could be made for is not put to the model night after night:
once all of it was looked at, the lens is tried again when its unsorted
answers have grown by a quarter, or TRIED_FOR later.

Its spend is logged, never billed: Topics bills per unit read. Without a
model nothing grows. When a model does not answer, the night ends there, and
the next one starts from the same answers, less those the sorting model had
put into a topic there was.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID

import numpy as np
import structlog
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from ee.agenthub.insights.llm import InsightModelError, Spend
from ee.agenthub.topics import assign, choose, design, discover, drain, summarise
from ee.agenthub.topics.naming import is_leftover
from ee.agenthub.topics.refit import _next_version, _unit
from tracer.services.topics import night, same, store

logger = structlog.get_logger(__name__)

DAYS = 30
MIN_SHARE = 0.2
MIN_UNITS = 50
# Unsorted answers looked at in one step, in the order of a stable hash.
MAX_UNITS = 5000
# Steps in one night. A full one that designs topics takes up to about ten
# minutes: two rounds of 200 questions, eight at a time, of 7 to 10 seconds
# each with Claude Haiku 5.5, one long question, and half a minute in the
# database of a lens with 600,000 sorted sessions. None begins later than this
# after the lens's nightly activity did (``began``), which ends after 30
# minutes and refits the lens first.
STEPS = 4
BEGIN_WITHIN_S = 15 * 60
# How long what was looked at is remembered, and how many times as many
# unsorted answers there must be before they are looked at again.
TRIED_FOR = timedelta(days=14)
GROWN = 1.25
GROWING_STATUSES = ("live", "backfilling")
# Answers looked up at once (``_before``).
LOOKUPS = 500
NEW = "new:"
# A theme a person turned away, or was asked about (``_turned_away``).
AWAY = "away:"
AWAY_SHOWN = 20


def _lens(config, lens_id: str) -> dict | None:
    """The lens as readings answer it, None for one sorted by its labels."""
    specs = drain.lens_specs(config.lenses, [lens_id])
    resolved = summarise.resolve_lenses(specs)
    return resolved[0] if resolved and resolved[0]["mode"] != "list" else None


def _tried_key(project, lens_id: str) -> str:
    """Where it is remembered what was looked at beside the topics the lens
    began with. A project read from the start (``topics_erase``) begins with
    others, and all its answers are looked at again."""
    from tracer.models.topics import TopicTaxonomyVersion

    versions = TopicTaxonomyVersion._base_manager.filter(project=project, lens=lens_id)
    began = versions.order_by("version").values_list("pk", flat=True).first()
    return f"topics_grow_tried:{project.pk}:{lens_id}:{began}"


@dataclass(frozen=True, slots=True)
class _Fact:
    """What a step uses of a session's fact: of the readings and the vectors
    (unit-length here) the lens's own alone. A step holds MAX_UNITS of these."""

    id: UUID
    said: dict
    vector: np.ndarray | None
    embed_model: str
    started_at: datetime
    language: str


@dataclass
class _Pool:
    """The unsorted answers one step looks at."""

    facts: list[_Fact]
    # About how many of the lens's answers are in no topic, and their share.
    without: float = 0.0
    share: float = 0.0
    # Where the next step goes on in the hash order; "" when none is left.
    after: str = ""


def _unsorted(project, lens_id: str, window, after: str = "") -> _Pool:
    """The next MAX_UNITS unsorted answers of the lens behind ``after``.
    Sessions without an answer to its question are neither read nor counted,
    however many there are."""
    from django.db.models.fields.json import KeyTransform
    from django.db.models.functions import MD5

    rows = store.assignments(project, lens_id, window=window).exclude(
        assigned_by=store.HUMAN
    )
    in_none = night.unsorted(project, lens_id)
    left = assign.taking_part(rows.filter(in_none), lens_id)
    count = left.count()
    if count < MIN_UNITS and not after:
        return _Pool([])
    in_topics = rows.exclude(in_none).count()
    ordered = left.annotate(order_hash=MD5("unit_id"))
    if after:
        ordered = ordered.filter(order_hash__gt=after)
    picked = (
        ordered.order_by("order_hash", "unit_id")
        .annotate(
            said=KeyTransform(lens_id, "fact__lens_readings"),
            vector=KeyTransform(lens_id, "fact__embeddings"),
        )
        .values_list(
            "order_hash",
            "fact__failure_present",
            "fact_id",
            "said",
            "vector",
            "fact__embed_model",
            "fact__started_at",
            "fact__language",
        )[:MAX_UNITS]
    )
    seen = 0
    last = ""
    facts = []
    for row in picked.iterator(chunk_size=500):
        last, failed, pk, said, vector, *rest = row
        seen += 1
        answer = str((said or {}).get("answer") or "")
        if assign.takes_part(lens_id, answer, bool(failed)):
            unit = _unit(vector)
            small = None if unit is None else unit.astype(np.float32)
            facts.append(_Fact(pk, said, small, *rest))
    without = count * len(facts) / max(1, seen)
    share = without / max(1.0, in_topics + without)
    return _Pool(facts, without, share, last if seen == MAX_UNITS else "")


def _too_many(pool: _Pool, left: int, silent: int = 0) -> bool:
    """Whether ``left`` of the step's answers, in no topic, are a large part
    of the lens's. ``silent`` ones turned out to be no answers at all
    (``Draft.silent``) and are counted on neither side."""
    each = pool.share / len(pool.facts)
    return left >= MIN_UNITS and each * left > MIN_SHARE * (1 - each * silent)


def _context(project, config, lens: dict, facts: list) -> str:
    language = str(config.naming_language or "").strip()
    if not language:
        spoken = Counter(f.language for f in facts if str(f.language or "").strip())
        language = spoken.most_common(1)[0][0] if spoken else ""
    agent = str(getattr(project, "description", "") or "")
    return discover._context(lens, agent, language)


def grow(
    project_id,
    lens_id: str,
    *,
    model_allowed: bool = True,
    began: float | None = None,
) -> int:
    """Adds the topics a lens lacks (see the module); returns how many. No
    step begins more than BEGIN_WITHIN_S after ``began`` (``monotonic``),
    else after the call."""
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
    key = _tried_key(project, lens_id)
    spend = Spend()
    began = monotonic() if began is None else began
    looked_at = added = placed = untold = 0
    try:
        for step in range(STEPS):
            if monotonic() - began > BEGIN_WITHIN_S:
                if not step:
                    logger.warning(
                        "topics_grow_no_time_left", project_id=str(project.id)
                    )
                break
            tried = cache.get(key) or {}
            after = tried.get("after") or ""
            pool = _unsorted(project, lens_id, window, after)
            if not after and (
                len(pool.facts) < MIN_UNITS
                or pool.share <= MIN_SHARE
                or pool.without < tried.get("left", 0) * GROWN
            ):
                break
            left = tried.get("left", 0)
            if pool.facts:
                from ee.agenthub.topics import billing

                try:
                    capped = billing.cap_reached(
                        project.organization, project, n_units=min(len(pool.facts), 50)
                    )
                except billing.CreditCheckUnavailable:
                    logger.warning(
                        "topics_grow_credit_check_unavailable",
                        project_id=str(project.id),
                    )
                    break
                if capped:
                    break
                made, moved, down = _told_step(
                    project, config, lens, pool, window, now, spend
                )
                looked_at += len(pool.facts)
                added += made
                placed += moved
                untold = 0 if made else untold + moved
                if down:
                    logger.warning(
                        "topics_grow_model_unavailable", project_id=str(project.id)
                    )
                    break
                left = max(pool.without - moved, 1.0)
            cache.set(
                key,
                {"after": pool.after, "left": left},
                timeout=int(TRIED_FOR.total_seconds()),
            )
            if not pool.after:
                break
    finally:
        # Sessions that go to a topic there was change no topic: the reads
        # that keep copies are told, once a night, however it ends.
        if untold:
            night.note_moved(project)
        if looked_at and spend.cost_usd > 0:
            from ee.agenthub.topics import billing

            try:
                billing.charge_units(
                    project.organization,
                    project,
                    min(looked_at, 50),
                    spend,
                    f"grow:{project.id}:{lens_id}:{window[0].date().isoformat()}",
                )
            except Exception:
                logger.exception(
                    "topics_grow_charge_failed", project_id=str(project.id)
                )
    if looked_at:
        logger.info(
            "topics_grown",
            project_id=str(project.id),
            lens=lens_id,
            looked_at=looked_at,
            added=added,
            placed=placed,
            cost_usd=round(spend.cost_usd, 6),
        )
    return added


def _told_step(project, *step) -> tuple[int, int, bool]:
    """``_step``, after which the reads that keep copies are told of the
    topics it made. A topic is there from when it is written, with the
    sessions the step looked at, and every other one with the same answers
    follows a day at a time (``_spread``): a page read in between holds a part
    of the topic, and is not found again once all of it is there, nor when the
    step broke off on the way. In the nightly run the topics are out of sight
    until its end, which is when the reads are told (``night``)."""
    try:
        made, moved, down = _step(project, *step)
    except InsightModelError:
        # Nothing was written.
        return 0, 0, True
    except Exception:
        night.note_moved(project)
        raise
    if made:
        night.note_moved(project)
    return made, moved, down


def _step(
    project, config, lens, pool: _Pool, window, now, spend
) -> tuple[int, int, bool]:
    """Sorts one step's answers into the topics there are, and into new ones
    while a large part fits none of them. Returns how many topics it added,
    how many sessions it placed, and whether a model did not answer when new
    topics were wanted. InsightModelError when the sorting model does not say
    which topics there are fit: nothing was written then."""
    lens_id = lens["id"]
    facts = pool.facts
    texts = {fact.id: choose.statement(fact.said) for fact in facts}
    question = choose.question_of(lens)
    open_topics = assign.topic_choices(project, lens_id)
    there = [*open_topics, *_turned_away(project, lens_id, open_topics)]
    chosen = _before(project, lens_id, texts.values(), open_topics)
    asked = {text for text in texts.values() if text not in chosen}
    if there:
        chosen.update(choose.answers(question, there, asked, spend))
    else:
        chosen.update(dict.fromkeys(asked))
    # The model said that no topic covers these. What it left out is put to
    # it once more, with the new topics.
    left = [text for text in texts.values() if chosen.get(text, "") is None]
    drafts: list[design.Draft] = []
    down = False
    try:
        if _too_many(pool, len(left)):
            drafts = design.design(
                left[: discover.SAMPLE_SIZE],
                context=_context(project, config, lens, facts),
                spend=spend,
                existing=[
                    design.Draft(choice.name, choice.description)
                    for choice in there
                    if not choice.under
                ],
                silence=design.may_be_silent(lens_id),
            )
        if any(not draft.silent for draft in drafts):
            new = [
                replace(choice, key=f"{NEW}{choice.key}")
                for choice in discover.choices_of(drafts)
            ]
            rest = [text for text in texts.values() if chosen.get(text) is None]
            every = [*there, *new]
            chosen.update(choose.answers(question, every, rest, spend))
    except InsightModelError:
        # No new topics tonight. What fits a topic there is goes to it still.
        drafts, down = [], True
    held: dict[str, list] = {}
    for fact in facts:
        key = chosen.get(texts[fact.id])
        if key and not key.startswith(AWAY):
            held.setdefault(key, []).append(fact)
    fresh = {
        key[len(NEW) :]: members for key, members in held.items() if key.startswith(NEW)
    }
    found = discover.folded(drafts, fresh, design.least(len(left)))
    quiet = {f"{NEW}{t}" for t, draft in enumerate(drafts) if draft.silent}
    silent = sum(chosen.get(text) in quiet for text in left)
    if silent and not _too_many(pool, len(left) - silent, silent):
        # Nearly all of it was no answer: the few others make no topics.
        found = []
    old = {key: members for key, members in held.items() if not key.startswith(NEW)}
    version, added, spots = _write(project, config, lens_id, found, old, now)
    placed = sum(len(members) for _, _, members in spots)
    where = {
        texts[fact.id]: (topic_id, sub_id)
        for topic_id, sub_id, members in spots
        for fact in members
    }
    answers = {
        str(fact.said.get("answer") or "")
        for _, _, members in spots
        for fact in members
    }
    placed += _spread(project, config, lens_id, where, answers, window, version, now)
    return added, placed, down


def _turned_away(project, lens_id: str, open_topics) -> list[choose.Choice]:
    """The themes a person decides about, as ``choose`` offers them: topics
    they hid or removed, and suggestions they ignored or have not answered
    yet, the latest AWAY_SHOWN of each. An answer that fits one is not
    unsorted, and no topic is made of it. The parts of a topic, and a topic
    split into parts, are told apart by the topics there are; and one that an
    open topic bears the name of was not turned away after all."""
    from tracer.models.topics import (
        Topic,
        TopicReviewItem,
        TopicReviewState,
        TopicStatus,
    )

    topics = night.in_sight(
        Topic.no_workspace_objects.filter(
            project=project, lens=lens_id, status=TopicStatus.HIDDEN, parent=None
        )
    ).order_by("-updated_at", "id")
    items = TopicReviewItem.no_workspace_objects.filter(
        project=project,
        lens=lens_id,
        state__in=(TopicReviewState.IGNORED, TopicReviewState.OPEN),
    ).order_by("-updated_at", "id")
    named = [
        (topic.name, topic.description)
        for topic in topics
        if not {"split_into", "split_from"} & (topic.origin_ref or {}).keys()
    ][:AWAY_SHOWN]
    named += [(i.proposed_name, i.description) for i in items[:AWAY_SHOWN]]
    taken = {choice.name.strip().casefold() for choice in open_topics}
    return [
        choose.Choice(f"{AWAY}{n}", name, description or "")
        for n, (name, description) in enumerate(named)
        if not is_leftover(name) and name.strip().casefold() not in taken
    ]


def _before(project, lens_id: str, texts, open_topics) -> dict[str, str | None]:
    """{answer: the open topic or subtopic that a session with exactly this
    answer is in already} (``same``): it is not asked about again."""
    keys = {choice.key for choice in open_topics}
    distinct = sorted({text for text in texts if text})
    found: dict[str, str | None] = {}
    for start in range(0, len(distinct), LOOKUPS):
        some = set(distinct[start : start + LOOKUPS])
        before = same.sorted_before(project, {lens_id: some}).get(lens_id, {})
        for text, (topic_id, sub_id) in before.items():
            key = sub_id if sub_id in keys else topic_id
            if key in keys:
                found[text] = key
    return found


def _write(
    project, config, lens_id: str, found, old: dict, now
) -> tuple[int, int, list]:
    """The new topics with their centroids and sessions, and the sessions
    that fit a topic there was, in one transaction. Every centroid the lens
    sorts against is carried into the new version (``refit``). A topic that
    was added while the models were asked (by a person, or by an attempt that
    was given up but went on) is not added again. In the nightly run the new
    topics are out of sight until it ends, and the sessions wait for that
    (``night.place``). Returns the version, how many topics are new, and
    [(topic id, subtopic id, the facts put there)]."""
    from tracer.models.topics import Topic, TopicCentroid, TopicOrigin, TopicStatus

    unseen: dict = {}
    if night.mark_of(project) is not None:
        unseen = {
            "status": TopicStatus.HIDDEN,
            "origin_ref": dict(night.OUT_OF_SIGHT),
        }
    model = config.embed_model or ""
    with transaction.atomic():
        store.lock_for_write(project, config)
        version, kept = store.active_centroids(project, lens_id)
        parents = assign._parents(project, lens_id)
        named = {c.name.casefold() for c in assign.topic_choices(project, lens_id)}
        found = [new for new in found if new[0].name.casefold() not in named]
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
                **unseen,
            )
            vectors = [
                fact.vector
                for fact in members
                if (fact.embed_model or "") == model and fact.vector is not None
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
            ids = [fact.id for fact in members]
            _place(project, lens_id, topic_id, sub_id, ids, version, now)
    return version, sum(1 + len(subs) for _, _, subs in found), spots


def _count_centroids(project, lens_id: str, version: int, count: int) -> None:
    from tracer.models.topics import TopicTaxonomyVersion

    TopicTaxonomyVersion._base_manager.filter(
        project=project, lens=lens_id, version=version
    ).update(centroid_count=count)


def _place(project, lens_id, topic_id, sub_id, fact_ids, version, now) -> int:
    """Moves the facts' rows that are still in no topic, while the project is
    held; returns how many. In the nightly run they wait (``night.place``)."""
    from tracer.models.topics import TopicAssignment

    topic_id, sub_id = night.place(project, lens_id, topic_id, sub_id)
    rows = TopicAssignment.no_workspace_objects.filter(
        night.unsorted(project, lens_id),
        project=project,
        lens=lens_id,
        fact_id__in=fact_ids,
    ).exclude(assigned_by=store.HUMAN)
    moved: int = rows.update(
        topic_id=topic_id,
        sub_topic_id=sub_id,
        distance=None,
        assigned_by=assign.CENTROID,
        taxonomy_version=version,
        updated_at=now,
    )
    return moved


def _spread(
    project, config, lens_id: str, where: dict, answers: set, window, version, now
) -> int:
    """Puts every other unsorted session whose answer is one of ``where``
    ({answer: (topic id, subtopic id)}) there too, whether a step looked at
    it or not: equal answers are never sorted apart. ``answers`` are the same
    answers as they are stored. One day of the window at a time, so what is
    held is bounded. Returns how many moved."""
    from django.db.models.fields.json import KeyTextTransform, KeyTransform

    reading = KeyTransform(lens_id, "fact__lens_readings")
    in_none = night.unsorted(project, lens_id)
    moved = 0
    day = window[0]
    while where and day < window[1]:
        until = min(day + timedelta(days=1), window[1])
        rows = (
            store.assignments(project, lens_id, window=(day, until))
            .filter(in_none)
            .exclude(assigned_by=store.HUMAN)
            .annotate(said=reading, answer=KeyTextTransform("answer", reading))
            .filter(answer__in=answers)
            .values_list("fact_id", "said", "fact__failure_present")
        )
        spots: dict[tuple, list] = {}
        for fact_id, said, failed in rows:
            place = where.get(choose.statement(said))
            answer = str(said.get("answer") or "")
            if place and assign.takes_part(lens_id, answer, bool(failed)):
                spots.setdefault(place, []).append(fact_id)
        if spots:
            with transaction.atomic():
                store.lock_for_write(project, config)
                for (topic_id, sub_id), ids in spots.items():
                    moved += _place(
                        project, lens_id, topic_id, sub_id, ids, version, now
                    )
        day = until
    return moved

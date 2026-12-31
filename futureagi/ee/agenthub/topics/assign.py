"""Sorting one reading into its topics (CONTRACT §2.2.14).

A free-answer lens sorts by meaning, in one of two ways:

- ``ask`` puts the answers of sessions read with a model to the fast model,
  against the topics' names and descriptions (``choose``). An answer sorted
  before keeps its topic: equal answers are never sorted apart.
- ``place`` compares an answer's vector with the topics' centroids and those
  of their subtopics, for what no model was asked about. A sentence embedding
  of this size tells broad themes apart, not neighbouring ones, and its cosine
  says little by itself; what shows that a topic is the right one is how much
  nearer it is than the next one (``embed.MIN_LEAD``). An answer without that
  lead is left in Other. Only vectors of the same embedding model are compared:
  with no comparable centroid the fact is left unsorted until the nightly refit
  re-embeds it.

An answer that says the question does not apply to the session (no
shortfall, or one the session does not show: ``takes_part``) belongs to no
topic. A list lens sorts by its label: the topic of that name. A person's
placement is never changed (``store.assign``).
"""

from __future__ import annotations

import numpy as np
import structlog

from ee.agenthub.insights import facets
from ee.agenthub.insights.llm import InsightModelSetupError
from ee.agenthub.topics import choose, embed, summarise
from ee.agenthub.topics.naming import is_leftover

logger = structlog.get_logger(__name__)

CENTROID = "centroid"
LABEL = "label"
USER = "user"

# (topic id, subtopic id)
Chosen = tuple[str | None, str | None]
# (topic id, subtopic id, distance to the topic's own centroid)
Placement = tuple[str | None, str | None, float | None]
NOWHERE: Placement = (None, None, None)


def _vector_of(centroid):
    vector = centroid.get("vector") if isinstance(centroid, dict) else centroid.vector
    return vector if isinstance(vector, list | tuple) else []


def _topic_id_of(centroid) -> str | None:
    topic_id = (
        centroid.get("topic_id") if isinstance(centroid, dict) else centroid.topic_id
    )
    return str(topic_id) if topic_id else None


def _parent_id(centroid) -> str | None:
    if isinstance(centroid, dict):
        parent = centroid.get("parent_id")
    else:
        parent = getattr(getattr(centroid, "topic", None), "parent_id", None)
    return str(parent) if parent else None


def takes_none(topic) -> bool:
    """Whether a topic holds what was left over, so nothing is sorted into
    it. One a person made is a topic whatever its name, but for "Other"."""
    name = getattr(topic, "name", "")
    if getattr(topic, "origin", "") == USER:
        return str(name or "").strip().casefold() == summarise.OTHER.casefold()
    return is_leftover(name)


def _rows(vectors) -> np.ndarray:
    rows = np.asarray(vectors, dtype=float) if len(vectors) else np.zeros((0, 0))
    return rows.reshape(1, -1) if rows.ndim == 1 else rows


def nearest(
    vectors, centroids, min_sim: float
) -> list[tuple[str | None, float | None]]:
    """For each vector, ``(topic id, 1 - cosine)`` of its nearest centroid
    when the cosine reaches ``min_sim``, else ``(None, 1 - cosine)``;
    ``(None, None)`` with nothing to compare. Vectors and centroids are
    taken as unit-normalised; centroids of another length are left out."""
    rows = _rows(vectors)
    count = len(rows)
    if not count:
        return []
    width = rows.shape[1]
    kept = [
        (_topic_id_of(c), _vector_of(c))
        for c in centroids or []
        if _topic_id_of(c) and len(_vector_of(c)) == width
    ]
    if not kept or width == 0:
        return [(None, None)] * count
    matrix = np.asarray([vector for _, vector in kept], dtype=float)
    sims = rows @ matrix.T
    out: list[tuple[str | None, float | None]] = []
    for row in sims:
        best = int(np.argmax(row))
        sim = float(row[best])
        distance = round(1.0 - sim, 6)
        out.append((kept[best][0] if sim >= min_sim else None, distance))
    return out


def _leader(sims: np.ndarray) -> tuple[int, float]:
    """The index of the highest value and its lead over the next one
    (infinite when there is no other)."""
    best = int(np.argmax(sims))
    if len(sims) < 2:
        return best, float("inf")
    return best, float(sims[best] - np.max(np.delete(sims, best)))


def place(vectors, centroids, embed_model: str) -> list[Placement]:
    """Where each vector goes: the topic whose centroid, or the centroid of
    one of whose subtopics, is nearest, when it leads every other topic by
    ``embed.MIN_LEAD`` and is not far off (``embed.far_for``); and the
    subtopic that leads the topic's others the same way. ``(None, None,
    distance)`` without such a lead. A lens's only topic has no other to
    lead, so an answer must be as near it as a group's members are
    (``embed.min_sim_for``). A leftover topic takes nothing. Vectors and
    centroids are taken as unit-normalised."""
    rows = _rows(vectors)
    if not len(rows):
        return []
    width = rows.shape[1]
    kept = [
        c
        for c in centroids or []
        if _topic_id_of(c)
        and len(_vector_of(c)) == width
        and not takes_none(getattr(c, "topic", None))
    ]
    tops = [c for c in kept if _parent_id(c) is None]
    if not tops or width == 0:
        return [NOWHERE] * len(rows)
    ids = [_topic_id_of(c) for c in tops]
    under: dict[str | None, list] = {}
    for c in kept:
        if _parent_id(c) in ids:
            under.setdefault(_parent_id(c), []).append(c)

    def sims_to(group) -> np.ndarray:
        matrix = np.asarray([_vector_of(c) for c in group], dtype=float)
        sims: np.ndarray = rows @ matrix.T
        return sims

    own = sims_to(tops)
    to_subs = {i: sims_to(under[key]) for i, key in enumerate(ids) if key in under}
    reach = own.copy()
    for i, sims in to_subs.items():
        reach[:, i] = np.maximum(own[:, i], sims.max(axis=1))
    alone = len(tops) == 1
    floor = embed.min_sim_for(embed_model) if alone else embed.far_for(embed_model)
    out: list[Placement] = []
    for r in range(len(rows)):
        best, lead = _leader(reach[r])
        distance = round(1.0 - float(own[r, best]), 6)
        if lead < embed.MIN_LEAD or reach[r, best] < floor:
            out.append((None, None, distance))
            continue
        sub_id = None
        if best in to_subs:
            sub, ahead = _leader(to_subs[best][r])
            if ahead >= embed.MIN_LEAD and to_subs[best][r, sub] >= own[r, best]:
                sub_id = _topic_id_of(under[ids[best]][sub])
        out.append((ids[best], sub_id, distance))
    return out


def takes_part(lens_id: str, answer: str, failure_present: bool) -> bool:
    """Whether a session's answer in a lens belongs in a topic at all, as
    discovery decides it (``facets.included``): not when it says the question
    does not apply, nor, for where the agent falls short, when the session
    does not show the shortfall."""
    return facets.included(
        {
            "lens_answer": answer or "",
            "failure_present": bool(failure_present),
            "attributes": {},
        },
        summarise.BUILT_IN.get(lens_id, "custom"),
        [],
    )


def taking_part(rows, lens_id: str):
    """``rows``, assignments of the lens, without those whose session the
    database can tell is left out (``takes_part``). In a lens most sessions
    have no answer for, a read cut to a number of rows would else hold next to
    none. What is left is still put to ``takes_part``, which knows more ways
    to say so."""
    from django.db.models import Func, TextField, Value
    from django.db.models.fields.json import KeyTextTransform, KeyTransform
    from django.db.models.functions import Coalesce, Lower, Trim

    lens = summarise.BUILT_IN.get(lens_id, "custom")
    if lens == "failures":
        rows = rows.filter(fact__failure_present=True)
    answer = KeyTextTransform("answer", KeyTransform(lens_id, "fact__lens_readings"))
    said = Func(
        Lower(Trim(Coalesce(answer, Value(""), output_field=TextField()))),
        Value("."),
        function="RTRIM",
        output_field=TextField(),
    )
    return rows.alias(lens_said=said).exclude(
        lens_said__in=["", *facets.lens_for(lens).exclude]
    )


def topic_choices(project, lens_id: str) -> list[choose.Choice]:
    """The lens's topics an answer may go to, as ``choose`` offers them: each
    open topic after its subtopics, in a fixed order. Leftover topics, and
    topics removed or split into others, are not offered."""
    from tracer.models.topics import Topic
    from tracer.services.topics import night
    from tracer.services.topics.add_preview import excluded

    rows = [
        topic
        for topic in Topic.no_workspace_objects.filter(
            night.sorted_into(), project_id=project.pk, lens=lens_id
        ).order_by("created_at", "id")
        if not excluded(topic) and not takes_none(topic)
    ]
    under: dict[str, list] = {}
    for topic in rows:
        if topic.parent_id:
            under.setdefault(str(topic.parent_id), []).append(topic)

    def choice(topic, **place) -> choose.Choice:
        examples = [str(text) for text in getattr(topic, "examples", None) or []]
        parts = [topic.description or ""]
        if examples:
            parts.append(f"For example: {'; '.join(examples)}")
        text = " ".join(part for part in parts if part)
        return choose.Choice(str(topic.id), topic.name, text, **place)

    choices = []
    for top in rows:
        if top.parent_id:
            continue
        subs = under.get(str(top.id), [])
        choices += [choice(sub, under=top.name) for sub in subs]
        choices.append(choice(top, has_subs=bool(subs)))
    return choices


def _parents(project, lens_id: str) -> dict[str, str | None]:
    """{open topic id: its parent's id} of the lens, with the topics of a
    nightly run under way (``night``)."""
    from tracer.models.topics import Topic
    from tracer.services.topics import night

    rows = Topic.no_workspace_objects.filter(
        night.sorted_into(), project_id=project.pk, lens=lens_id
    ).values_list("id", "parent_id")
    return {str(pk): str(parent) if parent else None for pk, parent in rows}


def ask(project, lenses, readings: dict, spend) -> dict[str, dict[str, Chosen]]:
    """``{lens id: {unit id: (topic id, subtopic id)}}`` for the units'
    ``readings``, chosen by the fast model; ``(None, None)`` where it says no
    topic covers the answer. A unit it gave no answer for is left out, and so
    is a lens without topics: ``assign_fact`` places those by their vectors.
    Reads the database but writes nothing, so it runs before the batch's
    transaction."""
    from tracer.services.topics import same

    asks, asked = [], []
    answers: dict[str, dict[str, str]] = {}
    for lens in lenses or []:
        if lens.get("mode") == "list":
            continue
        found = {}
        for unit_id, reading in readings.items():
            answer = (reading.get("lenses") or {}).get(lens["id"]) or {}
            failed = bool(reading.get("failure_present"))
            if takes_part(lens["id"], str(answer.get("answer") or ""), failed):
                found[unit_id] = choose.statement(answer)
        if found:
            answers[lens["id"]] = found
    before = same.sorted_before(
        project, {lens_id: set(found.values()) for lens_id, found in answers.items()}
    )
    known: dict[str, dict[str, Chosen]] = {}
    for lens in lenses or []:
        lens_id = lens["id"]
        if lens_id not in answers:
            continue
        choices = topic_choices(project, lens_id)
        if not choices:
            continue
        parents = _parents(project, lens_id)
        known[lens_id] = {}
        for text, (topic_id, sub_id) in before.get(lens_id, {}).items():
            if topic_id is None or topic_id in parents:
                kept = sub_id if parents.get(sub_id or "") == topic_id else None
                known[lens_id][text] = (topic_id, kept)
        left = [t for t in answers[lens_id].values() if t not in known[lens_id]]
        if left:
            asks.append(choose.Ask(choose.question_of(lens), choices, left))
            asked.append((lens_id, parents))
    try:
        replies = choose.choose(asks, spend)
    except InsightModelSetupError:
        logger.warning("topics_assign_model_unavailable", project_id=str(project.pk))
        replies = []
    for (lens_id, parents), reply in zip(asked, replies, strict=False):
        for text, key in reply.items():
            parent = parents.get(key) if key else None
            known[lens_id][text] = (parent, key) if parent else (key, None)
    return {
        lens_id: {
            unit_id: sorted_to[text]
            for unit_id, text in answers[lens_id].items()
            if text in sorted_to
        }
        for lens_id, sorted_to in known.items()
    }


def _label_topic(project, lens_id: str, label: str):
    from tracer.models.topics import Topic, TopicStatus

    if not label or label.strip().casefold() == summarise.OTHER.casefold():
        return None
    return (
        Topic.no_workspace_objects.filter(
            project_id=project.pk,
            lens=lens_id,
            name__iexact=label.strip(),
            status__in=(TopicStatus.ACTIVE, TopicStatus.CANDIDATE),
        )
        .order_by("created_at")
        .first()
    )


def _lens_version(project, lens_id: str) -> int:
    from django.db.models import Max

    from tracer.models.topics import TopicTaxonomyVersion

    versions = TopicTaxonomyVersion.all_objects.filter(project=project, lens=lens_id)
    return versions.aggregate(latest=Max("version"))["latest"] or 0


def _open_ids(project, lens_id: str, kept: dict | None) -> set[str]:
    """The ids of the lens's open topics, read once a batch (``kept``)."""
    key = f"{lens_id}:open"
    if kept is not None and key in kept:
        return set(kept[key])
    found = set(_parents(project, lens_id))
    if kept is not None:
        kept[key] = found
    return found


def _distance_to(topic_id: str | None, vector, centroids) -> float | None:
    """1 - cosine of ``vector`` to the topic's own centroid, when it has a
    comparable one."""
    own = [c for c in centroids if topic_id and _topic_id_of(c) == topic_id]
    if not vector or not own:
        return None
    return nearest([vector], own, -1.0)[0][1]


def assign_fact(
    project, fact, lenses, *, frozen_centroids=None, chosen=None
) -> dict[str, str | None]:
    """Sorts the fact into each lens's topic and writes the assignments;
    returns ``{lens id: topic id or None}`` for the lenses it wrote.
    ``chosen`` holds the topics a model chose (``ask``); one closed since is
    no choice. Anything else goes by its vector, and a lens whose topics have
    no centroid of the fact's embedding model is then skipped, unless the
    fact was read as having no answer in it: that one is in no topic, and a
    lens's sessions without a problem are counted by it. In a lens without
    topics the fact is in none, where the nightly run (``grow``) finds it.
    ``frozen_centroids`` keeps what was read of each lens for the next fact
    of the batch."""
    from tracer.services.topics import same, store

    placed: dict[str, str | None] = {}
    readings = fact.lens_readings or {}
    embeddings = fact.embeddings or {}
    for lens in lenses or []:
        lens_id = lens["id"] if isinstance(lens, dict) else str(lens)
        if lens_id in summarise.MAP_ONLY and not _open_ids(
            project, lens_id, frozen_centroids
        ):
            # Read for the map alone. It has topics where Topics was set up
            # with the map on; elsewhere nothing will ever sort it, so there is
            # nothing to note.
            continue
        mode = lens.get("mode") if isinstance(lens, dict) else "auto"
        reading = readings.get(lens_id) or {}
        if mode == "list":
            topic = _label_topic(project, lens_id, str(reading.get("label") or ""))
            store.assign(
                project,
                lens_id,
                fact,
                str(topic.pk) if topic else None,
                assigned_by=LABEL,
                taxonomy_version=_lens_version(project, lens_id),
            )
            placed[lens_id] = str(topic.pk) if topic else None
            continue
        if frozen_centroids is None:
            version, centroids = store.active_centroids(project, lens_id)
        else:
            if lens_id not in frozen_centroids:
                frozen_centroids[lens_id] = store.active_centroids(project, lens_id)
            version, centroids = frozen_centroids[lens_id]
        comparable = [
            c for c in centroids if (c.embed_model or "") == (fact.embed_model or "")
        ]
        choice = ((chosen or {}).get(lens_id) or {}).get(str(fact.unit_id))
        if choice is not None and choice[0]:
            open_topics = _open_ids(project, lens_id, frozen_centroids)
            if choice[0] not in open_topics:
                choice = None
            elif choice[1] not in open_topics:
                choice = (choice[0], None)
        raw_reading = readings.get(lens_id)
        unanswered = raw_reading is not None and not any(
            str(raw_reading.get(part) or "").strip() for part in ("answer", "label")
        )
        if (
            choice is None
            and not comparable
            and not unanswered
            and _open_ids(project, lens_id, frozen_centroids)
        ):
            continue
        vector = embeddings.get(lens_id) or []
        answer = str(reading.get("answer") or "")
        part = takes_part(lens_id, answer, bool(fact.failure_present))
        spot = NOWHERE
        if choice is not None:
            spot = (*choice, _distance_to(choice[0], vector, comparable))
        elif vector and part:
            spot = place([vector], comparable, fact.embed_model or "")[0]
        topic_id, sub_topic_id, distance = spot
        store.assign(
            project,
            lens_id,
            fact,
            topic_id,
            sub_topic_id=sub_topic_id,
            distance=distance,
            assigned_by=CENTROID,
            taxonomy_version=version,
            # Found again by the next unit that gives this answer, when a model
            # said where it goes. Where only its vector did, that unit is
            # asked about.
            ids=same.answer_ids(project, lens_id, choose.statement(reading))
            if part and choice is not None
            else (),
        )
        placed[lens_id] = topic_id
    return placed

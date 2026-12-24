"""Sorting one reading into its topics (CONTRACT §2.2.14).

A free-answer lens sorts by meaning: the fact's answer vector goes to the
nearest topic centroid of the lens's current taxonomy, when it is close
enough (``embed.min_sim_for``), else to Other; then to the nearest subtopic
of that topic the same way. Only vectors of the same embedding model are
compared: with no comparable centroid the fact is left unsorted until the
nightly refit re-embeds it. A list lens sorts by its label: the topic of
that name. A person's placement is never changed (``store.assign``).
"""

from __future__ import annotations

import numpy as np

from ee.agenthub.topics import embed, summarise

CENTROID = "centroid"
LABEL = "label"


def _vector_of(centroid):
    vector = centroid.get("vector") if isinstance(centroid, dict) else centroid.vector
    return vector if isinstance(vector, list | tuple) else []


def _topic_id_of(centroid) -> str | None:
    topic_id = (
        centroid.get("topic_id") if isinstance(centroid, dict) else centroid.topic_id
    )
    return str(topic_id) if topic_id else None


def nearest(
    vectors, centroids, min_sim: float
) -> list[tuple[str | None, float | None]]:
    """For each vector, ``(topic id, 1 - cosine)`` of its nearest centroid
    when the cosine reaches ``min_sim``, else ``(None, 1 - cosine)``;
    ``(None, None)`` with nothing to compare. Vectors and centroids are
    taken as unit-normalised; centroids of another length are left out."""
    rows = np.asarray(vectors, dtype=float) if len(vectors) else np.zeros((0, 0))
    if rows.ndim == 1:
        rows = rows.reshape(1, -1)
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


def _parent_id(centroid) -> str | None:
    topic = getattr(centroid, "topic", None)
    parent = getattr(topic, "parent_id", None) if topic is not None else None
    return str(parent) if parent else None


def assign_fact(
    project, fact, lenses, *, frozen_centroids=None
) -> dict[str, str | None]:
    """Sorts the fact into each lens's topic and writes the assignments;
    returns ``{lens id: topic id or None}`` for the lenses it wrote. A lens
    with no centroid of the fact's embedding model is skipped, unless the
    fact was read as having no answer in it: that one is in no topic, and a
    lens's sessions without a problem are counted by it."""
    from tracer.services.topics import store

    placed: dict[str, str | None] = {}
    readings = fact.lens_readings or {}
    embeddings = fact.embeddings or {}
    for lens in lenses or []:
        lens_id = lens["id"] if isinstance(lens, dict) else str(lens)
        mode = lens.get("mode") if isinstance(lens, dict) else "auto"
        if mode == "list":
            label = str((readings.get(lens_id) or {}).get("label") or "")
            topic = _label_topic(project, lens_id, label)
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
        reading = readings.get(lens_id)
        unanswered = reading is not None and not any(
            str(reading.get(part) or "").strip() for part in ("answer", "label")
        )
        if not comparable and not unanswered:
            continue
        vector = embeddings.get(lens_id) or []
        if not vector:
            store.assign(
                project,
                lens_id,
                fact,
                None,
                assigned_by=CENTROID,
                taxonomy_version=version,
            )
            placed[lens_id] = None
            continue
        min_sim = embed.min_sim_for(fact.embed_model)
        tops = [c for c in comparable if _parent_id(c) is None]
        topic_id, distance = nearest([vector], tops, min_sim)[0]
        sub_topic_id = None
        if topic_id:
            children = [c for c in comparable if _parent_id(c) == topic_id]
            if children:
                sub_topic_id, _ = nearest([vector], children, min_sim)[0]
        store.assign(
            project,
            lens_id,
            fact,
            topic_id,
            sub_topic_id=sub_topic_id,
            distance=distance,
            assigned_by=CENTROID,
            taxonomy_version=version,
        )
        placed[lens_id] = topic_id
    return placed

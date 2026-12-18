"""Suggest how one topic splits into smaller ones (E27).

A topic whose sessions already sit in two or more of its subtopics splits
along them, with no model call. Otherwise up to MAX_MEMBERS of its sessions
from the last WINDOW_DAYS days are grouped by k-means (k = 2 to 4) on their
vectors for the topic's lens; the k whose groups are best separated (cosine
silhouette) wins, and a split no better separated than MIN_SILHOUETTE is not
suggested. Each group is named against the nearest sessions of the other
groups, through ``naming.name_group``, which falls back to keyword names when
no model is set up.

Each part's sessions are ordered nearest the group's middle first, so the
first ones seed the new topic well.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

import numpy as np
from django.utils import timezone

from ee.agenthub.insights import clustering
from ee.agenthub.topics import naming
from tracer.services.topics import store

WINDOW_DAYS = 30
MAX_MEMBERS = 2000
MIN_MEMBERS = 40
MAX_PARTS = 6
MIN_SILHOUETTE = 0.05
CLUSTER_COUNTS = (2, 3, 4)
OPEN_STATUSES = ("active", "candidate")
LANGUAGE_CHARS = 40


def _window(now=None):
    end = now or timezone.now()
    return end - timedelta(days=WINDOW_DAYS), end


def _children(topic) -> list:
    """The topic's open subtopics."""
    from tracer.models.topics import Topic

    return list(
        Topic.no_workspace_objects.filter(
            project_id=topic.project_id,
            lens=topic.lens,
            parent_id=topic.id,
            status__in=OPEN_STATUSES,
            deleted=False,
        ).order_by("created_at", "id")
    )


def _config(project):
    from tracer.models.topics import TopicConfig

    return TopicConfig.no_workspace_objects.filter(project=project).first()


def _from_subtopics(project, topic, window) -> list[dict]:
    children = _children(topic)
    if len(children) < 2:
        return []
    rows = store.assignments(
        project, topic.lens, window=window, topic_ids=[str(topic.id)]
    )
    if hasattr(rows, "only"):
        rows = rows.only("unit_id", "sub_topic_id")
    members: dict[str, list[str]] = {}
    for row in rows:
        sub = getattr(row, "sub_topic_id", None)
        if sub is not None:
            members.setdefault(str(sub), []).append(str(row.unit_id))
    parts = [
        {
            "name": child.name,
            "unit_ids": members[str(child.id)],
            "sessions": len(members[str(child.id)]),
            "from": "subtopic",
        }
        for child in children
        if members.get(str(child.id))
    ]
    parts.sort(key=lambda part: (-part["sessions"], part["name"].casefold()))
    parts = parts[:MAX_PARTS]
    return parts if len(parts) >= 2 else []


def _item_text(reading) -> str:
    reading = reading if isinstance(reading, dict) else {}
    label = str(reading.get("label") or "").strip()
    answer = str(reading.get("answer") or "").strip()
    return f"{label}. {answer}" if label else answer


def _members(project, topic, window):
    """(unit ids, unit-normalised vectors, texts) of the topic's units that
    have a vector for its lens from the most common embedding model, in unit
    id order."""
    lens = topic.lens
    ids, _ = store.unit_ids_for_topic(
        project, lens, str(topic.id), window=window, limit=MAX_MEMBERS
    )
    if not ids:
        return [], np.zeros((0, 0)), []
    rows = []
    for fact in store.facts(project, unit_ids=set(ids)):
        vector = (getattr(fact, "embeddings", None) or {}).get(lens)
        if not isinstance(vector, list | tuple) or not vector:
            continue
        reading = (getattr(fact, "lens_readings", None) or {}).get(lens)
        rows.append((str(fact.unit_id), list(vector), fact.embed_model or "", reading))
    if not rows:
        return [], np.zeros((0, 0)), []
    model = Counter(row[2] for row in rows).most_common(1)[0][0]
    rows = [row for row in rows if row[2] == model]
    width = Counter(len(row[1]) for row in rows).most_common(1)[0][0]
    rows = sorted((row for row in rows if len(row[1]) == width), key=lambda r: r[0])
    vectors = np.asarray([row[1] for row in rows], dtype=float)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    vectors = vectors / np.where(norms == 0, 1, norms)
    return [row[0] for row in rows], vectors, [_item_text(row[3]) for row in rows]


def _silhouette(vectors: np.ndarray, labels: np.ndarray) -> float:
    from sklearn.metrics import silhouette_score

    return float(silhouette_score(vectors, labels, metric="cosine"))


def _best_labels(vectors: np.ndarray) -> np.ndarray | None:
    """The k-means labels whose groups are best separated, or None when no
    split is separated well enough."""
    n = len(vectors)
    best: tuple[float, np.ndarray] | None = None
    for k in CLUSTER_COUNTS:
        labels = clustering.kmeans(vectors, k, min_size=max(10, n // 20))
        if len(np.unique(labels)) < 2:
            continue
        score = _silhouette(vectors, labels)
        if best is None or score > best[0]:
            best = (score, labels)
    if best is None or best[0] < MIN_SILHOUETTE:
        return None
    return best[1]


def _context(project, topic) -> str:
    agent = " ".join(str(getattr(project, "description", "") or "").split())
    about = " ".join(f"{topic.name}. {topic.description or ''}".split())
    lines = [
        f"Agent: {agent or 'an AI application'}",
        f"Topic being split: {about}",
        "Name one smaller topic inside it.",
    ]
    config = _config(project)
    language = " ".join(str(getattr(config, "naming_language", "") or "").split())
    if language:
        lines.append(
            f"Write every name and description in {language[:LANGUAGE_CHARS]}."
        )
    return "\n".join(lines)


def _distinct_names(names: list[str], topic_name: str) -> list[str]:
    """Each name once (case-folded), none equal to the topic's own."""
    own = topic_name.casefold()
    renamed = [
        f"{name} · part {index}" if name.casefold() == own else name
        for index, name in enumerate(names, start=1)
    ]
    seen: set[str] = set()
    out = []
    for name in renamed:
        candidate, n = name, 2
        while candidate.casefold() in seen:
            candidate = f"{name} {n}"
            n += 1
        seen.add(candidate.casefold())
        out.append(candidate)
    return out


def _from_clusters(project, topic, window, spend) -> list[dict]:
    ids, vectors, texts = _members(project, topic, window)
    if len(ids) < MIN_MEMBERS:
        return []
    labels = _best_labels(vectors)
    if labels is None:
        return []
    groups = [
        np.where(labels == label)[0].tolist() for label in range(int(labels.max()) + 1)
    ]
    groups = [group for group in groups if group]
    groups.sort(key=lambda group: (-len(group), ids[group[0]]))
    groups = groups[:MAX_PARTS]
    context = _context(project, topic)
    rng = np.random.default_rng(clustering.SEED)
    names, ordered = [], []
    for index, members in enumerate(groups):
        centroid = vectors[members].mean(axis=0)
        sims = vectors[members] @ centroid
        ordered.append([members[i] for i in np.argsort(-sims, kind="stable").tolist()])
        chosen = members
        if len(members) > clustering.NAMING_INSIDE:
            drawn = rng.choice(members, clustering.NAMING_INSIDE, replace=False)
            chosen = sorted(int(i) for i in drawn)
        others = [i for g, group in enumerate(groups) if g != index for i in group]

        # A def, not a lambda: mypy cannot infer a lambda with a default
        # argument, and the default binds this loop's centroid.
        def nearest_first(i: int, c: np.ndarray = centroid) -> tuple[float, int]:
            return (-float(vectors[i] @ c), i)

        others.sort(key=nearest_first)
        inside = [texts[i] for i in chosen]
        outside = [texts[i] for i in others[: clustering.NAMING_OUTSIDE]]
        name, _, _ = naming.name_group(inside, outside, context=context, spend=spend)
        names.append(" ".join(str(name or "").split()) or "Unnamed")
    names = _distinct_names(names, topic.name)
    return [
        {
            "name": name,
            "unit_ids": [ids[i] for i in members],
            "sessions": len(members),
            "from": "cluster",
        }
        for name, members in zip(names, ordered, strict=True)
    ]


def propose_split(project, topic, *, spend) -> list[dict]:
    """[{"name", "unit_ids", "sessions", "from"}] for the smaller topics
    ``topic`` splits into, largest first; [] when it reads as one topic."""
    window = _window()
    parts = _from_subtopics(project, topic, window)
    if parts:
        return parts
    return _from_clusters(project, topic, window, spend)

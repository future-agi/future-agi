"""How many sessions match a topic of a person's own by their wording, before
it is added (E28), and the seed maths the re-sort shares.

A topic is described by its name, an optional description and up to three
example phrases. Those texts are embedded with the model the lens's sessions
were embedded with (vectors from different models are never compared) and
blended with the sessions they match best, so the seed reads like the
sessions do. A session matches when it is at least as close to the seed as a
session must be to join any topic, and closer to it than to every topic the
lens already has.

That is the rule the re-sort applies only where sessions are read without a
model. Otherwise it asks the model (``ee.agenthub.topics.claim``) and finds
far more: on real chats, with each of 77 topics added in turn, this counted
1,337 of the 9,057 sessions the model (Claude Haiku 5.5) had put in them, and
none for 31 of the topics; by name alone 746, and none for 44. The preview
runs while a person types, so it asks no model, and the drawer says that it
counts wording alone.

The preview reads a sample: up to SAMPLE_PER_DAY sessions a day over the last
DAYS days, and only their vector for this lens. Each day's count is scaled up
by the day's sessions over the day's sample.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import numpy as np
from django.db.models import Count
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import TruncDate
from django.utils import timezone

from tracer.services.topics import night, store

DAYS = 14
WEEK = 7
SAMPLE_PER_DAY = 360
TOP_K = 50
MIN_SEED_MATCHES = 5
EXAMPLES_SHOWN = 5
TOPICS_SHOWN = 3
EXCERPT_CHARS = 200
OTHER = "Other"
DEFAULT_MIN_SIM = 0.55


class PreviewUnavailable(Exception):
    """The texts can't be compared with the lens's sessions: nothing is
    embedded for the lens yet, or the embedding model changed."""


@dataclass
class Sample:
    unit_ids: list[str] = field(default_factory=list)
    started_at: list[datetime] = field(default_factory=list)
    # One unit-normalised row per unit, in unit_ids order.
    vectors: np.ndarray = field(default_factory=lambda: np.zeros((0, 0)))
    embed_model: str = ""
    # Units per UTC day in the window, and how many of them were sampled.
    day_totals: dict[date, int] = field(default_factory=dict)
    day_sampled: dict[date, int] = field(default_factory=dict)


def _unit(vector: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm else vector


def _unit_rows(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    rows: np.ndarray = matrix / np.where(norms == 0, 1, norms)
    return rows


def _day(value: date) -> date:
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).date()
    return value


def seed_texts(name, description, examples) -> list[str]:
    """The non-empty, trimmed texts that describe a topic."""
    texts = [name, description, *(examples or [])]
    return [" ".join(str(text).split()) for text in texts if str(text or "").strip()]


def min_similarity(embed_model: str) -> float:
    """How close a unit must be to a topic's centroid to join it."""
    try:
        from ee.agenthub.topics.embed import ASSIGN_MIN_SIM
    except ImportError:
        return DEFAULT_MIN_SIM
    return float(ASSIGN_MIN_SIM.get(embed_model, ASSIGN_MIN_SIM["*"]))


def build_sample(rows, day_totals: dict) -> Sample:
    """A Sample from (unit_id, started_at, vector, embed_model) rows: only
    the most common model's vectors are kept, each unit-normalised."""
    rows = [row for row in rows if isinstance(row[2], list) and row[2]]
    if not rows:
        return Sample(day_totals=dict(day_totals))
    model = Counter(row[3] or "" for row in rows).most_common(1)[0][0]
    kept = [row for row in rows if (row[3] or "") == model]
    width = Counter(len(row[2]) for row in kept).most_common(1)[0][0]
    kept = [row for row in kept if len(row[2]) == width]
    vectors = _unit_rows(np.asarray([row[2] for row in kept], dtype=float))
    sampled = Counter(_day(row[1]) for row in kept)
    return Sample(
        unit_ids=[str(row[0]) for row in kept],
        started_at=[row[1] for row in kept],
        vectors=vectors,
        embed_model=model,
        day_totals={_day(day): int(n) for day, n in day_totals.items()},
        day_sampled=dict(sampled),
    )


def _day_totals(facts) -> dict[date, int]:
    rows = (
        facts.annotate(day=TruncDate("started_at", tzinfo=UTC))
        .order_by()
        .values("day")
        .annotate(n=Count("id"))
        .values_list("day", "n")
    )
    return {_day(day): int(n) for day, n in rows if day is not None}


def _day_rows(facts, lens: str, day: date, per_day: int) -> list[tuple]:
    start = datetime.combine(day, time.min, tzinfo=UTC)
    return list(
        facts.filter(
            started_at__gte=start,
            started_at__lt=start + timedelta(days=1),
            embeddings__has_key=lens,
        )
        .order_by("-started_at")
        .annotate(vec=KeyTransform(lens, "embeddings"))
        .values_list("unit_id", "started_at", "vec", "embed_model")[:per_day]
    )


def lens_sample(project, config, lens: str, *, window, per_day=SAMPLE_PER_DAY):
    """Up to ``per_day`` of the newest units of each UTC day in ``window``
    that have a vector for ``lens``; only that vector is read."""
    unit = getattr(config, "unit", None) or "sessions"
    facts = store.facts(project, unit=unit, window=window)
    totals = _day_totals(facts)
    rows: list[tuple] = []
    for day in sorted(totals):
        rows.extend(_day_rows(facts, lens, day, per_day))
    return build_sample(rows, totals)


def text_seed(texts: list[str], sample: Sample) -> np.ndarray | None:
    """The seed vector for a topic described by ``texts``: their mean, blended
    half and half with the mean of the sample's TOP_K nearest units that are
    close enough to join a topic, when at least MIN_SEED_MATCHES are. None
    when there is no text."""
    if not texts:
        return None
    try:
        from ee.agenthub.topics.embed import embed_texts
    except ImportError as exc:
        raise PreviewUnavailable() from exc
    try:
        vectors, model = embed_texts(list(texts))
    except Exception as exc:  # noqa: BLE001 - any embedding failure is "not now"
        raise PreviewUnavailable() from exc
    if not sample.embed_model or model != sample.embed_model:
        raise PreviewUnavailable()
    vectors = np.asarray(vectors, dtype=float)
    if vectors.ndim != 2 or not len(vectors):
        raise PreviewUnavailable()
    seed = _unit(vectors.mean(axis=0))
    if not len(sample.unit_ids):
        return seed
    if sample.vectors.shape[1] != seed.shape[0]:
        raise PreviewUnavailable()
    sims = sample.vectors @ seed
    nearest = np.argsort(-sims, kind="stable")[:TOP_K]
    close = nearest[sims[nearest] >= min_similarity(model)]
    if len(close) >= MIN_SEED_MATCHES:
        return _unit(0.5 * seed + 0.5 * sample.vectors[close].mean(axis=0))
    return seed


def excluded(topic) -> bool:
    """A topic whose sessions go elsewhere, so its centroid is never used:
    deleted, removed, or split into other topics. One of a nightly run under
    way is only out of sight (``night``)."""
    ref = topic.origin_ref if isinstance(topic.origin_ref, dict) else {}
    removed = ref.get("removed") and not night.is_tonights(topic)
    return bool(topic.deleted or removed or ref.get("split_into"))


def unit_vector(vector) -> np.ndarray | None:
    if not isinstance(vector, list | tuple | np.ndarray):
        return None
    array = np.asarray(vector, dtype=float)
    if array.ndim != 1 or not array.size or not np.isfinite(array).all():
        return None
    norm = float(np.linalg.norm(array))
    return array / norm if norm else None


def lens_centroids(project, lens: str, model: str, *, active=None) -> dict:
    """{topic id: unit-normalised centroid} of the lens's kept topics, built
    with ``model``. The active set first; a topic missing from it (a person's
    edit makes a version with no centroids) keeps its newest centroid of any
    version. Hidden and merged topics keep theirs, so their sessions stay
    put; removed and split ones don't."""
    from tracer.models.topics import Topic, TopicCentroid

    if active is None:
        _, active = store.active_centroids(project, lens)
    topics = {
        str(topic.id): topic
        for topic in Topic.no_workspace_objects.filter(project=project, lens=lens)
    }
    found: dict[str, np.ndarray] = {}
    for row in active:
        topic = topics.get(str(row.topic_id))
        if topic is None or excluded(topic) or (row.embed_model or "") != model:
            continue
        vector = unit_vector(row.vector)
        if vector is not None:
            found[str(row.topic_id)] = vector
    missing = [
        key for key, topic in topics.items() if key not in found and not excluded(topic)
    ]
    if missing:
        rows = TopicCentroid.no_workspace_objects.filter(
            project=project, lens=lens, embed_model=model, topic_id__in=missing
        ).order_by("topic_id", "-taxonomy_version")
        for row in rows:
            key = str(row.topic_id)
            if key in found:
                continue
            vector = unit_vector(row.vector)
            if vector is not None:
                found[key] = vector
    return found


def best_existing(project, lens: str, sample: Sample) -> np.ndarray:
    """Per sampled unit, its similarity to the nearest centroid of the lens
    built with the sample's model; -1 where there is none."""
    width = sample.vectors.shape[1] if sample.vectors.ndim == 2 else 0
    rows = [
        vector
        for vector in lens_centroids(project, lens, sample.embed_model).values()
        if len(vector) == width
    ]
    if not rows or not len(sample.unit_ids):
        return np.full(len(sample.unit_ids), -1.0)
    matrix = np.asarray(rows, dtype=float)
    best: np.ndarray = (sample.vectors @ matrix.T).max(axis=1)
    return best


def matches(sample: Sample, seed: np.ndarray, existing: np.ndarray, min_sim: float):
    """(matched mask, similarity to the seed) per sampled unit: at least
    ``min_sim`` from the seed and nearer it than any existing topic."""
    sims = sample.vectors @ seed
    return (sims >= min_sim) & (sims > existing), sims


def _scale(sample: Sample, day: date) -> float:
    sampled = sample.day_sampled.get(day, 0)
    return sample.day_totals.get(day, 0) / sampled if sampled else 0.0


def _current_topics(project, lens: str, unit_ids: list[str]) -> dict[str, tuple]:
    """{unit id: (topic id, name)} for the units' current topics of the lens,
    following merges; units in no topic or in one that reads as Other are
    left out."""
    if not unit_ids:
        return {}
    catch_all = set(store.catch_all_ids(project, lens))
    rows = store.assignments(project, lens, unit_ids=set(unit_ids))
    if hasattr(rows, "select_related"):
        rows = rows.select_related("topic")
    found: dict[str, tuple] = {}
    for row in rows:
        topic = getattr(row, "topic", None)
        if topic is None:
            continue
        topic = store.resolve_topic(topic)
        if store.reads_as_other(topic, catch_all):
            continue
        found[str(row.unit_id)] = (str(topic.id), topic.name)
    return found


def _excerpts(project, unit: str, unit_ids: list[str]) -> dict[str, str]:
    if not unit_ids:
        return {}
    facts = store.facts(project, unit=unit, unit_ids=set(unit_ids))
    if hasattr(facts, "only"):
        facts = facts.only("unit_id", "quotes", "summary")
    excerpts = {}
    for fact in facts:
        quotes = getattr(fact, "quotes", None) or []
        first = quotes[0] if quotes else None
        quote = first.get("quote") if isinstance(first, dict) else None
        text = str(quote or getattr(fact, "summary", "") or "")
        excerpts[str(fact.unit_id)] = " ".join(text.split())[:EXCERPT_CHARS]
    return excerpts


def _days(now: datetime) -> list[date]:
    end = _day(now)
    return [end - timedelta(days=DAYS - 1 - i) for i in range(DAYS)]


def preview(project, config, lens: str, *, name, description, examples, now=None):
    """E28's result: the units a week that would match the topic, per day
    over the last DAYS days, the topics they are in now, and the five nearest
    examples. Raises PreviewUnavailable when nothing can be compared."""
    now = now or timezone.now()
    days = _days(now)
    window = (datetime.combine(days[0], time.min, tzinfo=UTC), now)
    sample = lens_sample(project, config, lens, window=window)
    if not len(sample.unit_ids):
        raise PreviewUnavailable()
    seed = text_seed(seed_texts(name, description, examples), sample)
    if seed is None:
        raise PreviewUnavailable()
    existing = best_existing(project, lens, sample)
    matched, sims = matches(sample, seed, existing, min_similarity(sample.embed_model))
    hits = [i for i in range(len(sample.unit_ids)) if matched[i]]

    per_day: dict[date, int] = Counter(_day(sample.started_at[i]) for i in hits)
    daily: list[dict[str, Any]] = [
        {"date": day, "sessions": int(round(per_day.get(day, 0) * _scale(sample, day)))}
        for day in days
    ]
    weekly = sum(entry["sessions"] for entry in daily[-WEEK:])

    week_start = days[-WEEK]
    recent = [i for i in hits if _day(sample.started_at[i]) >= week_start]
    nearest = sorted(hits, key=lambda i: -float(sims[i]))[:EXAMPLES_SHOWN]
    current = _current_topics(
        project, lens, [sample.unit_ids[i] for i in {*recent, *nearest}]
    )
    counts: dict[str | None, float] = defaultdict(float)
    names: dict[str | None, str] = {None: OTHER}
    for i in recent:
        topic_id, topic_name = current.get(sample.unit_ids[i], (None, OTHER))
        counts[topic_id] += _scale(sample, _day(sample.started_at[i]))
        names[topic_id] = topic_name
    ranked: list[str | None] = list(
        sorted(
            (key for key in counts if key is not None), key=lambda key: -counts[key]
        )[:TOPICS_SHOWN]
    )
    if None in counts:
        ranked.append(None)
    sorted_today = [
        {"topic_id": key, "name": names[key], "sessions": int(round(counts[key]))}
        for key in ranked
    ]

    unit = getattr(config, "unit", None) or "sessions"
    excerpts = _excerpts(project, unit, [sample.unit_ids[i] for i in nearest])
    shown = []
    for i in nearest:
        unit_id = sample.unit_ids[i]
        topic_id, topic_name = current.get(unit_id, (None, None))
        shown.append(
            {
                "unit_id": unit_id,
                "excerpt": excerpts.get(unit_id, ""),
                "from_topic": (
                    {"id": topic_id, "name": topic_name} if topic_id else None
                ),
            }
        )
    return {
        "weekly_matches": int(weekly),
        "daily": daily,
        "sorted_today": sorted_today,
        "examples": shown,
    }

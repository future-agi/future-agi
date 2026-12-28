"""The mini-map of one possible new topic (E35): where its units sit on the
lens's conversation map, and the topic it sits next to.

It is drawn from the lens's latest map layout and the stored facts, with no
model call. The suggestion's "island" is the unsorted (Other) points of the
last 7 days whose stored vector is close to the suggestion's centroid; the
"target" is the topic it would merge into, else the nearest topic cluster.
About 600 other points give the context. The result is cached for 10
minutes per suggestion and layout version.
"""

from __future__ import annotations

import hashlib
import math
from datetime import timedelta
from typing import cast

from django.core.cache import cache
from django.utils import timezone

CACHE_SECONDS = 600
WINDOW_DAYS = 7
# Unsorted points read for the island at most, picked by a stable hash.
OTHER_CAP = 3000
ISLAND_CAP = 200
CONTEXT_POINTS = 600
MIN_ISLAND = 3
MIN_TARGET_POINTS = 3
MIN_NEAREST_POINTS = 10
RADIUS_FLOOR = 0.3
RADIUS_PERCENTILE = 85
# The similarity a unit needs to the suggestion's centroid, by embedding
# model; the embedding module's own table when it is present.
FALLBACK_MIN_SIM = {"hash-v1": 0.30, "*": 0.55}
OTHER_GROUP = "__other__"
OPEN_STATUSES = ("active", "candidate")


def empty() -> dict:
    return {"points": [], "island": None, "target": None, "caption": "", "bounds": None}


def _min_sim(embed_model: str) -> float:
    try:
        from ee.agenthub.topics.embed import ASSIGN_MIN_SIM
    except ImportError:
        ASSIGN_MIN_SIM = FALLBACK_MIN_SIM
    return float(ASSIGN_MIN_SIM.get(embed_model, ASSIGN_MIN_SIM["*"]))


def _xy(point: dict) -> tuple[float, float] | None:
    try:
        x, y = float(point["x"]), float(point["y"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    return x, y


def _stable(value) -> str:
    return hashlib.sha1(str(value).encode()).hexdigest()


def _norm(vector) -> list[float] | None:
    try:
        values = [float(v) for v in vector]
    except (TypeError, ValueError):
        return None
    length = math.sqrt(sum(v * v for v in values))
    if not values or length == 0 or not math.isfinite(length):
        return None
    return [v / length for v in values]


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = (len(ordered) - 1) * pct / 100
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[int(rank)]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def ring(points: list[dict]) -> dict:
    """A group's 2D centre and the radius holding most of it."""
    # Callers pass only points that _xy accepted (``build`` keeps no others).
    xy = [cast(tuple[float, float], _xy(p)) for p in points]
    cx = sum(x for x, _ in xy) / len(xy)
    cy = sum(y for _, y in xy) / len(xy)
    distances = [math.hypot(x - cx, y - cy) for x, y in xy]
    radius = max(RADIUS_FLOOR, _percentile(distances, RADIUS_PERCENTILE))
    return {"centroid": [cx, cy], "radius": radius}


def evenly(points: list[dict], count: int) -> list[dict]:
    """``count`` points spread evenly through ``points``, in order."""
    if count >= len(points):
        return list(points)
    if count <= 0:
        return []
    step = len(points) / count
    return [points[int(i * step)] for i in range(count)]


def _units_word(project, config) -> str:
    if getattr(project, "source", "") == "simulator":
        return "calls"
    if config is not None and getattr(config, "unit", "sessions") == "traces":
        return "runs"
    return "sessions"


def island_ids(project, item, candidates: list[dict], unit: str) -> set[str]:
    """The unsorted units whose vector for the item's lens sits within the
    embedding model's similarity of the item's centroid. Vectors of another
    embedding model are never compared."""
    from tracer.services.topics import store

    centre = _norm(item.centroid or [])
    if centre is None or not candidates:
        return set()
    model = getattr(item, "embed_model", "") or ""
    floor = _min_sim(model)
    ids = {str(p["id"]) for p in candidates}
    rows = (
        store.facts(project, unit=unit, unit_ids=ids)
        .filter(embed_model=model)
        .values_list("unit_id", "embeddings")
    )
    near = set()
    for unit_id, embeddings in rows.iterator(chunk_size=500):
        vector = _norm((embeddings or {}).get(item.lens) or [])
        if vector is None or len(vector) != len(centre):
            continue
        if sum(a * b for a, b in zip(vector, centre, strict=True)) >= floor:
            near.add(str(unit_id))
    return near


def _target(item, by_topic: dict[str, list[dict]]):
    """(topic id, name, its points) of the item's merge suggestion when that
    topic is open, in the lens and has points on the map; else None (the
    caller then takes the nearest topic cluster)."""
    from tracer.services.topics import store

    suggested = getattr(item, "merge_suggestion", None)
    if suggested is not None:
        target = store.resolve_topic(suggested)
        tid = str(target.id) if target is not None else None
        if (
            target is not None
            and target.status in OPEN_STATUSES
            and target.lens == item.lens
            and len(by_topic.get(tid, [])) >= MIN_TARGET_POINTS
        ):
            return tid, target.name, by_topic[tid]
    return None


def _suggested_name(item) -> str | None:
    """The name of the topic the item would merge into, when that topic is
    open and in the item's lens, dots on the map or not."""
    from tracer.services.topics import store

    suggested = getattr(item, "merge_suggestion", None)
    if suggested is None:
        return None
    target = store.resolve_topic(suggested)
    if target is None or target.status not in OPEN_STATUSES:
        return None
    return target.name if target.lens == item.lens else None


def _nearest(project, island_centre, by_topic: dict[str, list[dict]]):
    from tracer.models.topics import Topic

    big = {tid: pts for tid, pts in by_topic.items() if len(pts) >= MIN_NEAREST_POINTS}
    if not big:
        return None
    rows = (
        Topic.no_workspace_objects.filter(project=project, id__in=list(big))
        .exclude(status__in=("hidden", "merged"))
        .values_list("id", "name")
    )
    names = {str(k): v for k, v in rows}
    best = None
    for tid, pts in big.items():
        if tid not in names:
            continue
        cx, cy = ring(pts)["centroid"]
        distance = math.hypot(cx - island_centre[0], cy - island_centre[1])
        if best is None or distance < best[0]:
            best = (distance, tid)
    if best is None:
        return None
    tid = best[1]
    return tid, names[tid], big[tid]


def build(project, item, layout) -> dict:
    from tracer.models.topics import TopicConfig
    from tracer.services.topics import map_read

    lens = item.lens
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    unit = getattr(config, "unit", "sessions") if config else "sessions"
    now = timezone.now()
    raw = map_read.points(
        project, lens, layout=layout, window=(now - timedelta(days=WINDOW_DAYS), now)
    )
    usable = [p for p in raw or [] if p.get("id") is not None and _xy(p) is not None]
    unsorted = [p for p in usable if not p.get("topic_id")]
    unsorted.sort(key=lambda p: _stable(p["id"]))
    near = island_ids(project, item, unsorted[:OTHER_CAP], unit)
    island = [p for p in usable if not p.get("topic_id") and str(p["id"]) in near]
    if len(island) < MIN_ISLAND:
        return empty()
    island_ring = ring(island)

    groups: dict[str, list[dict]] = {}
    for point in usable:
        if not point.get("topic_id") and str(point["id"]) in near:
            continue
        key = str(point["topic_id"]) if point.get("topic_id") else OTHER_GROUP
        groups.setdefault(key, []).append(point)
    by_topic = {k: v for k, v in groups.items() if k != OTHER_GROUP}
    # The caption names the merge suggestion, as Review's Merge into does,
    # even when it has too few dots to ring; only with none is it the
    # nearest topic.
    suggested = _suggested_name(item)
    found = _target(item, by_topic)
    if found is None and suggested is None:
        found = _nearest(project, island_ring["centroid"], by_topic)
    target = None
    target_id = None
    target_name = None
    if found is not None:
        target_id, target_name, target_points = found
        target = {"topic_id": target_id, "name": target_name, **ring(target_points)}

    points = [_point(p, "island") for p in evenly(island, ISLAND_CAP)]
    context = sum(len(g) for g in groups.values())
    share = min(1.0, CONTEXT_POINTS / max(1, context))
    for key in sorted(groups):
        group = groups[key]
        count = max(1, int(len(group) * share))
        cls = "target" if key == target_id else "bg"
        points.extend(_point(p, cls) for p in evenly(group, count))

    bounds = getattr(layout, "bounds", None) or {}
    low, high = bounds.get("min"), bounds.get("max")
    return {
        "points": points,
        "island": island_ring,
        "target": target,
        "caption": (
            f"Sits next to {target_name or suggested or 'Other'} · "
            f"{int(item.sessions or 0):,} {_units_word(project, config)}"
        ),
        "bounds": (
            {"min": list(low)[:2], "max": list(high)[:2]}
            if low is not None and high is not None
            else None
        ),
    }


def _point(point: dict, cls: str) -> dict:
    # Only points that _xy accepted reach here (see ``build``).
    x, y = cast(tuple[float, float], _xy(point))
    return {"x": x, "y": y, "cls": cls}


def cache_key(item, layout) -> str:
    return f"topics-mini:{item.id}:{layout.layout_version}"


def mini(project, review_item) -> dict:
    """E35: the suggestion's mini-map, or the empty shape when the lens has
    no layout yet, the suggestion has no centroid, or too few of its units
    are on the map."""
    from tracer.services.topics import map_read

    layout = map_read.latest_layout(project, review_item.lens)
    if layout is None or not (review_item.centroid or []):
        return empty()
    key = cache_key(review_item, layout)
    cached: dict | None = cache.get(key)
    if cached is not None:
        return cached
    result = build(project, review_item, layout)
    cache.set(key, result, CACHE_SECONDS)
    return result

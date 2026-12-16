"""The conversation map (E33): one lens of a project's topics drawn as dots.

Each dot stands for about ``sessions_per_point`` units of the 14 days ending
at ``end``. Positions come from the nightly layout (``TopicMapLayout`` and
``TopicMapPoint``, written by ``ee.agenthub.topics.map_job``), so groups stay
put from one night to the next; units read since then are drawn hollow
(``placed``: placed by neighbours and read after the layout ran).

The catch-all topic (a top-level topic named "Other", which the overview also
lists last) is not a kind of request: its units draw with the units that fit
no topic, as the map's Other, and suggestions are carved out of both.

Sizes and outcome mixes are exact counts over the store's assignments for the
7 days ending at ``end`` (``prev_size`` for the 7 days before). Dots are a
deterministic sample: units in md5(unit_id) order, so the same unit is picked
in every lens and dots keep their ids when the grouping changes. Small groups
get at least ``MIN_DOTS`` dots this week and ``MIN_DOTS_LAST`` last week.

Optional parts come from other modules and are skipped when absent: failing
parts and regions (``map_lobes``), release markers
(``release_attribution``) and "Show me" links (``map_lobes.highlights``).
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta

import structlog
from django.core.cache import cache
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import MD5
from django.utils import timezone

logger = structlog.get_logger(__name__)

SPP_STEPS = (1, 2, 5, 10, 12, 15, 20, 25, 30, 40, 50, 60, 75, 90, 100, 120, 150)
MAX_DOTS_WEEK = 2100
MIN_DOTS = 10
MIN_DOTS_LAST = 3
DAYS = 14
WEEK = 7
MAPPED = ("want", "short", "feel", "did")
OUTCOME_BUCKET = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
FACT_OUTCOMES = {
    "resolved": ("resolved",),
    "partial": ("partially_resolved",),
    "escalated": ("escalated",),
    "unresolved": ("unresolved", "abandoned"),
    "unclear": ("unclear",),
}
BAD = frozenset({"unresolved", "escalated"})
CAT_SEQ = (2, 6, 3, 5, 7, 4)
EMERGING_COLOR = 1
OTHER_COLOR = 8
OTHER = "other"
LENS_LABEL = {
    "want": "What users want",
    "short": "Where it falls short",
    "feel": "How it feels",
    "did": "What the AI did",
}
KIND_OF_LENS = {
    "want": "topic",
    "short": "topic",
    "feel": "feeling",
    "did": "behaviour",
}
# The lens each cluster's links pair with (exact aggregate).
LINK_LENS = {"want": "short", "short": "want", "feel": "want", "did": "want"}
DID_CAPTION = "Showing what the AI did · Group by still applies to the other views"
CACHE_SECONDS = 300
KICK_SECONDS = 3600
SUMMARY_CHARS = 160
SHORT_NAME_CHARS = 28
EDGE_RMS = 1.6
RADIUS_RMS = 1.25
RADIUS_MIN, RADIUS_MAX = 0.6, 4.0
PART_RADIUS_MIN = 0.3
ATTR_PRESENCE = 0.5
ATTR_VALUES = (2, 50)
ATTR_KEYS_MAX = 8
STORY_MIN_DOTS = 30
STORY_MIN_GAP = 0.08
NEIGHBOURS = 3
LINKS_TOP = 3
PARTS_TOP = 3
GREW = 1.5
NO_TOOL_SHARE = 0.6
WANT_MIN_SHARE = 0.01
ASSIGN_MIN_SIM = {"hash-v1": 0.30, "*": 0.55}
POINT_FIELDS = (
    "unit_id",
    "fact_id",
    "topic_id",
    "sub_topic_id",
    "started_at",
    "fact__outcome",
    "fact__feeling",
    "fact__summary",
    "fact__attrs",
    "fact__no_tool",
    "fact__read_at",
)
OTHER_NAME = "other"
DID_FIELDS = (
    "fact__signals",
    "fact__silent_failure",
    "fact__failure_present",
)
SIGNALS = ("reasked", "corrected", "left_mid", "asked_human")


# ─── Small helpers ───────────────────────────────────────────────────────────
def unit_words(project, unit: str) -> dict:
    if unit == "traces":
        if getattr(project, "source", "") == "simulator":
            return {"one": "call", "many": "calls"}
        return {"one": "run", "many": "runs"}
    return {"one": "session", "many": "sessions"}


def sessions_per_point(total: int) -> int:
    """The smallest step that draws a week of ``total`` units in at most
    ``MAX_DOTS_WEEK`` dots."""
    for step in SPP_STEPS:
        if total / step <= MAX_DOTS_WEEK:
            return step
    return SPP_STEPS[-1]


def quota(size: int, spp: int, floor: int) -> int:
    if size <= 0:
        return 0
    return min(size, max(floor, round(size / spp)))


def plan_dots(
    this: dict[str, int], last: dict[str, int], max_points: int
) -> tuple[int, dict[str, int], dict[str, int]]:
    """(spp, dots this week per cluster, dots last week per cluster). The
    step rises until both weeks fit in ``max_points``."""
    spp = sessions_per_point(sum(this.values()))
    index = SPP_STEPS.index(spp)
    while True:
        q_this = {key: quota(size, spp, MIN_DOTS) for key, size in this.items()}
        q_last = {key: quota(size, spp, MIN_DOTS_LAST) for key, size in last.items()}
        drawn = sum(q_this.values()) + sum(q_last.values())
        if drawn <= max_points or index >= len(SPP_STEPS) - 1:
            return spp, q_this, q_last
        index += 1
        spp = SPP_STEPS[index]


def short_name(name: str) -> str:
    name = (name or "").strip()
    if len(name) <= SHORT_NAME_CHARS:
        return name
    cut = name[:SHORT_NAME_CHARS].rsplit(" ", 1)[0].rstrip(" ,·:-")
    return f"{cut or name[:SHORT_NAME_CHARS]}…"


def _day(at: datetime) -> str:
    return f"{at:%b} {at.day}"


def _day_index(at, day0: datetime) -> int | None:
    if at is None:
        return None
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            return None
    if timezone.is_naive(at):
        at = at.replace(tzinfo=UTC)
    return max(0, min(DAYS - 1, int((at - day0).total_seconds() // 86400)))


def _pct(value: float) -> int:
    return int(round(value * 100))


def _fmt(n) -> str:
    return f"{int(n):,}"


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _centre(points: list[dict]) -> list[float]:
    return [round(_mean([p[axis] for p in points]), 3) for axis in ("x", "y", "z")]


def _rms_xy(points: list[dict], centre: list[float]) -> float:
    if not points:
        return 0.0
    total = sum((p["x"] - centre[0]) ** 2 + (p["y"] - centre[1]) ** 2 for p in points)
    return math.sqrt(total / len(points))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _resolver(topics: Mapping[str, object]):
    """A function from a topic id to the top-level live topic it counts
    under: merges are followed to their target, subtopics to their parent."""

    def resolve(topic_id: str | None) -> str | None:
        seen = set()
        current = topic_id
        while current and current not in seen:
            seen.add(current)
            topic = topics.get(current)
            if topic is None:
                return current
            target = getattr(topic, "merged_into_id", None) or getattr(
                topic, "parent_id", None
            )
            if not target:
                return current
            current = str(target)
        return current

    return resolve


def _catch_all(topic) -> bool:
    """The catch-all topic: top level and named "Other" (any case)."""
    name = str(getattr(topic, "name", "") or "").strip().casefold()
    return getattr(topic, "parent_id", None) is None and name == OTHER_NAME


def _folding(resolve, catch_all: set[str]):
    """``resolve``, with the catch-all topics (and what counts under them)
    read as Other."""

    def folded(topic_id: str | None) -> str | None:
        target = resolve(topic_id)
        return OTHER if target in catch_all else target

    return folded


def _recent(position: dict, read_at, layout) -> bool:
    """Drawn hollow: placed next to its neighbours and read after the layout
    ran, so the nightly run's own placements never are."""
    if not position.get("placed"):
        return False
    computed = getattr(layout, "computed_at", None)
    if read_at is None or computed is None:
        return True
    if isinstance(read_at, str):
        try:
            read_at = datetime.fromisoformat(read_at.replace("Z", "+00:00"))
        except ValueError:
            return True
    if timezone.is_naive(read_at):
        read_at = read_at.replace(tzinfo=UTC)
    if timezone.is_naive(computed):
        computed = computed.replace(tzinfo=UTC)
    return bool(read_at >= computed)


def _min_sim(embed_model: str) -> float:
    try:
        from ee.agenthub.topics.embed import ASSIGN_MIN_SIM as table
    except ImportError:
        table = ASSIGN_MIN_SIM
    return float(table.get(embed_model, table.get("*", ASSIGN_MIN_SIM["*"])))


def _unit_vector(values) -> list[float] | None:
    if not isinstance(values, list) or not values:
        return None
    try:
        floats = [float(v) for v in values]
    except (TypeError, ValueError):
        return None
    norm = math.sqrt(sum(v * v for v in floats))
    if norm <= 0:
        return None
    return [v / norm for v in floats]


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return -1.0
    return sum(x * y for x, y in zip(a, b, strict=True))


# ─── Layout and points ───────────────────────────────────────────────────────
def latest_layout(project, lens: str):
    from tracer.models.topics import TopicMapLayout

    return (
        TopicMapLayout.no_workspace_objects.filter(project=project, lens=lens)
        .order_by("-computed_at")
        .first()
    )


def points(project, lens: str, *, layout, window=None) -> list[dict]:
    """The layout's live points: ``{id, fact_id, unit_id, x, y, z, placed,
    topic_id}``, optionally only for units that started inside ``window``."""
    from tracer.models.topics import TopicAssignment, TopicMapPoint

    rows = TopicMapPoint.no_workspace_objects.filter(
        project=project, lens=lens, layout_version=layout.layout_version
    )
    if window is not None:
        rows = rows.filter(
            fact__started_at__gte=window[0], fact__started_at__lt=window[1]
        )
    topic_of = TopicAssignment.no_workspace_objects.filter(
        project=project, lens=lens, fact_id=OuterRef("fact_id")
    ).values("topic_id")[:1]
    point_rows = rows.annotate(topic=Subquery(topic_of)).values(
        "fact_id", "unit_id", "x", "y", "z", "placed", "topic"
    )
    # The catch-all topic's units fit no topic: they read as unsorted (no
    # topic), so a suggestion's island is found among them too.
    catch_all = _catch_all_ids(project, lens)
    return [
        {
            "id": str(row["unit_id"]),
            "fact_id": str(row["fact_id"]),
            "unit_id": str(row["unit_id"]),
            "x": float(row["x"]),
            "y": float(row["y"]),
            "z": float(row["z"]),
            "placed": bool(row["placed"]),
            "topic_id": (
                str(row["topic"])
                if row["topic"] and str(row["topic"]) not in catch_all
                else None
            ),
        }
        for row in point_rows
    ]


def _catch_all_ids(project, lens: str) -> set[str]:
    """The lens's catch-all topics (top level, named "Other"): one read."""
    from tracer.models.topics import Topic

    rows = Topic.no_workspace_objects.filter(
        project=project, lens=lens, parent__isnull=True, name__iexact=OTHER_NAME
    ).values_list("id", "name")
    return {str(pk) for pk, name in rows if name.strip().casefold() == OTHER_NAME}


def _positions(project, lens: str, layout_version: str, fact_ids: list) -> dict:
    from tracer.models.topics import TopicMapPoint

    found = {}
    for start in range(0, len(fact_ids), 2000):
        rows = TopicMapPoint.no_workspace_objects.filter(
            project=project,
            lens=lens,
            layout_version=layout_version,
            fact_id__in=fact_ids[start : start + 2000],
        ).values("fact_id", "x", "y", "z", "placed")
        found.update({str(row["fact_id"]): row for row in rows})
    return found


# ─── The model ───────────────────────────────────────────────────────────────
def _cache_key(
    project, lens, layout_version, window, topic_id, unit_ids, max_points, compare
):
    start, end = window
    if unit_ids is None:
        scope = "all"
    else:
        scope = hashlib.sha256(
            "\n".join(sorted(str(u) for u in unit_ids)).encode()
        ).hexdigest()[:16]
    return ":".join(
        [
            "topics-map",
            str(project.id),
            lens,
            str(layout_version),
            start.date().isoformat(),
            end.strftime("%Y-%m-%dT%H"),
            str(topic_id or ""),
            scope,
            str(max_points),
            str(int(bool(compare))),
        ]
    )


def _outcome_labels(project, unit: str) -> dict[str, str]:
    """The outcome buckets in the project's words ("Returned" on runs), as
    the overview names them, for the map's colours and cards."""
    from tracer.services.topics.measures import outcome_words

    return outcome_words(project, unit)


def _meta(project, lens: str, unit: str, days: list[str]) -> dict:
    return {
        "lens": lens,
        "lens_label": LENS_LABEL.get(lens, lens),
        "unit": unit,
        "unit_label": unit_words(project, unit),
        "outcome_labels": _outcome_labels(project, unit),
        "sessions_per_point": 1,
        "min_dots": MIN_DOTS,
        "total": 0,
        "total_all": 0,
        "days": days,
        "window": {"this": [WEEK, DAYS - 1], "last": [0, WEEK - 1]},
        "releases": [],
        "highlights": [],
        "answer": None,
        "caption": DID_CAPTION if lens == "did" else None,
        "attr_keys": [],
        "story_key": None,
        "filter_note": None,
        "matched": None,
        "state": "ok",
        "sorting_pct": None,
        "layout_queued": False,
        # Why there is no map, when the read knows: "no_vectors" when no unit
        # in the 14 days carries an embedding for the lens.
        "reason": None,
    }


def _empty(meta: dict, layout=None) -> dict:
    return {
        "layout_version": getattr(layout, "layout_version", None),
        "refreshed_at": layout.computed_at.isoformat() if layout else None,
        "bounds": getattr(layout, "bounds", None) or None,
        "meta": meta,
        "points": [],
        "clusters": [],
    }


def _has_vectors(project, lens: str, unit: str, window) -> bool:
    """Whether any unit read in ``window`` carries an embedding for the
    lens: without one there is nothing to lay out."""
    from tracer.services.topics import store

    found: bool = (
        store.facts(project, unit=unit, window=window)
        .filter(embeddings__has_key=lens)
        .exists()
    )
    return found


def _queue_layout(project, lens: str) -> bool:
    """Asks for a first layout of a lens that has readings to draw, at most
    once an hour per project and lens. True while one is asked for."""
    key = f"topics-map-kick:{project.id}:{lens}"
    if not cache.add(key, 1, timeout=KICK_SECONDS):
        return True
    start_layout: Callable[..., str] | None
    try:
        from tfc.temporal.topics.starters import start_layout
    except ImportError:
        start_layout = None
    if start_layout is None:
        return False
    try:
        start_layout(str(project.id), str(project.organization_id), lens)
    except Exception:  # noqa: BLE001 - asking for a layout must never fail the read
        logger.exception("topics_map_layout_kick_failed", project_id=str(project.id))
        cache.delete(key)
        return False
    return True


def _sorting_pct(project) -> float | None:
    from tracer.services.topics import store

    try:
        sorting = (store.coverage(project) or {}).get("sorting")
    except Exception:  # noqa: BLE001 - a missing progress figure is shown as unknown
        logger.exception("topics_map_coverage_unavailable", project_id=str(project.id))
        return None
    if isinstance(sorting, dict) and sorting.get("pct") is not None:
        return float(sorting["pct"])
    return None


def _week_counts(base, this_start, resolve) -> dict[str, dict]:
    """Exact per-cluster counts: this week, last week, this week's outcome
    buckets and units without a tool call."""
    this = Q(started_at__gte=this_start)
    aggregates = {
        "this": Count("id", filter=this),
        "last": Count("id", filter=Q(started_at__lt=this_start)),
        "no_tool": Count("id", filter=this & Q(fact__no_tool=True)),
    }
    for bucket, outcomes in FACT_OUTCOMES.items():
        aggregates[f"o_{bucket}"] = Count(
            "id", filter=this & Q(fact__outcome__in=outcomes)
        )
    counts: dict[str, dict] = {}
    for row in base.order_by().values("topic_id").annotate(**aggregates):
        topic_id = str(row["topic_id"]) if row["topic_id"] else None
        key = resolve(topic_id) if topic_id else OTHER
        entry = counts.setdefault(
            key,
            {"this": 0, "last": 0, "no_tool": 0, "mix": dict.fromkeys(BUCKETS, 0)},
        )
        entry["this"] += row["this"]
        entry["last"] += row["last"]
        entry["no_tool"] += row["no_tool"]
        for bucket in BUCKETS:
            entry["mix"][bucket] += row[f"o_{bucket}"]
    return counts


def _sample(
    base,
    project,
    lens,
    layout_version,
    members,
    week,
    limit,
    fields,
    vector_lens=None,
    other_ids=(),
):
    """Up to ``limit`` assignments of the cluster (``members`` topic ids, or
    None for Other: no topic, or one of ``other_ids``) in ``week`` that have a
    map position, in md5 order."""
    from tracer.models.topics import TopicMapPoint

    if limit <= 0:
        return []
    rows = base.filter(started_at__gte=week[0], started_at__lt=week[1])
    if members is None:
        other = Q(topic_id__isnull=True)
        if other_ids:
            other |= Q(topic_id__in=list(other_ids))
        rows = rows.filter(other)
    else:
        rows = rows.filter(topic_id__in=list(members))
    has_point = TopicMapPoint.no_workspace_objects.filter(
        project=project,
        lens=lens,
        layout_version=layout_version,
        fact_id=OuterRef("fact_id"),
    )
    rows = rows.filter(Exists(has_point)).annotate(order_hash=MD5("unit_id"))
    names = list(fields)
    if vector_lens:
        rows = rows.annotate(vector=KeyTransform(vector_lens, "fact__embeddings"))
        names.append("vector")
    return list(rows.order_by("order_hash", "unit_id").values(*names)[:limit])


def _open_suggestions(project, lens: str) -> str:
    """A short fingerprint of the lens's open suggestions (one indexed
    read), so the cached map changes when one is decided."""
    from tracer.models.topics import TopicReviewItem

    if lens != "want":
        return "-"
    ids = TopicReviewItem.no_workspace_objects.filter(
        project=project, lens=lens, state="open"
    ).values_list("id", flat=True)
    joined = "\n".join(sorted(str(pk) for pk in ids))
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


def _emerging_items(project, lens, config) -> list[dict]:
    """Open suggestions of the lens whose centroid was built with the
    embedding model the lens uses now."""
    from tracer.models.topics import TopicReviewItem

    embed_model = getattr(config, "embed_model", "") or ""
    if lens != "want" or not embed_model:
        return []
    items = []
    rows = TopicReviewItem.no_workspace_objects.filter(
        project=project, lens=lens, state="open"
    ).order_by("-sessions", "created_at")
    for item in rows:
        if (getattr(item, "embed_model", "") or "") != embed_model:
            continue
        vector = _unit_vector(getattr(item, "centroid", None))
        if vector is None:
            continue
        items.append({"item": item, "id": f"sug:{item.id}", "vector": vector})
    return items


def _carve_other(rows: list[dict], islands: list[dict], quotas: dict, min_sim: float):
    """Splits Other's candidate rows between the islands (nearest centroid
    within ``min_sim``) and Other, each up to its quota."""
    taken: dict[str, list[dict]] = {OTHER: []}
    for island in islands:
        taken[island["id"]] = []
    for row in rows:
        vector = _unit_vector(row.get("vector"))
        home = OTHER
        if vector is not None:
            best, best_sim = None, min_sim
            for island in islands:
                sim = _cosine(vector, island["vector"])
                if sim >= best_sim:
                    best, best_sim = island["id"], sim
            if best is not None:
                home = best
        if len(taken[home]) < quotas.get(home, 0):
            taken[home].append(row)
        if all(len(taken[key]) >= quotas.get(key, 0) for key in taken):
            break
    return taken


def _attr_keys(this_points: list[dict]) -> list[str]:
    n = len(this_points)
    if not n:
        return []
    presence: Counter = Counter()
    values: dict[str, set] = defaultdict(set)
    for point in this_points:
        for key, value in (point.get("attrs") or {}).items():
            if value is None or isinstance(value, dict | list):
                continue
            presence[key] += 1
            if len(values[key]) <= ATTR_VALUES[1]:
                values[key].add(str(value))
    low, high = ATTR_VALUES
    keys = [
        key
        for key, count in presence.items()
        if count >= ATTR_PRESENCE * n
        and low <= len(values[key]) <= high
        and key != "user_id"
        and not key.endswith("_id")
    ]
    keys.sort(key=lambda key: (-presence[key], key))
    return keys[:ATTR_KEYS_MAX]


def _story_key(this_points: list[dict], keys: list[str]) -> str | None:
    """The attribute with the widest gap in bad outcomes between one of its
    values (at least 30 dots) and the rest."""
    best, best_gap = None, STORY_MIN_GAP
    for key in keys:
        groups: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for point in this_points:
            value = (point.get("attrs") or {}).get(key)
            if value is None:
                continue
            group = groups[str(value)]
            group[1] += 1
            group[0] += point["outcome"] in BAD
        bad_total = sum(group[0] for group in groups.values())
        n_total = sum(group[1] for group in groups.values())
        for bad, n in groups.values():
            rest = n_total - n
            if n < STORY_MIN_DOTS or rest <= 0:
                continue
            gap = bad / n - (bad_total - bad) / rest
            if gap > best_gap:
                best, best_gap = key, gap
    return best


def _neighbours(clusters: list[dict]) -> None:
    # Other's dots are diffuse: its centre says nothing about who is near.
    drawn = [
        c
        for c in clusters
        if c["dots"] > 0 and not c["flags"]["merged"] and c["kind"] != "other"
    ]
    for cluster in drawn:
        cx, cy = cluster["centroid"][0], cluster["centroid"][1]
        others = sorted(
            (
                (other["centroid"][0] - cx) ** 2 + (other["centroid"][1] - cy) ** 2,
                other["id"],
            )
            for other in drawn
            if other["id"] != cluster["id"]
        )
        cluster["neighbors"] = [cid for _, cid in others[:NEIGHBOURS]]


def color_indexes(clusters: list[dict]) -> None:
    """Greedy by size: each cluster takes the first categorical colour that
    none of its near clusters (its neighbours, and the clusters that list it
    as a neighbour) already has. Suggestions get 1, Other gets 8, a merged
    cluster its target's colour."""
    by_id = {c["id"]: c for c in clusters}
    near: dict[str, set] = defaultdict(set)
    for cluster in clusters:
        for other in cluster.get("neighbors") or []:
            near[cluster["id"]].add(other)
            near[other].add(cluster["id"])
    for cluster in clusters:
        if cluster["kind"] == "other":
            cluster["color_index"] = OTHER_COLOR
        elif cluster["kind"] == "emerging":
            cluster["color_index"] = EMERGING_COLOR
    order = sorted(
        (c for c in clusters if c["color_index"] is None and not c["flags"]["merged"]),
        key=lambda c: (-c["size"], c["id"]),
    )
    for cluster in order:
        used = Counter(
            by_id[other]["color_index"]
            for other in near[cluster["id"]]
            if other in by_id and by_id[other]["color_index"] is not None
        )
        free = [index for index in CAT_SEQ if index not in used]
        cluster["color_index"] = (
            free[0]
            if free
            else min(CAT_SEQ, key=lambda index: (used[index], CAT_SEQ.index(index)))
        )
    for cluster in clusters:
        if cluster["flags"]["merged"]:
            target = by_id.get(cluster.get("merged_into") or "")
            cluster["color_index"] = target["color_index"] if target else OTHER_COLOR


def answer(lens: str, clusters: list[dict], unit_label: dict) -> dict | None:
    """The one line above the map, and the part of it that is bad."""
    many = unit_label["many"]
    live = [c for c in clusters if c["size"] > 0 and not c["flags"]["merged"]]
    if not live:
        return None
    largest = max(live, key=lambda c: (c["size"], c["id"]))
    named = [c for c in live if c["kind"] not in ("other", "emerging")]
    if lens == "want":
        candidates = [c for c in named if c["share"] >= WANT_MIN_SHARE]
        suggested = sum(1 for c in clusters if c["kind"] == "emerging")
        if candidates:
            worst = max(
                candidates,
                key=lambda c: (c["outcome_mix"]["unresolved"] / c["size"], c["size"]),
            )
            bad = f"{_pct(worst['outcome_mix']['unresolved'] / worst['size'])}% unresolved"
            text = f"{worst['name']} · {bad}"
            if suggested:
                text += f" · {suggested} suggested"
            return {"text": text, "bad": bad, "cluster_id": worst["id"]}
    elif lens == "short":
        failing = [c for c in named if c.get("lobes")]
        pick = (
            max(failing, key=lambda c: c["size"])
            if failing
            else (max(named, key=lambda c: c["size"]) if named else largest)
        )
        bad = f"{_pct(pick['share'])}%"
        text = f"{pick['short_name'] or pick['name']} · {bad}"
        if pick["prev_size"] and pick["size"] / pick["prev_size"] >= GREW:
            text += f" · {round(pick['size'] / pick['prev_size'], 1)}x last week"
        return {"text": text, "bad": bad, "cluster_id": pick["id"]}
    elif lens == "feel":
        pick = max(named, key=lambda c: c["size"]) if named else largest
        bad = f"{_pct(pick['share'])}%"
        text = f"{pick['name']} {bad}"
        if pick["links"]:
            text += f" · mostly {pick['links'][0]['name']}"
        return {"text": text, "bad": bad, "cluster_id": pick["id"]}
    elif lens == "did":
        failed = [c for c in named if c.get("region") == "failed_quietly"]
        if failed:
            n = sum(c["size"] for c in failed)
            top = max(failed, key=lambda c: c["size"])
            bad = _fmt(n)
            text = f"Failed quietly · {bad} {many}"
            if top["links"]:
                link = top["links"][0]
                text += f" · {_pct(link['share'])}% {link['name']}"
            return {"text": text, "bad": bad, "cluster_id": top["id"]}
    pick = max(named, key=lambda c: c["size"]) if named else largest
    return {
        "text": f"{pick['short_name'] or pick['name']} · {_fmt(pick['size'])} {many}",
        "bad": None,
        "cluster_id": pick["id"],
    }


def map_model(
    project,
    lens: str,
    *,
    window,
    unit_ids: set[str] | None,
    topic_id: str | None,
    max_points: int,
    compare: bool,
) -> dict:
    """The E33 result for one lens."""
    from tracer.models.topics import TopicConfig

    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    unit = getattr(config, "unit", "") or "sessions"
    start, end = window
    day0 = end - timedelta(days=DAYS)
    this_start = end - timedelta(days=WEEK)
    days = [(day0 + timedelta(days=i)).date().isoformat() for i in range(DAYS)]
    meta = _meta(project, lens, unit, days)

    layout = latest_layout(project, lens)
    if layout is None:
        meta["state"] = "no_layout"
        if _has_vectors(project, lens, unit, (day0, end)):
            meta["layout_queued"] = _queue_layout(project, lens)
        else:
            # No layout can be drawn, and none is asked for.
            meta["reason"] = "no_vectors"
        return _empty(meta)

    key = _cache_key(
        project,
        lens,
        layout.layout_version,
        window,
        topic_id,
        unit_ids,
        max_points,
        compare,
    )
    # A suggestion added, merged or ignored is no longer an island: a read
    # after the decision is not served the island from the cache.
    key = f"{key}:{_open_suggestions(project, lens)}"
    cached: dict | None = cache.get(key)
    if cached is not None:
        return cached
    result: dict = _build(
        project,
        config,
        lens,
        unit,
        layout,
        meta,
        day0,
        this_start,
        end,
        unit_ids,
        topic_id,
        max_points,
    )
    # A grouping still sorting is asked for again every few seconds: only a
    # drawable map is kept.
    if result["meta"]["state"] == "ok":
        cache.set(key, result, timeout=CACHE_SECONDS)
    return result


def _build(
    project,
    config,
    lens,
    unit,
    layout,
    meta,
    day0,
    this_start,
    end,
    unit_ids,
    topic_id,
    max_points,
):
    from tracer.models.topics import Topic, TopicStatus
    from tracer.services.topics import store

    every = list(Topic.no_workspace_objects.filter(project=project, lens=lens))
    by_id = {str(t.id): t for t in every}
    base_resolve = _resolver(by_id)
    shown = {
        str(s) for s in (TopicStatus.ACTIVE, TopicStatus.CANDIDATE, TopicStatus.HIDDEN)
    }
    open_ = {str(s) for s in (TopicStatus.ACTIVE, TopicStatus.CANDIDATE)}
    tops = [t for t in every if t.parent_id is None and str(t.status) in shown]
    if not any(str(t.status) in open_ for t in tops):
        meta["state"] = "sorting"
        meta["sorting_pct"] = _sorting_pct(project)
        return _empty(meta, layout)
    catch_all = {str(t.id) for t in tops if _catch_all(t)}
    resolve = _folding(base_resolve, catch_all)
    tops = [t for t in tops if str(t.id) not in catch_all]
    # Every topic that counts under a catch-all one draws as Other.
    other_ids = sorted(str(t.id) for t in every if base_resolve(str(t.id)) in catch_all)
    merged = [
        t
        for t in every
        if t.parent_id is None
        and str(t.status) == str(TopicStatus.MERGED)
        and t.merged_into_id
        and resolve(str(t.id)) != OTHER
    ]
    members: dict[str, list[str]] = {str(t.id): [str(t.id)] for t in tops}
    for t in every:
        target = resolve(str(t.id))
        if target in members and str(t.id) != target:
            members[target].append(str(t.id))

    base = store.assignments(project, lens, window=(day0, end), include_other=True)
    if lens == "short":
        base = base.filter(topic_id__isnull=False)
    counts = _week_counts(base, this_start, resolve)
    for t in tops:
        counts.setdefault(
            str(t.id),
            {"this": 0, "last": 0, "no_tool": 0, "mix": dict.fromkeys(BUCKETS, 0)},
        )
    if lens != "short":
        counts.setdefault(
            OTHER,
            {"this": 0, "last": 0, "no_tool": 0, "mix": dict.fromkeys(BUCKETS, 0)},
        )
    counts = {k: v for k, v in counts.items() if k == OTHER or k in members}

    islands = _emerging_items(project, lens, config)
    island_sessions = sum(int(island["item"].sessions or 0) for island in islands)
    sizes_this = {k: v["this"] for k, v in counts.items()}
    sizes_last = {k: v["last"] for k, v in counts.items()}
    if islands:
        sizes_this[OTHER] = max(0, sizes_this.get(OTHER, 0) - island_sessions)
        for island in islands:
            sizes_this[island["id"]] = int(island["item"].sessions or 0)
    total = sum(v["this"] for v in counts.values())
    total_all = store.facts(project, unit=unit, window=(this_start, end)).count()
    spp, q_this, q_last = plan_dots(sizes_this, sizes_last, max_points)

    fields = POINT_FIELDS + (DID_FIELDS if lens == "did" else ())
    weeks = {"this": (this_start, end), "last": (day0, this_start)}
    sampled: list[tuple[str, str, dict]] = []  # (cluster id, week, row)
    for key in counts:
        if key == OTHER and islands:
            continue
        ids = None if key == OTHER else members[key]
        for week, quotas in (("this", q_this), ("last", q_last)):
            rows = _sample(
                base,
                project,
                lens,
                layout.layout_version,
                ids,
                weeks[week],
                quotas.get(key, 0),
                fields,
                other_ids=other_ids,
            )
            sampled.extend((key, week, row) for row in rows)
    if islands:
        island_quota = {island["id"]: q_this.get(island["id"], 0) for island in islands}
        island_quota[OTHER] = q_this.get(OTHER, 0)
        candidates = _sample(
            base,
            project,
            lens,
            layout.layout_version,
            None,
            weeks["this"],
            2 * sum(island_quota.values()),
            fields,
            vector_lens=lens,
            other_ids=other_ids,
        )
        carved = _carve_other(
            candidates, islands, island_quota, _min_sim(config.embed_model)
        )
        for key, rows in carved.items():
            sampled.extend((key, "this", row) for row in rows)
        rows = _sample(
            base,
            project,
            lens,
            layout.layout_version,
            None,
            weeks["last"],
            q_last.get(OTHER, 0),
            fields,
            other_ids=other_ids,
        )
        sampled.extend((OTHER, "last", row) for row in rows)

    fact_ids = [str(row["fact_id"]) for _, _, row in sampled]
    where = _positions(project, lens, layout.layout_version, fact_ids)
    links = _point_links(project, lens, [str(row["unit_id"]) for _, _, row in sampled])
    dots_of = Counter(
        (key, week) for key, week, row in sampled if str(row["fact_id"]) in where
    )
    pts: list[dict] = []
    private: dict[str, dict] = {}
    for key, week, row in sampled:
        position = where.get(str(row["fact_id"]))
        if position is None:
            continue
        size = sizes_this.get(key, 0) if week == "this" else sizes_last.get(key, 0)
        dots = dots_of[(key, week)] or 1
        unit_id = str(row["unit_id"])
        own_topic = None if key == OTHER or key.startswith("sug:") else key
        sub = row.get("sub_topic_id")
        sub = str(sub) if sub else None
        if sub and getattr(by_id.get(sub), "parent_id", None) is not None:
            if str(by_id[sub].parent_id) not in members.get(own_topic or "", []):
                sub = None
        point = {
            "id": unit_id,
            "x": round(float(position["x"]), 3),
            "y": round(float(position["y"]), 3),
            "z": round(float(position["z"]), 3),
            "cluster_id": key,
            "topic_id": own_topic,
            "outcome": OUTCOME_BUCKET.get(row.get("fact__outcome") or "", "unclear"),
            "feeling": row.get("fact__feeling") or "",
            "day": _day_index(row["started_at"], day0),
            "placed": _recent(position, row.get("fact__read_at"), layout),
            "attrs": dict(row.get("fact__attrs") or {}),
            "summary": (row.get("fact__summary") or "")[:SUMMARY_CHARS],
            "sessions": round(size / dots, 1),
            "lobe_id": None,
            "sub_topic_id": sub,
            "edge": False,
            "matches": unit_ids is None or unit_id in unit_ids,
            "links": {**links.get(unit_id, {}), lens: key},
        }
        if lens == "short" and point["links"].get("short") == OTHER:
            point["links"]["short"] = None
        pts.append(point)
        if lens == "did" and week == "this":
            _collect_did(private, key, row)

    this_points = [p for p in pts if p["day"] >= WEEK]
    keys = _attr_keys(this_points)
    meta["attr_keys"] = keys
    meta["story_key"] = _story_key(this_points, keys)
    for point in pts:
        point["attrs"] = {k: v for k, v in point["attrs"].items() if k in keys}

    clusters = _clusters(
        project,
        lens,
        tops,
        merged,
        by_id,
        resolve,
        counts,
        islands,
        pts,
        sizes_this,
        sizes_last,
        total,
        this_start,
        day0,
    )
    _neighbours(clusters)
    color_indexes(clusters)
    _cluster_links(project, lens, base, clusters, members, resolve, this_start, end)
    if lens == "feel":
        _feel_parts(project, clusters, pts)
    if topic_id:
        _subtopics(base, by_id, clusters, members, str(topic_id), this_start, end)

    _hook_lobes(project, lens, clusters, pts, days=meta["days"])
    if lens == "did":
        _hook_regions(clusters, private)
    meta["releases"] = _releases(project, day0, end)

    meta.update(
        sessions_per_point=spp,
        total=total,
        total_all=total_all,
        unit_label=unit_words(project, unit),
    )
    if lens == "short":
        meta["caption"] = (
            f"Only {meta['unit_label']['many']} where something went wrong · "
            f"{_fmt(total)} of {_fmt(total_all)}"
        )
    if unit_ids is not None:
        meta["matched"] = base.filter(
            started_at__gte=this_start, unit_id__in=list(unit_ids)
        ).count()
    meta["answer"] = answer(lens, clusters, meta["unit_label"])

    if pts:
        bounds: dict | None = {
            "min": [min(p[a] for p in pts) for a in ("x", "y", "z")],
            "max": [max(p[a] for p in pts) for a in ("x", "y", "z")],
        }
    else:
        bounds = getattr(layout, "bounds", None) or None
    model = {
        "layout_version": layout.layout_version,
        "refreshed_at": layout.computed_at.isoformat() if layout.computed_at else None,
        "bounds": bounds,
        "meta": meta,
        "points": pts,
        "clusters": clusters,
    }
    meta["highlights"] = _hook_highlights(model)
    return model


def _point_links(project, lens: str, unit_ids: list[str]) -> dict[str, dict]:
    from tracer.services.topics import store

    if not unit_ids:
        return {}
    wanted = set(unit_ids)
    links: dict[str, dict] = defaultdict(dict)
    for other in MAPPED:
        if other == lens:
            continue
        rows = (
            store.assignments(project, other, unit_ids=wanted, include_other=True)
            .order_by()
            .values("unit_id", "topic_id")
        )
        for row in rows:
            topic = row["topic_id"]
            links[str(row["unit_id"])][other] = (
                str(topic) if topic else (None if other == "short" else OTHER)
            )
    return links


def _collect_did(private: dict, key: str, row: dict) -> None:
    entry = private.setdefault(
        key,
        {"n": 0, "silent": 0, "failure": 0, "no_tool": 0, **dict.fromkeys(SIGNALS, 0)},
    )
    entry["n"] += 1
    entry["silent"] += bool(row.get("fact__silent_failure"))
    entry["failure"] += bool(row.get("fact__failure_present"))
    entry["no_tool"] += bool(row.get("fact__no_tool"))
    signals = row.get("fact__signals") or {}
    for name in SIGNALS:
        entry[name] += bool(signals.get(name)) if isinstance(signals, dict) else 0


def _cluster(cid, kind, topic, name, size, prev, total, mix, no_tool, this_start):
    first_seen = getattr(topic, "first_seen_at", None) if topic else None
    progress = (getattr(topic, "sort_progress", None) or {}) if topic else {}
    sorting = bool(progress.get("started_at")) and not progress.get("finished_at")
    status = getattr(topic, "status", "") if topic else ""
    new = bool(first_seen and first_seen >= this_start)
    return {
        "id": cid,
        "kind": kind,
        "topic_id": str(topic.id) if topic else None,
        "name": name,
        "short_name": short_name(name),
        "centroid": [0.0, 0.0, 0.0],
        "radius": RADIUS_MIN,
        "size": int(size),
        "prev_size": int(prev),
        "share": round(size / total, 4) if total else 0.0,
        "dots": 0,
        "outcome_mix": dict(mix),
        "flags": {
            "new": new,
            "no_tool": bool(size and no_tool >= NO_TOOL_SHARE * size),
            "grew": bool(prev and size / prev >= GREW),
            "handoff_expected": bool(getattr(topic, "expected_handoff", False)),
            "hidden": status == "hidden",
            "merged": status == "merged",
            "sorting": sorting,
        },
        "since": _day(first_seen) if new and first_seen is not None else None,
        "emerging": None,
        "lobes": [],
        "neighbors": [],
        "region": None,
        "links": [],
        "merged_into": None,
        "color_index": None,
    }


def _clusters(
    project,
    lens,
    tops,
    merged,
    by_id,
    resolve,
    counts,
    islands,
    pts,
    sizes_this,
    sizes_last,
    total,
    this_start,
    day0,
):
    kind = KIND_OF_LENS.get(lens, "topic")
    empty_mix = dict.fromkeys(BUCKETS, 0)
    clusters = []
    for topic in sorted(
        tops, key=lambda t: (-counts.get(str(t.id), {}).get("this", 0), str(t.id))
    ):
        entry = counts.get(str(topic.id))
        if entry is None:
            continue
        progress = getattr(topic, "sort_progress", None) or {}
        added = (
            topic.status == "candidate"
            and bool(progress.get("started_at"))
            and not progress.get("finished_at")
        )
        clusters.append(
            _cluster(
                str(topic.id),
                "added" if added else kind,
                topic,
                topic.name,
                entry["this"],
                entry["last"],
                total,
                entry["mix"],
                entry["no_tool"],
                this_start,
            )
        )
    for island in islands:
        item = island["item"]
        first_seen = getattr(item, "first_seen", None)
        cluster = _cluster(
            island["id"],
            "emerging",
            None,
            item.proposed_name,
            sizes_this.get(island["id"], 0),
            0,
            total,
            empty_mix,
            0,
            this_start,
        )
        daily = [int(v) for v in (item.daily or []) if isinstance(v, int | float)][
            -DAYS:
        ]
        suggestion = (
            getattr(item, "merge_suggestion", None)
            if getattr(item, "merge_suggestion_id", None)
            else None
        )
        cluster["emerging"] = {
            "review_id": str(item.id),
            "first_seen": first_seen.date().isoformat() if first_seen else None,
            "sessions": int(item.sessions or 0),
            "daily": [0] * (DAYS - len(daily)) + daily,
            "merge_into": (
                {"topic_id": str(suggestion.id), "name": suggestion.name}
                if suggestion
                else None
            ),
        }
        cluster["since"] = _day(first_seen) if first_seen else None
        cluster["flags"]["new"] = True
        clusters.append(cluster)
    if OTHER in counts:
        entry = counts[OTHER]
        clusters.append(
            _cluster(
                OTHER,
                "other",
                None,
                "Other",
                sizes_this.get(OTHER, entry["this"]),
                sizes_last.get(OTHER, entry["last"]),
                total,
                entry["mix"],
                entry["no_tool"],
                this_start,
            )
        )
    by_cluster: dict[str, list[dict]] = defaultdict(list)
    for point in pts:
        by_cluster[point["cluster_id"]].append(point)
    for cluster in clusters:
        own = by_cluster.get(cluster["id"], [])
        this_week = [p for p in own if p["day"] >= WEEK]
        cluster["dots"] = len(this_week)
        basis = this_week or own
        if basis:
            centre = _centre(basis)
            cluster["centroid"] = centre
            rms = _rms_xy(basis, centre)
            cluster["radius"] = round(
                _clamp(RADIUS_RMS * rms, RADIUS_MIN, RADIUS_MAX), 3
            )
            limit = EDGE_RMS * rms
            for point in own:
                gap = math.hypot(point["x"] - centre[0], point["y"] - centre[1])
                point["edge"] = bool(rms and gap > limit)
    by_id_cluster = {c["id"]: c for c in clusters}
    for topic in merged:
        target = resolve(str(topic.id))
        cluster = _cluster(
            str(topic.id),
            kind,
            topic,
            topic.name,
            0,
            0,
            total,
            empty_mix,
            0,
            this_start,
        )
        cluster["flags"]["merged"] = True
        cluster["merged_into"] = target if target in by_id_cluster else None
        if cluster["merged_into"]:
            cluster["centroid"] = list(by_id_cluster[target]["centroid"])
        clusters.append(cluster)
    return clusters


def _cluster_links(project, lens, base, clusters, members, resolve, this_start, end):
    """Each cluster's top 3 groups in the paired lens, by share of its units
    this week (exact)."""
    from tracer.models.topics import Topic, TopicAssignment

    other_lens = LINK_LENS.get(lens)
    if not other_lens:
        return
    paired = TopicAssignment.no_workspace_objects.filter(
        project=project, lens=other_lens, fact_id=OuterRef("fact_id")
    ).values("topic_id")[:1]
    rows = (
        base.filter(started_at__gte=this_start, started_at__lt=end)
        .annotate(paired=Subquery(paired))
        .order_by()
        .values("topic_id", "paired")
        .annotate(n=Count("id"))
    )
    table: dict[str, Counter] = defaultdict(Counter)
    for row in rows:
        own = resolve(str(row["topic_id"])) if row["topic_id"] else OTHER
        target = str(row["paired"]) if row["paired"] else None
        if target is None and other_lens == "short":
            continue
        table[own][target or OTHER] += row["n"]
    ids = {tid for counter in table.values() for tid in counter if tid != OTHER}
    names = {
        str(k): v
        for k, v in Topic.no_workspace_objects.filter(id__in=list(ids)).values_list(
            "id", "name"
        )
    }
    for cluster in clusters:
        counter = table.get(cluster["id"])
        if not counter or not cluster["size"]:
            continue
        whole = sum(counter.values()) or 1
        cluster["links"] = [
            {
                "lens": other_lens,
                "cluster_id": target,
                "name": names.get(target, "Other"),
                "share": round(n / whole, 4),
            }
            for target, n in counter.most_common(LINKS_TOP)
        ]


def _feel_parts(project, clusters, pts) -> None:
    from tracer.models.topics import Topic

    by_cluster: dict[str, list[dict]] = defaultdict(list)
    for point in pts:
        if point["day"] >= WEEK:
            by_cluster[point["cluster_id"]].append(point)
    wanted: dict[str, list[tuple[str, list[dict]]]] = {}
    ids: set[str] = set()
    for cluster in clusters:
        groups: dict[str, list[dict]] = defaultdict(list)
        for point in by_cluster.get(cluster["id"], []):
            want = (point.get("links") or {}).get("want")
            if want and want != OTHER:
                groups[want].append(point)
        top = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:PARTS_TOP]
        wanted[cluster["id"]] = top
        ids.update(tid for tid, _ in top)
    names = {
        str(k): v
        for k, v in Topic.no_workspace_objects.filter(id__in=list(ids)).values_list(
            "id", "name"
        )
    }
    for cluster in clusters:
        parts = []
        dots = cluster["dots"] or 1
        for tid, members in wanted.get(cluster["id"], []):
            centre = _centre(members)
            parts.append(
                {
                    "id": f"{cluster['id']}:want:{tid}",
                    "topic_id": tid,
                    "name": names.get(tid, "Other"),
                    "centroid": centre,
                    "radius": round(
                        _clamp(
                            RADIUS_RMS * _rms_xy(members, centre),
                            PART_RADIUS_MIN,
                            RADIUS_MAX,
                        ),
                        3,
                    ),
                    "dots": len(members),
                    "share": round(len(members) / dots, 4),
                }
            )
        cluster["parts"] = parts


def _subtopics(base, by_id, clusters, members, topic_id, this_start, end) -> None:
    focus = next((c for c in clusters if c["id"] == topic_id), None)
    if focus is None:
        return
    rows = (
        base.filter(
            started_at__gte=this_start,
            started_at__lt=end,
            topic_id__in=members.get(topic_id, [topic_id]),
            sub_topic_id__isnull=False,
        )
        .order_by()
        .values("sub_topic_id")
        .annotate(n=Count("id"))
    )
    subtopics = []
    for row in rows:
        sub = by_id.get(str(row["sub_topic_id"]))
        if sub is None:
            continue
        subtopics.append({"id": str(sub.id), "name": sub.name, "sessions": row["n"]})
    focus["subtopics"] = sorted(subtopics, key=lambda s: (-s["sessions"], s["name"]))


def _hook_lobes(project, lens, clusters, pts, days=None) -> None:
    lobes_for: Callable[..., dict[str, list[dict]]] | None
    try:
        from tracer.services.topics.map_lobes import lobes_for
    except ImportError:
        lobes_for = None
    if lobes_for is None:
        return
    by_cluster: dict[str, list[dict]] = defaultdict(list)
    for point in pts:
        if point["day"] >= WEEK:
            by_cluster[point["cluster_id"]].append(point)
    targets = {
        c["id"]: by_cluster.get(c["id"], [])
        for c in clusters
        if c["kind"] in ("topic", "behaviour", "feeling") and c["dots"]
    }
    try:
        found = lobes_for(project, lens, targets, days=days) or {}
    except Exception:  # noqa: BLE001 - failing parts are optional; the map still draws
        logger.exception("topics_map_lobes_failed", project_id=str(project.id))
        return
    by_point = {p["id"]: p for p in pts}
    for cluster in clusters:
        lobes = list(found.get(cluster["id"]) or [])
        for lobe in lobes:
            for unit_id in lobe.pop("unit_ids", None) or []:
                point = by_point.get(str(unit_id))
                if point is not None:
                    point["lobe_id"] = lobe.get("id")
        cluster["lobes"] = lobes


def _hook_regions(clusters, private) -> None:
    for cluster in clusters:
        entry = private.get(cluster["id"])
        if not entry:
            continue
        n = entry["n"] or 1
        cluster["_signals"] = {name: round(entry[name] / n, 4) for name in SIGNALS}
        cluster["_silent_share"] = round(entry["silent"] / n, 4)
        cluster["_failure_share"] = round(entry["failure"] / n, 4)
        cluster["_no_tool_share"] = round(entry["no_tool"] / n, 4)
    regions_for: Callable[[list[dict]], dict[str, str]] | None
    try:
        from tracer.services.topics.map_lobes import regions_for
    except ImportError:
        regions_for = None
    try:
        regions = (regions_for(clusters) or {}) if regions_for is not None else {}
    except Exception:  # noqa: BLE001 - regions are optional; the legend just omits them
        logger.exception("topics_map_regions_failed")
        regions = {}
    for cluster in clusters:
        region = regions.get(cluster["id"])
        cluster["region"] = region if cluster["kind"] != "other" else None
        for private_key in (
            "_signals",
            "_silent_share",
            "_failure_share",
            "_no_tool_share",
        ):
            cluster.pop(private_key, None)


def _releases(project, day0, end) -> list[dict]:
    markers_in: Callable[..., list[dict]] | None
    try:
        from tracer.services.topics.release_attribution import markers_in
    except ImportError:
        markers_in = None
    if markers_in is None:
        return []
    try:
        markers = markers_in(project, (day0, end)) or []
    except Exception:  # noqa: BLE001 - release markers are optional on the map
        logger.exception("topics_map_releases_failed", project_id=str(project.id))
        return []
    out = []
    for marker in markers:
        at = marker.get("at")
        out.append(
            {
                "id": str(marker.get("id")),
                "name": str(marker.get("name") or ""),
                "at": at.isoformat() if isinstance(at, datetime) else str(at or ""),
                "day": _day_index(at, day0),
            }
        )
    return out


def _hook_highlights(model: dict) -> list[dict]:
    highlights: Callable[[dict], list[dict]] | None
    try:
        from tracer.services.topics.map_lobes import highlights
    except ImportError:
        highlights = None
    if highlights is None:
        return []
    try:
        return list(highlights(model) or [])[:3]
    except Exception:  # noqa: BLE001 - "Show me" links are optional
        logger.exception("topics_map_highlights_failed")
        return []

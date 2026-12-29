"""A number over every topic, its change split by kind of request.

When the whole project's rate moves, part of the move can come from who is
asking rather than from how the agent answers: a new kind of request that
resolves rarely pulls the rate down although the agent did not change.
``split`` reads each topic of the lens on the two sides of the change, in
one grouped read of the lens's assignments joined to their facts, and splits
the move as Explore's "What moved" does (``topics.explore.moved``), each
topic one segment of ``decompose.split``:

- a topic seen on both sides carries ``w1 (r1 - r0)`` from being handled
  better or worse and ``(w1 - w0) (r0 - before)`` from being asked more or
  less;
- a topic new after the change carries ``w1 (r1 - before)``;
- a topic gone after it carries ``-w0 (r0 - before)``.

The parts add up to the change. On top of the split, ``mix`` holds what the
explainer's users verdict and the page's "Different requests" hero read:

- ``new_part``: the part from topics with no session before the change;
- ``same_part``: the rest, from the topics that were already asked;
- ``counterfactual``: the number had the earlier kinds of requests come in,
  ``after - new_part``;
- ``shares``: each topic's share of the sessions on both sides;
- ``steps``: the topics the waterfall names, the largest first, and the
  ``rest``, rounded so the shown steps add up to the shown change.

Unassigned sessions (Topics' Other) are one segment of their own and never a
new kind of request. A percentile is not a mean of its sessions, so it does
not split.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Case, Count, F, IntegerField, Sum, Value, When

from tracer.models.topics import Topic
from tracer.services.topics import store
from tracer.services.why import decompose, topic_compare, topic_series

SEGMENT_KEY = "topic"
# The rows the split shows before folding the rest into one Other row.
TOP = 6
# Steps the waterfall names at most; the rest is one step.
MAX_STEPS = 6
# A step smaller than this share of the change folds into the rest.
FOLD_SHARE = 0.05
# Topics whose shares are listed on each side; the rest is one row.
MAX_SHARES = 5
# A lens holds at most this many topics with sessions in the windows; past
# it the read stops rather than return one row per session.
MAX_TOPICS = 500
OTHER_LABEL = "Other"
OTHER_TOPICS = "Other topics"


def _names(project, ids: set[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = Topic._base_manager.filter(project_id=project.pk, id__in=ids).values(
        "id", "name"
    )
    return {str(row["id"]): str(row["name"] or "Topic") for row in rows}


def _cells(project, metric, before, after) -> dict[str | None, list[Any]]:
    """``{topic id or None: [n0, s0, q0, n1, s1, q1]}`` over the two windows,
    a merged topic counted under the topic it went into. The counts are
    ints, the sums floats."""
    at = before[1]
    window = (before[0], after[1])
    lens = metric["lens"]
    facts = topic_series._two_sides(project, metric, before, after)
    rows = (
        store.with_fact_scope(
            store.assignments(project, lens, window=window, include_other=True),
            project,
            window,
        )
        .filter(fact_id__in=facts.values("pk"))
        .annotate(
            side=Case(
                When(fact__started_at__lt=at, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            reading=topic_compare._reading(metric, "fact__"),
        )
        .values("topic_id", "side")
        .annotate(
            n=Count("reading"),
            total=Sum("reading"),
            squares=Sum(F("reading") * F("reading")),
        )
        .order_by()
    )
    cap = 2 * (MAX_TOPICS + 1)
    rows = list(rows[: cap + 1])
    if len(rows) > cap:
        raise decompose.TooManySegments("Too many topics to split by.")
    scale = 100.0 if topic_series.unit_of(metric) == "%" else 1.0
    merged = store.merge_map(project, lens)
    cells: dict[str | None, list[Any]] = {}
    for row in rows:
        raw = str(row["topic_id"]) if row["topic_id"] is not None else None
        key = merged.get(raw, raw) if raw is not None else None
        cell = cells.setdefault(key, [0, 0.0, 0.0, 0, 0.0, 0.0])
        side = 3 * int(row["side"])
        cell[side] += int(row["n"] or 0)
        cell[side + 1] += float(row["total"] or 0.0) * scale
        cell[side + 2] += float(row["squares"] or 0.0) * scale * scale
    return cells


def _steps(rows: list[dict], delta: float, digits: int) -> dict:
    """The topics the waterfall names, largest first, and the rest, rounded
    so that the shown steps add up to the shown change."""
    named = sorted(
        (row for row in rows if row["topic_id"] is not None),
        key=lambda row: (-abs(row["d"]), row["label"]),
    )
    floor = FOLD_SHARE * abs(delta)
    named = [row for row in named if abs(row["d"]) >= floor and row["d"]]
    named = named[:MAX_STEPS]
    rest = delta - sum(row["d"] for row in named)
    shown, total = decompose.largest_remainder(
        [row["d"] for row in named] + [rest], delta, digits
    )
    steps = [
        {
            "topic_id": row["topic_id"],
            "label": row["label"],
            "d": row["d"],
            "d_display": part,
            "new": row["new"],
        }
        for row, part in zip(named, shown[:-1], strict=True)
    ]
    return {
        "steps": steps,
        "rest": rest,
        "rest_display": shown[-1],
        "delta_display": total,
    }


def _shares(rows: list[dict], n0: int, n1: int) -> list[dict]:
    """Each topic's share of the sessions before and after, in percent: the
    new kinds of request first (one is the cause, "Cancel subscription 0% →
    6%", so it is never folded into Other), then the largest; topics past
    MAX_SHARES and Other are one row."""
    ranked = sorted(
        (row for row in rows if row["topic_id"] is not None),
        key=lambda row: (-max(row["n0"] / n0, row["n1"] / n1), row["label"]),
    )
    new = [row for row in ranked if row["new"]][:MAX_SHARES]
    shown = new + [row for row in ranked if not row["new"]][: MAX_SHARES - len(new)]
    found = [
        {
            "topic_id": row["topic_id"],
            "name": row["label"],
            "before": 100.0 * row["n0"] / n0,
            "after": 100.0 * row["n1"] / n1,
            "new": row["new"],
        }
        for row in shown
    ]
    left = [row for row in rows if row not in shown]
    if left:
        found.append(
            {
                "topic_id": None,
                "name": OTHER_TOPICS,
                "before": 100.0 * sum(row["n0"] for row in left) / n0,
                "after": 100.0 * sum(row["n1"] for row in left) / n1,
                "new": False,
            }
        )
    return found


def mix_of(
    cells: dict[str | None, list[Any]], names: dict[str, str], rate: bool = False
) -> dict:
    """``decompose.split`` over the topics, each row named (``key`` is the
    topic's name, ``topic_id`` its id, ``new`` when it had no session
    before), with ``mix``; ``mix`` is None when a side has no session.
    ``rate`` says every session reads 0 or 100."""
    segments = []
    for key, cell in cells.items():
        kind = decompose.VALUE if key is not None else decompose.NOT_SET
        segments.append(decompose.Segment(key, kind, *cell))
    found = decompose.split(segments, top=TOP, rate=rate)
    if found["delta"] is None:
        return {"split": found, "mix": None}
    n0 = sum(int(cell[0]) for cell in cells.values())
    n1 = sum(int(cell[3]) for cell in cells.values())
    before = float(found["before"])
    rows: list[dict] = []
    for key, cell in cells.items():
        c_n0, c_s0, _, c_n1, c_s1, _ = cell
        w0, w1 = c_n0 / n0, c_n1 / n1
        r0 = c_s0 / c_n0 if c_n0 else None
        r1 = c_s1 / c_n1 if c_n1 else None
        base = r0 if r0 is not None else r1
        d = 0.0
        if base is not None:
            d = (w1 - w0) * (base - before)
            if r1 is not None:
                d += w1 * (r1 - base)
        rows.append(
            {
                "topic_id": key,
                "label": names.get(key, "Topic") if key is not None else OTHER_LABEL,
                "n0": int(c_n0),
                "n1": int(c_n1),
                "d": d,
                "new": key is not None and not c_n0 and bool(c_n1),
            }
        )
    for row in found["segments"]:
        key = row.get("key")
        row["topic_id"] = key if row["kind"] == decompose.VALUE else None
        row["new"] = bool(
            row["kind"] == decompose.VALUE and not row["n0"] and row["n1"]
        )
        if row["kind"] == decompose.VALUE:
            row["key"] = names.get(str(key), "Topic")
        elif row["kind"] == decompose.NOT_SET:
            row["key"] = OTHER_LABEL
    if found.get("worst") is not None:
        found["worst"] = names.get(str(found["worst"]), "Topic")
    delta = float(found["delta"])
    new_part = sum(row["d"] for row in rows if row["new"])
    mix = {
        "before": before,
        "after": float(found["after"]),
        "delta": delta,
        "new_part": new_part,
        "same_part": delta - new_part,
        "counterfactual": float(found["after"]) - new_part,
        "new_topics": [
            {"topic_id": row["topic_id"], "name": row["label"], "d": row["d"]}
            for row in sorted(rows, key=lambda row: -abs(row["d"]))
            if row["new"]
        ],
        "shares": _shares(rows, n0, n1),
        **_steps(rows, delta, int(found["digits"])),
    }
    return {"split": found, "mix": mix}


def split(project, metric, before, after) -> dict:
    """``{segment_key, split, mix, reason}``: the change between ``before``
    and ``after`` split by the topics of the measure's lens. ``reason`` says
    why there is no split: the measure is not a mean of its sessions, or a
    side has no session."""
    from tracer.services.why import explanations

    empty = {"segment_key": SEGMENT_KEY, "split": None, "mix": None}
    if not topic_compare.supported(metric):
        return {**empty, "reason": explanations.METRIC_NOT_SUPPORTED}
    cells = _cells(project, metric, before, after)
    names = _names(project, {key for key in cells if key is not None})
    found = mix_of(cells, names, rate=topic_series.unit_of(metric) == "%")
    if found["mix"] is None:
        return {**empty, "reason": explanations.NO_SEGMENTS}
    split_part = {**found["split"], "unit": topic_series.unit_of(metric)}
    return {
        "segment_key": SEGMENT_KEY,
        "split": split_part,
        "mix": found["mix"],
        "reason": None,
    }

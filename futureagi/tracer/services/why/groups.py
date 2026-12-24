"""A group comparison: the number on one group of sessions against another
over the same days ("Spanish vs English"), instead of the days after a
change against the days before it.

The question names a split ``{key, a, b}``: an attribute (``attr:<key>``, or
``service_name`` for a system metric) and two of its values. Group ``a`` is
the one asked about and ``b`` the one it is held against, so the change
reads ``b``'s level as before, ``a``'s as after and the gap ``a - b`` as its
delta, in the change point's own shape (``read``). Nothing happened at a
time, so the onset is only where the window's points start: no change fits
by timing, and the truth check does not apply.

The gap is real when a same-days test separates the groups: for a rate, the
two groups' pooled counts (a two-proportion test); for any other number, the
buckets both groups have, paired, each bucket's gap against their spread.

For a topic's measure the gap is then split by the lanes its sessions ran
(``attribute``): prompt version, model and release, each one shift-share
split of the gap (``decompose.split``) with group ``b``'s sessions as the
before side and group ``a``'s as the after side. What a lane carries by its
mix, the groups running different versions or models, is the part it
explains; the rest is the gap within the same version or model, which it
does not. A lane whose values the two groups never share (every ``a``
session on one model, every ``b`` session on another) cannot be told apart
from the groups themselves, so it explains nothing.
"""

from __future__ import annotations

import math
from typing import Any

from django.db.models import Case, Count, F, IntegerField, Sum, Value, When
from django.db.models.fields.json import KeyTextTransform

from tracer.services.why import explain, lanes, topic_series

# The split reads load decompose and topic_compare (and the compare service
# behind it) only when a group comparison splits its gap, as the explainer
# loads its other services.
GROUPS = "groups"
# The group asked about, then the group it is held against.
SIDES = ("a", "b")
ATTRIBUTE_PREFIX = "attr:"
SCOPE_OP = "eq"
# Each group needs this many units before its gap is read.
MIN_UNITS = 30
# The same-days test a gap must pass, as a change's comparison does.
ALPHA = explain.SAME_DAYS_ALPHA
# Buckets both groups have that a gap in any number but a rate needs.
MIN_BUCKETS = 5
# The lanes a topic's sessions keep as fact attributes: the attribute, its
# lane and how a value of it is named ("Model gpt-5.1").
LANE_KEYS = (
    ("prompt_version", "prompt", "Prompt"),
    ("model", "model", "Model"),
    # A voice agent's speech-to-text model, on the Model & provider lane.
    ("stt_model", "model", "Speech-to-text model"),
    ("service_version", "agent", "Release"),
)
# A value of a lane is shared by the groups once each has this many sessions
# on it.
MIN_SHARED = 10
# A lane carrying this share of the gap is its cause; this share, a part.
CAUSE_SHARE = explain.CAUSE_SHARE
PART_SHARE = explain.LEADS_SHARE
# A lane with more values than this in the window is not split.
MAX_VALUES = 200
SAME_TEXT = "Same days, side by side"
# The headline when no test could run, as the explainer's own
# (``explanations.TOO_FEW_HEADLINE``).
TOO_FEW_HEADLINE = "Too few readings yet"
# A split row of one value (``decompose.VALUE``).
VALUE = "value"


def is_groups(asked: dict | None) -> bool:
    """Whether a kept request compares two groups."""
    compare = (asked or {}).get("compare")
    return isinstance(compare, dict) and compare.get("mode") == GROUPS


def compare_part() -> dict:
    """The ``compare`` a group comparison's request keeps."""
    return {"mode": GROUPS}


def split_of(asked: dict) -> dict:
    """The split a kept request names: ``{key, a, b}``."""
    split: dict = asked.get("split") or {}
    return split


def side_filters(asked: dict, side: str) -> list[dict]:
    """The scope filters of group ``side`` ("a" or "b") of a system metric:
    the question's own, and the split's key at that group's value."""
    split = split_of(asked)
    own = list((asked.get("scope") or {}).get("filters") or [])
    return [*own, {"key": split["key"], "op": SCOPE_OP, "value": split[side]}]


def fact_key(key: str) -> str:
    """The fact attribute an ``attr:<key>`` split names."""
    return key.removeprefix(ATTRIBUTE_PREFIX)


def side_metric(metric: dict, asked: dict, side: str) -> dict:
    """A topic's measure narrowed to group ``side``'s sessions, as
    ``topic_series`` reads its ``group``."""
    split = split_of(asked)
    return {**metric, "group": {"key": fact_key(split["key"]), "value": split[side]}}


def level(points: list[dict], totals: bool = False) -> tuple[float | None, int]:
    """``(level, units)`` of one group's points: the mean over every unit,
    each point weighted by its ``n``, or for a number that is a total per
    bucket (cost, span count) the mean of its buckets. None with no points."""
    units = sum(int(point.get("n") or 0) for point in points)
    if not points:
        return None, units
    if totals:
        return sum(float(point["value"]) for point in points) / len(points), units
    if units <= 0:
        return None, units
    weighted = sum(float(p["value"]) * int(p.get("n") or 0) for p in points)
    return weighted / units, units


def rate_p(
    level_a: float,
    units_a: int,
    level_b: float,
    units_b: int,
) -> float | None:
    """The two-sided p of a two-proportion test between two percents, each
    of its own units; None when a side has no units."""
    if units_a <= 0 or units_b <= 0:
        return None
    hits = level_a / 100 * units_a + level_b / 100 * units_b
    pooled = hits / (units_a + units_b)
    variance = pooled * (1 - pooled) * (1 / units_a + 1 / units_b)
    if variance <= 0:
        return 1.0 if math.isclose(level_a, level_b) else 0.0
    z = abs(level_a - level_b) / 100 / math.sqrt(variance)
    return math.erfc(z / math.sqrt(2))


def shared_buckets(points_a: list[dict], points_b: list[dict]) -> list[float]:
    """Each bucket both groups have, as group ``a``'s value less ``b``'s."""
    by_time = {lanes.utc(point["t"]): float(point["value"]) for point in points_b}
    return [
        float(point["value"]) - by_time[lanes.utc(point["t"])]
        for point in points_a
        if lanes.utc(point["t"]) in by_time
    ]


def paired_p(points_a: list[dict], points_b: list[dict]) -> float | None:
    """The two-sided p of a paired t-test of the mean gap over the buckets
    both groups have, against the spread of those gaps, with one fewer
    degree of freedom than buckets (as the change-point test reads a t, not
    a normal tail: a handful of buckets needs a wider gap); None with fewer
    than MIN_BUCKETS."""
    gaps = shared_buckets(points_a, points_b)
    count = len(gaps)
    if count < MIN_BUCKETS:
        return None
    mean = sum(gaps) / count
    variance = sum((gap - mean) ** 2 for gap in gaps) / (count - 1)
    if variance <= 0:
        return 1.0 if mean == 0 else 0.0
    from scipy import stats

    t = abs(mean) / math.sqrt(variance / count)
    return float(2 * stats.t.sf(t, count - 1))


def read(
    points_a: list[dict],
    points_b: list[dict],
    split: dict,
    unit: str = "",
    totals: bool = False,
) -> dict:
    """The gap between the groups in the change point's shape: segments
    ``b`` then ``a``, each over its points with its level as ``mean``, its
    units as ``n`` and its value; an onset with the gap as ``delta`` and the
    same-days test's ``p`` when the gap is real, at the first point either
    group has; and ``groups``, each group's value, level and units with the
    test's ``p`` (None when no test could run) and, for any number but a
    rate, the ``buckets`` both groups have. A group with fewer than
    MIN_UNITS units has no real gap."""
    level_a, units_a = level(points_a, totals)
    level_b, units_b = level(points_b, totals)
    segments = []
    for side, points, value, units in (
        ("b", points_b, level_b, units_b),
        ("a", points_a, level_a, units_a),
    ):
        if points and value is not None:
            times = [lanes.utc(point["t"]) for point in points]
            segments.append(
                {
                    "start": min(times),
                    "end": max(times),
                    "mean": value,
                    "n": units,
                    "group": side,
                    "value": split.get(side),
                }
            )
    p: float | None = None
    # The buckets both groups have, which a test of any number but a rate
    # pairs; None for a rate, tested on its pooled counts instead.
    buckets: int | None = None
    if level_a is not None and level_b is not None:
        if unit == "%" and not totals:
            p = rate_p(level_a, units_a, level_b, units_b)
        else:
            p = paired_p(points_a, points_b)
            buckets = len(shared_buckets(points_a, points_b))
    enough = units_a >= MIN_UNITS and units_b >= MIN_UNITS
    onset = None
    if enough and p is not None and p < ALPHA and level_a != level_b:
        assert level_a is not None and level_b is not None
        delta = level_a - level_b
        onset = {
            "t": min(segment["start"] for segment in segments),
            "direction": "up" if delta > 0 else "down",
            "delta": delta,
            "p": p,
        }
    return {
        "onset": onset,
        "segments": segments,
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": onset is None,
        "groups": {
            "key": split.get("key"),
            "p": p,
            "buckets": buckets,
            "a": {"value": split.get("a"), "level": level_a, "n": units_a},
            "b": {"value": split.get("b"), "level": level_b, "n": units_b},
        },
    }


# ---------------------------------------------------------------- the split


def lane_cells(project, metric, asked, window, key) -> dict | None:
    """``{value or None: [n0, s0, q0, n1, s1, q1]}`` of the lane attribute
    ``key`` over the two groups' sessions in ``window``, group ``b`` side 0
    and group ``a`` side 1, in one grouped read. Sessions without the key
    are one None cell. None when the lane holds more than MAX_VALUES values
    in the window."""
    split = split_of(asked)
    group = fact_key(split["key"])
    from tracer.services.why import topic_compare

    in_a = topic_series.in_group(group, split["a"])
    in_b = topic_series.in_group(group, split["b"])
    start, end = window
    rows = (
        topic_series._facts(project, metric, start, end)
        .filter(in_a | in_b)
        .annotate(
            side=Case(
                When(in_a, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            ),
            reading=topic_compare._reading(metric),
            lane_value=KeyTextTransform(key, "attrs"),
        )
        .values("lane_value", "side")
        .annotate(
            n=Count("reading"),
            total=Sum("reading"),
            squares=Sum(F("reading") * F("reading")),
        )
        .order_by()
    )
    cap = 2 * (MAX_VALUES + 1)
    found = list(rows[: cap + 1])
    if len(found) > cap:
        return None
    scale = 100.0 if topic_series.unit_of(metric) == "%" else 1.0
    cells: dict[str | None, list[Any]] = {}
    for row in found:
        raw = row["lane_value"]
        value = str(raw) if raw not in (None, "") else None
        cell = cells.setdefault(value, [0, 0.0, 0.0, 0, 0.0, 0.0])
        at = 3 * int(row["side"])
        cell[at] += int(row["n"] or 0)
        cell[at + 1] += float(row["total"] or 0.0) * scale
        cell[at + 2] += float(row["squares"] or 0.0) * scale * scale
    return cells


def lane_split(cells: dict, rate: bool = False) -> dict | None:
    """``decompose.split`` of the gap over one lane's cells, with how many
    values it holds (``values``) and whether the groups share one of them
    (``shared``); None when a group has no session."""
    from tracer.services.why import decompose

    segments = [
        decompose.Segment(
            value, decompose.VALUE if value is not None else decompose.NOT_SET, *cell
        )
        for value, cell in cells.items()
    ]
    found = decompose.split(segments, top=decompose.TOP, rate=rate)
    if found["delta"] is None:
        return None
    shared = any(
        value is not None and cell[0] >= MIN_SHARED and cell[3] >= MIN_SHARED
        for value, cell in cells.items()
    )
    values = sum(1 for value in cells if value is not None)
    return {**found, "shared": shared, "values": values}


def pick_lane(read_lanes: list[dict]) -> dict | None:
    """The lane that explains most of the gap by its mix, the way the gap
    goes, of the lanes the groups share a value of and that hold two values
    or more; None when none carries any of it that way. A lane whose mix
    pulls against the gap explains none of it, however large. Every lane
    splits the same sessions, so each split's ``delta`` is the gap."""

    def toward(row: dict) -> float:
        split = row["split"]
        sign = -1.0 if float(split["delta"]) < 0 else 1.0
        return sign * float(split["mix_part"])

    usable = [
        row
        for row in read_lanes
        if row["split"]["shared"] and row["split"]["values"] >= 2 and toward(row) > 0
    ]
    return max(usable, key=toward, default=None)


def attribute(project, metric: dict, asked: dict, window) -> dict:
    """``{segment_key, split, lanes, lane, word, reason}``: the gap between
    the groups split by the lane that explains most of it by its mix, of the
    lanes the groups share a value of. ``lanes`` lists every lane read with
    its mix and within parts. ``reason`` says why there is no split: the
    measure is not a mean of its sessions, or no lane the groups share has
    two values."""
    from tracer.services.why import explanations, topic_compare

    empty: dict[str, Any] = {"segment_key": None, "split": None, "lanes": []}
    if not topic_compare.supported(metric):
        return {**empty, "reason": explanations.METRIC_NOT_SUPPORTED}
    unit = topic_series.unit_of(metric)
    read_lanes: list[dict[str, Any]] = []
    for key, lane, word in LANE_KEYS:
        cells = lane_cells(project, metric, asked, window, key)
        if cells is None:
            continue
        found = lane_split(cells, rate=unit == "%")
        if found is None or not found["values"]:
            continue
        read_lanes.append({"key": key, "lane": lane, "word": word, "split": found})
    listed = [
        {
            "key": row["key"],
            "lane": row["lane"],
            "mix": row["split"]["mix_part"],
            "within": row["split"]["behaviour_part"],
            "values": row["split"]["values"],
            "shared": row["split"]["shared"],
        }
        for row in read_lanes
    ]
    best = pick_lane(read_lanes)
    if best is None:
        return {**empty, "lanes": listed, "reason": explanations.NO_SEGMENTS}
    return {
        "segment_key": f"{ATTRIBUTE_PREFIX}{best['key']}",
        "split": {**best["split"], "unit": unit},
        "lanes": listed,
        "lane": best["lane"],
        "word": best["word"],
        "reason": None,
    }


# ---------------------------------------------------------------- the verdict


def _lead_row(split: dict, delta: float) -> dict | None:
    """The value the gap's mix leans on most, the way the gap goes."""
    rows = [
        row
        for row in split.get("segments") or []
        if row.get("kind") == VALUE and float(row["mix"]) * delta > 0
    ]
    return max(rows, key=lambda row: abs(row["mix"]), default=None)


def _prompt_ruled_out(decomposed: dict, delta: float) -> bool:
    """Whether the prompt lane was read and its mix carries less than a
    part of the gap: the groups ran the same prompt versions."""
    for row in decomposed.get("lanes") or []:
        if row.get("lane") == "prompt" and row.get("mix") is not None:
            return bool(abs(float(row["mix"])) < PART_SHARE * abs(delta))
    return False


def _capital(text: str) -> str:
    return f"{text[:1].upper()}{text[1:]}"


def _share(value: float) -> str:
    return f"{round(100 * value)}%"


def decide(
    change: dict,
    decomposed: dict | None,
    sources: list[dict],
    events: list[dict],
    metric: str = "the number",
    unit: str = "",
    units: str = "sessions",
) -> dict:
    """``explain.explain``'s result for a group comparison: the gap named by
    the lane that explains it (``attribute``), as a cause when it carries
    CAUSE_SHARE of the gap and as a part from PART_SHARE; a real gap no lane
    explains is not known; a gap the same-days test does not separate is
    normal ups and downs; groups too small to test, or with too few buckets
    both have to pair, read "Too few readings yet" and say nothing of
    chance, as no test ran. The waterfall runs
    from group ``b``'s level to group ``a``'s, its ends named by the
    groups. No change is timed, so every lane row reads its last change."""
    found = change.get("groups") or {}
    a, b = found.get("a") or {}, found.get("b") or {}
    name_a = str(a.get("value") or "Group A")
    name_b = str(b.get("value") or "Group B")
    level_a, level_b = a.get("level"), b.get("level")
    units_a, units_b = int(a.get("n") or 0), int(b.get("n") or 0)
    p = found.get("p")
    by_lane = {row["source"]: row for row in sources}
    rows = [
        explain._lane(lane, by_lane.get(lane, {}), events, {}, None, {})
        for lane in lanes.LANES
    ]
    timing = (
        "Timing",
        explain.NOT_APPLICABLE,
        "Both groups are read over the same days, so nothing is timed.",
    )
    replay = (
        "Replay",
        explain.NOT_APPLICABLE,
        "Not needed: both groups ran on the same days.",
    )
    counts = f"{explain._count(units_a)} vs {explain._count(units_b)} {units}"
    base: dict[str, Any] = {
        "cause_event_id": None,
        "confidence_capped_by": [],
        "odds": explain._chance(p),
        "replay_confirmed": False,
        "sources": rows,
    }
    onset = change.get("onset") or {}
    if level_a is None or level_b is None:
        empty = name_a if level_a is None else name_b
        text = f"{empty} has no {units} in this window, so there is nothing to compare."
        return {
            **base,
            "family": None,
            "verdict": {
                "kind": explain.UNKNOWN,
                "headline": "Nothing to compare",
                "sentence": text,
            },
            "confidence": None,
            "odds": None,
            "checks": explain._items(
                timing, (SAME_TEXT, explain.NOT_AVAILABLE, text), replay
            ),
            "waterfall": [],
        }
    shown_a = explain._in_unit(level_a, unit)
    shown_b = explain._in_unit(level_b, unit)
    sides = f"{name_a} {shown_a} vs {name_b} {shown_b}, same days, {counts}."
    untested = None
    if units_a < MIN_UNITS or units_b < MIN_UNITS:
        untested = (
            f"Too few {units} to tell the groups apart: {counts} over the "
            f"same days, and each group needs {MIN_UNITS}."
        )
    elif p is None:
        shared = int(found.get("buckets") or 0)
        untested = (
            f"{_capital(metric)} is {shown_a} on {name_a} and {shown_b} on "
            f"{name_b}, but only {shared} of the window's time buckets have "
            f"readings on both groups, too few to test the gap (it needs "
            f"{MIN_BUCKETS})."
        )
    if untested is not None:
        # No test ran, so nothing is said of chance either way.
        return {
            **base,
            "family": None,
            "verdict": {
                "kind": explain.UNKNOWN,
                "headline": TOO_FEW_HEADLINE,
                "sentence": untested,
            },
            "confidence": None,
            "odds": None,
            "checks": explain._items(
                timing, (SAME_TEXT, explain.NOT_AVAILABLE, sides), replay
            ),
            "waterfall": [],
        }
    if change.get("is_noise") or not onset.get("delta"):
        sentence = (
            f"{_capital(metric)} is {shown_a} on {name_a} and {shown_b} on "
            f"{name_b} over the same days, a gap chance alone could make."
        )
        return {
            **base,
            "family": explain.NOISE,
            "verdict": {
                "kind": explain.NOISE,
                "headline": "No real gap",
                "sentence": sentence,
            },
            "confidence": None,
            "checks": explain._items(timing, (SAME_TEXT, explain.FAIL, sides), replay),
            "waterfall": [],
        }
    delta = float(onset["delta"])
    decomposed = decomposed or {}
    split = decomposed.get("split")
    explained = float(split["mix_part"]) if split else 0.0
    share = explained / delta if delta else 0.0
    kind = explain.UNKNOWN
    if split and share >= CAUSE_SHARE:
        kind = explain.CAUSE
    elif split and share >= PART_SHARE:
        kind = explain.PARTIAL
    lead = _lead_row(split, delta) if split and kind != explain.UNKNOWN else None
    if lead is None:
        kind = explain.UNKNOWN
    levels = f"{shown_a} vs {shown_b}"
    gap = f"{_capital(metric)} is {shown_a} on {name_a} and {shown_b} on {name_b}"
    gap += " over the same days."
    if kind == explain.UNKNOWN:
        why = "No prompt version, model or release the groups ran explains the gap."
        if decomposed.get("reason") not in (None, "no_segments"):
            why = "What the groups ran is not split for this number."
        return {
            **base,
            "family": None,
            "verdict": {
                "kind": explain.UNKNOWN,
                "headline": f"{name_a} vs {name_b}: {levels}",
                "sentence": f"{gap} {why}",
            },
            "confidence": None,
            "checks": explain._items(timing, (SAME_TEXT, explain.PASS, sides), replay),
            "waterfall": [],
        }
    assert lead is not None
    word = str(decomposed.get("word") or "")
    label = f"{word} {lead['key']}".strip()
    points = f"{explain._num(abs(explained))} of {explain._num(abs(delta))} points"
    not_prompt = False
    if decomposed.get("lane") != "prompt":
        not_prompt = _prompt_ruled_out(decomposed, delta)
    prefix = "Not the prompt. " if not_prompt else ""
    headline = f"{prefix}{name_a} on {label} · {points}"
    ran = (
        f"{_share(lead['w1'])} of {name_a} {units} ran {label}, against "
        f"{_share(lead['w0'])} of {name_b} {units}"
    )
    rest = "the rest is the gap within the same "
    rest += f"{word.lower() or 'lane'}."
    sentence = f"{prefix}{gap} {ran}, which explains {points}; {rest}"
    return {
        **base,
        "family": explain.AGENT,
        "verdict": {"kind": kind, "headline": headline, "sentence": sentence},
        "confidence": explain.LIKELY,
        "checks": explain._items(timing, (SAME_TEXT, explain.PASS, sides), replay),
        "waterfall": [
            {"kind": "anchor", "label": name_b, "value": level_b, "group": "b"},
            {
                "kind": "step",
                "label": label,
                "d": explained,
                "event_id": None,
                "source": decomposed.get("lane"),
            },
            {
                "kind": "rest",
                "label": "Not explained",
                "d": delta - explained,
                "leads": None,
            },
            {
                "kind": "anchor",
                "label": name_a,
                "value": level_b + delta,
                "group": "a",
            },
        ],
    }

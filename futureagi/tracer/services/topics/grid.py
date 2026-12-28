"""A topic's two-attribute grid (E20, F091): "One group, or two together?".

The topic's units are crossed by two attributes. Each cell holds the topic's
measure on the units with both values (lenses other than ``short``), or, on
the falls-short lens ``short``, the share of every unit with both values
that hit the problem (how often it happens). A cell is "worse" when it is
clearly worse than the topic as a whole; a cell under 50 units is "too few"
and carries no value. The answer says whether one group or the two together
explain the gap (proto explore.js:1842-1971).

Reads only what Topics stored: the store's assignments and facts, the split
module's value of a key per unit, and the measure module. No model, no
ClickHouse DDL. Every rate is a fraction (0.61), as everywhere in the API.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast

from tracer.services.topics import measures, split, store

TOO_FEW = 50
MAX_VALUES = 9
TOPIC_UNIT_CAP = 20000
POPULATION_CAP = 50000
# A worse cell: 5 points below the topic for rates (the grid's own cut,
# explore.js:1901), 12% for other measures, 1.5x the rest of the topic on
# the falls-short lens.
WORSE_POINTS = 0.05
WORSE_RELATIVE = 0.12
RATIO_WORSE = 1.5
# The answer (explore.js:1950-1967), in API units.
TWO_CAUSES_GAP = 0.03
TWO_CAUSES_FACTOR = 1.5
BAD_ROW_GAP = 0.03
# A row (or column) is "low for every column" only on at least this many
# cells with enough units; hatched cells say nothing.
MIN_LINE_CELLS = 2
FREQ_TWO_CAUSES_SHARE = 0.5
FREQ_TWO_CAUSES_FACTOR = 1.25
MARGIN_FLOOR = 1e-4
QUARTILE_MIN_DISTINCT = 5

SHORT = "short"
MEASURE_MODE = "measure"
FREQUENCY_MODE = "frequency"
OTHER = "__other__"
UNSET = "__unset__"
OTHER_LABEL = "Other"
UNSET_LABEL = "Not set"
OTHER_SUFFIX = " (rest)"
UNSET_SUFFIX = " (no value)"
YES_LABEL = "Yes"
NO_LABEL = "No"
TWO_CAUSES = "two_causes"
ONE_CAUSE = "one_cause"
NO_GAP = "no_gap"
_EPS = 1e-9


# ── Small helpers ───────────────────────────────────────────────────────────
def _r4(value):
    """A finite number rounded to 4 decimals, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 4) if math.isfinite(number) else None


def _or0(value) -> float:
    return 0.0 if value is None else value


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _norm(value):
    """A stored value as the grid reads it: bools and finite numbers as they
    are, anything else as trimmed text. Empty is not set."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value if math.isfinite(value) else None
    text = str(value).strip()
    return text or None


def _text(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _sig3(value: float) -> str:
    """A number at 3 significant digits: 0.0123, 1.23, 12,300."""
    if value == 0:
        return "0"
    digits = 2 - int(math.floor(math.log10(abs(value))))
    rounded = round(value, digits)
    if digits <= 0:
        return f"{int(rounded):,}"
    return f"{rounded:.{digits}f}".rstrip("0").rstrip(".")


def value_key(axis: dict) -> str:
    """The key ``split.unit_values`` reads for an axis: the attribute key,
    ``eval:<config_id>`` for an eval, ``annotation:<name>`` for an
    annotation."""
    key = str(axis.get("key") or "")
    kind = str(axis.get("type") or "attribute").lower()
    if kind == "eval":
        return key if key.startswith("eval:") else f"eval:{key}"
    if kind == "annotation":
        if key.startswith("annotation:"):
            return key
        name = key[len("annotation.") :] if key.startswith("annotation.") else key
        return f"annotation:{name}"
    return key


def value_keys(axis: dict) -> list[str]:
    """The keys an axis reads, in order. An annotation reads its label's
    column first, then its key's, as Split by does (split._read_spec)."""
    first = value_key(axis)
    if str(axis.get("type") or "").lower() != "annotation":
        return [first]
    label = str(axis.get("label") or "").strip()
    keys = [f"annotation:{label}"] if label else []
    keys.append(first)
    return list(dict.fromkeys(keys))


def axis_values(project, unit: str, unit_ids: list[str], axis: dict) -> dict:
    """Each unit's value on the axis (None when it has none), reading the
    axis's keys in order until a unit has a value."""
    found: dict[str, object] = {}
    missing = list(unit_ids)
    for key in value_keys(axis):
        if not missing:
            break
        values = split.unit_values(project, unit, missing, key) or {}
        for uid, value in values.items():
            if value is not None and value != "":
                found[str(uid)] = value
        missing = [uid for uid in missing if str(uid) not in found]
    return {str(uid): found.get(str(uid)) for uid in unit_ids}


def axis_label(axis: dict) -> str:
    label = str(axis.get("label") or "").strip()
    if label:
        return label
    key = str(axis.get("key") or "")
    return cast(str, getattr(split, "SYSTEM_LABELS", {}).get(key, key))


def _unit_many(project, config) -> str:
    """calls on a voice project, runs on another trace project, else
    sessions (C2)."""
    if getattr(project, "source", None) == "simulator":
        return "calls"
    if (getattr(config, "unit", None) or "sessions") == "traces":
        return "runs"
    return "sessions"


# ── Buckets ─────────────────────────────────────────────────────────────────
def _bucket(v, label, *, sessions, is_other=False, is_unset=False, cut=None):
    return {
        "v": v,
        "label": label,
        "is_other": is_other,
        "is_unset": is_unset,
        "cut": cut,
        "sessions": sessions,
    }


def _unique_labels(buckets: list[dict]) -> list[dict]:
    """Qualify an Other / Not set label that a real value on the same axis
    already uses, so every label on an axis is distinct."""
    taken = {b["label"] for b in buckets if not (b["is_other"] or b["is_unset"])}
    for bucket in buckets:
        if not (bucket["is_other"] or bucket["is_unset"]):
            continue
        suffix = OTHER_SUFFIX if bucket["is_other"] else UNSET_SUFFIX
        while bucket["label"] in taken:
            bucket["label"] += suffix
        taken.add(bucket["label"])
    return buckets


def _quartile_cuts(numbers: list[float]) -> list[float]:
    import numpy as np

    raw = np.percentile(np.asarray(numbers, dtype=float), [25, 50, 75])
    cuts: list[float] = []
    for cut in (float(c) for c in raw):
        if not cuts or cut > cuts[-1]:
            cuts.append(cut)
    return cuts


def _segments(cuts: list[float], whole: bool = False) -> list[dict]:
    """Ranges split at the cuts, ascending: "< q1", "q1–q2", …, "≥ q3".
    ``whole``: every number is one (``split.range_label``)."""
    ends: list[float | None] = [None, *cuts, None]
    return [
        {
            "v": f"__n{i}__",
            "label": split.range_label(lo, hi, _sig3, whole),
            "lo": lo,
            "hi": hi,
        }
        for i, (lo, hi) in enumerate(zip(ends, ends[1:], strict=False))
    ]


def _segment_of(segments: list[dict], number: float) -> str | None:
    for segment in segments:
        lo, hi = segment["lo"], segment["hi"]
        if (lo is None or number >= lo) and (hi is None or number < hi):
            return cast(str, segment["v"])
    return None


def _fit_bool(value):
    value = _norm(value)
    if value is None:
        return UNSET
    if isinstance(value, bool):
        return "true" if value else "false"
    return None


def _bool_axis(normed: dict, present: list):
    yes = sum(1 for value in present if value is True)
    no = len(present) - yes
    buckets = []
    if yes:
        buckets.append(_bucket("true", YES_LABEL, sessions=yes))
    if no:
        buckets.append(_bucket("false", NO_LABEL, sessions=no))
    unit_to = {
        uid: ("true" if value else "false")
        for uid, value in normed.items()
        if value is not None
    }
    return buckets, unit_to, _fit_bool


def _number_axis(normed: dict, present: list):
    numbers = [float(value) for value in present]
    segments = _segments(_quartile_cuts(numbers), split.all_whole(numbers))
    counts: Counter = Counter()
    unit_to: dict[str, str | None] = {}
    for uid, value in normed.items():
        if value is None:
            continue
        v = _segment_of(segments, float(value))
        unit_to[uid] = v
        counts[v] += 1
    buckets = [
        _bucket(
            segment["v"],
            segment["label"],
            sessions=counts[segment["v"]],
            cut={"lo": _r4(segment["lo"]), "hi": _r4(segment["hi"])},
        )
        for segment in segments
        if counts[segment["v"]]
    ]

    def fit(value):
        value = _norm(value)
        if value is None:
            return UNSET
        return _segment_of(segments, float(value)) if _is_number(value) else None

    return buckets, unit_to, fit


def _text_axis(normed: dict, present: list, has_unset: bool):
    counts = Counter(_text(value) for value in present)
    room = MAX_VALUES - (1 if has_unset else 0)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    named = ranked if len(ranked) <= room else ranked[: max(1, room - 1)]
    named_set = {text for text, _ in named}
    buckets = [_bucket(text, text, sessions=n) for text, n in named]
    rest = sum(n for text, n in ranked if text not in named_set)
    if rest:
        buckets.append(_bucket(OTHER, OTHER_LABEL, sessions=rest, is_other=True))
    unit_to: dict[str, str] = {}
    for uid, value in normed.items():
        if value is not None:
            text = _text(value)
            unit_to[uid] = text if text in named_set else OTHER

    def fit(value):
        value = _norm(value)
        if value is None:
            return UNSET
        text = _text(value)
        return text if text in named_set else OTHER

    return buckets, unit_to, fit


def _build(values: dict):
    """(buckets, unit id → bucket v, fit) for one axis. ``fit(value)`` puts
    any other unit's value into these buckets (the population of a
    falls-short topic): the bucket's v, or None when no bucket holds it."""
    normed = {str(uid): _norm(value) for uid, value in (values or {}).items()}
    present = [value for value in normed.values() if value is not None]
    unset = [uid for uid, value in normed.items() if value is None]
    if present and all(isinstance(value, bool) for value in present):
        buckets, unit_to, fit = _bool_axis(normed, present)
    elif (
        present
        and all(_is_number(value) for value in present)
        and len(set(present)) >= QUARTILE_MIN_DISTINCT
    ):
        buckets, unit_to, fit = _number_axis(normed, present)
    else:
        buckets, unit_to, fit = _text_axis(normed, present, bool(unset))
    if unset:
        buckets.append(_bucket(UNSET, UNSET_LABEL, sessions=len(unset), is_unset=True))
        for uid in unset:
            unit_to[uid] = UNSET
    return _unique_labels(buckets), unit_to, fit


def buckets_for(values: dict[str, object]) -> tuple[list[dict], dict[str, str]]:
    """The buckets of one axis and each unit's bucket (by its ``v``).

    Not set (None or "") always comes last. Booleans give Yes and No.
    Numbers with at least 5 distinct values split at their quartiles
    ("< 1.2", "1.2–3.4", "3.4–5.6", "≥ 5.6"; duplicate cuts collapse, empty
    ranges are dropped). Anything else is text: the most common values, then
    Other for the rest, at most 9 buckets in all. Each bucket is
    ``{v, label, is_other, is_unset, cut, sessions}``.
    """
    buckets, unit_to, _fit = _build(values)
    return buckets, unit_to


# ── The answer ──────────────────────────────────────────────────────────────
def _points(points: float, rate: bool, topic_value) -> float:
    """A cut in points for a rate; the same share of the worse cut for any
    other measure (relative to the topic's value)."""
    if rate:
        return points
    return points / WORSE_POINTS * WORSE_RELATIVE * abs(_or0(topic_value))


def _bad_row(
    cells: list[dict], hib: bool, cut: float, axis: str = "x"
) -> tuple[str, float] | None:
    """The line (a row on ``axis`` "x", a column on "y") whose best cell is
    below every other line's cells by more than ``cut`` (explore.js:
    1955-1960), with how far below; None when there is none. A line needs
    MIN_LINE_CELLS cells with enough units, each with a cell of another line
    to compare with across it: one cell, or one with nothing beside it, is
    not "every column"."""
    cross = "y" if axis == "x" else "x"
    sign = 1 if hib else -1
    by_line: dict[str, list[dict]] = defaultdict(list)
    for cell in cells:
        by_line[cell[axis]].append(cell)
    for line, mine in by_line.items():
        if len(mine) < MIN_LINE_CELLS:
            continue
        others = [c for other, cs in by_line.items() if other != line for c in cs]
        beside = {c[cross] for c in others}
        if not others or any(c[cross] not in beside for c in mine):
            continue
        best = max(sign * c["value"] for c in mine)
        floor = min(sign * c["value"] for c in others)
        if best < floor - cut:
            return line, floor - best
    return None


def _too_few_answer(unit_many: str) -> dict:
    return {
        "text": f"Too few {unit_many} to cross two attributes",
        "kind": NO_GAP,
        "x": None,
        "y": None,
    }


def answer_for(
    cells: list[dict],
    margins: dict,
    *,
    mode: str,
    hib: bool = True,
    rate: bool = True,
    topic_value=None,
    base_rate=None,
    unit_many: str = "sessions",
) -> dict:
    """``{text, kind, x, y}``: two causes together, one cause, or no group
    standing apart (explore.js:1941-1967, in API units)."""
    frequency = mode == FREQUENCY_MODE
    big = [
        c
        for c in cells
        if (c.get("sessions") or 0) >= TOO_FEW and c.get("value") is not None
    ]
    base = base_rate if frequency else topic_value
    if not big or base is None:
        return _too_few_answer(unit_many)

    def gap(value):
        if value is None:
            return None
        if frequency:
            return value - base_rate
        return topic_value - value if hib else value - topic_value

    margin_x = {m["v"]: m.get("value") for m in (margins or {}).get("x", [])}
    margin_y = {m["v"]: m.get("value") for m in (margins or {}).get("y", [])}
    worst = max(big, key=lambda c: gap(c["value"]))
    worst_gap = gap(worst["value"])
    margin_gap = max(
        _or0(gap(margin_x.get(worst["x"]))),
        _or0(gap(margin_y.get(worst["y"]))),
        MARGIN_FLOOR,
    )
    if frequency:
        two = (
            worst_gap > FREQ_TWO_CAUSES_SHARE * base_rate
            and worst_gap >= FREQ_TWO_CAUSES_FACTOR * margin_gap - _EPS
        )
    else:
        two = (
            worst_gap > _points(TWO_CAUSES_GAP, rate, topic_value)
            and worst_gap >= TWO_CAUSES_FACTOR * margin_gap - _EPS
        )
    if two:
        return {
            "text": f"Worst: {worst['x']} × {worst['y']} · two causes together",
            "kind": TWO_CAUSES,
            "x": worst["x"],
            "y": worst["y"],
        }
    if frequency:
        row = [c for c in cells if c["x"] == worst["x"]]
        if row and all(
            (c.get("sessions") or 0) < TOO_FEW
            or (c.get("ratio") is not None and c["ratio"] >= RATIO_WORSE)
            for c in row
        ):
            return {
                "text": f"{worst['x']} · high in every column",
                "kind": ONE_CAUSE,
                "x": worst["x"],
                "y": None,
            }
    else:
        # The same group is named whichever way the grid is turned: a row
        # low for every column, or a column low for every row.
        cut = _points(BAD_ROW_GAP, rate, topic_value)
        lines = [
            (found, axis)
            for axis in ("x", "y")
            if (found := _bad_row(big, hib, cut, axis)) is not None
        ]
        if lines:
            (bad, _), axis = max(lines, key=lambda line: line[0][1])
            across = "column" if axis == "x" else "row"
            tail = f"low for every {across}" if hib else f"high in every {across}"
            return {
                "text": f"{bad} · {tail}",
                "kind": ONE_CAUSE,
                "x": bad if axis == "x" else None,
                "y": bad if axis == "y" else None,
            }
    return {
        "text": f"Weakest: {worst['x']} × {worst['y']} · no group stands apart",
        "kind": NO_GAP,
        "x": worst["x"],
        "y": worst["y"],
    }


# ── The grid ────────────────────────────────────────────────────────────────
def _is_worse(gap: float | None, topic_value, rate: bool) -> bool:
    if gap is None or gap <= 0:
        return False
    if rate:
        return gap >= WORSE_POINTS - _EPS
    return topic_value is not None and gap >= WORSE_RELATIVE * abs(topic_value) - _EPS


def _axis_out(axis: dict, buckets: list[dict]) -> dict:
    return {
        "key": str(axis.get("key") or ""),
        "label": axis_label(axis),
        "values": [b["label"] for b in buckets],
        "buckets": buckets,
    }


@dataclass
class _Crossing:
    """The topic's units crossed by the two axes."""

    project: object
    unit: str
    window: tuple
    ids: list[str]
    xb: list[dict]
    yb: list[dict]
    xfit: Callable[[object], str | None]
    yfit: Callable[[object], str | None]
    groups: dict = field(default_factory=lambda: defaultdict(list))
    rows: dict = field(default_factory=lambda: defaultdict(list))
    cols: dict = field(default_factory=lambda: defaultdict(list))


def _cross(project, unit, window, ids, x, y) -> _Crossing:
    xv = axis_values(project, unit, ids, x) if ids else {}
    yv = axis_values(project, unit, ids, y) if ids else {}
    xb, xmap, xfit = _build(xv)
    yb, ymap, yfit = _build(yv)
    crossing = _Crossing(project, unit, window, ids, xb, yb, xfit, yfit)
    for uid in ids:
        bx, by = xmap.get(uid), ymap.get(uid)
        if bx is None or by is None:
            continue
        crossing.groups[(bx, by)].append(uid)
        crossing.rows[bx].append(uid)
        crossing.cols[by].append(uid)
    return crossing


def _fact_rows(c: _Crossing, measure_id: str) -> dict[str, list[dict]]:
    """The topic's facts in the window, by canonical unit id, with only the
    fields the measure reads (``measures.reduce_python``): one read for
    every cell, instead of one read per cell that sends the topic's ids
    each time."""
    fields = ["unit_id", "outcome", "metrics", "failure_present", "signals"]
    fields += ["feeling", "sentiment"]
    parsed = measures.parse_id(measure_id)
    if parsed.startswith(measures.EVAL_PREFIX):
        fields.append("evals")
    if parsed.startswith(measures.ATTR_PREFIX) or parsed == "thumbs_down_rate":
        fields.append("attrs")
    rows: dict[str, list[dict]] = defaultdict(list)
    facts = store.facts(c.project, unit=c.unit, window=c.window, unit_ids=set(c.ids))
    for row in facts.order_by().values(*fields):
        rows[store.canonical_unit_id(row["unit_id"])].append(row)
    return rows


def _measure_body(c: _Crossing, measure_id: str, hib: bool, rate: bool):
    # Its own name: the closure below must not see the crossing's rows,
    # which are unpacked under ``rows`` further down.
    by_unit = _fact_rows(c, measure_id) if c.ids else {}

    def reading_of(unit_ids) -> tuple[float | None, int]:
        """The measure over the units, and how many have a reading of it."""
        if not by_unit or not unit_ids:
            return None, 0
        members = [
            row
            for uid in unit_ids
            for row in by_unit.get(store.canonical_unit_id(uid), ())
        ]
        value, measured = measures.reading_python(measure_id, members)
        return _r4(value), measured

    def value_of(unit_ids):
        return reading_of(unit_ids)[0]

    topic_value = None
    if by_unit:
        everything = [row for found in by_unit.values() for row in found]
        topic_value = _r4(measures.reduce_python(measure_id, everything))
    xb, yb, groups, rows, cols, ids = c.xb, c.yb, c.groups, c.rows, c.cols, c.ids
    cells = []
    for bx in xb:
        for by in yb:
            members = groups.get((bx["v"], by["v"]), [])
            n = len(members)
            value, measured = reading_of(members)
            # Too few with a reading of the measure, however many there are.
            few = measured < TOO_FEW
            if few:
                value = None
            if value is None or topic_value is None:
                gap = None
            else:
                gap = topic_value - value if hib else value - topic_value
            cells.append(
                {
                    "x": bx["label"],
                    "y": by["label"],
                    "sessions": n,
                    "measured": measured,
                    "value": value,
                    "worse": (not few) and _is_worse(gap, topic_value, rate),
                    "too_few": few,
                }
            )
    margins = {
        "x": [
            {
                "v": b["label"],
                "sessions": len(rows[b["v"]]),
                "value": value_of(rows[b["v"]]),
            }
            for b in xb
            if rows.get(b["v"])
        ],
        "y": [
            {
                "v": b["label"],
                "sessions": len(cols[b["v"]]),
                "value": value_of(cols[b["v"]]),
            }
            for b in yb
            if cols.get(b["v"])
        ],
        "all": {"sessions": len(ids), "value": topic_value},
    }
    return cells, margins, topic_value


def _population(c: _Crossing, unit_ids) -> list[str]:
    """The newest units of the window (the hub filters' units only), at most
    POPULATION_CAP: who could have hit the problem."""
    if unit_ids is not None and not unit_ids:
        return []
    facts = store.facts(c.project, unit=c.unit, window=c.window, unit_ids=unit_ids)
    newest = facts.order_by("-started_at").values_list("unit_id", flat=True)
    return [str(u) for u in newest[:POPULATION_CAP]]


def _frequency_body(c: _Crossing, unit_ids, x: dict, y: dict):
    population = _population(c, unit_ids)
    xb, yb, groups, rows, cols, ids = c.xb, c.yb, c.groups, c.rows, c.cols, c.ids
    xs = {b["v"] for b in xb}
    ys = {b["v"] for b in yb}
    px, py = {}, {}
    if population:
        px = axis_values(c.project, c.unit, population, x)
        py = axis_values(c.project, c.unit, population, y)
    in_cell: Counter = Counter()
    in_row: Counter = Counter()
    in_col: Counter = Counter()
    for uid in population:
        vx, vy = c.xfit(px.get(uid)), c.yfit(py.get(uid))
        if vx in xs:
            in_row[vx] += 1
        if vy in ys:
            in_col[vy] += 1
        if vx in xs and vy in ys:
            in_cell[(vx, vy)] += 1
    topic_n = len(ids)
    # The topic's own units count even when the population cap left them out.
    everyone = max(len(population), topic_n)
    cells = []
    for bx in xb:
        for by in yb:
            n = len(groups.get((bx["v"], by["v"]), []))
            total = max(in_cell[(bx["v"], by["v"])], n)
            few = n < TOO_FEW
            share = n / total if total else None
            rest_total = everyone - total
            rest_rate = (topic_n - n) / rest_total if rest_total > 0 else None
            ratio = share / rest_rate if share is not None and rest_rate else None
            worse = (not few) and (
                (ratio is not None and ratio >= RATIO_WORSE - _EPS)
                or (rest_rate == 0 and n > 0)
            )
            cells.append(
                {
                    "x": bx["label"],
                    "y": by["label"],
                    "sessions": n,
                    "value": None if few else _r4(share),
                    "worse": worse,
                    "too_few": few,
                    "ratio": None if few else _r4(ratio),
                    "total": total,
                }
            )

    def margin(bucket, members, counted):
        n = len(members)
        total = max(counted[bucket["v"]], n)
        return {
            "v": bucket["label"],
            "sessions": n,
            "value": _r4(n / total) if total else None,
            "total": total,
        }

    margins = {
        "x": [margin(b, rows[b["v"]], in_row) for b in xb if rows.get(b["v"])],
        "y": [margin(b, cols[b["v"]], in_col) for b in yb if cols.get(b["v"])],
        "all": {
            "sessions": topic_n,
            "value": _r4(topic_n / everyone) if everyone else None,
            "total": everyone,
        },
    }
    base_rate = topic_n / everyone if everyone else None
    return cells, margins, base_rate


def grid(project, topic, *, config, measure_id, window, unit_ids, x, y) -> dict:
    """E20's result for ``topic`` (already followed past any merge) crossed
    by the axes ``x`` and ``y`` (``{key, type, value_type, label}``) over
    ``window``. ``unit_ids`` (the hub filters' units, None for no filters)
    narrows the topic and, on the falls-short lens, the population."""
    unit = getattr(config, "unit", None) or "sessions"
    frequency = topic.lens == SHORT
    ids, truncated = store.unit_ids_for_topic(
        project, topic.lens, str(topic.id), window=window, limit=TOPIC_UNIT_CAP
    )
    ids = [str(i) for i in ids or []]
    if unit_ids is not None:
        keep = {str(i) for i in unit_ids}
        ids = [i for i in ids if i in keep]

    crossing = _cross(project, unit, window, ids, x, y)
    hib = bool(measures.higher_is_better(measure_id))
    # The catalog knows a numeric attribute is a score, not a rate.
    measure_unit = measures.describe(project, measure_id, topic.lens)["unit"]
    rate = measure_unit == "pct"
    unit_many = _unit_many(project, config)
    if frequency:
        cells, margins, base_rate = _frequency_body(crossing, unit_ids, x, y)
        answer = answer_for(
            cells,
            margins,
            mode=FREQUENCY_MODE,
            base_rate=base_rate,
            unit_many=unit_many,
        )
    else:
        cells, margins, topic_value = _measure_body(crossing, measure_id, hib, rate)
        answer = answer_for(
            cells,
            margins,
            mode=MEASURE_MODE,
            hib=hib,
            rate=rate,
            topic_value=topic_value,
            unit_many=unit_many,
        )
    return {
        "mode": FREQUENCY_MODE if frequency else MEASURE_MODE,
        "measure": {
            "id": measure_id,
            "unit": measure_unit or "pct",
            "higher_is_better": hib,
        },
        "x": _axis_out(x, crossing.xb),
        "y": _axis_out(y, crossing.yb),
        "cells": cells,
        "margins": margins,
        "answer": answer,
        "sessions_total": len(ids),
        "truncated": bool(truncated),
    }

"""The "Show all pairs" heat grid of Explore's "Who is hit hardest" (E19
``hurt`` with ``grid=1``; F162 and the grid half of F163).

Rows are topics, columns are the values of up to three attributes, and each
cell compares one group with the rest of its topic (gap mode), or, on the
"Where it falls short" lens, how often a group hits the problem against
everyone else (ratio mode). Only the attributes, columns and topics with a
clearly worse cell are kept; the other topics come back marked ``quiet``.

explore-2's ``hurt.py`` calls ``grid_for`` and puts the result in
``extra.grid``. Live only (D6). One read of the facts and one of the
assignments; all bucketing and cell maths run here, in Python. No ClickHouse,
no model.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

from tracer.services.topics.explore.trends import (
    SHORT,
    canon,
    live_id,
    row_lens,
    shown_topics,
    stable_sample,
    topic_config,
    topic_index,
    unit_label,
    unit_of,
)

MAX_FACTS = 60_000
TOP_VALUES = 10
OTHER = "__other__"
UNSET = "__unset__"
QUARTERS = ("q1", "q2", "q3", "q4")
QUARTER_LABELS = {"q1": "Lowest", "q2": "Low-mid", "q3": "High-mid", "q4": "Highest"}
RATIO_CLEAR = 1.5
SEV_GAP_SPAN = 0.30
SEV_RATIO_SPAN = 2.5
ALL_LOW_POINTS = 0.10
DEFAULT_MEASURE = "resolution_rate"

# Measures this grid can score per fact, and whether higher is better.
RATE_MEASURES = {
    "resolution_rate": ("Resolution rate", True),
    "escalation_rate": ("Escalation rate", False),
    "unresolved_rate": ("Unresolved rate", False),
    "ended_badly": ("Ended badly", False),
    "error_share": ("Error share", False),
}
SYSTEM_KEYS = (
    "model",
    "provider",
    "prompt_version",
    "service_version",
    "environment",
    "user_id",
    "tool_name",
)
KEY_LABELS = {
    "model": "Model",
    "provider": "Provider",
    "prompt_version": "Prompt version",
    "service_version": "Version",
    "environment": "Environment",
    "user_id": "User",
    "tool_name": "Tool",
}
# System dims an Observe list can filter on; the others have no column, so a
# click on them opens the topic's units without a value filter.
FILTERABLE_SYSTEM = {"model", "provider", "user_id"}
COL_TYPES = {
    "system": "SYSTEM_METRIC",
    "attribute": "SPAN_ATTRIBUTE",
    "annotation": "ANNOTATION",
    "eval": "EVAL_METRIC",
}


def _split_rules() -> tuple[int, float]:
    """The Split view's rule, so the grid and Split call the same cells
    worse: (MIN_CELL, WORSE_POINTS)."""
    try:
        from tracer.services.topics import split
    except ImportError:
        return 30, 0.08
    return int(getattr(split, "MIN_CELL", 30)), float(
        getattr(split, "WORSE_POINTS", 0.08)
    )


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, value))


def humanize(text: str) -> str:
    text = str(text).replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:] if text else text


def key_label(key: str) -> str:
    """ "Prompt version", "Plan tier" (metadata.plan_tier), "<name>" for an
    annotation."""
    if key in KEY_LABELS:
        return KEY_LABELS[key]
    if key.startswith("annotation."):
        return key[len("annotation.") :] or key
    return humanize(key.rsplit(".", 1)[-1])


def prop_of(attribute: Any) -> dict:
    """An attribute as the E14 property {key, type, value_type, label};
    accepts a property dict or a bare key."""
    if isinstance(attribute, dict):
        key = str(attribute.get("key") or "")
        kind = attribute.get("type")
        value_type = attribute.get("value_type")
        label = attribute.get("label")
    else:
        key, kind, value_type, label = str(attribute or ""), None, None, None
    if key.startswith("eval:"):
        key, kind = key[len("eval:") :], "eval"
    if kind not in COL_TYPES:
        if key in SYSTEM_KEYS:
            kind = "system"
        elif key.startswith("annotation."):
            kind = "annotation"
        else:
            kind = "attribute"
    return {
        "key": key,
        "type": kind,
        "value_type": value_type
        if value_type in ("string", "number", "bool")
        else None,
        "label": str(label) if label else key_label(key),
    }


def measure_of(measure_id: str | None) -> str:
    """The measure the grid scores: a per-fact rate, else resolution rate
    (explore.js:1058: behaviour signals, cost and latency fall back)."""
    measure_id = str(measure_id or "")
    if measure_id in RATE_MEASURES:
        return measure_id
    if measure_id.startswith("eval:") and len(measure_id) > 5:
        return measure_id
    if measure_id.startswith("attr:") and len(measure_id) > 5:
        return measure_id
    return DEFAULT_MEASURE


def _local_higher_is_better(measure_id: str) -> bool:
    if measure_id in RATE_MEASURES:
        return RATE_MEASURES[measure_id][1]
    return True


def higher_is_better(measure_id: str) -> bool:
    """overview-1's measure catalogue decides; this module's map when that
    module is absent or does not know the id."""
    try:
        from tracer.services.topics import measures

        return bool(measures.higher_is_better(measure_id))
    except (ImportError, AttributeError, KeyError, ValueError):
        return _local_higher_is_better(measure_id)


def _project_word(measure_id: str, units: dict | None) -> str | None:
    """The project's own name for a measure ("Task completed" on runs,
    "Call resolved" on calls; measures.UNIT_WORDS), or None."""
    try:
        from tracer.services.topics import measures
    except ImportError:
        return None
    one = str((units or {}).get("one") or "")
    words = getattr(measures, "UNIT_WORDS", {}).get(one) or {}
    label = (words.get(measure_id) or {}).get("label")
    return str(label) if label else None


def measure_label(measure_id: str, units: dict | None = None) -> str:
    if measure_id in RATE_MEASURES:
        return _project_word(measure_id, units) or RATE_MEASURES[measure_id][0]
    if measure_id.startswith("eval:"):
        return "Eval"
    return key_label(measure_id[len("attr:") :])


def hit_of(measure_id: str, outcome: object, metrics, evals, attrs) -> bool | None:
    """Whether the fact counts for the measure (resolved, escalated, …), or
    None when the fact is not scored for it (no eval result, no bool)."""
    outcome = str(outcome or "")
    if measure_id == "resolution_rate":
        return outcome == "resolved"
    if measure_id == "escalation_rate":
        return outcome == "escalated"
    if measure_id == "unresolved_rate":
        return outcome in ("unresolved", "abandoned")
    if measure_id == "ended_badly":
        return outcome not in ("resolved", "unclear")
    if measure_id == "error_share":
        try:
            return float((metrics or {}).get("error_count") or 0) > 0
        except (TypeError, ValueError):
            return False
    if measure_id.startswith("eval:"):
        entry = (evals or {}).get(measure_id[len("eval:") :])
        passed = entry.get("passed") if isinstance(entry, dict) else None
        return passed if isinstance(passed, bool) else None
    if measure_id.startswith("attr:"):
        value = (attrs or {}).get(measure_id[len("attr:") :])
        return value if isinstance(value, bool) else None
    return None


def raw_value(prop: dict, attrs, evals):
    """The fact's value for an attribute: its attrs entry, or for an eval
    attribute the result's label, pass or score."""
    if prop["type"] == "eval":
        entry = (evals or {}).get(prop["key"])
        if not isinstance(entry, dict):
            return None
        for field in ("label", "passed", "score"):
            if entry.get(field) is not None and entry.get(field) != "":
                return entry[field]
        return None
    value = (attrs or {}).get(prop["key"])
    return None if value == "" else value


def value_kind(values, declared: str | None = None) -> str:
    """number | bool | string, from the declared type or the values seen."""
    if declared in ("number", "bool", "string"):
        return declared
    seen: Counter[str] = Counter()
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool):
            seen["bool"] += 1
        elif isinstance(value, int | float):
            seen["number"] += 1
        else:
            seen["string"] += 1
    return seen.most_common(1)[0][0] if seen else "string"


def as_number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def enum_key(value) -> str | None:
    """A string or bool value as a column key ("true"/"false" for bools)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def enum_label(v: str, kind: str) -> str:
    if v == OTHER:
        return "Other"
    if v == UNSET:
        return "Not set"
    if kind == "bool":
        return "Yes" if v == "true" else "No"
    return v


def quartile_cuts(numbers: list[float]) -> tuple[float, float, float] | None:
    """The 25th, 50th and 75th percentiles (linear), or None without data."""
    data = sorted(numbers)
    if not data:
        return None

    def at(q):
        pos = q * (len(data) - 1)
        lo = math.floor(pos)
        hi = min(lo + 1, len(data) - 1)
        return data[lo] + (data[hi] - data[lo]) * (pos - lo)

    return at(0.25), at(0.5), at(0.75)


def bucketize(value, kind: str, *, top: set[str] | None = None, cuts=None) -> str:
    """The column a value falls in: a top value, Other or Not set for
    strings and bools; q1..q4 against the cut points for numbers."""
    if kind == "number":
        number = as_number(value)
        if number is None or cuts is None:
            return UNSET
        if number <= cuts[0]:
            return "q1"
        if number <= cuts[1]:
            return "q2"
        if number <= cuts[2]:
            return "q3"
        return "q4"
    key = enum_key(value)
    if key is None:
        return UNSET
    return key if top is None or key in top else OTHER


def cells_gap(
    *,
    n: int,
    hits: int,
    topic_n: int,
    topic_hits: int,
    hib: bool,
    folded: bool,
    min_cell: int,
    worse_points: float,
) -> dict:
    """One gap-mode cell: the group against the rest of its topic."""
    value = hits / n if n else None
    rest_n = topic_n - n
    rest = (topic_hits - hits) / rest_n if rest_n > 0 else None
    gap = None
    if value is not None and rest is not None:
        gap = (rest - value) if hib else (value - rest)
    too_few = n < min_cell
    worse = (not too_few) and not folded and gap is not None and gap >= worse_points
    return {
        "value": value,
        "ratio": None,
        "worse": worse,
        "too_few": too_few,
        "sessions": n,
        "rest": rest,
        "gap": gap,
        "group_total": None,
        "rest_rate": None,
        "extra": n * gap if gap is not None else 0.0,
        "sev": _clamp((gap - worse_points) / SEV_GAP_SPAN)
        if worse and gap is not None
        else None,
    }


def cells_ratio(
    *, n: int, group_total: int, topic_n: int, all_n: int, folded: bool, min_cell: int
) -> dict:
    """One ratio-mode cell: how often this group hits the problem (n of the
    group's T units) against everyone else."""
    rate = n / group_total if group_total else None
    rest_den = all_n - group_total
    rest_rate = (topic_n - n) / rest_den if rest_den > 0 else None
    ratio = None
    if rate is not None and rest_rate:
        ratio = rate / rest_rate
    too_few = n < min_cell
    worse = (not too_few) and not folded and ratio is not None and ratio >= RATIO_CLEAR
    return {
        "value": rate,
        "ratio": ratio,
        "worse": worse,
        "too_few": too_few,
        "sessions": n,
        "rest": None,
        "gap": None,
        "group_total": group_total,
        "rest_rate": rest_rate,
        "extra": (n - group_total * topic_n / all_n) if all_n else 0.0,
        "sev": _clamp((ratio - RATIO_CLEAR) / SEV_RATIO_SPAN)
        if worse and ratio is not None
        else None,
    }


def wire_filter(prop: dict, v: str, kind: str, cell_range: dict | None) -> dict | None:
    """The Observe wire filter for one column value (None for Other, and for
    keys no Observe list can filter on)."""
    if v == OTHER:
        return None
    category = prop["type"]
    if category == "system" and prop["key"] not in FILTERABLE_SYSTEM:
        return None
    column_id = prop["key"]
    if category == "annotation" and column_id.startswith("annotation."):
        column_id = column_id[len("annotation.") :]
    config: dict[str, Any] = {"col_type": COL_TYPES[category]}
    if v == UNSET:
        config.update(filter_type="text", filter_op="is_null", filter_value=None)
    elif kind == "number":
        lo = (cell_range or {}).get("lo")
        hi = (cell_range or {}).get("hi")
        if lo is None or hi is None:
            return None
        config.update(filter_type="number", filter_op="between", filter_value=[lo, hi])
    elif kind == "bool":
        config.update(
            filter_type="boolean", filter_op="equals", filter_value=v == "true"
        )
    else:
        config.update(filter_type="text", filter_op="in", filter_value=[v])
    return {
        "column_id": column_id,
        "display_name": prop["label"],
        "filter_config": config,
    }


def _attribute_grid(prop, facts, topics, *, mode, hib, min_cell, worse_points):
    """Columns and per-topic cells for one attribute.

    facts: [{"topic_id", "hit", "values": {key: raw}}]; topics: [{topic_id}].
    Returns {"prop", "kind", "columns": [...], "cells": {topic_id: [cell]}}.
    """
    key = prop["key"]
    raw = [f["values"].get(key) for f in facts]
    kind = value_kind(raw, prop.get("value_type"))
    by_topic: dict[str, list[dict]] = {}
    for fact in facts:
        if fact["topic_id"] is not None:
            by_topic.setdefault(fact["topic_id"], []).append(fact)

    if kind == "number":
        numbers = [x for x in (as_number(v) for v in raw) if x is not None]
        project_cuts = quartile_cuts(numbers)
        vs = list(QUARTERS) + (
            [UNSET] if any(as_number(v) is None for v in raw) else []
        )
        top = None
    else:
        counts = Counter(k for k in (enum_key(v) for v in raw) if k is not None)
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        top = {k for k, _ in ranked[:TOP_VALUES]}
        vs = [k for k, _ in ranked[:TOP_VALUES]]
        if len(ranked) > TOP_VALUES:
            vs.append(OTHER)
        if any(enum_key(v) is None for v in raw):
            vs.append(UNSET)
        project_cuts = None

    columns = [
        {
            "key": key,
            "v": v,
            "label": QUARTER_LABELS.get(v)
            if kind == "number" and v in QUARTER_LABELS
            else enum_label(v, kind),
            "key_label": prop["label"],
            "range": kind == "number",
            "is_other": v == OTHER,
            "is_unset": v == UNSET,
        }
        for v in vs
    ]

    # Group sizes over every fact (ratio mode's T), on project-wide cuts, and
    # each project-wide quarter's range.
    group_totals: Counter = Counter()
    project_ranges: dict[str, dict] = {}
    for value in raw:
        v = bucketize(value, kind, top=top, cuts=project_cuts)
        group_totals[v] += 1
        number = as_number(value) if kind == "number" else None
        if number is not None:
            span = project_ranges.setdefault(v, {"lo": number, "hi": number})
            span["lo"], span["hi"] = min(span["lo"], number), max(span["hi"], number)
    all_n = len(facts)
    cells: dict[str, list[dict]] = {}
    for topic in topics:
        tid = topic["topic_id"]
        members = by_topic.get(tid, [])
        if kind == "number" and mode == "gap":
            cuts = quartile_cuts(
                [
                    x
                    for x in (as_number(m["values"].get(key)) for m in members)
                    if x is not None
                ]
            )
        else:
            cuts = project_cuts
        scored = [m for m in members if m["hit"] is not None]
        topic_n = len(scored) if mode == "gap" else len(members)
        topic_hits = sum(1 for m in scored if m["hit"])
        groups: dict[str, list[dict]] = {}
        for m in members:
            groups.setdefault(
                bucketize(m["values"].get(key), kind, top=top, cuts=cuts), []
            ).append(m)
        row = []
        for column in columns:
            v = column["v"]
            group = groups.get(v, [])
            folded = v in (OTHER, UNSET)
            if mode == "gap":
                in_scored = [m for m in group if m["hit"] is not None]
                cell = cells_gap(
                    n=len(in_scored),
                    hits=sum(1 for m in in_scored if m["hit"]),
                    topic_n=topic_n,
                    topic_hits=topic_hits,
                    hib=hib,
                    folded=folded,
                    min_cell=min_cell,
                    worse_points=worse_points,
                )
            else:
                cell = cells_ratio(
                    n=len(group),
                    group_total=group_totals.get(v, 0),
                    topic_n=topic_n,
                    all_n=all_n,
                    folded=folded,
                    min_cell=min_cell,
                )
            cell_range = None
            if kind == "number" and v in QUARTERS:
                if mode == "gap":
                    nums = [
                        x
                        for x in (as_number(m["values"].get(key)) for m in group)
                        if x is not None
                    ]
                    if nums:
                        cell_range = {"lo": min(nums), "hi": max(nums)}
                elif v in project_ranges:
                    cell_range = dict(project_ranges[v])
            cell["v"] = v
            cell["range"] = cell_range
            cell["filter"] = wire_filter(prop, v, kind, cell_range)
            row.append(cell)
        cells[tid] = row
    return {"prop": prop, "kind": kind, "columns": columns, "cells": cells}


def prune(attr_grids, topics, *, mode, max_attributes, max_columns):
    """Keeps the attributes with a worse cell (best score first, at most
    ``max_attributes`` and within ``max_columns``; the first always stays),
    their columns with a worse cell, and marks the topics without one quiet.
    Returns (kept [(grid, column indexes)], rows)."""

    def score(grid):
        best = None
        for row in grid["cells"].values():
            for cell in row:
                if not cell["worse"]:
                    continue
                s = (
                    cell["extra"]
                    if mode == "ratio"
                    else cell["gap"] * math.sqrt(cell["sessions"])
                )
                best = s if best is None else max(best, s)
        return best

    scored = [(score(g), i, g) for i, g in enumerate(attr_grids)]
    scored = [s for s in scored if s[0] is not None]
    scored.sort(key=lambda s: (-s[0], s[1]))
    kept: list[tuple[dict, list[int]]] = []
    used = 0
    for _, _, grid in scored:
        if len(kept) >= max_attributes:
            break
        idx = [
            j
            for j in range(len(grid["columns"]))
            if any(row[j]["worse"] for row in grid["cells"].values())
        ]
        if kept and used + len(idx) > max_columns:
            continue
        kept.append((grid, idx))
        used += len(idx)

    rows = []
    for topic in topics:
        tid = topic["topic_id"]
        cells = [grid["cells"][tid][j] for grid, idx in kept for j in idx]
        rows.append(
            {**topic, "quiet": not any(c["worse"] for c in cells), "cells": cells}
        )
    return kept, rows


def build_grid(
    facts: list[dict],
    topics: list[dict],
    attributes: list,
    *,
    mode: str,
    measure_id: str,
    hib: bool,
    units: dict,
    sampled: bool = False,
    max_attributes: int = 3,
    max_columns: int = 18,
) -> dict:
    """The grid from in-memory facts. ``facts`` = [{"topic_id" (live id or
    None), "hit" (bool|None), "values": {key: raw}}]; ``topics`` = [{topic_id,
    name}] in the order to draw. Pure."""
    min_cell, worse_points = _split_rules()
    props = []
    seen = set()
    for attribute in attributes or []:
        prop = prop_of(attribute)
        if prop["key"] and prop["key"] not in seen:
            seen.add(prop["key"])
            props.append(prop)
    all_n = len(facts)
    scored_all = [f for f in facts if f["hit"] is not None]
    project_value = (
        sum(1 for f in scored_all if f["hit"]) / len(scored_all) if scored_all else None
    )
    members: dict[str, list[dict]] = {}
    for fact in facts:
        if fact["topic_id"] is not None:
            members.setdefault(fact["topic_id"], []).append(fact)
    base_rows = []
    for topic in topics:
        mine = members.get(topic["topic_id"], [])
        if mode == "ratio":
            value = len(mine) / all_n if all_n else None
            low = False
        else:
            scored = [m for m in mine if m["hit"] is not None]
            value = sum(1 for m in scored if m["hit"]) / len(scored) if scored else None
            low = (
                value is not None
                and project_value is not None
                and (
                    project_value - value >= ALL_LOW_POINTS
                    if hib
                    else value - project_value >= ALL_LOW_POINTS
                )
            )
        base_rows.append(
            {
                "topic_id": topic["topic_id"],
                "name": topic.get("name") or "",
                "sessions": len(mine),
                "all": value,
                "all_low": low,
            }
        )
    grids = [
        _attribute_grid(
            prop,
            facts,
            base_rows,
            mode=mode,
            hib=hib,
            min_cell=min_cell,
            worse_points=worse_points,
        )
        for prop in props
    ]
    kept, rows = prune(
        grids,
        base_rows,
        mode=mode,
        max_attributes=max_attributes,
        max_columns=max_columns,
    )
    columns = [grid["columns"][j] for grid, idx in kept for j in idx]
    return {
        "mode": mode,
        "measure": {
            "id": measure_id,
            "label": measure_label(measure_id, units),
            "unit": "pct",
            "higher_is_better": hib,
        },
        "project_value": project_value,
        "unit_label": units,
        "attributes": [
            {
                "key": grid["prop"]["key"],
                "label": grid["prop"]["label"],
                "type": grid["prop"]["type"],
                "kind": "buckets" if grid["kind"] == "number" else "enum",
            }
            for grid, _ in kept
        ],
        "columns": columns,
        "rows": rows,
        "quiet_count": sum(1 for r in rows if r["quiet"]),
        "sampled": sampled,
        "min_cell": min_cell,
        "worse_points": worse_points,
    }


_ENTRY_SOURCES = ("attrs", "metrics", "evals")


def _entry_reads(measure: str, props: list[dict]) -> dict:
    """``{alias: KeyTransform}`` for each stored entry ``hit_of`` and
    ``raw_value`` read: a prop's attribute or eval result, the measure's eval
    result or attribute, and the error count."""
    from django.db.models.fields.json import KeyTransform

    wanted: list[tuple[str, str]] = []
    for prop in props:
        wanted.append(("evals" if prop["type"] == "eval" else "attrs", prop["key"]))
    if measure == "error_share":
        wanted.append(("metrics", "error_count"))
    elif measure.startswith("eval:"):
        wanted.append(("evals", measure[len("eval:") :]))
    elif measure.startswith("attr:"):
        wanted.append(("attrs", measure[len("attr:") :]))
    return {
        f"entry{index}": (source, key, KeyTransform(key, source))
        for index, (source, key) in enumerate(dict.fromkeys(wanted))
    }


def _entries(row: dict, reads: dict) -> tuple[dict, dict, dict]:
    """The (attrs, metrics, evals) a fact's row gives, holding the entries
    read: what ``hit_of`` and ``raw_value`` look up in the whole columns."""
    found: dict[str, dict] = {source: {} for source in _ENTRY_SOURCES}
    for alias, (source, key, _expr) in reads.items():
        value = row.get(alias)
        if value is not None:
            found[source][key] = value
    return found["attrs"], found["metrics"], found["evals"]


def grid_for(
    project,
    *,
    lens,
    window,
    unit_ids,
    attributes,
    measure_id: str = DEFAULT_MEASURE,
    topic_ids: list[str] | None = None,
    max_attributes: int = 3,
    max_columns: int = 18,
) -> dict:
    """E19 hurt ``extra.grid``. The contract's keywords come first; the rest
    are optional, so ``grid_for(project, lens=, window=, unit_ids=,
    attributes=)`` works as is."""
    from tracer.services.topics import store

    rl = row_lens(lens)
    mode = "ratio" if rl == SHORT else "gap"
    measure = measure_of(measure_id)
    hib = higher_is_better(measure)
    config = topic_config(project)
    props = [prop_of(a) for a in (attributes or [])]
    props = [p for p in props if p["key"]]

    index = topic_index(project, rl)
    shown = {
        tid: row
        for tid, row in shown_topics(index).items()
        if not row.get("expected_handoff")
    }
    if topic_ids:
        wanted = {live_id(index, t) or str(t) for t in topic_ids}
        shown = {tid: row for tid, row in shown.items() if tid in wanted}

    topic_of: dict[str, str] = {}
    pairs = store.assignments(
        project, rl, window=window, unit_ids=unit_ids, include_other=False
    ).values_list("fact_id", "topic_id")
    for fact_id, topic_id in pairs.iterator(chunk_size=5000):
        tid = live_id(index, topic_id)
        if tid in shown:
            topic_of[str(fact_id)] = tid

    qs = store.facts(project, unit=unit_of(config), window=window, unit_ids=unit_ids)
    total = qs.count()
    keep = MAX_FACTS / total if total > MAX_FACTS else 1.0
    facts: list[dict] = []
    # Only the entries the measure and the attributes read, not each fact's
    # whole attributes, metrics and evals: the same values, a fraction of
    # the rows to read and decode.
    reads = _entry_reads(measure, props)
    rows = qs.values(
        "id",
        "unit_id",
        "outcome",
        **{alias: spec[2] for alias, spec in reads.items()},
    )
    for row in rows.iterator(chunk_size=5000):
        if keep < 1 and not stable_sample(canon(row["unit_id"]), keep):
            continue
        attrs, metrics, evals = _entries(row, reads)
        facts.append(
            {
                "topic_id": topic_of.get(str(row["id"])),
                "hit": hit_of(measure, row["outcome"], metrics, evals, attrs),
                "values": {p["key"]: raw_value(p, attrs, evals) for p in props},
            }
        )

    sizes = Counter(f["topic_id"] for f in facts if f["topic_id"] is not None)
    topics = sorted(
        (
            {"topic_id": tid, "name": row["name"]}
            for tid, row in shown.items()
            if sizes.get(tid)
        ),
        key=lambda t: (-sizes[t["topic_id"]], t["name"].lower()),
    )
    return build_grid(
        facts,
        topics,
        props,
        mode=mode,
        measure_id=measure,
        hib=hib,
        units=unit_label(project, config),
        sampled=keep < 1,
        max_attributes=max_attributes,
        max_columns=max_columns,
    )

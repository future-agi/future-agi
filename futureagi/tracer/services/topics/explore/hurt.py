"""Explore view ``hurt`` (E19, F159-F161, F163): who is hit hardest.

Every checked attribute at once: for each topic and attribute, the group
(one value of the attribute) that does worst against the rest of its topic,
ranked by the gap. The gaps come from ``split`` (the units read once for
every attribute, ``split.read_batch``), so they equal Split view's. On the
falls-short grouping a group is ranked by how many times as often it hits
the problem as everyone else (``ratio``, F163).

Live Topics only (D6): on a report sample this answers
``state: "bridge_unavailable"`` and the card hides.

The checked attributes are, in order: the Split by attribute when one is set
(the card locks to it, F161), else the attributes the user picked
(``params["attributes"]``, F160), else the default set (fields with 12 values
or fewer and number fields, without evals, annotations, results such as
Status, user ids and fields that repeat another one).

The landing's default read (live, Past 7D, no filters, no topic, the default
attributes) is worked out ahead by the topic sweep and served from
``hurt_snapshot`` when the exact cache misses.
"""

from __future__ import annotations

import inspect
import math
import re
import time
from collections import Counter
from typing import cast

import structlog
from django.core.cache import cache
from django.db import connections
from django.db.models import CharField, F, Func
from django.db.models.fields.json import HasKey, KeyTextTransform, KeyTransform

from tracer.models.topics import Topic
from tracer.services.topics import freshness, measures, split, stats, store
from tracer.services.topics.change_dimensions import LINKED_ID_KEYS
from tracer.services.topics.explore import data_stamp, hurt_snapshot
from tracer.services.topics.explore.moved import (
    BRIDGE,
    OFF_NOTE,
    OFF_STATES,
    SHORT,
    cache_key,
    default_measure,
    envelope,
    humanise,
    lens_name,
    load_config,
    measure_meta,
    rows_lens,
)
from tracer.services.topics.split import MIN_CELL, WORSE_POINTS
from tracer.utils.skill_files_read import (
    nonspan_attributes,
    reserved_value_key,
    stored_attribute_value,
)

logger = structlog.get_logger(__name__)

TITLE = "Who is hit hardest"
CACHE_S = 120
# An answer cut short by the time budget is kept briefly, so the next open
# checks every attribute again instead of showing the partial one for long.
PARTIAL_CACHE_S = 15
# Benjamini-Hochberg q below this keeps a gap.
Q = 0.1
# Falls-short: called out from 1.5x as often; ranked above 1.05x.
RATIO_CLEAR = 1.5
RATIO_MIN = 1.05
# The smallest gap on a rate a row is listed for (explore.js gapPts >= 5).
MIN_GAP_POINTS = 0.05
DEFAULT_MAX = 16
CHECK_MAX = 24
# Seconds of split work, after the units are read, before the view answers
# with what it has.
BUDGET_S = 10
TOP = 10
SAMPLE = 2000
DISTINCT_CAP = 1000
DEFAULT_DISTINCT = 12
MIN_COVERAGE = 0.05
GRID_ATTRIBUTES = 3

SYSTEM_KEYS = (
    "prompt_version",
    "model",
    "service_version",
    "environment",
    "tool_name",
    "provider",
    "user_id",
)
SYSTEM_LABELS = {
    "prompt_version": "Prompt version",
    "model": "Model",
    "service_version": "Version",
    "environment": "Environment",
    "tool_name": "Tool",
    "provider": "Provider",
    "user_id": "User",
}
# Results, not groups: one row each at most, and never in the default set.
OUTCOME_LIKE = {"status", "error", "is_error", "error_count", "outcome"}
# A field that gives the same groups as another one.
MIRRORS = {"provider": "model"}
COL_TYPE = {
    "system": "SYSTEM_METRIC",
    "attribute": "SPAN_ATTRIBUTE",
    "annotation": "ANNOTATION",
    "eval": "EVAL_METRIC",
}
# A group as people say it (explore.js:924-943).
FRIENDLY_V = {
    "gen_ai.guardrail.result": {
        "flagged": "Guardrail flagged",
        "pass": "Guardrail passed",
    },
    "gen_ai.tool.name": {"handoff_to_human": "Handed to human"},
}
FRIENDLY_SUFFIX = {
    "plan_tier": " plan",
    "org_plan": " plan",
    "channel": " channel",
    "customer_tier": " customer",
    "repo_size": " repo",
    "agent_mode": " mode",
    "branch_kind": " branch",
}

WEAK_NOTE = "No group is clearly worse than the rest this week."
NONE_TEXT = "No group clearly worse this week"
SHORT_SCOPE = "Where AI falls short · How often it happens"
ANNOTATION = "annotation."
EVAL = "eval:"


# --------------------------------------------------------------------------
# Attributes
# --------------------------------------------------------------------------


def outcome_like(key: str) -> bool:
    key = str(key or "").lower()
    return (
        key in OUTCOME_LIKE
        or key.endswith(".status")
        or key.split(".")[-1] in OUTCOME_LIKE
    )


def label_for(key: str) -> str:
    """A field's name: the product's name for a system field (Prompt
    version), else the last dotted part of the key, humanised, so
    metadata.plan_tier reads Plan tier."""
    if key in SYSTEM_LABELS:
        return SYSTEM_LABELS[key]
    if key.startswith(ANNOTATION):
        return humanise(key[len(ANNOTATION) :])
    return humanise(key.split(".")[-1])


def _type_of(value) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    return "string"


def vkey(value) -> str | None:
    """A group value as one comparable string ("true" for True)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def catalog_from_sample(sample, eval_items=()) -> list[dict]:
    """The attributes the newest facts carry, with their kind of value,
    number of distinct values (up to 1,000) and coverage; then the project's
    evals. System fields come first, then by coverage."""
    seen: dict = {}
    n = 0
    for attrs in sample:
        if not isinstance(attrs, dict):
            continue
        n += 1
        for key, value in attrs.items():
            if value is None or value == "" or key in LINKED_ID_KEYS:
                continue
            entry = seen.setdefault(
                key, {"types": Counter(), "values": set(), "count": 0}
            )
            entry["count"] += 1
            entry["types"][_type_of(value)] += 1
            if len(entry["values"]) <= DISTINCT_CAP:
                entry["values"].add(vkey(value))
    catalog = []
    for key, entry in seen.items():
        if key in SYSTEM_KEYS:
            category = "system"
        elif key.startswith(ANNOTATION):
            category = "annotation"
        else:
            category = "attribute"
        catalog.append(
            {
                "key": key,
                "label": label_for(key),
                "category": category,
                "value_type": entry["types"].most_common(1)[0][0],
                "distinct": min(len(entry["values"]), DISTINCT_CAP),
                "coverage": round(entry["count"] / n, 4) if n else 0.0,
            }
        )
    catalog.sort(
        key=lambda c: (
            0 if c["category"] == "system" else 1,
            SYSTEM_KEYS.index(c["key"]) if c["category"] == "system" else 0,
            -c["coverage"],
            c["key"],
        )
    )
    for item in eval_items or []:
        if not item.get("id"):
            continue
        label = re.sub(r"^Eval\s*·\s*", "", str(item.get("label") or "Eval"))
        catalog.append(
            {
                "key": item["id"],
                "label": label,
                "category": "eval",
                "value_type": "bool",
                "distinct": 2,
                "coverage": None,
            }
        )
    return catalog


def _reserved_prop(prop: dict) -> bool:
    """Whether a property's values are stored under a key whose values are
    never read back (skill file-read evidence and its containers). Only a
    property read from the span attributes under its key can be: an eval is
    read from the fact's evals and an annotation from its own
    ``annotation.`` keys (split's ``_read_spec``), so neither is refused
    here."""
    key = str(prop.get("key") or "")
    kind = str(prop.get("type") or "attribute").lower()
    return kind not in ("eval", "annotation") and reserved_value_key(key)


def default_keys(catalog: list[dict]) -> list[str]:
    """Fields with 12 values or fewer and number fields, seen on 5% or more
    of the sample; never evals, annotations, results, user ids, a field that
    repeats another (explore.js:857, tip :1048) or a key whose values are
    never read back (``reserved_value_key``)."""
    present = {c["key"] for c in catalog}
    keep = []
    for c in catalog:
        key = c["key"]
        if c["category"] not in ("system", "attribute"):
            continue
        if key == "user_id" or outcome_like(key) or reserved_value_key(key):
            continue
        if MIRRORS.get(key) in present:
            continue
        if (
            c.get("value_type") != "number"
            and (c.get("distinct") or 0) > DEFAULT_DISTINCT
        ):
            continue
        if (c.get("coverage") or 0) < MIN_COVERAGE:
            continue
        keep.append(c)
    keep.sort(
        key=lambda c: (
            0 if c["key"] in SYSTEM_KEYS else 1,
            SYSTEM_KEYS.index(c["key"]) if c["key"] in SYSTEM_KEYS else 0,
            -(c.get("coverage") or 0),
            c["key"],
        )
    )
    return [c["key"] for c in keep][:DEFAULT_MAX]


def prop_for(key: str, catalog_by: dict) -> dict:
    """The E14 property for a catalog key."""
    entry = catalog_by.get(key) or {}
    label = entry.get("label") or label_for(key)
    value_type = entry.get("value_type") or "string"
    if key.startswith(EVAL):
        return {
            "key": key[len(EVAL) :],
            "type": "eval",
            "value_type": value_type,
            "label": label,
        }
    if key.startswith(ANNOTATION):
        kind = "annotation"
    elif key in SYSTEM_KEYS:
        kind = "system"
    else:
        kind = "attribute"
    return {"key": key, "type": kind, "value_type": value_type, "label": label}


def catalog_key(prop: dict) -> str:
    return f"{EVAL}{prop['key']}" if prop.get("type") == "eval" else prop["key"]


def split_prop(raw, catalog_by: dict) -> dict | None:
    """The Split by property (E14 shape) with its type and label filled."""
    if not isinstance(raw, dict) or not raw.get("key"):
        return None
    key = str(raw["key"])
    ckey = f"{EVAL}{key}" if raw.get("type") == "eval" else key
    base = prop_for(ckey, catalog_by)
    # The catalog's name wins: a split picked from Suggested may carry the
    # raw key as its label ("language"), the list names it "Language".
    known = (catalog_by.get(ckey) or {}).get("label")
    return {
        "key": key,
        "type": raw.get("type") or base["type"],
        "value_type": raw.get("value_type") or base["value_type"],
        "label": known or raw.get("label") or base["label"],
    }


# --------------------------------------------------------------------------
# Words and filters
# --------------------------------------------------------------------------


def _text(value) -> str:
    return vkey(value) or ""


# Values whose case is not a capital first letter.
DISPLAY_V = {"ios": "iOS", "macos": "macOS", "ipados": "iPadOS"}


def _display(text: str) -> str:
    """A stored value as people write it: its own case when it has a
    capital past the first letter ("iOS"), a known spelling, else with a
    capital first letter ("Business")."""
    if text.lower() in DISPLAY_V:
        return DISPLAY_V[text.lower()]
    if any(c.isupper() for c in text[1:]):
        return text.replace("_", " ").strip()
    return humanise(text)


def friendly(prop: dict, v, label: str, unset: bool = False) -> str:
    """A group as people say it: "Prompt v2.4", "Business plan", "Guardrail
    flagged", "Tool: refund lookup" (explore.js:930-943)."""
    if unset:
        return f"{label}: not set"
    key = str(prop.get("key") or "")
    text = _text(v)
    if text in (FRIENDLY_V.get(key) or {}):
        return FRIENDLY_V[key][text]
    last = key.split(".")[-1]
    if last in FRIENDLY_SUFFIX:
        return _display(text) + FRIENDLY_SUFFIX[last]
    if "prompt" in label.lower() and re.match(r"^v?\d", text):
        return f"Prompt {text}"
    if text and text[0] in "<>≤≥":
        return f"{label} {text}"
    if text.lower() in ("true", "false"):
        return label if text.lower() == "true" else f"{label}: no"
    if last == "tool_name" or key == "gen_ai.tool.name":
        return f"Tool: {text.replace('_', ' ')}"
    return f"{label}: {text}"


def kv_text(label: str, v) -> str:
    text = _text(v)
    return f"{label} {text}" if text and text[0] in "<>≤≥" else f"{label} = {text}"


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def wire_filter(prop: dict, v, cut: dict | None = None, unset: bool = False) -> dict:
    """The Observe filter for one group, in the wire shape the Sessions and
    Trace lists take (filter-contract ops)."""
    kind = prop.get("type") or "attribute"
    key = str(prop.get("key") or "")
    column = (
        key[len(ANNOTATION) :]
        if kind == "annotation" and key.startswith(ANNOTATION)
        else key
    )
    value_type = prop.get("value_type") or "string"
    config: dict = {
        "filter_type": {"number": "number", "bool": "boolean"}.get(value_type, "text"),
        "col_type": COL_TYPE.get(kind, "SPAN_ATTRIBUTE"),
    }
    if unset:
        config["filter_op"] = "is_null"
    elif cut and (cut.get("lo") is not None or cut.get("hi") is not None):
        lo, hi = cut.get("lo"), cut.get("hi")
        config["filter_type"] = "number"
        if lo is not None and hi is not None:
            config["filter_op"] = "between"
            config["filter_value"] = [lo, hi]
        elif lo is None:
            config["filter_op"] = "less_than"
            config["filter_value"] = hi
        else:
            config["filter_op"] = "greater_than_or_equal"
            config["filter_value"] = lo
    elif value_type == "bool" or isinstance(v, bool):
        config["filter_type"] = "boolean"
        config["filter_op"] = "equals"
        # Split names an eval's groups Passed and Failed.
        config["filter_value"] = (
            v if isinstance(v, bool) else _text(v).lower() in ("true", "passed")
        )
    elif value_type == "number":
        config["filter_op"] = "equals"
        config["filter_value"] = _number(v)
    else:
        config["filter_op"] = "in"
        config["filter_value"] = [_text(v)]
    return {
        "column_id": column,
        "display_name": prop.get("label") or key,
        "filter_config": config,
    }


# --------------------------------------------------------------------------
# Candidates and ranking (pure)
# --------------------------------------------------------------------------


def _public(prop: dict) -> dict:
    return {
        "key": prop["key"],
        "label": prop["label"],
        "type": prop["type"],
        "value_type": prop["value_type"],
    }


def _shown(prop: dict, v, meta: dict):
    """What a group is called: the split's own label (a bucket such as
    "< 1.2 s"), except for yes/no fields, which friendly() words itself."""
    if isinstance(v, bool) or prop.get("value_type") == "bool":
        return v
    return meta.get("label") if meta.get("label") is not None else v


def _cells(res: dict):
    """(row, cell, value entry) for every listed group of every row."""
    values = {vkey(v.get("v")): v for v in res.get("values") or []}
    for row in res.get("rows") or []:
        for cell in row.get("cells") or []:
            yield row, cell, values.get(vkey(cell.get("v"))) or {}


def want_candidates(
    res: dict, prop: dict, names: dict, *, hib: bool = True
) -> list[dict]:
    """One candidate per group with 30+ sessions that have a reading of the
    measure (``measured``) and does worse than the rest of its topic: rest =
    the mean of the topic's other groups, each weighing as many sessions as
    have one, as Split view computes it (CONTRACT.md:833)."""
    out = []
    for row, cell, meta in _cells(res):
        tid = str(row.get("topic_id"))
        if tid not in names or meta.get("is_other") or meta.get("is_unset"):
            continue
        n = cell.get("measured") or 0
        value = cell.get("value")
        if value is None or n < MIN_CELL:
            continue
        others = [
            c
            for c in row.get("cells") or []
            if c is not cell and c.get("value") is not None and c.get("measured")
        ]
        rest_n = sum(c["measured"] for c in others)
        if rest_n <= 0:
            continue
        rest = sum(c["value"] * c["measured"] for c in others) / rest_n
        mag = rest - value if hib else value - rest
        if mag <= 0:
            continue
        k1 = round(n * (1 - value)) if hib else round(n * value)
        k2 = round(rest_n * (1 - rest)) if hib else round(rest_n * rest)
        p = stats.fisher_p(k1, n, k2, rest_n)
        lo, hi = stats.wilson(round(n * value), n)
        v = cell.get("v")
        shown = _shown(prop, v, meta)
        out.append(
            {
                "topic_id": tid,
                "name": names[tid],
                "property": _public(prop),
                "v": v,
                "v_text": _text(
                    meta.get("label") if meta.get("label") is not None else v
                ),
                "v_label": friendly(prop, shown, prop["label"]),
                "sessions": cell.get("sessions") or 0,
                "measured": n,
                "topic_sessions": row.get("sessions") or 0,
                "value": value,
                "rest": rest,
                "gap": -mag,
                "ci95": [lo, hi],
                "hurt": k1,
                "about_more": round(n * mag),
                "ratio": None,
                "p": p,
                "mag": mag,
                "cut": meta.get("cut"),
                "filter": wire_filter(prop, v, meta.get("cut")),
            }
        )
    return out


def short_candidates(
    res: dict, prop: dict, names: dict, totals: dict, total: int
) -> list[dict]:
    """Falls-short (F163): how many times as often a group hits the problem
    as everyone else, (n/T) / ((count - n)/(total - T)) (explore.js:865-870).
    T is every unit in the window with that value; evals are skipped."""
    if prop.get("type") == "eval":
        return []
    out = []
    for row, cell, meta in _cells(res):
        tid = str(row.get("topic_id"))
        if tid not in names or meta.get("is_other") or meta.get("is_unset"):
            continue
        n = cell.get("sessions") or 0
        count = row.get("sessions") or 0
        if n < MIN_CELL or n >= count:
            continue
        v = cell.get("v")
        group = totals.get(vkey(v)) or 0
        if group <= 0 or total - group <= 0:
            continue
        rate = n / group
        rest = (count - n) / (total - group)
        if rest <= 0:
            continue
        ratio = rate / rest
        if ratio <= RATIO_MIN:
            continue
        p = stats.fisher_p(n, group, count - n, total - group)
        lo, hi = stats.wilson(n, group)
        shown = _shown(prop, v, meta)
        out.append(
            {
                "topic_id": tid,
                "name": names[tid],
                "property": _public(prop),
                "v": v,
                "v_text": _text(
                    meta.get("label") if meta.get("label") is not None else v
                ),
                "v_label": friendly(prop, shown, prop["label"]),
                "sessions": n,
                "topic_sessions": count,
                "group_total": group,
                "value": rate,
                "rest": rest,
                "gap": -(rate - rest),
                "ci95": [lo, hi],
                "hurt": n,
                "about_more": round(n - group * count / total),
                "ratio": round(ratio, 2),
                "p": p,
                "mag": rate - rest,
                "cut": meta.get("cut"),
                "filter": wire_filter(prop, v, meta.get("cut")),
            }
        )
    return out


def rank(
    candidates: list[dict], *, locked: bool = False, short: bool = False
) -> list[dict]:
    """BH q < 0.1; the worst group per topic and attribute; at most 2 rows
    per attribute (1 for results such as Status) unless Split by locks the
    card; the top 10. ``clear`` marks a gap Split view also calls worse."""
    if not candidates:
        return []
    qs = stats.bh([c["p"] for c in candidates])
    best: dict = {}
    for c, q in zip(candidates, qs, strict=True):
        # Locked to Split by's attribute, the card flags what Split view
        # flags (8 points, or 1.5x, on 30+ units), so the two never disagree;
        # otherwise a gap must pass the test across every group checked.
        split_rule = locked and (
            (c.get("ratio") or 0) >= RATIO_CLEAR - 1e-9
            if short
            else c["mag"] >= WORSE_POINTS - 1e-9
        )
        if not split_rule and (q is None or q >= Q):
            continue
        # A significant gap still has to be big enough to be "hit hardest":
        # 5 points on a rate, 1.5x as often on falls short, however many
        # attributes were checked.
        if short and (c.get("ratio") or 0) < RATIO_CLEAR - 1e-9:
            continue
        if not short and c["mag"] < MIN_GAP_POINTS - 1e-9:
            continue
        pair = (c["topic_id"], c["property"]["key"])
        score = c["ratio"] if short else c["mag"]
        if pair not in best or score > best[pair][0]:
            best[pair] = (score, {**c, "q": q})
    ordered = [c for _score, c in sorted(best.values(), key=lambda sc: -sc[0])]
    if not locked:
        used: Counter = Counter()
        capped = []
        for c in ordered:
            key = c["property"]["key"]
            used[key] += 1
            if used[key] <= (1 if outcome_like(key) else 2):
                capped.append(c)
        ordered = capped
    out = []
    for c in ordered[:TOP]:
        if short:
            clear = (c.get("ratio") or 0) >= RATIO_CLEAR
        else:
            clear = c["mag"] >= WORSE_POINTS - 1e-9
        item = {k: v for k, v in c.items() if k not in ("p", "mag")}
        item["clear"] = bool(clear)
        for key in ("value", "rest", "gap"):
            item[key] = round(item[key], 4)
        item["ci95"] = [round(x, 4) for x in item["ci95"]]
        out.append(item)
    return out


WEAK_ROWS = 3


def weak_rows(candidates: list[dict], *, short: bool = False) -> list[dict]:
    """When no group is clearly worse: the biggest gaps there are (at most
    WEAK_ROWS, one per topic and attribute), marked ``weak`` and never
    ``clear``, so the card draws them in neutral ink."""
    best: dict = {}
    for c in candidates:
        pair = (c["topic_id"], c["property"]["key"])
        score = (c.get("ratio") or 0) if short else c["mag"]
        if pair not in best or score > best[pair][0]:
            best[pair] = (score, c)
    out = []
    for _score, c in sorted(best.values(), key=lambda sc: -sc[0])[:WEAK_ROWS]:
        item = {k: v for k, v in c.items() if k not in ("p", "mag")}
        for key in ("value", "rest", "gap"):
            item[key] = round(item[key], 4)
        item["ci95"] = [round(x, 4) for x in item["ci95"]]
        item["clear"] = False
        item["weak"] = True
        out.append(item)
    return out


def _pct(x: float) -> str:
    return f"{math.floor(x * 100 + 0.5)}%"


def answer_for(items: list[dict], *, short: bool = False) -> dict:
    """The first clear group: "Prompt v2.4 in Refund status · 55% vs 91%"
    (short: "· 4.1x"). The topic drops out when group and topic run past
    6 words (explore.js:1143-1154)."""
    first = next((i for i in items if i.get("clear")), None)
    if first is None:
        return {"text": NONE_TEXT, "value": None, "tone": "neutral"}
    label = first["v_label"]
    if short:
        # "Said it was done but the tool failed · Prompt v2.4: 1.8x as often"
        return {
            "text": f"{first['name']} · {label}: {first['ratio']:.1f}x as often",
            "value": first["ratio"],
            "tone": "bad",
        }
    tail = f"{_pct(first['value'])} vs {_pct(first['rest'])}"
    if len(f"{label} {first['name']}".split()) > 6:
        head = label
    else:
        head = f"{label} in {first['name']}"
    return {"text": f"{head} · {tail}", "value": first["gap"], "tone": "bad"}


def cut_text(text: str, size: int) -> str:
    return text if len(text) <= size else text[: size - 1] + "…"


def grid_keys(
    items, props, candidates, results, *, locked: bool, short: bool
) -> list[str]:
    """Up to 3 attributes for the grid: those of the clear rows first, then
    by the biggest gap times sqrt(sessions); never a per-topic top 10
    (explore.js:1111-1124)."""
    if locked:
        return [props[0]["key"]] if props else []
    keys: list[str] = []
    for item in items:
        key = item["property"]["key"]
        if (
            item.get("clear")
            and key not in keys
            and item["property"].get("type") != "eval"
        ):
            keys.append(key)
    score: dict = {}
    for c in candidates:
        key = c["property"]["key"]
        value = c.get("about_more") if short else c["mag"] * math.sqrt(c["measured"])
        score[key] = max(score.get(key, 0), value or 0)
    for prop in sorted(props, key=lambda p: -score.get(p["key"], 0)):
        if len(keys) >= GRID_ATTRIBUTES:
            break
        if (
            prop["key"] in keys
            or prop.get("type") == "eval"
            or score.get(prop["key"], 0) <= 0
        ):
            continue
        res = results.get(catalog_key(prop)) or {}
        if (res.get("property") or {}).get("kind") == "topN":
            continue
        keys.append(prop["key"])
    return keys[:GRID_ATTRIBUTES]


# --------------------------------------------------------------------------
# DB reads
# --------------------------------------------------------------------------


def _unit(config) -> str:
    return getattr(config, "unit", None) or "sessions"


def load_topics(project, row_lens: str, topic_id: str | None) -> dict:
    """{topic id: name} of the lens's active top-level topics, the rows its
    list shows, without expected hand-offs (explore.js:1064). A sub-topic's
    units count under its topic, as in Split view, so a sub-topic (one of a
    hand-off topic's included) never ranks as a topic of its own. A topic
    page's read keeps the one topic it asks for."""
    qs = Topic.objects.filter(
        project=project, lens=row_lens, status="active", expected_handoff=False
    )
    if topic_id:
        qs = qs.filter(id=topic_id)
    else:
        qs = qs.filter(parent__isnull=True)
    return {str(t["id"]): t["name"] for t in qs.values("id", "name")}


def build_catalog(project, config, row_lens, window, unit_ids) -> list[dict]:
    facts = store.facts(project, unit=_unit(config), window=window, unit_ids=unit_ids)
    rows = facts.order_by("-started_at").values_list("attrs", flat=True)[:SAMPLE]
    # Each fact's attributes without skill file-read evidence.
    sample = [
        nonspan_attributes(attrs) if isinstance(attrs, dict) else attrs
        for attrs in rows
    ]
    try:
        groups = (measures.catalog(project, row_lens) or {}).get("groups") or []
    except (ValueError, LookupError):
        groups = []
    evals = next((g.get("items") or [] for g in groups if g.get("id") == "evals"), [])
    return catalog_from_sample(sample, evals)


def count_units(project, config, window, unit_ids) -> int:
    count: int = store.facts(
        project, unit=_unit(config), window=window, unit_ids=unit_ids
    ).count()
    return count


def value_counts(project, config, window, unit_ids, keys) -> tuple[dict, int]:
    """For each key, the window's units by the text stored under it (as
    ``->>`` reads it), the numbers among them and the units without the key;
    and every unit in the window. One read of the facts for every key: each
    unit is counted once per key (``value_totals`` reads these).

    Each grouped text is read as split reads it, without skill file-read
    evidence (``stored_attribute_value``): texts that read the same add up,
    and one that reads empty counts with the units without the key. A key
    whose values are never read back (``reserved_value_key``) is not read and
    has no values."""
    facts = store.facts(project, unit=_unit(config), window=window, unit_ids=unit_ids)
    keys = list(dict.fromkeys(keys))
    found: dict = {
        key: {"text": Counter(), "numbers": Counter(), "unset": 0} for key in keys
    }
    keys = [key for key in keys if not reserved_value_key(key)]
    if not keys:
        return found, facts.count()
    columns: dict = {}
    for i, key in enumerate(keys):
        columns[f"t{i}"] = KeyTextTransform(key, "attrs")
        columns[f"y{i}"] = Func(
            KeyTransform(key, "attrs"),
            function="jsonb_typeof",
            output_field=CharField(),
        )
        columns[f"h{i}"] = HasKey(F("attrs"), key)
    inner = facts.order_by().values(**columns)
    inner_sql, params = store.sql_of(inner)
    values_sql = ", ".join(
        f'({i}, u."t{i}", u."y{i}", u."h{i}")' for i in range(len(keys))
    )
    sql = (
        f"SELECT kv.i, kv.t, kv.y, kv.h, COUNT(*) FROM ({inner_sql}) AS u "
        f"CROSS JOIN LATERAL (VALUES {values_sql}) AS kv(i, t, y, h) "
        "GROUP BY 1, 2, 3, 4"
    )
    with connections[inner.db].cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    total = 0
    for i, text, kind, has, n in rows:
        key = keys[i]
        entry = found[key]
        if i == 0:
            total += n
        if not has:
            entry["unset"] += n
        if text is None:
            continue
        # One check per grouped text, never per unit.
        value = stored_attribute_value(text, key=key)
        if not value:
            entry["unset"] += n
            continue
        entry["text"][value] += n
        if kind == "number":
            # The float ::double precision reads from the same text.
            entry["numbers"][float(text)] += n
    return found, total


def value_totals(
    project, config, window, unit_ids, prop, res, counts=None
) -> tuple[dict, int]:
    """Units per group across every topic, for the falls-short ratio: a
    grouped count on the attribute; number groups count their cut. Other is
    what is left after the listed groups and the unset ones. A key whose
    values are never read back (``reserved_value_key``) has no groups, and a
    value that reads empty without skill file-read evidence is not set, as
    split reads it (``value_counts``). ``counts``: ``value_counts`` already
    read for the key."""
    key = prop["key"]
    if counts is None:
        counts = value_counts(project, config, window, unit_ids, [key])
    found, total = counts
    if reserved_value_key(key):
        return {}, total
    entry = found[key]
    values = res.get("values") or []
    totals: dict = {}
    bucketed = (res.get("property") or {}).get("kind") == "buckets"
    if bucketed:
        for val in values:
            cut = val.get("cut") or {}
            if val.get("is_other") or val.get("is_unset") or not cut:
                continue
            lo, hi = cut.get("lo"), cut.get("hi")
            totals[vkey(val.get("v"))] = sum(
                n
                for number, n in entry["numbers"].items()
                if (lo is None or number >= lo) and (hi is None or number < hi)
            )
    else:
        for val in values:
            if not (val.get("is_other") or val.get("is_unset")):
                totals[vkey(val.get("v"))] = entry["text"].get(vkey(val.get("v")), 0)
    unset = entry["unset"]
    listed = sum(totals.values())
    for val in values:
        if val.get("is_unset"):
            totals[vkey(val.get("v"))] = unset
        elif val.get("is_other"):
            totals[vkey(val.get("v"))] = max(0, total - listed - unset)
    return totals, total


def call_grid(project, *, lens, window, unit_ids, attributes, measure_id):
    """explore-3's topic x group grid, when it is installed."""
    try:
        from tracer.services.topics.explore.hurt_grid import grid_for
    except ImportError:
        return None
    if not attributes:
        return None
    kwargs = {
        "lens": lens,
        "window": window,
        "unit_ids": unit_ids,
        "attributes": attributes,
    }
    if _accepts(grid_for, "measure_id"):
        kwargs["measure_id"] = measure_id
    return grid_for(project, **kwargs)


def read_units(
    project, *, row_lens: str, props: list, measure_id: str, window, unit_ids, topic_ids
):
    """The scope's units read once with every attribute to check (split's
    batch), so each attribute is grouped in memory instead of reading the
    units again; None where split has no batch or the read fails, and each
    attribute then reads its own."""
    read_batch = getattr(split, "read_batch", None)
    if read_batch is None or getattr(split, "split_batch", None) is None:
        return None
    splittable = [p for p in props if split.eligible(p)[0]]
    if not splittable:
        return None
    try:
        return read_batch(
            project,
            lens=row_lens,
            props=splittable,
            measure_id=measure_id,
            window=window,
            unit_ids=unit_ids,
            topic_ids=topic_ids,
        )
    except (ValueError, LookupError):
        logger.warning("topics_explore_hurt_batch_failed", project_id=str(project.id))
        return None


def _accepts(fn, name: str) -> bool:
    """Whether ``fn`` takes the keyword ``name`` (False when unreadable)."""
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters


def pick_measure(project, row_lens: str, measure_id: str) -> tuple[dict, bool]:
    """A rate measure; anything else (and the behaviour signals) falls back
    to the grouping's default (explore.js:1058)."""
    fallback = default_measure(row_lens)
    # The catalog's unit: a numeric attribute is a score, not a rate.
    asked = measure_meta(project, row_lens, measure_id)
    if (
        asked is not None
        and asked["unit"] == "pct"
        and not str(measure_id).startswith("signal_")
    ):
        return asked, False
    m = fallback
    meta = measure_meta(project, row_lens, m) or {
        "id": m,
        "label": humanise(m),
        "unit": "pct",
        "higher_is_better": m != "ended_badly",
    }
    return meta, m != measure_id


# --------------------------------------------------------------------------
# compute
# --------------------------------------------------------------------------


def default_scope(
    *, unit_ids: object, topic_id: object, params: dict, source: str
) -> bool:
    """Whether a read is the landing's own: live Topics, no hub filters, no
    topic, and no attributes, Split by or grid of its own. Only these are
    worked out ahead (hurt_snapshot)."""
    return (
        source == "live"
        and unit_ids is None
        and not topic_id
        and not params.get("attributes")
        and not params.get("split")
        and not params.get("grid")
        and not params.get("filters")
    )


def compute(
    project, *, lens, window, compare, measure_id, unit_ids, topic_id, params, source
) -> dict:
    params = params or {}
    key = cache_key(
        "topics-explore-hurt:v2",
        project,
        lens=lens,
        window=[w.isoformat() for w in window],
        measure=measure_id,
        unit_ids=unit_ids,
        topic_id=topic_id,
        attributes=params.get("attributes"),
        split=params.get("split"),
        grid=bool(params.get("grid")),
        filters=params.get("filters") or [],
        source=source,
        stamp=data_stamp(project, lens),
    )
    # Explore's own copy of the card is as old as this one, and as short.
    kept = cache.get(key)
    if isinstance(kept, dict) and "value" in kept:
        freshness.note_kept(kept, CACHE_S)
        return cast(dict, kept["value"])
    # The landing's window ends on a new stamp every 30 s, so the exact key
    # above misses on a cold open: the sweep's copy of the default read
    # serves it instead, and nothing is written to the cache for it.
    if default_scope(
        unit_ids=unit_ids, topic_id=topic_id, params=params, source=source
    ):
        served = hurt_snapshot.lookup(
            project, row_lens=rows_lens(lens), measure_id=measure_id, window=window
        )
        if served is not None:
            return served
    with freshness.building() as made_of:
        result = _compute(
            project,
            lens=lens,
            window=window,
            measure_id=measure_id,
            unit_ids=unit_ids,
            topic_id=topic_id,
            params=params,
            source=source,
        )
    partial = bool((result.get("extra") or {}).get("partial"))
    life = made_of.life(PARTIAL_CACHE_S if partial else CACHE_S)
    cache.set(key, made_of.entry(value=result), life)
    return result


def precompute(
    project,
    *,
    row_lens: str,
    measure_id: str,
    window,
    budget_s: float,
    deadline: float | None = None,
) -> dict:
    """The landing's default read, worked out ahead by the topic sweep
    (hurt_snapshot): live, no filters, no topic, the default attributes, with
    ``budget_s`` seconds for the splits. No split starts after ``deadline``
    (a ``time.monotonic()`` value), however much of the budget is left.
    Nothing is cached here."""
    return _compute(
        project,
        lens=row_lens,
        window=window,
        measure_id=measure_id,
        unit_ids=None,
        topic_id=None,
        params={"filters": []},
        source="live",
        budget_s=budget_s,
        deadline=deadline,
    )


def _compute(
    project,
    *,
    lens,
    window,
    measure_id,
    unit_ids,
    topic_id,
    params,
    source,
    budget_s: float | None = None,
    deadline: float | None = None,
) -> dict:
    if source == BRIDGE:
        return envelope(title=TITLE, state="bridge_unavailable", extra={})
    config = load_config(project)
    if config is None or getattr(config, "status", "off") in OFF_STATES:
        return envelope(title=TITLE, state="cannot_draw", note=OFF_NOTE)
    state = "sorting" if config.status == "backfilling" else "ok"
    row_lens = rows_lens(lens)
    short = row_lens == SHORT

    meta, forced = pick_measure(project, row_lens, measure_id)
    m, hib = meta["id"], meta["higher_is_better"]
    if short:
        scope_tag = SHORT_SCOPE
    else:
        scope_tag = f"{lens_name(config, row_lens)} · {meta['label']}"
        if forced:
            scope_tag += " (this grouping)"

    names = load_topics(project, row_lens, topic_id)
    catalog = build_catalog(project, config, row_lens, window, unit_ids)
    catalog_by = {c["key"]: c for c in catalog}
    defaults = default_keys(catalog)
    locked_prop = split_prop(params.get("split"), catalog_by)
    if locked_prop is not None:
        props = [locked_prop]
    elif params.get("attributes"):
        picked = [
            k
            for k in params["attributes"]
            if k in catalog_by and not reserved_value_key(k)
        ][:CHECK_MAX]
        props = [prop_for(k, catalog_by) for k in picked]
    else:
        props = [prop_for(k, catalog_by) for k in defaults]
    # A key whose values are never read back is not checked, even as the
    # Split by attribute.
    props = [p for p in props if not _reserved_prop(p)]
    locked = locked_prop is not None
    title = (
        f"Who is hit · by {cut_text(locked_prop['label'], 24)}"
        if locked_prop is not None
        else TITLE
    )

    extra: dict = {
        "attributes": [c["key"] for c in catalog],
        "default_attributes": defaults,
        "locked_to": locked_prop["key"] if locked_prop is not None else None,
        "grid": None,
        "attribute_catalog": catalog,
        "groups_checked": 0,
        "checked": [catalog_key(p) for p in props],
        "row_lens": row_lens,
        "partial": False,
        "sessions": count_units(project, config, window, unit_ids),
    }
    if not names or not props:
        return envelope(
            title=title, scope_tag=scope_tag, state="weak", note=WEAK_NOTE, extra=extra
        )

    candidates: list[dict] = []
    pending: list[tuple[dict, dict]] = []
    results: dict = {}
    checked = 0
    # One read of the units for every attribute; each is then grouped in
    # memory (split.split per attribute read them all again each time).
    batch = read_units(
        project,
        row_lens=row_lens,
        props=props,
        measure_id=m,
        window=window,
        unit_ids=unit_ids,
        topic_ids=list(names),
    )
    # The budget is for the splits, so it starts after the one read: a slow
    # read on a large scope must still leave time to check an attribute. The
    # sweep's read ahead gets a longer one, cut at the deadline its warm
    # shares between reads.
    limit = BUDGET_S if budget_s is None else budget_s
    started = time.monotonic()
    stop_at = started + limit
    if deadline is not None:
        stop_at = min(stop_at, deadline)
    for prop in props:
        if time.monotonic() > stop_at:
            extra["partial"] = True
            break
        checked += 1
        ok, _reason = split.eligible(prop)
        if not ok:
            continue
        try:
            if batch is not None:
                res = split.split_batch(
                    batch, prop=prop, filters=params.get("filters") or []
                )
            else:
                res = split.split(
                    project,
                    lens=row_lens,
                    prop=prop,
                    measure_id=m,
                    window=window,
                    unit_ids=unit_ids,
                    topic_ids=list(names),
                    source="live",
                    run_id=None,
                    filters=params.get("filters") or [],
                )
        except (ValueError, LookupError):
            logger.warning(
                "topics_explore_hurt_split_failed",
                project_id=str(project.id),
                key=prop["key"],
            )
            continue
        blocked = (res or {}).get("blocked")
        if blocked:
            if locked:
                return envelope(
                    title=title,
                    scope_tag=scope_tag,
                    state="weak",
                    note=blocked.get("message") or WEAK_NOTE,
                    extra=extra,
                )
            continue
        results[catalog_key(prop)] = res
        extra["groups_checked"] += sum(
            1
            for v in res.get("values") or []
            if not (v.get("is_other") or v.get("is_unset"))
        )
        if short:
            # Each group's units across every topic are counted once for all
            # of them, below.
            pending.append((prop, res))
        else:
            candidates.extend(want_candidates(res, prop, names, hib=hib))
    if pending:
        counts = value_counts(
            project, config, window, unit_ids, [prop["key"] for prop, _ in pending]
        )
        for prop, res in pending:
            totals, total = value_totals(
                project, config, window, unit_ids, prop, res, counts=counts
            )
            candidates.extend(short_candidates(res, prop, names, totals, total))

    items = rank(candidates, locked=locked, short=short)
    weak = not items
    if weak:
        # Nothing clearly worse: the chart still draws what there is, the
        # biggest gaps in neutral ink, under the answer that says so.
        items = weak_rows(candidates, short=short)
    if params.get("grid"):
        extra["grid"] = call_grid(
            project,
            lens=row_lens,
            window=window,
            unit_ids=unit_ids,
            attributes=grid_keys(
                items, props, candidates, results, locked=locked, short=short
            ),
            measure_id=m,
        )
    note = f"Checked {checked} of {len(props)} attributes" if extra["partial"] else None
    if weak:
        # The answer already says no group is clearly worse; the note would
        # say it again.
        state = "weak"
    return envelope(
        title=title,
        scope_tag=scope_tag,
        answer=answer_for(items, short=short),
        state=state,
        note=note,
        items=items,
        extra=extra,
    )

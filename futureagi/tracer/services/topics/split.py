"""
Split by: each topic's units grouped by the values of one property, every
value set against the rest of the same topic (E14), and the properties whose
values explain the biggest gaps (E15).

Both read the facts Topics stored (live) or the sessions a report run kept
(the Phase 1 bridge). Nothing here calls a model and every result is
deterministic.

- A value is clearly worse when it is WORSE_POINTS (rates) or WORSE_RELATIVE
  (other measures) worse than the other values of the same topic, on MIN_CELL
  or more units with a reading of the measure (a vote, an eval's result), and
  the others weigh as many units as have one. "Other" (the values past the
  top TOP_VALUES) and "Not set" are drawn but never called out.
- Numbers split at the quartiles of the whole split population, so every
  topic shares the same ranges.
- On the bridge a split needs FLOOR_SESSIONS units in the (filtered) sample.
- A filter on the split key keeps only the value groups it matches.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

import structlog
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils import timezone

from tracer.services.topics import freshness, pg_memory
from tracer.services.topics.change_dimensions import LINKED_ID_KEYS
from tracer.utils.skill_files_read import (
    CONTAINER_KEYS,
    PREFIX,
    RESERVED_KEY_MESSAGE,
    nonspan_attributes,
    reserved_value_key,
    stored_attribute_value,
)

logger = structlog.get_logger(__name__)

# ── Frozen constants (CONTRACT §2.2.5) ──────────────────────────────────────
FLOOR_SESSIONS = 100  # D6, applies to source "insights_report"
WORSE_POINTS = 0.08  # rates; non-rates use WORSE_RELATIVE
MIN_CELL = 30
TOP_VALUES = 10

# ── Internal limits ─────────────────────────────────────────────────────────
WORSE_RELATIVE = 0.12
SPLIT_MAX_UNITS = 200_000
SUGGEST_MAX_UNITS = 20_000
# How a read over its limit takes the newest assignments: by start, and those
# that started at the same instant by their fact (one live assignment a fact
# in a lens), so the same ones every time. The fact is in the index the
# window is read from (topic_asg_window_cover_idx); the assignment's own id
# is not, and ordering by it reads every one of their rows.
NEWEST_FIRST = ("-started_at", "-fact_id")
SUGGEST_MAX_KEYS = 40
# A key with more stored values than this among the newest units is never
# read for Suggested: it folds into Other.
SUGGEST_MAX_DISTINCT = 1_000
SUGGEST_LIMIT = 3
# The attribute keys a picker lists from the topics' own units, at most, and
# how long one read of a scope's keys is kept for the picker's other read.
ATTRIBUTE_KEYS_MAX = 100
KEYS_KEPT_S = 60
KEYS_PREFIX = "topics-split-keys:v1"
FACT_CHUNK = 5_000
UNIT_DATA_CHUNK = 500
UNIT_VALUES_DAYS = 30
VALUE_MAX_CHARS = 200
EPS = 1e-9

OTHER = "__other__"
UNSET = "__unset__"
OTHER_LABEL = "Other"
UNSET_LABEL = "Not set"
LIVE = "live"
BRIDGE = "insights_report"

SYSTEM_DIMS = frozenset(
    {
        "model",
        "provider",
        "prompt_version",
        "service_version",
        "environment",
        "user_id",
        "tool_name",
    }
)
SYSTEM_LABELS = {
    "model": "Model",
    "provider": "Provider",
    "prompt_version": "Prompt version",
    "service_version": "Service version",
    "environment": "Environment",
    "user_id": "User",
    "tool_name": "Tool",
}
# Words a key spells in lower case that read as initialisms.
ACRONYMS = {
    word: word.upper()
    for word in ("ide", "id", "url", "api", "sdk", "llm", "ui", "os", "ip", "sku")
}
# The key a property is stored under in facts.attrs.
READ_ALIASES = {
    "user": "user_id",
    "tool.name": "tool_name",
    "gen_ai.tool.name": "tool_name",
}
# Keys that hold the same thing under two names: a filter on one narrows the
# other (Provider for Model).
SPLIT_ALIASES = {
    "model": frozenset({"provider"}),
    "provider": frozenset({"model"}),
    "prompt_version": frozenset({"llm.prompt_template.version"}),
    "llm.prompt_template.version": frozenset({"prompt_version"}),
}
ID_KEYS = frozenset(
    {
        "trace_id",
        "span_id",
        "session_id",
        "session",
        "session.id",
        "conversation_id",
        "gen_ai.conversation.id",
        "gen_ai.response.id",
        "gen_ai.tool.call.id",
        "call_id",
        *LINKED_ID_KEYS,
    }
)
ID_RE = re.compile(
    r"(^|[._])(trace|span|session|call|response|tool\.call|conversation)[._]?id$",
    re.IGNORECASE,
)
# Outcomes and linked ids, not groups of users: never suggested.
NOT_GROUPS = frozenset({"status", "error_rate", *LINKED_ID_KEYS})

ID_REASON = "Per-session ID: can’t be split"
LIST_REASON = "List: can’t be split"
DATE_REASON = "Date: can’t be split"
TEXT_REASON = "Free text: can’t be split"
METRIC_REASON = "Metric: can’t be split"
NO_KEY_REASON = "Choose a property to split by."
FLOOR_MESSAGE = "Needs 100 sessions in the sample"

_LIST_TYPES = frozenset({"array", "list", "map", "json", "annotator"})
_DATE_TYPES = frozenset({"date", "datetime"})
_METRIC_TYPES = frozenset(
    {"number", "score", "numeric", "star", "float", "integer", "int"}
)
_SCORED_KINDS = frozenset({"system", "eval", "annotation"})
_RANGE_START = ("<", ">", "≤", "≥")

# ── Measures ────────────────────────────────────────────────────────────────
# Fact outcomes and API buckets both map to the API bucket (CONTRACT §2.2).
_OUTCOME_BUCKET = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "partial": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
_RATE_OUTCOMES = {
    "resolution_rate": frozenset({"resolved"}),
    "ended_badly": frozenset({"escalated", "unresolved"}),
    "escalation_rate": frozenset({"escalated"}),
    "unresolved_rate": frozenset({"unresolved"}),
}
_SIGNALS = {
    "signal_reasked": "reasked",
    "signal_corrected": "corrected",
    "signal_left_mid": "left_mid",
    "signal_asked_human": "asked_human",
}
_FEELINGS = {
    "frustrated_share": "frustrated",
    "satisfied_share": "satisfied",
    "confused_share": "confused",
}
# Unit and direction when measures.py can't say (CONTRACT §2.2.3 ids).
_LOCAL_META = {
    "resolution_rate": ("pct", True),
    "ended_badly": ("pct", False),
    "escalation_rate": ("pct", False),
    "unresolved_rate": ("pct", False),
    "error_share": ("pct", False),
    "cost_per_session": ("usd", False),
    "latency_p50": ("ms", False),
    "latency_p95": ("ms", False),
    "sentiment_avg": ("score", True),
    "thumbs_down_rate": ("pct", False),
    "signal_reasked": ("pct", False),
    "signal_corrected": ("pct", False),
    "signal_left_mid": ("pct", False),
    "signal_asked_human": ("pct", False),
    "frustrated_share": ("pct", False),
    "satisfied_share": ("pct", True),
    "confused_share": ("pct", False),
}
_LOWER_IS_BETTER_ATTR = re.compile(
    r"(error|fail|latency|cost|thumbs.?down|escalat|retry|timeout|abandon)",
    re.IGNORECASE,
)


@dataclass
class _Measure:
    id: str
    unit: str
    hib: bool
    agg: str = "mean"  # mean | p50 | p95 | eval
    per_unit: Any = None  # fact -> reading; _measure() always passes one
    needs: tuple | None = None  # ("attrs" | "evals", key) read per unit
    # No unit has a reading of it as it is: the thumbs-down rate until its
    # attribute is found (``_live_measure``), or an id measures.py refuses.
    fallback: bool = False
    # The fact fields ``per_unit`` reads, so a split reads no others (every
    # fact's signals and metrics are a JSON decode each).
    fields: tuple = ()

    @property
    def clear(self) -> float:
        return WORSE_POINTS if self.unit == "pct" else WORSE_RELATIVE


@dataclass
class _Read:
    source: str  # attrs | evals
    keys: tuple = ()
    rule: str = "last_root_span"


@dataclass
class _Loaded:
    units: list = field(default_factory=list)
    truncated: bool = False
    # As ``truncated``, of the units in no topic, which are read apart; None
    # when they are not read.
    rest_truncated: bool | None = None


def _number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _bucket(fact: dict) -> str | None:
    return _OUTCOME_BUCKET.get(str(fact.get("outcome") or "").strip().lower())


def _metric(fact: dict, name: str) -> float | None:
    metrics = fact.get("metrics")
    return _number(metrics.get(name)) if isinstance(metrics, dict) else None


def _error_share(fact: dict) -> float:
    errors = _metric(fact, "error_count")
    if errors is not None:
        return 1.0 if errors > 0 else 0.0
    return 1.0 if fact.get("failure_present") else 0.0


def _eval_measure(fact: dict) -> tuple:
    entry = fact.get("mraw")
    if not isinstance(entry, dict):
        return (None, None)
    passed = entry.get("passed")
    flag = 1.0 if passed is True else 0.0 if passed is False else None
    return (flag, _number(entry.get("score")))


def _attr_measure(fact: dict) -> float | None:
    value = fact.get("mraw")
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, int | float):
        return _number(value)
    return None


def _meta(measure_id: str, project=None, lens: str = "want") -> tuple[str, bool]:
    """The measure's unit and direction, from measures.py when it knows the
    id (the project's catalog when a project is given), else from the
    built-in table."""
    unit, hib = _LOCAL_META.get(measure_id, (None, None))
    if unit is None and measure_id.startswith("eval:"):
        unit, hib = "pct", True
    if unit is None and measure_id.startswith("attr:"):
        unit = "pct"
        hib = not _LOWER_IS_BETTER_ATTR.search(measure_id[5:])
    try:
        from tracer.services.topics import measures as topic_measures

        if project is not None:
            unit = topic_measures.describe(project, measure_id, lens)["unit"] or unit
        else:
            unit = topic_measures.unit_of(measure_id) or unit
        hib = bool(topic_measures.higher_is_better(measure_id))
    except (ImportError, AttributeError, KeyError, ValueError):
        pass
    return unit or "pct", True if hib is None else bool(hib)


def _measure(
    measure_id: str, source: str, project=None, lens: str = "want"
) -> _Measure:
    """The per-unit reading of a measure and how a group of units adds up,
    kept in step with measures.value() (the parity test checks it)."""
    unit, hib = _meta(measure_id, project, lens)
    bridge = source == BRIDGE
    if measure_id in _RATE_OUTCOMES:
        wanted = _RATE_OUTCOMES[measure_id]

        def outcome_rate(fact):
            return 1.0 if _bucket(fact) in wanted else 0.0

        return _Measure(
            measure_id, unit, hib, per_unit=outcome_rate, fields=("outcome",)
        )
    if measure_id == "error_share":
        return _Measure(
            measure_id,
            unit,
            hib,
            per_unit=_error_share,
            fields=("metrics", "failure_present"),
        )
    if measure_id == "cost_per_session":
        return _Measure(
            measure_id,
            unit,
            hib,
            per_unit=lambda fact: _metric(fact, "cost_usd"),
            fields=("metrics",),
        )
    if measure_id in ("latency_p50", "latency_p95"):
        return _Measure(
            measure_id,
            unit,
            hib,
            agg="p50" if measure_id == "latency_p50" else "p95",
            per_unit=lambda fact: _metric(fact, "latency_ms"),
            fields=("metrics",),
        )
    if measure_id == "sentiment_avg":
        return _Measure(
            measure_id,
            unit,
            hib,
            per_unit=lambda fact: _number(fact.get("sentiment")),
            fields=("sentiment",),
        )
    if measure_id in _SIGNALS:
        name = _SIGNALS[measure_id]

        def signal(fact):
            # The bridge reads no behaviour signals: no value, never a zero.
            if bridge:
                return None
            signals = fact.get("signals")
            hit = isinstance(signals, dict) and signals.get(name) in (1, True, "1")
            return 1.0 if hit else 0.0

        return _Measure(measure_id, unit, hib, per_unit=signal, fields=("signals",))
    if measure_id in _FEELINGS:
        wanted_feeling = _FEELINGS[measure_id]

        def feeling(fact):
            felt = str(fact.get("feeling") or "").strip().lower()
            if not felt:
                return None
            return 1.0 if felt == wanted_feeling else 0.0

        return _Measure(measure_id, unit, hib, per_unit=feeling, fields=("feeling",))
    if measure_id.startswith("eval:") and len(measure_id) > 5:
        return _Measure(
            measure_id,
            unit,
            hib,
            agg="eval",
            per_unit=_eval_measure,
            needs=("evals", measure_id[5:]),
        )
    # An attribute whose values are never read back (reserved_value_key) has
    # no reading here: it is the fallback measure, as an unknown id is, which
    # measures.py refuses too (parse_id).
    if (
        measure_id.startswith("attr:")
        and len(measure_id) > 5
        and not reserved_value_key(measure_id[5:])
    ):
        return _Measure(
            measure_id,
            unit,
            hib,
            per_unit=_attr_measure,
            needs=("attrs", measure_id[5:]),
        )
    return _Measure(measure_id, unit, hib, per_unit=lambda fact: None, fallback=True)


def _live_measure(project, measure_id: str, window, lens: str = "want") -> _Measure:
    """The measure of a live split, one the database can count every unit's
    reading of (``_group_plan``). The thumbs-down rate reads the project's
    thumbs-down attribute, found once in the window's facts as the Topics
    list finds it (``analytics.resolved_measure``), so every topic and value
    reads the same one. Without such an attribute no unit has a reading, nor
    on an id measures.py refuses: every value is null, a settled answer that
    asking again would not change."""
    from tracer.services.topics import analytics, measures

    asked = _measure(measure_id, LIVE, project, lens)
    try:
        found = analytics.resolved_measure(project, measure_id, window)
    except ValueError:
        return asked
    if found is None:
        return asked
    # A thumbs annotation's votes are read only from the id found here, so
    # an asked ``thumbs:`` id stays the fallback (``_measure``).
    voted = measures.votes_key(found)
    if voted is not None:
        return _Measure(
            found,
            asked.unit,
            asked.hib,
            per_unit=lambda fact: measures.vote_of(fact.get("mraw")),
            needs=("attrs", voted),
        )
    return replace(_measure(found, LIVE), unit=asked.unit, hib=asked.hib)


def _percentile(values: list[float], q: float) -> float:
    import numpy as np

    return float(np.percentile(np.asarray(values, dtype=float), q))


def _aggregate(measure: _Measure, values: list) -> float | None:
    if measure.agg == "eval":
        passed = [v[0] for v in values if v and v[0] is not None]
        if passed:
            return math.fsum(passed) / len(passed)
        scores = [v[1] for v in values if v and v[1] is not None]
        return math.fsum(scores) / len(scores) if scores else None
    numbers = [v for v in values if v is not None]
    if not numbers:
        return None
    if measure.agg == "p50":
        return _percentile(numbers, 50)
    if measure.agg == "p95":
        return _percentile(numbers, 95)
    return math.fsum(numbers) / len(numbers)


def _value_fn(measure: _Measure):
    """How one group of units becomes one number."""
    return lambda members: _aggregate(measure, [u["m"] for u in members])


# A grouped read (``_grouped_live``) gives one row per topic, value and
# reading with how many units hold it: a unit row with ``n`` (units) and
# ``ms`` ([(reading, units)]). A unit read on its own counts once.
def _weight(unit: dict) -> int:
    return int(unit.get("n", 1))


def _size(units) -> int:
    return sum(_weight(u) for u in units)


def _mean_counted(pairs) -> float:
    """The mean of each reading taken ``count`` times: exactly what
    ``math.fsum`` over every unit's reading gives (whole readings repeated
    are summed as integers, which fsum adds exactly)."""
    total = 0
    whole = 0
    has_whole = False
    parts: list[float] = []
    for value, count in pairs:
        total += count
        number = float(value)
        if count > 1 and number.is_integer():
            whole += int(number) * count
            has_whole = True
        else:
            parts.extend([number] * count)
    if has_whole:
        if int(float(whole)) != whole:
            parts = [float(v) for v, c in pairs for _ in range(c)]
        else:
            parts.append(float(whole))
    return math.fsum(parts) / total


def _aggregate_counted(measure: _Measure, pairs: list) -> float | None:
    """``_aggregate`` over (reading, units) pairs, equal to it over the
    readings each repeated that many times."""
    if measure.agg == "eval":
        flags = [(v[0], c) for v, c in pairs if v and v[0] is not None]
        if flags:
            return _mean_counted(flags)
        scores = [(v[1], c) for v, c in pairs if v and v[1] is not None]
        return _mean_counted(scores) if scores else None
    numbers = [(v, c) for v, c in pairs if v is not None]
    if not numbers:
        return None
    if measure.agg in ("p50", "p95"):
        every = [float(v) for v, c in numbers for _ in range(c)]
        return _percentile(every, 50 if measure.agg == "p50" else 95)
    return _mean_counted(numbers)


def _counted_value_fn(measure: _Measure):
    """``_value_fn`` for grouped unit rows."""
    return lambda members: _aggregate_counted(
        measure, [pair for u in members for pair in u["ms"]]
    )


def _measured(measure: _Measure, members: list) -> int:
    """How many of the units (each read, or counted in grouped rows) have a
    reading of the measure: those their number is over (``_aggregate``)."""
    pairs: list[tuple[Any, int]] = [
        pair
        for u in members
        for pair in (u["ms"] if "ms" in u else [(u["m"], _weight(u))])
    ]
    if measure.agg == "eval":
        passed = sum(c for v, c in pairs if v and v[0] is not None)
        return passed or sum(c for v, c in pairs if v and v[1] is not None)
    return sum(c for v, c in pairs if v is not None)


def _degraded(reason: str) -> None:
    """An answer read past a part it could not read: a shared copy of it
    (``analytics.shared_read``) is kept only briefly."""
    freshness.mark_degraded(reason)


# ── Eligibility (F131) ──────────────────────────────────────────────────────
def eligible(prop: dict) -> tuple[bool, str | None]:
    """Whether a property can split topics, and the reason when it can't.

    Checked in order: keys whose stored values are never read back (skill
    file-read evidence and its containers), per-session IDs, lists (and the
    Annotator), dates, free text, then metrics (System numbers, eval scores,
    numeric annotations). Everything else splits: strings, booleans,
    attribute numbers, eval pass/fail and choices, categorical and thumbs
    annotations.
    """
    prop = prop or {}
    key = str(prop.get("key") or "")
    kind = str(prop.get("type") or "attribute").lower()
    value_type = str(prop.get("value_type") or "string").lower()
    if not key:
        return False, NO_KEY_REASON
    if kind != "eval" and not _read_spec(prop).keys:
        return False, RESERVED_KEY_MESSAGE
    if key.lower() in ID_KEYS or ID_RE.search(key):
        return False, ID_REASON
    if (
        value_type in _LIST_TYPES
        or kind == "annotator"
        or (kind == "annotation" and key == "annotator")
    ):
        return False, LIST_REASON
    if value_type in _DATE_TYPES:
        return False, DATE_REASON
    if value_type == "text":
        return False, TEXT_REASON
    if kind in _SCORED_KINDS and value_type in _METRIC_TYPES:
        return False, METRIC_REASON
    return True, None


# ── Reading values (F133) ───────────────────────────────────────────────────
def _canon(value) -> str:
    """A unit id as the store keys it: a dashed lower-case UUID when it
    parses, else the trimmed text."""
    if value is None:
        return ""
    text = str(value).strip()
    # Already in that form, as the store writes every id: nothing to parse
    # (a split reads it once per unit, 184,000 times on a large week).
    if _CANONICAL_UUID.fullmatch(text):
        return text
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


_CANONICAL_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def _norm(value):
    """A stored value as a split reads it: bools and finite numbers as they
    are, anything else as trimmed text of at most 200 characters. Empty is
    not set."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value if math.isfinite(value) else None
    text = str(value)[:VALUE_MAX_CHARS].strip()
    return text or None


def _eval_value(entry):
    """An eval result as a group: its label, else Passed or Failed."""
    if not isinstance(entry, dict):
        return None
    label = entry.get("label")
    if isinstance(label, str) and label.strip():
        return label.strip()[:VALUE_MAX_CHARS]
    passed = entry.get("passed")
    if passed is True:
        return "Passed"
    if passed is False:
        return "Failed"
    return None


def _readable(keys) -> tuple:
    """``keys`` in order and without repeats, less those whose stored values
    are never read back (``reserved_value_key``: skill file-read evidence and
    its containers)."""
    return tuple(key for key in dict.fromkeys(keys) if not reserved_value_key(key))


def _read_spec(prop: dict) -> _Read:
    """How a property's values are read. Its attrs keys are ``_readable``
    ones: a property stored only under reserved keys reads no key."""
    key = str(prop.get("key") or "")
    kind = str(prop.get("type") or "attribute").lower()
    if kind == "eval":
        return _Read("evals", (key,), "session")
    if kind == "annotation":
        keys = []
        label = str(prop.get("label") or "").strip()
        if label:
            keys.append(f"annotation.{label}")
        keys.append(key if key.startswith("annotation.") else f"annotation.{key}")
        return _Read("attrs", _readable(keys), "session")
    read_key = READ_ALIASES.get(key, key)
    rule = "most_called" if read_key == "tool_name" else "last_root_span"
    return _Read("attrs", _readable((read_key,)), rule)


def _read_value(read: _Read, entries: list):
    """The first stored value among a unit's entries, one per read key in
    order. An attrs entry is read as the value of its key without skill
    file-read evidence (``stored_attribute_value``)."""
    for key, entry in zip(read.keys, entries, strict=True):
        if read.source == "evals":
            value = _eval_value(entry)
        else:
            value = _norm(stored_attribute_value(entry, key=key))
        if value is not None:
            return value
    return None


def property_label(key: str) -> str:
    """A property's name in a menu: the product's name for a system field,
    else the last dotted part of the key in sentence case, so ``language``
    reads Language and ``metadata.plan_tier`` Plan tier (as Explore names
    them)."""
    if key in SYSTEM_LABELS:
        return SYSTEM_LABELS[key]
    last = str(key).split(".")[-1].replace("_", " ")
    text = re.sub(r"\s+", " ", last).strip()
    if not text:
        return str(key)
    # Known initialisms keep their capitals ("IDE", "Repo URL").
    words = [ACRONYMS.get(word.casefold(), word) for word in text.split(" ")]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def _text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


# ── Value groups ────────────────────────────────────────────────────────────
def _fmt_num(value: float) -> str:
    """1.2M, 12.3k, 1,250, 3.14; no unit."""
    size = abs(value)
    sign = "-" if value < 0 else ""
    if size >= 1e6:
        text = f"{size / 1e6:.1f}".rstrip("0").rstrip(".") + "M"
    elif size >= 1e4:
        text = f"{size / 1e3:.1f}".rstrip("0").rstrip(".") + "k"
    elif size >= 100:
        text = f"{int(math.floor(size + 0.5)):,}"
    else:
        text = f"{size:.2f}".rstrip("0").rstrip(".")
    return sign + (text or "0")


def _quartiles(numbers: list[float]) -> list[float]:
    import numpy as np

    cuts = np.percentile(np.asarray(numbers, dtype=float), [0, 25, 50, 75, 100])
    return [float(c) for c in cuts]


def range_label(lo, hi, shown: Callable[[float], str], whole: bool = False) -> str:
    """A range's name, from ``lo`` up to but not with ``hi`` (None: open):
    "< 2.5", "2.5–4", "≥ 4". Whole numbers are named by the ones it holds:
    "< 2", "2–4", "≥ 5", and "3" alone. Two ranges name the same one only where
    ``shown`` rounds: 12,300 and 12,301 both print as "12.3k"."""
    if whole:
        lo = None if lo is None else math.ceil(lo)
        hi = None if hi is None else math.ceil(hi)
        if lo is not None and hi is not None and hi > lo:
            return shown(lo) if hi == lo + 1 else f"{shown(lo)}–{shown(hi - 1)}"
    if lo is None:
        return f"< {shown(hi)}"
    if hi is None:
        return f"≥ {shown(lo)}"
    return f"{shown(lo)}–{shown(hi)}"


def all_whole(numbers) -> bool:
    return all(float(number).is_integer() for number in numbers)


def _segments(cuts: list[float], whole: bool = False) -> list[dict]:
    """Quartile ranges. A lower quartile at the minimum is a point mass: one
    group for exactly the minimum ("None" for zero), and zero-width quartiles
    merge into the next range, so no group reads "< 0" or "0–0". Ids name
    the quartile a range ends at (q1…q4; q0 is the minimum). ``whole``: every
    number is one (``range_label``)."""
    segments = []
    k0 = 0
    while k0 < 4 and cuts[k0 + 1] <= cuts[0]:
        k0 += 1
    if k0 > 0:
        segments.append(
            {
                "v": "q0",
                "label": "None" if cuts[0] == 0 else _fmt_num(cuts[0]),
                "lo": cuts[0],
                "hi": cuts[0],
                "point": True,
                "last": False,
            }
        )
    if k0 >= 4:
        return segments
    ends = [k0]
    for j in range(k0 + 1, 5):
        if cuts[j] > cuts[ends[-1]]:
            ends.append(j)
        elif j == 4:
            ends[-1] = 4
    count = len(ends) - 1
    for i in range(count):
        a, b = ends[i], ends[i + 1]
        lo, hi = cuts[a], cuts[b]
        last = i == count - 1
        segment = {"v": f"q{b}", "point": False, "last": last}
        if i == 0 and segments:
            # Just above the minimum, which the point-mass group holds.
            step = 1.0 if float(lo).is_integer() and float(hi).is_integer() else 0.01
            above = lo + 1 if whole else lo + step
            above = above if above < hi or (whole and last) else (lo + hi) / 2
            end = None if last else hi
            label = range_label(above, end, _fmt_num, whole)
            segment.update(label=label, lo=lo, hi=end)
        elif i == 0 and last:
            segment.update(label="All", lo=None, hi=None)
        else:
            # The first range is open below, the last one above.
            start, end = None if i == 0 else lo, None if last else hi
            label = range_label(start, end, _fmt_num, whole)
            segment.update(label=label, lo=start, hi=end)
        segments.append(segment)
    return segments


def _match(segments: list[dict], number: float) -> str | None:
    """The first group holding ``number``: the point group by equality, a
    range by [lo, hi); None when no group holds it."""
    for segment in segments:
        if segment["point"]:
            if number == segment["lo"]:
                return str(segment["v"])
            continue
        lo, hi = segment["lo"], segment["hi"]
        if lo is not None and number < lo:
            continue
        if hi is not None and not segment["last"] and number >= hi:
            continue
        return str(segment["v"])
    return None


def _segment_of(segments: list[dict], number: float) -> str:
    v = _match(segments, number)
    return str(segments[-1]["v"]) if v is None else v


def bucket_of(values: list[dict], number: float) -> str | None:
    """The listed number group (``values`` as split returns them) holding
    ``number``, or None. Wire cuts are rounded (``_r4``), so is the number."""
    segments = []
    for value in values:
        cut = value.get("cut")
        if not cut or value.get("is_other") or value.get("is_unset"):
            continue
        lo, hi = cut.get("lo"), cut.get("hi")
        segments.append(
            {
                "v": value["v"],
                "lo": lo,
                "hi": hi,
                "point": lo is not None and lo == hi,
                "last": False,
            }
        )
    return _match(segments, _r4(number))


def _observe(raws: list) -> tuple[str, str]:
    """The kind of split and the observed value type, from the values seen."""
    seen = [r for r in raws if r is not None]
    if seen and all(isinstance(r, bool) for r in seen):
        return "enum", "bool"
    if seen and all(
        isinstance(r, int | float) and not isinstance(r, bool) for r in seen
    ):
        return "buckets", "number"
    return "enum", "string"


def _value_groups(units: list[dict]) -> dict:
    """Assigns each unit its group (``u["g"]``) and returns the groups in
    population order: the top TOP_VALUES named values (or the quartile
    ranges), then Other, then Not set."""
    raws = [u["raw"] for u in units]
    kind, value_type = _observe(raws)
    has_unset = any(r is None for r in raws)
    values: list[dict] = []
    note = None
    if kind == "buckets":
        numbers = []
        for u in units:
            if u["raw"] is not None:
                numbers.extend([float(u["raw"])] * _weight(u))
        segments = _segments(_quartiles(numbers), all_whole(numbers))
        for u in units:
            u["g"] = (
                UNSET if u["raw"] is None else _segment_of(segments, float(u["raw"]))
            )
        values = [
            {
                "v": s["v"],
                "label": s["label"],
                "is_other": False,
                "is_unset": False,
                "cut": {"lo": s["lo"], "hi": s["hi"]},
            }
            for s in segments
        ]
        distinct = len(set(numbers))
    else:
        texts = [_text(r) for r in raws]
        counts: Counter = Counter()
        for u, text in zip(units, texts, strict=True):
            if text is not None:
                counts[text] += _weight(u)
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        distinct = len(ranked)
        top = ranked[:TOP_VALUES]
        keep = {v for v, _ in top}
        folded = distinct > TOP_VALUES
        if folded:
            kind = "topN"
            note = f"Top {TOP_VALUES} of {distinct:,} values · rest in Other"
        for u, text in zip(units, texts, strict=True):
            u["g"] = UNSET if text is None else (text if text in keep else OTHER)
        values = [
            {"v": v, "label": v, "is_other": False, "is_unset": False, "cut": None}
            for v, _ in top
        ]
        if folded:
            values.append(
                {
                    "v": OTHER,
                    "label": OTHER_LABEL,
                    "is_other": True,
                    "is_unset": False,
                    "cut": None,
                }
            )
    if has_unset:
        values.append(
            {
                "v": UNSET,
                "label": UNSET_LABEL,
                "is_other": False,
                "is_unset": True,
                "cut": None,
            }
        )
    return {
        "kind": kind,
        "value_type": value_type,
        "distinct": distinct,
        "values": values,
        "note": note,
    }


def _special(value: dict) -> bool:
    return bool(value.get("is_other") or value.get("is_unset"))


# ── Filters on the split key (F136, F138) ───────────────────────────────────
def _wire(filters) -> list[dict]:
    """Observe wire filters as {column_id, op, values, raw, display_name}."""
    out = []
    for item in filters or []:
        if not isinstance(item, dict):
            continue
        column = item.get("column_id") or item.get("columnId")
        config = item.get("filter_config") or item.get("filterConfig") or {}
        if not column or not isinstance(config, dict):
            continue
        op = str(config.get("filter_op") or config.get("filterOp") or "").lower()
        raw = config.get("filter_value", config.get("filterValue"))
        raw = (
            list(raw)
            if isinstance(raw, list | tuple)
            else ([] if raw is None else [raw])
        )
        out.append(
            {
                "column_id": str(column),
                "op": op,
                "values": [str(x).strip().lower() for x in raw],
                "raw": raw,
                "display_name": item.get("display_name") or "",
            }
        )
    return out


def _related(column_id: str, key: str) -> bool:
    return column_id == key or column_id in SPLIT_ALIASES.get(key, ())


def _matches(flt: dict, value: dict, named: set) -> bool:
    """Whether a filter keeps a value group (port of the prototype's sbMatch)."""
    op, wanted = flt["op"], flt["values"]
    is_other, is_unset = bool(value.get("is_other")), bool(value.get("is_unset"))
    cut = value.get("cut")
    label = str(value.get("label")).lower()
    hit = str(value.get("v")).lower() in wanted or label in wanted
    first = _number(flt["raw"][0]) if flt["raw"] else None
    if op == "is_null":
        return is_unset
    if op == "is_not_null":
        return not is_unset
    if is_unset:
        return False
    if op == "in" or (op == "equals" and (cut is None or first is None)):
        if is_other:
            return any(w not in named for w in wanted)
        return hit
    if op in ("not_in", "not_equals"):
        return True if is_other else not hit
    needle = wanted[0] if wanted else ""
    if op == "contains":
        return is_other or needle in label
    if op == "not_contains":
        return is_other or needle not in label
    if cut is None:
        return True
    lo = -math.inf if cut.get("lo") is None else cut["lo"]
    hi = math.inf if cut.get("hi") is None else cut["hi"]
    if op == "equals":
        # The equals branch above already returned when first is None.
        assert first is not None
        return lo <= first <= hi
    if op in ("greater_than", "greater_than_or_equal"):
        return first is None or hi >= first
    if op in ("less_than", "less_than_or_equal"):
        return first is None or lo <= first
    if op in ("between", "not_between"):
        bounds = [_number(x) for x in flt["raw"][:2]]
        if len(bounds) < 2 or None in bounds:
            return True
        numbers = [x for x in bounds if x is not None]
        a, b = min(numbers), max(numbers)
        if op == "between":
            return hi >= a and lo <= b
        return lo < a or hi > b
    return True


def _narrow(units, values, key, filters, label):
    """Keeps only the value groups a filter on the split key matches."""
    own = [f for f in _wire(filters) if f["column_id"] == key]
    if not own:
        return units, values, None
    named = set()
    for value in values:
        if not _special(value):
            named.add(str(value["v"]).lower())
            named.add(str(value["label"]).lower())
    keep = [v for v in values if all(_matches(f, v, named) for f in own)]
    if not keep or len(keep) == len(values):
        return units, values, None
    kept = {v["v"] for v in keep}
    count = sum(1 for v in keep if not _special(v))
    note = f"Filtered to {count} value{'' if count == 1 else 's'} of {label}"
    return [u for u in units if u["g"] in kept], keep, note


# ── Cells and rows (F134) ───────────────────────────────────────────────────
def _round_half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def _r4(value):
    return None if value is None else round(float(value), 4)


def _oriented(
    value: float | None, rest: float | None, measure: _Measure
) -> float | None:
    """How far a value sits from the rest of its topic, negative = worse:
    points for rates, a relative change otherwise."""
    if value is None or rest is None:
        return None
    if measure.unit == "pct":
        raw = value - rest
    else:
        raw = (value - rest) / abs(rest) if rest else 0.0
    return raw if measure.hib else -raw


def _fmt_measure(value: float, unit: str) -> str:
    if unit == "pct":
        return f"{_round_half_up(value * 100)}%"
    if unit == "usd":
        return f"${value:.3f}" if abs(value) < 1 else f"${value:,.2f}"
    if unit == "ms":
        if abs(value) < 1000:
            return f"{_round_half_up(value)} ms"
        return f"{value / 1000:.1f} s"
    if unit == "score":
        return f"{value:.1f}"
    return f"{_round_half_up(value):,}"


def _spread(cells: list[dict], unit: str) -> str:
    valued = [c["value"] for c in cells if c["value"] is not None]
    if not valued:
        return ""
    if len(valued) == 1:
        return "one value only"
    low, high = min(valued), max(valued)
    if unit == "pct":
        points = _round_half_up((high - low) * 100)
        return "no spread" if points < 1 else f"{points}-point spread"
    low_text, high_text = _fmt_measure(low, unit), _fmt_measure(high, unit)
    return "no spread" if low_text == high_text else f"{low_text} to {high_text}"


def _gap_label(gap: float, measure: _Measure, arrow: str = "↓") -> str:
    points = _round_half_up(abs(gap) * 100)
    return f"{arrow}{points}{'' if measure.unit == 'pct' else '%'}"


def _rest(cells: list[dict], cell: dict, overall):
    count = 0
    total = 0.0
    for other in cells:
        if other is cell or other["value"] is None:
            continue
        count += other["measured"]
        total += other["value"] * other["measured"]
    return total / count if count else overall


def _better(cell, cells, measure, named_count) -> bool:
    clear = measure.clear
    if (
        not cell["trusted"]
        or cell["worse"]
        or named_count <= 2
        or cell["gap"] is None
        or cell["gap"] < clear - EPS
    ):
        return False
    # Green only when it still beats the others once the worse ones are out.
    count = 0
    total = 0.0
    for other in cells:
        if other is cell or other["worse"] or other["value"] is None:
            continue
        count += other["measured"]
        total += other["value"] * other["measured"]
    if not count:
        return False
    gap = _oriented(cell["value"], total / count, measure)
    return gap is not None and gap >= clear - EPS


def _topic_rows(units, values, measure: _Measure, value_of) -> list[dict]:
    """One row per topic: a cell per value present in it, each against the
    rest of the topic. Clear rows first (worst gap first), then quiet rows
    by size."""
    order = [v["v"] for v in values]
    special = {v["v"] for v in values if _special(v)}
    by_topic: dict[str, list] = defaultdict(list)
    for u in units:
        by_topic[u["topic_id"]].append(u)
    clear = measure.clear
    rows = []
    for topic_id, members in by_topic.items():
        groups: dict[str, list] = defaultdict(list)
        for u in members:
            groups[u["g"]].append(u)
        cells = []
        for v in order:
            group = groups.get(v)
            if not group:
                continue
            cells.append(
                {
                    "v": v,
                    "sessions": _size(group),
                    # Those with a reading of the measure: what the value is
                    # over, and what it is judged on.
                    "measured": _measured(measure, group),
                    "value": value_of(group),
                    "special": v in special,
                }
            )
        overall = value_of(members)
        named_count = sum(1 for c in cells if not c["special"])
        for cell in cells:
            cell["rest"] = _rest(cells, cell, overall)
            cell["gap"] = _oriented(cell["value"], cell["rest"], measure)
            cell["too_few"] = cell["measured"] < MIN_CELL
            cell["trusted"] = not cell["too_few"] and not cell["special"]
            cell["worse"] = (
                cell["trusted"]
                and cell["gap"] is not None
                and cell["gap"] <= -clear + EPS
            )
        for cell in cells:
            cell["better"] = _better(cell, cells, measure, named_count)
        worse = [c for c in cells if c["worse"]]
        worst = min(worse, key=lambda c: (c["gap"], str(c["v"]))) if worse else None
        rows.append(
            {
                "topic_id": str(topic_id),
                "sessions": _size(members),
                "value": overall,
                "gap": worst["gap"] if worst else None,
                "gap_label": _gap_label(worst["gap"], measure)
                if worst
                else _spread(cells, measure.unit),
                "quiet": worst is None,
                "worst": worst,
                "cells": cells,
            }
        )
    hot = sorted(
        (r for r in rows if not r["quiet"]),
        key=lambda r: (r["gap"], -r["sessions"], r["topic_id"]),
    )
    quiet = sorted(
        (r for r in rows if r["quiet"]), key=lambda r: (-r["sessions"], r["topic_id"])
    )
    return hot + quiet


def _calm(row: dict) -> dict:
    """The row of the units in no topic: they are many kinds of request, so
    none of its values is called out."""
    cells = [{**cell, "worse": False, "better": False} for cell in row["cells"]]
    return {
        **row,
        "gap": None,
        "gap_label": "",
        "quiet": True,
        "worst": None,
        "cells": cells,
    }


def _row_out(row: dict) -> dict:
    return {
        "topic_id": row["topic_id"],
        "sessions": row["sessions"],
        "value": _r4(row["value"]),
        "gap": _r4(row["gap"]),
        "gap_label": row["gap_label"],
        "quiet": row["quiet"],
        "cells": [
            {
                "v": c["v"],
                "sessions": c["sessions"],
                "measured": c["measured"],
                "value": _r4(c["value"]),
                "worse": bool(c["worse"]),
                "better": bool(c["better"]),
                "too_few": bool(c["too_few"]),
            }
            for c in row["cells"]
        ],
    }


def _ordered_values(values: list[dict], units: list[dict], kind: str) -> list[dict]:
    """values[] with their unit counts: named by units (ranges in order),
    then Other, then Not set; groups left empty are dropped."""
    counts: Counter = Counter()
    for u in units:
        counts[u["g"]] += _weight(u)
    out = []
    for value in values:
        sessions = counts.get(value["v"], 0)
        if sessions:
            out.append({**value, "sessions": sessions})
    named = [v for v in out if not _special(v)]
    if kind != "buckets":
        named.sort(key=lambda v: (-v["sessions"], str(v["v"])))
    other = [v for v in out if v.get("is_other")]
    unset = [v for v in out if v.get("is_unset")]
    return named + other + unset


def _value_out(value: dict) -> dict:
    cut = value.get("cut")
    return {
        "v": value["v"],
        "label": value["label"],
        "sessions": value["sessions"],
        "is_other": bool(value.get("is_other")),
        "is_unset": bool(value.get("is_unset")),
        "cut": None
        if cut is None
        else {"lo": _r4(cut.get("lo")), "hi": _r4(cut.get("hi"))},
    }


# ── Loading units ───────────────────────────────────────────────────────────
def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _run(project, run_id):
    if not run_id:
        return None
    from tracer.models.insights import InsightRun

    try:
        return InsightRun.objects.filter(
            id=run_id, project=project, deleted=False
        ).first()
    except (ValueError, ValidationError):
        return None


def _config_unit(project) -> str:
    from tracer.models.topics import TopicConfig

    config = TopicConfig.objects.filter(project=project).first()
    unit = getattr(config, "unit", None) if config is not None else None
    return unit if unit in ("sessions", "traces") else "sessions"


def _unit_many(project, unit: str, source: str) -> str:
    if source == BRIDGE or unit != "traces":
        return "sessions"
    return "calls" if getattr(project, "source", "") == "simulator" else "runs"


def _live_topics(project, ids, keep=()) -> dict[str, str]:
    """{stored topic id: the live topic it counts under}; hidden and deleted
    topics are left out, merged ones follow their target. A hidden topic
    in ``keep`` (the topics a read asks for by id, as a hidden topic's own
    page does) stays: its groups read as they do while it is shown."""
    from tracer.models.topics import Topic
    from tracer.services.topics import store

    clean = sorted({str(i) for i in ids if i})
    if not clean:
        return {}
    kept = {str(i) for i in keep or ()}
    out = {}
    for topic in Topic.objects.filter(project=project, id__in=clean):
        target = topic
        if str(getattr(topic, "status", "")) == "merged":
            target = store.resolve_topic(topic)
        if target is None or getattr(target, "deleted", False):
            continue
        hidden = str(getattr(target, "status", "")) == "hidden"
        if hidden and str(target.id) not in kept:
            continue
        out[str(topic.id)] = str(target.id)
    return out


def _split_scope(project, lens: str, *, window, unit_ids, topic_ids, unplaced: bool):
    """The assignments a split reads at once: the units in a topic (a hidden
    one too), or with ``unplaced`` those in none. Never both: they can be most
    of a lens's units, and under one limit would take the topics' place."""
    from tracer.services.topics import store

    scope = store.assignments(
        project,
        lens,
        window=window,
        topic_ids=topic_ids,
        unit_ids=unit_ids,
        include_other=unplaced,
    )
    return scope.filter(topic__isnull=True) if unplaced else scope


def _fact_topics(
    project,
    *,
    lens: str,
    window,
    unit_ids,
    topic_ids,
    limit: int,
    rest=None,
    unplaced: bool = False,
) -> tuple[dict, bool]:
    """{fact id: the live topic it counts under} for the newest ``limit``
    assignments of the scope (``_split_scope``), and whether older ones were
    left out. Those that started at the same instant are taken in
    NEWEST_FIRST's order, as ``_newest`` takes them. The units in no topic, or
    in a hidden one, count under ``rest`` (None: they are left out)."""
    assignments = _split_scope(
        project,
        lens,
        window=window,
        topic_ids=topic_ids,
        unit_ids=unit_ids,
        unplaced=unplaced,
    )
    rows = list(
        assignments.order_by(*NEWEST_FIRST).values_list(
            "fact_id", "topic_id", "sub_topic_id"
        )[: limit + 1]
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    wanted = {str(t) for t in topic_ids or []}
    topic_of = _live_topics(
        project, [r[1] for r in rows] + [r[2] for r in rows if r[2]], keep=wanted
    )
    fact_topic = {}
    for fact_id, topic_id, sub_topic_id in rows:
        target = topic_of.get(str(topic_id))
        if wanted and target not in wanted:
            sub_target = topic_of.get(str(sub_topic_id)) if sub_topic_id else None
            target = sub_target if sub_target in wanted else None
        target = target or rest
        if target is not None:
            fact_topic[fact_id] = target
    return fact_topic, truncated


def _joined_rows(
    project,
    *,
    lens: str,
    unit: str,
    window,
    unit_ids,
    topic_ids,
    limit,
    fields,
    exprs,
    rest=None,
    unplaced: bool = False,
) -> tuple[dict, list[dict]] | None:
    """The scope's units with their facts' ``fields`` and ``exprs`` (on the
    fact) in one joined read: ``({fact id: the live topic it counts
    under}, rows)``, the same units and values ``_fact_topics`` and the
    reads of their facts by id give. None when the scope holds more than
    ``limit`` units: only the newest are read then, which that path does.
    The facts are scoped as that path reads them (the project, live, the
    unit kind, started in the window: ``store.with_fact_scope``)."""
    from django.db.models import F

    from tracer.services.topics import store

    scope = _split_scope(
        project,
        lens,
        window=window,
        topic_ids=topic_ids,
        unit_ids=unit_ids,
        unplaced=unplaced,
    )
    # Counted on the assignments alone (and no further than the limit), so
    # a scope over it reads none of its facts here.
    if scope.order_by().values("pk")[: limit + 1].count() > limit:
        return None
    assignments = store.with_fact_scope(scope, project, window).filter(fact__unit=unit)
    named = {f"f_{name}": F(f"fact__{name}") for name in fields}
    rows = list(
        assignments.order_by().values(
            "fact_id", "topic_id", "sub_topic_id", **named, **exprs
        )[: limit + 1]
    )
    if len(rows) > limit:
        return None
    wanted = {str(t) for t in topic_ids or []}
    topic_of = _live_topics(
        project,
        {r["topic_id"] for r in rows} | {r["sub_topic_id"] for r in rows},
        keep=wanted,
    )
    fact_topic = {}
    kept = []
    for row in rows:
        target = topic_of.get(str(row["topic_id"]))
        if wanted and target not in wanted:
            sub = row["sub_topic_id"]
            sub_target = topic_of.get(str(sub)) if sub else None
            target = sub_target if sub_target in wanted else None
        target = target or rest
        if target is None:
            continue
        fact_topic[row["fact_id"]] = target
        fact = {name: row[f"f_{name}"] for name in fields}
        fact.update({key: row[key] for key in exprs})
        kept.append(fact)
    return fact_topic, kept


# The fact fields a live split may read: the unit, then what a measure's
# per-unit reading reads (``_Measure.fields``).
FACT_FIELDS = (
    "id",
    "unit_id",
    "outcome",
    "sentiment",
    "feeling",
    "failure_present",
    "signals",
    "metrics",
)


def _fact_fields(measure: _Measure) -> list[str]:
    """The unit's id and key, and only the fields its measure reads."""
    return list(dict.fromkeys(("id", "unit_id", *measure.fields)))


def _load_live(
    project,
    *,
    lens: str,
    unit: str,
    window,
    unit_ids,
    topic_ids,
    read: _Read,
    measure: _Measure,
    limit: int,
    with_attrs: bool = False,
    rest: str | None = None,
    unplaced: bool = False,
) -> _Loaded:
    from django.db.models.fields.json import KeyTransform

    from tracer.services.topics import store

    fields = _fact_fields(measure)
    if with_attrs:
        fields.append("attrs")

    def exprs(prefix: str) -> dict:
        out = {
            f"raw{i}": KeyTransform(key, prefix + read.source)
            for i, key in enumerate(read.keys)
        }
        if measure.needs:
            out["mraw"] = KeyTransform(measure.needs[1], prefix + measure.needs[0])
        return out

    def unit_of(row, fact_topic) -> dict:
        entries = [row.get(f"raw{i}") for i in range(len(read.keys))]
        return {
            "fact_id": row["id"],
            "unit_id": _canon(row["unit_id"]),
            "topic_id": fact_topic[row["id"]],
            "raw": _read_value(read, entries) if read.keys else None,
            "m": measure.per_unit(row),
            # Without skill file-read evidence (nonspan_attributes).
            "attrs": nonspan_attributes(row.get("attrs")) if with_attrs else None,
        }

    # One joined read when the scope fits the limit, as it mostly does.
    joined = _joined_rows(
        project,
        lens=lens,
        unit=unit,
        window=window,
        unit_ids=unit_ids,
        topic_ids=topic_ids,
        limit=limit,
        fields=fields,
        exprs=exprs("fact__"),
        rest=rest,
        unplaced=unplaced,
    )
    if joined is not None:
        fact_topic, rows = joined
        return _Loaded([unit_of(row, fact_topic) for row in rows], False)

    # More units than the limit: the newest, by their assignments.
    fact_topic, truncated = _fact_topics(
        project,
        lens=lens,
        window=window,
        unit_ids=unit_ids,
        topic_ids=topic_ids,
        limit=limit,
        rest=rest,
        unplaced=unplaced,
    )
    units = []
    for chunk in _chunks(list(fact_topic), FACT_CHUNK):
        facts = store.facts(project, unit=unit, window=window).filter(id__in=chunk)
        for row in facts.values(*fields, **exprs("")):
            units.append(unit_of(row, fact_topic))
    return _Loaded(units, truncated)


# ── Grouped reads (live) ────────────────────────────────────────────────────
# A live split counts its units in the database: one row per topic, value of
# each property read and measure reading, with how many units hold it (and,
# for a continuous measure, the numbers its units hold), instead of one row
# per unit decoded here. The rows fold into the same groups, cells and rows
# as the units read one by one (``_load_live``, what the grouped read is held
# to, and what reads a scope this one can't).
@dataclass
class _GroupPlan:
    """How a measure's per-unit reading is read by a grouped read: the fact
    fields it groups by (alias -> (expression, holds JSON)), the reading of
    a unit from them, and for a continuous measure the number collected per
    row and the reading of a unit that holds one."""

    group: dict
    reading: Callable[[dict], Any]
    number: Any = None
    numbered: Callable[[dict, float], Any] | None = None


@dataclass
class _Grouped:
    # _read_id(read) -> its unit rows ({topic_id, raw, n, ms}).
    by_read: dict
    truncated: bool = False


def _json_type(expr):
    from django.db.models import CharField, Func

    return Func(expr, function="jsonb_typeof", output_field=CharField())


def _number_or_null(entry, text):
    """A stored JSON number as a float (what json decoding gives); NULL for
    any other value."""
    from django.db.models import Case, FloatField, Value, When
    from django.db.models.functions import Cast
    from django.db.models.lookups import Exact

    return Case(
        When(Exact(_json_type(entry), Value("number")), then=Cast(text, FloatField())),
        default=None,
        output_field=FloatField(),
    )


def _unless_number(entry):
    """A stored JSON value unless it is a number (whose units are counted
    with ``_number_or_null``)."""
    from django.db.models import Case, JSONField, Value, When
    from django.db.models.lookups import Exact

    return Case(
        When(Exact(_json_type(entry), Value("number")), then=Value(None)),
        default=entry,
        output_field=JSONField(),
    )


def _group_plan(measure: _Measure) -> _GroupPlan | None:
    """The grouped read of a measure's per-unit reading: each unit's reading
    is ``measure.per_unit`` of the fields grouped (or of its number). A
    measure no unit has a reading of reads no field of it: the units are
    counted by topic and value alone. None for a reading of any other kind."""
    from django.db.models import Case, F, JSONField, Value, When
    from django.db.models.fields.json import KeyTextTransform, KeyTransform
    from django.db.models.lookups import Exact

    if measure.fallback:
        return _GroupPlan({}, lambda g: None)
    per_unit = measure.per_unit
    mid = measure.id
    if mid in _RATE_OUTCOMES:
        return _GroupPlan(
            {"m_outcome": (F("fact__outcome"), False)},
            lambda g: per_unit({"outcome": g["m_outcome"]}),
        )
    if mid == "error_share":
        return _GroupPlan(
            {
                "m_errors": (KeyTransform("error_count", "fact__metrics"), True),
                "m_failure": (F("fact__failure_present"), False),
            },
            lambda g: per_unit(
                {
                    "metrics": {"error_count": g["m_errors"]},
                    "failure_present": g["m_failure"],
                }
            ),
        )
    if mid in ("cost_per_session", "latency_p50", "latency_p95"):
        name = "cost_usd" if mid == "cost_per_session" else "latency_ms"
        entry = KeyTransform(name, "fact__metrics")
        return _GroupPlan(
            {"m_other": (_unless_number(entry), True)},
            lambda g: per_unit({"metrics": {name: g["m_other"]}}),
            number=_number_or_null(entry, KeyTextTransform(name, "fact__metrics")),
            numbered=lambda g, x: per_unit({"metrics": {name: x}}),
        )
    if mid == "sentiment_avg":
        return _GroupPlan(
            {"m_sentiment": (F("fact__sentiment"), False)},
            lambda g: per_unit({"sentiment": g["m_sentiment"]}),
        )
    if mid in _SIGNALS:
        signal = _SIGNALS[mid]
        return _GroupPlan(
            {"m_signal": (KeyTransform(signal, "fact__signals"), True)},
            lambda g: per_unit({"signals": {signal: g["m_signal"]}}),
        )
    if mid in _FEELINGS:
        return _GroupPlan(
            {"m_feeling": (F("fact__feeling"), False)},
            lambda g: per_unit({"feeling": g["m_feeling"]}),
        )
    if measure.needs and measure.needs[0] == "evals":
        result = KeyTransform(measure.needs[1], "fact__evals")
        score = KeyTransform("score", result)
        return _GroupPlan(
            {
                "m_passed": (KeyTransform("passed", result), True),
                "m_score": (_unless_number(score), True),
            },
            lambda g: per_unit(
                {"mraw": {"passed": g["m_passed"], "score": g["m_score"]}}
            ),
            number=_number_or_null(score, KeyTextTransform("score", result)),
            numbered=lambda g, x: per_unit(
                {"mraw": {"passed": g["m_passed"], "score": x}}
            ),
        )
    from tracer.services.topics import measures

    voted = measures.votes_key(mid)
    if voted is not None:
        return _GroupPlan(
            {"m_vote": (measures.vote_value(voted, "fact__"), False)},
            # A raw read may give the number as a Decimal.
            lambda g: None if g["m_vote"] is None else float(g["m_vote"]),
        )
    if measure.needs and measure.needs[0] == "attrs":
        key = measure.needs[1]
        entry = KeyTransform(key, "fact__attrs")
        flag = Case(
            When(Exact(_json_type(entry), Value("boolean")), then=entry),
            default=None,
            output_field=JSONField(),
        )
        return _GroupPlan(
            {"m_flag": (flag, True)},
            lambda g: per_unit({"mraw": g["m_flag"]}),
            number=_number_or_null(entry, KeyTextTransform(key, "fact__attrs")),
            numbered=lambda g, x: per_unit({"mraw": x}),
        )
    return None


def _read_columns(read: _Read) -> list:
    """The stored entries a property's value is read from, one column each:
    an attribute's value, or an eval result's label and passed."""
    from django.db.models.fields.json import KeyTransform

    if read.source == "evals":
        columns = []
        for key in read.keys:
            result = KeyTransform(key, "fact__evals")
            columns += [KeyTransform("label", result), KeyTransform("passed", result)]
        return columns
    return [KeyTransform(key, "fact__attrs") for key in read.keys]


def _read_entries(read: _Read, values: list) -> list:
    """The entries ``_read_value`` reads, from the columns' values."""
    if read.source == "evals":
        return [
            {"label": values[i], "passed": values[i + 1]}
            for i in range(0, len(values), 2)
        ]
    return values


def _loads(text):
    return None if text is None else json.loads(text)


def _newest(scope, limit: int) -> tuple[Any, bool]:
    """``(the newest limit assignments of scope, whether older ones were
    left out)``. Over the limit the newest are the scope from the
    limit-th newest start on, a bound the window index reads directly,
    so a big week reads only them and not every assignment of the table
    by id. When the next older assignment started at that same instant,
    the limit newest are picked within the same bound in NEWEST_FIRST's
    order, so a tie reads the same assignments every time, as
    ``_fact_topics`` does.

    The bound is read by one statement and the assignments by the next,
    so they can disagree by what is written or deleted in between: an
    assignment written then that starts at or after the bound is read too
    (the read then holds that many more than the limit), and one deleted
    then is not read and not replaced by an older one. Either way it is
    a few assignments at the bound of a read over the limit, which the
    answer already notes as its newest only. A shared copy of that answer
    (``shared_read``) lasts until the lens's data stamp moves
    (``analytics.lens_stamp`` says which writes move it), and at most
    OVERVIEW_CACHE_S."""
    edge = list(
        scope.order_by("-started_at").values_list("started_at", flat=True)[
            limit - 1 : limit + 1
        ]
    )
    if len(edge) < 2:
        return scope, False
    bounded = scope.filter(started_at__gte=edge[0])
    if edge[1] < edge[0]:
        return bounded, True
    newest = bounded.order_by(*NEWEST_FIRST).values("fact_id")[:limit]
    return bounded.filter(fact_id__in=newest), True


def _grouped_live(
    project,
    *,
    lens: str,
    unit: str,
    window,
    unit_ids,
    topic_ids,
    reads: list[_Read],
    measure: _Measure,
    limit: int,
    rest: str | None = None,
    unplaced: bool = False,
) -> _Grouped | None:
    """The live units of the scope ``_load_live`` reads, counted by topic,
    each read's value and the measure's reading, in one grouped read for
    every property in ``reads``. None for a measure with no grouped read
    (``_group_plan``), or without a property to read. ``rest`` and
    ``unplaced``: ``_fact_topics``."""
    from django.db import connections
    from django.db.models import F

    from tracer.services.topics import store

    plan = _group_plan(measure)
    read_cols = [_read_columns(read) for read in reads]
    width = max((len(cols) for cols in read_cols), default=0)
    if plan is None or not width:
        return None
    scope = _split_scope(
        project,
        lens,
        window=window,
        topic_ids=topic_ids,
        unit_ids=unit_ids,
        unplaced=unplaced,
    )
    # Counted on the assignments alone, as the unit reads count them: a scope
    # over the limit reads only its newest assignments.
    scope, truncated = _newest(scope, limit)
    assignments = store.with_fact_scope(scope, project, window).filter(fact__unit=unit)

    wanted = {str(t) for t in topic_ids or []}
    columns: dict = {"g_topic": F("topic_id")}
    if wanted:
        columns["g_sub"] = F("sub_topic_id")
    names = []
    for j, cols in enumerate(read_cols):
        names.append([f"r{j}_{i}" for i in range(len(cols))])
        columns.update(zip(names[-1], cols, strict=True))
    for alias, (expr, _) in plan.group.items():
        columns[alias] = expr
    if plan.number is not None:
        columns["g_num"] = plan.number
    inner = assignments.order_by().values(**columns)
    inner_sql, params = store.sql_of(inner)

    def text(alias: str) -> str:
        return f'u."{alias}"::text'

    # Each unit once per property read: (read index, its columns as text).
    values_sql = ", ".join(
        "({}, {})".format(
            j, ", ".join([text(a) for a in cols] + ["NULL::text"] * (width - len(cols)))
        )
        for j, cols in enumerate(names)
    )
    keys = [f"kv.v{i}" for i in range(width)]
    groups = ['u."g_topic"', *(['u."g_sub"'] if wanted else []), "kv.i", *keys]
    groups += [
        text(alias) if is_json else f'u."{alias}"'
        for alias, (_, is_json) in plan.group.items()
    ]
    select = [*groups, "COUNT(*)"]
    if plan.number is not None:
        select.append('ARRAY_AGG(u."g_num")')
    kv_columns = ", ".join(f"v{i}" for i in range(width))
    sql = (
        f"SELECT {', '.join(select)} FROM ({inner_sql}) AS u "
        f"CROSS JOIN LATERAL (VALUES {values_sql}) AS kv(i, {kv_columns}) "
        f"GROUP BY {', '.join(groups)}"
    )
    with connections[inner.db].cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    seen = {row[0] for row in rows}
    if wanted:
        seen |= {row[1] for row in rows if row[1]}
    topic_of = _live_topics(project, seen, keep=wanted)
    head = 2 if wanted else 1
    plan_aliases = list(plan.group)
    by_read: dict = {_read_id(read): [] for read in reads}
    for row in rows:
        target = topic_of.get(str(row[0]))
        if wanted and target not in wanted:
            sub = row[1]
            sub_target = topic_of.get(str(sub)) if sub else None
            target = sub_target if sub_target in wanted else None
        target = target or rest
        if target is None:
            continue
        j = row[head]
        read = reads[j]
        stored = [_loads(v) for v in row[head + 1 : head + 1 + len(names[j])]]
        at = head + 1 + width
        g = {}
        for alias in plan_aliases:
            value = row[at]
            g[alias] = _loads(value) if plan.group[alias][1] else value
            at += 1
        n = int(row[at])
        numbered = plan.numbered
        numbers = (
            [x for x in row[at + 1] or () if x is not None]
            if plan.number is not None and numbered is not None
            else []
        )
        ms = [(numbered(g, x), 1) for x in numbers] if numbered is not None else []
        if n > len(numbers):
            ms.append((plan.reading(g), n - len(numbers)))
        by_read[_read_id(read)].append(
            {
                "topic_id": target,
                "raw": _read_value(read, _read_entries(read, stored)),
                "n": n,
                "ms": ms,
            }
        )
    return _Grouped(by_read, truncated)


def _bridge_unit_data(project, ids: list[str], window, reader: str) -> dict:
    """unit_data reads for the bridge's sessions, 500 at a time, keyed by
    canonical id; empty when the reader is not installed."""
    try:
        from tracer.services.topics import unit_data
    except ImportError:
        return {}
    read = getattr(unit_data, reader, None)
    if read is None:
        return {}
    out = {}
    for chunk in _chunks(ids, UNIT_DATA_CHUNK):
        for unit_id, data in (
            read(str(project.id), "sessions", chunk, window) or {}
        ).items():
            out[_canon(unit_id)] = data if isinstance(data, dict) else {}
    return out


def _load_bridge(
    project,
    run,
    *,
    lens: str,
    window,
    unit_ids,
    topic_ids,
    read: _Read,
    measure: _Measure,
    with_attrs: bool = False,
) -> _Loaded:
    from tracer.services.topics import store

    allowed = {_canon(i) for i in unit_ids} if unit_ids is not None else None
    wanted = {str(t) for t in topic_ids or []}
    kept = []
    for fact in store.report_facts(run, lens) or []:
        unit_id = _canon(fact.get("unit_id"))
        if not unit_id or (allowed is not None and unit_id not in allowed):
            continue
        topic_id = fact.get("topic_id")
        topic_id = str(topic_id) if topic_id not in (None, "") else None
        if wanted and topic_id not in wanted:
            sub_topic_id = fact.get("sub_topic_id")
            topic_id = (
                str(sub_topic_id)
                if sub_topic_id and str(sub_topic_id) in wanted
                else None
            )
        if topic_id is None:
            continue
        kept.append((unit_id, topic_id, fact))

    ids = [unit_id for unit_id, _, _ in kept]
    measure_reads = measure.needs[0] if measure.needs else None
    need_attrs = bool(
        with_attrs or (read.source == "attrs" and read.keys) or measure_reads == "attrs"
    )
    need_evals = bool(
        (read.source == "evals" and read.keys) or measure_reads == "evals"
    )
    attrs = (
        _bridge_unit_data(project, ids, window, "attrs_for_units")
        if need_attrs and ids
        else {}
    )
    evals = (
        _bridge_unit_data(project, ids, window, "evals_for_units")
        if need_evals and ids
        else {}
    )

    units = []
    for unit_id, topic_id, fact in kept:
        # Without skill file-read evidence (nonspan_attributes).
        unit_attrs = nonspan_attributes(attrs.get(unit_id) or {})
        unit_evals = evals.get(unit_id) or {}
        stored = unit_evals if read.source == "evals" else unit_attrs
        row = dict(fact)
        if measure.needs:
            source = unit_evals if measure.needs[0] == "evals" else unit_attrs
            row["mraw"] = source.get(measure.needs[1])
        units.append(
            {
                "fact_id": None,
                "unit_id": unit_id,
                "topic_id": topic_id,
                "raw": _read_value(read, [stored.get(k) for k in read.keys])
                if read.keys
                else None,
                "m": measure.per_unit(row),
                "attrs": unit_attrs if with_attrs else None,
            }
        )
    return _Loaded(units, False)


def _topic_names(project, run, topic_ids: set) -> dict[str, str]:
    if run is not None:
        categories = (run.result or {}).get("categories") or []
        return {
            str(c.get("id")): str(c.get("name") or c.get("id"))
            for c in categories
            if isinstance(c, dict) and c.get("id") is not None
        }
    from tracer.models.topics import Topic

    clean = [t for t in topic_ids if t]
    return {
        str(topic_id): name
        for topic_id, name in Topic.objects.filter(
            project=project, id__in=clean
        ).values_list("id", "name")
    }


# ── Suggested splits (F130) ─────────────────────────────────────────────────
def _observed_type(values: set) -> str:
    if values == {"bool"}:
        return "bool"
    if values == {"number"}:
        return "number"
    return "string"


def _type_name(value) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    return "string"


def _group_text(name: str, value: dict) -> str:
    label = str(value["label"])
    if value.get("cut") is not None or label.startswith(_RANGE_START):
        return f"{name} {label}"
    return f"{name} = {label}"


def _candidates(coverage: Counter, observed: dict, exclude: set) -> list[tuple]:
    """The keys a suggestion may name, as (key, units, value type, kind): the
    most covered SUGGEST_MAX_KEYS that can split."""
    candidates = []
    for key, count in coverage.items():
        if key.startswith("annotation.") or key in NOT_GROUPS or key in exclude:
            continue
        # A key whose values are never read back is never suggested.
        if reserved_value_key(key):
            continue
        value_type = _observed_type(observed[key])
        kind = "system" if key in SYSTEM_DIMS else "attribute"
        ok, _ = eligible({"key": key, "type": kind, "value_type": value_type})
        if ok:
            candidates.append((key, count, value_type, kind))
    candidates.sort(key=lambda c: (-c[1], c[0]))
    return candidates[:SUGGEST_MAX_KEYS]


def _score(key, kind, value_type, units, measure: _Measure, value_of) -> dict | None:
    """How much one key's values explain (the gaps' squares weighted by
    units) and its worst clear gap; None for a key folded into Other or
    with no value clearly worse. ``units`` hold the key's value as raw."""
    groups = _value_groups(units)
    if groups["kind"] == "topN":
        return None
    by_v = {v["v"]: v for v in groups["values"]}
    weighted = 0.0
    total = 0
    best = None
    for row in _topic_rows(units, groups["values"], measure, value_of):
        for cell in row["cells"]:
            if cell["special"] or cell["value"] is None or cell["gap"] is None:
                continue
            weighted += cell["measured"] * cell["gap"] ** 2
            total += cell["measured"]
            if cell["worse"] and (best is None or cell["gap"] < best[0] - EPS):
                best = (
                    cell["gap"],
                    row["topic_id"],
                    by_v[cell["v"]],
                    cell["value"],
                    cell.get("rest"),
                )
    if best is None:
        return None
    return {
        "key": key,
        "kind": kind,
        "value_type": value_type,
        "score": weighted / total if total else 0.0,
        "best": best,
    }


def _rank(units, measure: _Measure, value_of, names: dict, exclude: set) -> list[dict]:
    """The keys whose values explain the biggest gaps, best first (≤3)."""
    coverage: Counter = Counter()
    observed: dict[str, set] = defaultdict(set)
    for u in units:
        for key, value in (u.get("attrs") or {}).items():
            value = _norm(value)
            if value is None:
                continue
            coverage[key] += 1
            observed[key].add(_type_name(value))
    scored = []
    for key, _, value_type, kind in _candidates(coverage, observed, exclude):
        for u in units:
            u["raw"] = _norm((u.get("attrs") or {}).get(key))
        entry = _score(key, kind, value_type, units, measure, value_of)
        if entry is not None:
            entry["distinct"] = len({u["raw"] for u in units if u["raw"] is not None})
            scored.append(entry)
    return _suggestions(scored, measure, names)


def _suggestions(scored: list[dict], measure: _Measure, names: dict) -> list[dict]:
    """The best SUGGEST_LIMIT scored keys as E15 items."""
    scored.sort(key=lambda s: (-round(s["score"], 12), s["key"]))

    unit_word = " points " if measure.unit == "pct" else "% "
    direction = "lower" if measure.hib else "higher"
    arrow = "↓" if measure.hib else "↑"
    items = []
    for index, entry in enumerate(scored[:SUGGEST_LIMIT]):
        gap, topic_id, value, group_value, rest_value = entry["best"]
        key = entry["key"]
        # The reason names the key as the label does ("Plan tier").
        name = property_label(key)
        points = _round_half_up(abs(gap) * 100)
        topic_name = names.get(str(topic_id)) or str(topic_id)
        items.append(
            {
                "key": key,
                "label": name,
                "type": entry["kind"],
                "value_type": entry["value_type"],
                "gap": _r4(gap),
                "gap_label": _gap_label(gap, measure, arrow),
                "topic_id": str(topic_id),
                "why": f"{_group_text(name, value)} is {points}{unit_word}{direction} on {topic_name}",
                "top": index == 0,
                "distinct": entry.get("distinct"),
                # The worst group's own value and the rest of its topic's,
                # for a card that draws the one against the other.
                "group_value": _r4(group_value),
                "rest_value": _r4(rest_value),
            }
        )
    return items


def _suggest(
    project,
    *,
    lens,
    measure: _Measure,
    window,
    unit_ids,
    source,
    run,
    topic_ids,
    exclude: set,
    beside=(),
    found: list | None = None,
) -> list[dict]:
    if measure.fallback:
        # The thumbs-down rate, or an id nothing reads: none is suggested.
        return []
    blank = _Read("attrs", (), "last_root_span")
    if source == BRIDGE:
        if run is None:
            return []
        loaded = _load_bridge(
            project,
            run,
            lens=lens,
            window=window,
            unit_ids=unit_ids,
            topic_ids=topic_ids,
            read=blank,
            measure=measure,
            with_attrs=True,
        )
        units = loaded.units[:SUGGEST_MAX_UNITS]
    else:
        return _suggest_live(
            project,
            lens=lens,
            measure=measure,
            window=window,
            unit_ids=unit_ids,
            topic_ids=topic_ids,
            exclude=exclude,
            beside=beside,
            found=found,
        )
    if not units:
        return []
    names = _topic_names(project, run, {u["topic_id"] for u in units})
    return _rank(units, measure, _value_fn(measure), names, exclude)


@functools.cache
def _blank_chars() -> str:
    """The characters ``str.strip()`` takes off (what ``_norm`` trims)."""
    return "".join(c for c in map(chr, range(0x3001)) if c.isspace())


def reserved_key_sql(column: str, bind=None) -> tuple[str, list]:
    """SQL that is true where ``column``, a stored attribute key, is one
    ``reserved_value_key`` refuses: the skill file-read evidence namespace
    as whole segments, and the ``fi`` and ``fi.skill`` containers. A jsonb
    key holds no NUL character, so none is removed first.

    Each value is a ``%s`` placeholder, the values returned in order; or,
    given ``bind``, the placeholder ``bind(value)`` returns (a named one),
    and no values are returned."""
    values: list = []

    def placeholder(value) -> str:
        if bind is not None:
            return str(bind(value))
        values.append(value)
        return "%s"

    namespace = PREFIX[:-1]
    sql = (
        f"({column} = ANY({placeholder([namespace, *CONTAINER_KEYS])}) "
        f"OR left({column}, {placeholder(len(PREFIX))}) = {placeholder(PREFIX)} "
        f"OR strpos({column}, {placeholder(f'.{PREFIX}')}) > 0 "
        f"OR right({column}, {placeholder(len(namespace) + 1)}) "
        f"= {placeholder(f'.{namespace}')})"
    )
    return sql, values


# Text holding this may hold skill file-read evidence (or a backslash escape
# that spells it): such a value is read in Python, as split reads it.
EVIDENCE_MARK = "files_read"


def may_hold_evidence_sql(value: str) -> tuple[str, list]:
    """SQL that is true where the jsonb ``value`` may read otherwise without
    skill file-read evidence (``stored_attribute_value``), so it is read in
    Python; false where it reads as stored. Text does when it holds
    ``EVIDENCE_MARK`` or a backslash (an escape may spell it); a map or a
    list when its JSON text holds either, or a ``fi`` or ``fi.skill`` key
    (a container, read as one at any depth)."""
    text = f"({value} #>> '{{}}')"
    json_text = f"({value})::text"
    containers = " ".join(f"OR strpos({json_text}, %s) > 0" for _ in CONTAINER_KEYS)
    sql = (
        f"((jsonb_typeof({value}) = 'string' AND (strpos({text}, %s) > 0 "
        f"OR strpos({text}, chr(92)) > 0)) "
        f"OR (jsonb_typeof({value}) IN ('object', 'array') "
        f"AND (strpos({json_text}, %s) > 0 OR strpos({json_text}, chr(92)) > 0 "
        f"{containers})))"
    )
    params = [
        EVIDENCE_MARK,
        EVIDENCE_MARK,
        *(json.dumps(key) for key in CONTAINER_KEYS),
    ]
    return sql, params


def _covered(key: str, stored: str):
    """A stored value that may hold skill file-read evidence, as ``_rank``
    reads it from a unit's cleaned attributes (``nonspan_attributes``):
    the value without the evidence, or None when nothing of it is left."""
    value = nonspan_attributes({key: json.loads(stored)}).get(key)
    return None if _norm(value) is None else value


def _key_coverage(
    project, *, lens: str, unit: str, window, unit_ids, topic_ids
) -> tuple[Counter, dict, Counter, bool]:
    """Over the scope's newest SUGGEST_MAX_UNITS units (as the unit reads
    take them: by their assignments, then their facts): each attribute key's
    units holding a value (``_norm``), the types of its values, its distinct
    stored values, and whether older units were left out. One grouped read
    of the units' stored keys.

    A key whose values are never read back (``reserved_value_key``) is left
    out of the read. A value that may hold skill file-read evidence
    (``may_hold_evidence_sql``) comes back on a row of its own and is read
    here without the evidence (``_covered``): one that reads as nothing holds
    no value. Each such value counts as a distinct value of its own."""
    from django.db import connections
    from django.db.models import F

    from tracer.services.topics import store

    fact_topic, truncated = _fact_topics(
        project,
        lens=lens,
        window=window,
        unit_ids=unit_ids,
        topic_ids=topic_ids,
        limit=SUGGEST_MAX_UNITS,
    )
    coverage: Counter = Counter()
    observed: dict[str, set] = defaultdict(set)
    distinct: Counter = Counter()
    if not fact_topic:
        return coverage, observed, distinct, truncated
    facts = store.facts(project, unit=unit, window=window)
    inner = facts.order_by().values(g_id=F("id"), g_attrs=F("attrs"))
    inner_sql, params = store.sql_of(inner)
    reserved_sql, reserved_params = reserved_key_sql("e.key")
    suspect_sql, suspect_params = may_hold_evidence_sql("e.value")
    # Each key's stored values, but JSON null and text that trims to nothing
    # (as ``_norm`` reads them); a value that may hold evidence on its own.
    sql = (
        "SELECT e.key, jsonb_typeof(e.value), COUNT(*), COUNT(DISTINCT e.value), "
        f"(CASE WHEN {suspect_sql} THEN e.value END)::text "
        f"FROM ({inner_sql}) AS u CROSS JOIN LATERAL jsonb_each("
        """CASE WHEN jsonb_typeof(u."g_attrs") = 'object' THEN u."g_attrs" """
        "ELSE '{}'::jsonb END) AS e "
        """WHERE u."g_id" = ANY(%s) AND jsonb_typeof(e.value) <> 'null' """
        "AND NOT (jsonb_typeof(e.value) = 'string' "
        "AND btrim(left(e.value #>> '{}', %s), %s) = '') "
        f"AND NOT {reserved_sql} "
        "GROUP BY 1, 2, 5"
    )
    with connections[inner.db].cursor() as cursor:
        cursor.execute(
            sql,
            [
                *suspect_params,
                *params,
                list(fact_topic),
                VALUE_MAX_CHARS,
                _blank_chars(),
                *reserved_params,
            ],
        )
        rows = cursor.fetchall()
    types = {"boolean": "bool", "number": "number"}
    cleaned: dict[str, set] = defaultdict(set)
    for key, kind, n, values, stored in rows:
        if reserved_value_key(key):
            continue
        if stored is not None:
            value = _covered(key, stored)
            if value is None:
                continue
            coverage[key] += int(n)
            observed[key].add(_type_name(value))
            cleaned[key].add(json.dumps(value, sort_keys=True, default=str))
            continue
        coverage[key] += int(n)
        observed[key].add(types.get(kind, "string"))
        # Values of two types are never equal: their counts add up.
        distinct[key] += int(values)
    for key, values in cleaned.items():
        distinct[key] += len(values)
    return coverage, observed, distinct, truncated


def _kept_coverage(
    project, *, lens: str, unit: str, window, unit_ids, topic_ids, fresh=False
) -> tuple[Counter, dict, Counter, bool]:
    """``_key_coverage``, kept KEYS_KEPT_S for the same scope, so the
    suggestions and the attribute list of one picker read the keys once.
    ``fresh`` reads them again (the suggestions do), and keeps that."""
    body = {
        "project": str(project.id),
        "lens": lens,
        "unit": unit,
        "window": [str(window[0]), str(window[1])],
        "units": (
            None
            if unit_ids is None
            else hashlib.sha1(
                "\n".join(sorted(str(u) for u in unit_ids)).encode(),
                usedforsecurity=False,
            ).hexdigest()
        ),
        "topics": sorted(str(t) for t in topic_ids or []),
    }
    digest = hashlib.sha1(
        json.dumps(body, sort_keys=True).encode(), usedforsecurity=False
    ).hexdigest()
    key = f"{KEYS_PREFIX}:{digest}"
    kept = None if fresh else cache.get(key)
    if isinstance(kept, tuple) and len(kept) == 4:
        freshness.note_within(KEYS_KEPT_S)
        return kept
    found = _key_coverage(
        project,
        lens=lens,
        unit=unit,
        window=window,
        unit_ids=unit_ids,
        topic_ids=topic_ids,
    )
    cache.set(key, found, KEYS_KEPT_S)
    return found


def attribute_keys(project, *, lens: str, window, unit_ids, topic_id=None) -> list:
    """The attribute keys the scope's newest units hold, most held first (at
    most ATTRIBUTE_KEYS_MAX): ``[{key, value_type, distinct, units}]``, so a
    picker lists the attributes Topics can split by even where the property
    catalog lists none (``attribute_keys_read``)."""
    found, _ = attribute_keys_read(
        project, lens=lens, window=window, unit_ids=unit_ids, topic_id=topic_id
    )
    return found


def attribute_keys_read(
    project, *, lens: str, window, unit_ids, topic_id=None
) -> tuple[list, bool]:
    """``attribute_keys``, and whether they are every key the scope's units
    hold: read from all of its units (a split reads up to SPLIT_MAX_UNITS,
    the keys only the newest SUGGEST_MAX_UNITS) and not cut at
    ATTRIBUTE_KEYS_MAX. Only then does a key missing from them hold no value
    in the scope. The keys suggestions read (``_key_coverage``), with the
    server's own split keys and annotations left out."""
    coverage, observed, distinct, truncated = _kept_coverage(
        project,
        lens=lens,
        unit=_config_unit(project),
        window=window,
        unit_ids=unit_ids,
        topic_ids=[str(topic_id)] if topic_id else None,
    )
    found: list[dict] = []
    for key, units in sorted(coverage.items(), key=lambda item: (-item[1], item[0])):
        if key.startswith("annotation.") or key in NOT_GROUPS or key in SYSTEM_DIMS:
            continue
        # A key whose values are never read back is never listed.
        if reserved_value_key(key):
            continue
        found.append(
            {
                "key": key,
                "value_type": _observed_type(observed[key]),
                "distinct": int(distinct[key]),
                "units": int(units),
            }
        )
        if len(found) >= ATTRIBUTE_KEYS_MAX:
            break
    # A list at its cap may leave keys out, as may a read of the newest units.
    return found, not truncated and len(found) < ATTRIBUTE_KEYS_MAX


def _suggest_live(
    project,
    *,
    lens,
    measure: _Measure,
    window,
    unit_ids,
    topic_ids,
    exclude: set,
    beside=(),
    found: list | None = None,
) -> list[dict]:
    """Suggested on live Topics: the keys the scope's newest units hold, each
    scored on every unit a split of it reads (SPLIT_MAX_UNITS), so a
    suggestion's gap is the one Split view shows. Counted in the database:
    the keys in one grouped read, then every key's values in another.
    ``found`` takes that second read's units, with the values of ``beside``
    (properties the caller may split by next) that the newest units hold,
    for ``read_batch(known=...)``."""
    unit = _config_unit(project)
    coverage, observed, distinct, _ = _kept_coverage(
        project,
        lens=lens,
        unit=unit,
        window=window,
        unit_ids=unit_ids,
        topic_ids=topic_ids,
        fresh=True,
    )
    # A key holding more than SUGGEST_MAX_DISTINCT values among the newest
    # units folds into Other however they trim (a number never does).
    keys = [
        candidate
        for candidate in _candidates(coverage, observed, exclude)
        if candidate[2] == "number" or distinct[candidate[0]] <= SUGGEST_MAX_DISTINCT
    ]
    if not keys:
        return []
    reads = [_Read("attrs", (key,), "last_root_span") for key, *_ in keys]
    read_ids = {_read_id(read) for read in reads}
    more = [
        read
        for read in (_read_spec(prop) for prop in beside if eligible(prop)[0])
        if _read_id(read) not in read_ids and any(coverage[key] for key in read.keys)
    ]
    grouped = _grouped_live(
        project,
        lens=lens,
        unit=unit,
        window=window,
        unit_ids=unit_ids,
        topic_ids=topic_ids,
        reads=reads + more,
        measure=measure,
        limit=SPLIT_MAX_UNITS,
    )
    if grouped is None:
        return []
    if found is not None:
        found.append(grouped)
    value_of = _counted_value_fn(measure)
    scored = []
    topic_ids_seen: set = set()
    for (key, _, value_type, kind), read in zip(keys, reads, strict=True):
        units = grouped.by_read[_read_id(read)]
        topic_ids_seen |= {u["topic_id"] for u in units}
        entry = _score(key, kind, value_type, units, measure, value_of)
        if entry is not None:
            # How many values it holds among the newest units ("4 values").
            entry["distinct"] = int(distinct[key])
            scored.append(entry)
    names = _topic_names(project, None, topic_ids_seen)
    return _suggestions(scored, measure, names)


@pg_memory.parallel_fallback()
def suggest(
    project,
    *,
    lens: str,
    measure_id: str,
    window,
    unit_ids,
    source: str,
    run_id,
    topic_id,
    beside=(),
    found: list | None = None,
) -> list[dict]:
    """The properties whose values explain the biggest gaps on the measure,
    best first (≤3; E15 items). Deterministic; no model. On live Topics each
    gap is read on the units a split of the property reads, so it is the gap
    Split view shows; ``beside`` and ``found``: ``_suggest_live``."""
    run = _run(project, run_id) if source == BRIDGE else None
    return _suggest(
        project,
        lens=lens,
        measure=_measure(measure_id, source, project, lens),
        window=window,
        unit_ids=unit_ids,
        source=source,
        run=run,
        topic_ids=[str(topic_id)] if topic_id else None,
        exclude=set(),
        beside=beside,
        found=found,
    )


# ── The split (E14) ─────────────────────────────────────────────────────────
def _result(prop_out: dict, rule: str, **fields) -> dict:
    result: dict[str, Any] = {
        "property": prop_out,
        "rule": rule,
        "note": None,
        "values": [],
        "rows": [],
        "other": None,
        "quiet_count": 0,
        "sessions_total": 0,
        "floor": FLOOR_SESSIONS,
        "blocked": None,
    }
    result.update(fields)
    return result


def _padded(found, project, lens, window, unit_ids, topic_ids, exclude) -> list:
    """A blocked split's suggestions, up to SUGGEST_LIMIT: the scored ones,
    then the attributes that still hold two or more values in the scope,
    most held first. A filter keeping one Model value left one suggestion
    (Prompt version) where Channel and Country still varied: only keys with
    a clear gap are scored, but any key that varies can be split."""
    named = {item["key"] for item in found}
    topic_id = topic_ids[0] if topic_ids and len(topic_ids) == 1 else None
    try:
        held = attribute_keys(
            project, lens=lens, window=window, unit_ids=unit_ids, topic_id=topic_id
        )
    except Exception:  # noqa: BLE001 - the scored suggestions still stand
        logger.warning("topics_split_blocked_keys_unreadable", exc_info=True)
        _degraded("blocked_keys_unreadable")
        return list(found)
    padded = list(found)
    for entry in held:
        key = entry["key"]
        if len(padded) >= SUGGEST_LIMIT:
            break
        if key in exclude or key in named or int(entry.get("distinct") or 0) < 2:
            continue
        ok, _ = eligible(
            {"key": key, "type": "attribute", "value_type": entry["value_type"]}
        )
        if ok:
            padded.append({"key": key, "label": property_label(key)})
            named.add(key)
    return padded


def _blocked(reason: str, message: str, suggestions=None) -> dict:
    return {
        "reason": reason,
        "message": message,
        "suggestions": [
            {"key": s["key"], "label": s["label"]} for s in suggestions or []
        ][:SUGGEST_LIMIT],
    }


@pg_memory.parallel_fallback()
def split(
    project,
    *,
    lens: str,
    prop: dict,
    measure_id: str,
    window,
    unit_ids,
    topic_ids,
    source: str,
    run_id,
    filters: list,
    with_other: bool = False,
) -> dict:
    """Each topic's units grouped by one property's values, every value set
    against the rest of its topic (E14 result). ``with_other``: a live split of
    the whole lens also counts the units in none of its topics, in the values'
    counts and in a row of their own (``other``), as the Topics list does;
    under the lens's own Other topic when it has one."""
    prop = dict(prop or {})
    key, label, read, prop_out = _prop_parts(prop)

    ok, reason = eligible(prop)
    if not ok:
        # eligible() gives a reason whenever it refuses.
        assert reason is not None
        return _result(prop_out, read.rule, blocked=_blocked("ineligible", reason))

    asked = _measure(measure_id, source, project, lens)
    measure = (
        asked if source == BRIDGE else _live_measure(project, measure_id, window, lens)
    )
    run = _run(project, run_id) if source == BRIDGE else None
    unit = "sessions" if source == BRIDGE else _config_unit(project)
    unit_many = _unit_many(project, unit, source)

    def suggestions(exclude: set) -> list[dict]:
        found = _suggest(
            project,
            lens=lens,
            # As ``suggest`` reads it, so both name the same properties.
            measure=asked,
            window=window,
            unit_ids=unit_ids,
            source=source,
            run=run,
            topic_ids=topic_ids,
            exclude=exclude,
        )
        if source == BRIDGE or len(found) >= SUGGEST_LIMIT:
            return found
        return _padded(found, project, lens, window, unit_ids, topic_ids, exclude)

    if source == BRIDGE:
        loaded = (
            _load_bridge(
                project,
                run,
                lens=lens,
                window=window,
                unit_ids=unit_ids,
                topic_ids=topic_ids,
                read=read,
                measure=measure,
            )
            if run is not None
            else _Loaded()
        )
        if len(loaded.units) < FLOOR_SESSIONS:
            return _result(
                prop_out,
                read.rule,
                sessions_total=len(loaded.units),
                blocked=_blocked("below_floor", FLOOR_MESSAGE),
            )
        value_of = _value_fn(measure)
    else:
        rest = None
        if with_other and not topic_ids:
            from tracer.services.topics import analytics

            rest = analytics.catch_all(project, lens) or OTHER

        def load(unplaced: bool) -> tuple[_Loaded, Callable]:
            scope: dict[str, Any] = {
                "lens": lens,
                "unit": unit,
                "window": window,
                "unit_ids": unit_ids,
                "topic_ids": topic_ids,
                "measure": measure,
                "limit": SPLIT_MAX_UNITS,
                "rest": rest,
                "unplaced": unplaced,
            }
            grouped = _grouped_live(project, reads=[read], **scope)
            if grouped is None:
                return _load_live(project, read=read, **scope), _value_fn(measure)
            units = grouped.by_read[_read_id(read)]
            return _Loaded(units, grouped.truncated), _counted_value_fn(measure)

        # The topics' units are the same with and without the others beside
        # them: each has a limit of its own.
        loaded, value_of = load(unplaced=False)
        if rest is not None:
            others, _ = load(unplaced=True)
            loaded = _Loaded(
                [*loaded.units, *others.units], loaded.truncated, others.truncated
            )
    return _finish(
        prop_out,
        read,
        key=key,
        label=label,
        loaded=loaded,
        measure=measure,
        value_of=value_of,
        filters=filters,
        unit_many=unit_many,
        suggestions=suggestions,
    )


def _prop_parts(prop: dict) -> tuple[str, str, _Read, dict]:
    """(key, label, how it is read, the result's property) of a property."""
    key = str(prop.get("key") or "")
    kind = str(prop.get("type") or "attribute")
    label = str(prop.get("label") or "").strip() or SYSTEM_LABELS.get(key) or key
    read = _read_spec(prop)
    prop_out = {
        "key": key,
        "label": label,
        "type": kind,
        "value_type": str(prop.get("value_type") or "string"),
        "kind": "enum",
        "distinct": 0,
    }
    return key, label, read, prop_out


def _cut_note(loaded: _Loaded, unit_many: str) -> str | None:
    """What the split counts when a scope went over the limit: the newest units
    of the topics, of those in no topic, or of each; None for all of them."""
    many = f"{SPLIT_MAX_UNITS:,} {unit_many}"
    if loaded.truncated and loaded.rest_truncated:
        return f"Topics and {OTHER_LABEL}: newest {many} of each only"
    if loaded.rest_truncated:
        return f"{OTHER_LABEL}: newest {many} only"
    if loaded.truncated and loaded.rest_truncated is not None:
        return f"Topics: newest {many} only"
    return f"Newest {many} only" if loaded.truncated else None


def _finish(
    prop_out: dict,
    read: _Read,
    *,
    key: str,
    label: str,
    loaded: _Loaded,
    measure: _Measure,
    value_of: Callable[[list], float | None],
    filters: list,
    unit_many: str,
    suggestions: Callable[[set], list[dict]],
) -> dict:
    """The E14 result from the units read for one property: value groups,
    a filter on the key, one row per topic and the notes; or the blocked
    result when there is nothing to split."""
    units = loaded.units

    if all(u["raw"] is None for u in units):
        return _result(
            prop_out,
            read.rule,
            sessions_total=_size(units),
            blocked=_blocked(
                "no_values",
                f"No values of {label} are recorded on these {unit_many}.",
                suggestions({key}),
            ),
        )

    groups = _value_groups(units)
    prop_out.update(
        value_type=groups["value_type"],
        kind=groups["kind"],
        distinct=groups["distinct"],
    )
    units, values, narrowed = _narrow(units, groups["values"], key, filters, label)
    values = _ordered_values(values, units, groups["kind"])
    rows = _topic_rows(units, values, measure, value_of)
    other = next((_calm(r) for r in rows if r["topic_id"] == OTHER), None)
    rows = [r for r in rows if r["topic_id"] != OTHER]

    related = [f for f in _wire(filters) if _related(f["column_id"], key)]
    named = [v for v in values if not _special(v) and v["sessions"] > 0]
    if related and len(named) <= 1:
        kept = f" ({named[0]['label']})" if named else ""
        return _result(
            prop_out,
            read.rule,
            sessions_total=_size(units),
            blocked=_blocked(
                "single_value_filter",
                f"Your filter keeps one {label} value{kept}, so there is nothing to split.",
                suggestions({key} | set(SPLIT_ALIASES.get(key, ()))),
            ),
        )

    notes = []
    cut = _cut_note(loaded, unit_many)
    if cut:
        notes.append(cut)
    if narrowed:
        notes.append(narrowed)
    if groups["note"]:
        notes.append(groups["note"])
    return _result(
        prop_out,
        read.rule,
        note=". ".join(notes) if notes else None,
        values=[_value_out(v) for v in values],
        rows=[_row_out(r) for r in rows],
        other=_row_out(other) if other else None,
        quiet_count=sum(1 for r in rows if r["quiet"]),
        sessions_total=_size(units),
    )


# ── Many properties over one read (Explore's "Who is hit hardest") ─────────
@dataclass
class Batch:
    """A live scope's units, read once with the values of many properties,
    so each property splits without reading the units again."""

    project: Any
    unit: str
    window: Any
    measure: _Measure
    units: list = field(default_factory=list)
    truncated: bool = False
    # A property's read (source, keys) -> its value on each unit, in order.
    raws: dict = field(default_factory=dict)
    # Read grouped (``_grouped_live``): a property's read -> its unit rows.
    grouped: dict | None = None

    @property
    def size(self) -> int:
        """How many units the batch read."""
        if self.grouped is None:
            return len(self.units)
        return _size(next(iter(self.grouped.values()), []))


def _read_id(read: _Read) -> tuple:
    return (read.source, read.keys)


def _no_suggestions(exclude: set) -> list[dict]:
    return []


def read_batch(
    project,
    *,
    lens: str,
    props: list,
    measure_id: str,
    window,
    unit_ids,
    topic_ids,
    known: _Grouped | None = None,
) -> Batch:
    """The units ``split`` reads for a live scope, read once with the values
    of every property in ``props`` that can split: one pass over the
    assignments and facts instead of one per property. ``known`` holds the
    same scope's units on the same measure with some properties' values
    read already (``suggest``'s ``found``): only the others are read."""
    from django.db.models.fields.json import KeyTransform

    from tracer.services.topics import store

    measure = _live_measure(project, measure_id, window, lens)
    unit = _config_unit(project)
    reads: list[_Read] = []
    seen: set[tuple] = set()
    for prop in props or []:
        if not eligible(prop)[0]:
            continue
        read = _read_spec(prop)
        if read.keys and _read_id(read) not in seen:
            seen.add(_read_id(read))
            reads.append(read)

    # Counted by topic, value and reading in the database, as ``split``
    # counts them.
    if _group_plan(measure) is not None:
        held = known.by_read if known is not None else {}
        unread = [read for read in reads if _read_id(read) not in held]
        grouped = (
            _grouped_live(
                project,
                lens=lens,
                unit=unit,
                window=window,
                unit_ids=unit_ids,
                topic_ids=topic_ids,
                reads=unread,
                measure=measure,
                limit=SPLIT_MAX_UNITS,
            )
            if unread
            else None
        )
        parts = [part for part in (known, grouped) if part is not None]
        by_read = {key: rows for part in parts for key, rows in part.by_read.items()}
        return Batch(
            project=project,
            unit=unit,
            window=window,
            measure=measure,
            truncated=any(part.truncated for part in parts),
            grouped={
                _read_id(read): by_read[_read_id(read)]
                for read in reads
                if _read_id(read) in by_read
            },
        )

    def exprs(prefix: str) -> dict:
        out = {
            f"raw{j}_{i}": KeyTransform(key, prefix + read.source)
            for j, read in enumerate(reads)
            for i, key in enumerate(read.keys)
        }
        if measure.needs:
            out["mraw"] = KeyTransform(measure.needs[1], prefix + measure.needs[0])
        return out

    units: list[dict] = []
    raws: dict[tuple, list] = {_read_id(read): [] for read in reads}

    def add(row, fact_topic) -> None:
        for j, read in enumerate(reads):
            entries = [row.get(f"raw{j}_{i}") for i in range(len(read.keys))]
            raws[_read_id(read)].append(_read_value(read, entries))
        units.append(
            {
                "fact_id": row["id"],
                "unit_id": _canon(row["unit_id"]),
                "topic_id": fact_topic[row["id"]],
                "raw": None,
                "m": measure.per_unit(row),
                "attrs": None,
            }
        )

    # One joined read when the scope fits the limit, as it mostly does.
    joined = _joined_rows(
        project,
        lens=lens,
        unit=unit,
        window=window,
        unit_ids=unit_ids,
        topic_ids=topic_ids,
        limit=SPLIT_MAX_UNITS,
        fields=_fact_fields(measure),
        exprs=exprs("fact__"),
    )
    truncated = False
    if joined is not None:
        fact_topic, rows = joined
        for row in rows:
            add(row, fact_topic)
    else:
        fact_topic, truncated = _fact_topics(
            project,
            lens=lens,
            window=window,
            unit_ids=unit_ids,
            topic_ids=topic_ids,
            limit=SPLIT_MAX_UNITS,
        )
        for chunk in _chunks(list(fact_topic), FACT_CHUNK):
            facts = store.facts(project, unit=unit, window=window).filter(id__in=chunk)
            for row in facts.values(*_fact_fields(measure), **exprs("")):
                add(row, fact_topic)
    return Batch(
        project=project,
        unit=unit,
        window=window,
        measure=measure,
        units=units,
        truncated=truncated,
        raws=raws,
    )


def split_batch(batch: Batch, *, prop: dict, filters: list) -> dict:
    """``split`` of one property over a batch's units (``read_batch``): the
    result ``split`` gives on the batch's scope, except that a blocked split
    suggests no other property. LookupError for a property the batch did not
    read. Calls on one batch run one at a time: each sets the units' values
    of its own property."""
    prop = dict(prop or {})
    key, label, read, prop_out = _prop_parts(prop)
    ok, reason = eligible(prop)
    if not ok:
        # eligible() gives a reason whenever it refuses.
        assert reason is not None
        return _result(prop_out, read.rule, blocked=_blocked("ineligible", reason))
    measure = batch.measure
    if batch.grouped is not None:
        rows = batch.grouped.get(_read_id(read))
        if rows is None:
            raise LookupError(f"{key} was not read with this batch.")
        loaded = _Loaded(rows, batch.truncated)
        value_of = _counted_value_fn(measure)
    else:
        values = batch.raws.get(_read_id(read))
        if values is None:
            raise LookupError(f"{key} was not read with this batch.")
        for unit_row, raw in zip(batch.units, values, strict=True):
            unit_row["raw"] = raw
        loaded = _Loaded(batch.units, batch.truncated)
        value_of = _value_fn(measure)
    return _finish(
        prop_out,
        read,
        key=key,
        label=label,
        loaded=loaded,
        measure=measure,
        value_of=value_of,
        filters=filters,
        unit_many=_unit_many(batch.project, batch.unit, LIVE),
        suggestions=_no_suggestions,
    )


# ── One key's value per unit ────────────────────────────────────────────────
def unit_values(project, unit: str, unit_ids: list[str], key: str) -> dict[str, object]:
    """The value of ``key`` on each unit, None when it has none.

    ``key`` is a plain attribute key (aliases such as tool.name apply),
    ``eval:<config_id>`` (the eval's label, else Passed or Failed) or
    ``annotation:<name>``. Facts are read first. Units without a fact (a
    report's sessions) are read through unit_data over the last 30 days: this
    signature carries no window, so that window is assumed. A key whose
    values are never read back (``reserved_value_key``) has none on any unit.
    """
    from tracer.services.topics import store

    if key.startswith("eval:"):
        read = _Read("evals", (key[5:],), "session")
    elif key.startswith("annotation:"):
        read = _Read("attrs", _readable((f"annotation.{key[11:]}",)), "session")
    else:
        read = _Read(
            "attrs", _readable((READ_ALIASES.get(key, key),)), "last_root_span"
        )

    requested = {_canon(i): i for i in unit_ids or [] if _canon(i)}
    if not read.keys:
        return dict.fromkeys(requested.values())
    found: dict[str, object] = {}
    if requested:
        facts = store.facts(project, unit=unit, unit_ids=set(requested))
        for row in facts.values("unit_id", "attrs", "evals"):
            stored = row.get(read.source) or {}
            found[_canon(row["unit_id"])] = _read_value(
                read, [stored.get(k) for k in read.keys]
            )
    missing = [i for i in requested if i not in found]
    if missing:
        try:
            from tracer.services.topics import unit_data
        except ImportError:
            pass
        else:
            now = timezone.now()
            window = (now - timedelta(days=UNIT_VALUES_DAYS), now)
            reader = (
                unit_data.evals_for_units
                if read.source == "evals"
                else unit_data.attrs_for_units
            )
            for chunk in _chunks(missing, UNIT_DATA_CHUNK):
                data = reader(str(project.id), unit, chunk, window) or {}
                for unit_id, stored in data.items():
                    stored = stored if isinstance(stored, dict) else {}
                    found[_canon(unit_id)] = _read_value(
                        read, [stored.get(k) for k in read.keys]
                    )
    return {original: found.get(canon) for canon, original in requested.items()}

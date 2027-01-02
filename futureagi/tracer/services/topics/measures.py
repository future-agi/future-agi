"""What a Topics number can measure (CONTRACT §2.2.3, E08).

Every measure is one number over a set of facts (``TopicSessionFact``):

- rates (a share of the units: outcome, error, signal, feeling, eval pass);
- means (cost per unit, sentiment, a numeric attribute);
- percentiles (latency p50 and p95, continuous, as numpy's default).

``value`` gives one number over a fact queryset; ``aggregates`` gives the
same as named aggregate expressions over any relation to the facts (prefix
``fact__`` from assignments), so a grouped query reads many topics at once;
``reduce_python`` gives the same over plain dicts (a report sample on the
bridge). The three agree with split.py's per-unit reading (the parity test
in ``test_topics_filters_split_3_service.py``).

Eval and attribute keys only ever reach SQL through ``KeyTransform`` and
``KeyTextTransform`` (bound parameters), never as text in a query or as a
lookup path.
"""

from __future__ import annotations

import functools
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any, TypeVar, cast

import structlog
from django.core.cache import cache
from django.db.models import (
    Aggregate,
    Avg,
    Case,
    CharField,
    Count,
    F,
    FloatField,
    Func,
    IntegerField,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Lower
from django.db.models.lookups import Exact
from django.utils import timezone

from tracer.services.topics import freshness
from tracer.utils.score_filter import (
    THUMBS_DOWN_WORDS,
    THUMBS_TRIM,
    THUMBS_UP_WORDS,
    thumb_of,
    thumbs_word,
)
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE, reserved_value_key

logger = structlog.get_logger(__name__)

_Read = TypeVar("_Read", bound=Callable[..., Any])

# ── Groups and ids ──────────────────────────────────────────────────────────
MEASURE_GROUPS: list[dict] = [
    # Falls short's own measure (Ended badly), alone at the top.
    {"id": "grouping", "label": "This grouping"},
    {"id": "builtin", "label": "Built in"},
    {"id": "signals", "label": "Detected from behaviour"},
    {"id": "feelings", "label": "How users feel"},
    {"id": "evals", "label": "Your evals"},
    {"id": "attributes", "label": "Your attributes"},
]
GROUP_LABELS = {group["id"]: group["label"] for group in MEASURE_GROUPS}

CAPTION = "Options come from this project’s evals and span attributes."
CACHE_SECONDS = 300
CACHE_PREFIX = "topics-measures"
SAMPLE_DAYS = 30
SAMPLE_SIZE = 2000
# The newest units looked through for thumbs-down votes when the sample holds
# none: as many as a split reads (``split.SPLIT_MAX_UNITS``).
VOTES_MAX_UNITS = 200_000
MAX_EVALS = 30
MAX_ATTRIBUTES = 40
MAX_KEY_LENGTH = 200

EVAL_PREFIX = "eval:"
ATTR_PREFIX = "attr:"
# The resolved id of a thumbs annotation's votes (``votes_id``): never
# accepted from a request (``parse_id``), only from ``votes_measure``.
VOTES_PREFIX = "thumbs:"
# A thumbs annotation's stored word as a vote, matched as ``thumbs_word``
# gives it in SQL and Python alike: 1.0 down, 0.0 up.
VOTE_WORDS: dict[str, float] = {
    **dict.fromkeys(sorted(THUMBS_DOWN_WORDS), 1.0),
    **dict.fromkeys(sorted(THUMBS_UP_WORDS), 0.0),
}
ALIASES = {"sentiment": "sentiment_avg"}

# Fact outcomes, by API bucket (CONTRACT §2.2).
RESOLVED = ("resolved",)
PARTIAL = ("partially_resolved",)
ESCALATED = ("escalated",)
UNRESOLVED = ("unresolved", "abandoned")
UNCLEAR = ("unclear",)
OUTCOME_BUCKETS = {
    "resolved": RESOLVED,
    "partial": PARTIAL,
    "escalated": ESCALATED,
    "unresolved": UNRESOLVED,
    "unclear": UNCLEAR,
}
# A fact outcome or an API bucket (the bridge sends either) → API bucket.
BUCKET_OF = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "partial": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
FEELINGS = ("satisfied", "neutral", "confused", "frustrated")
# What the reader is told to answer where the agent fell short of nothing.
NO_PROBLEM_ANSWER = "none"
SIGNALS = ("reasked", "corrected", "left_mid", "asked_human")
# Attributes every fact carries for Split by, not for measuring.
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
_LOWER_IS_BETTER = re.compile(
    r"(error|fail|latency|cost|thumbs.?down|escalat|retry|timeout|abandon)",
    re.IGNORECASE,
)
_THUMBS_DOWN = re.compile(r"thumbs?[ _-]?down", re.IGNORECASE)
_EVAL_ID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
# Attribute keys as spans carry them: letters, digits and . _ - : / space.
_ATTR_KEY = re.compile(r"^[A-Za-z0-9_.:/ \-]{1,200}$")

PCT, USD, MS, SCORE, COUNT = "pct", "usd", "ms", "score", "count"
RATE, MEAN, PCTL, EVAL = "rate", "mean", "pctl", "eval"


def _rate(label, hib, hint, group="builtin"):
    return {
        "label": label,
        "unit": PCT,
        "hib": hib,
        "hint": hint,
        "kind": RATE,
        "group": group,
    }


# The built-in measures. Labels with {one} take the project's unit word.
BUILTIN: dict[str, dict] = {
    "resolution_rate": _rate(
        "Resolution rate", True, "Ended with what the user came for"
    ),
    "ended_badly": _rate(
        "Ended badly",
        False,
        "Escalated or unresolved: handed to a person, or ended without what "
        "the user came for.",
    ),
    "escalation_rate": _rate("Escalation rate", False, "Handed to a person"),
    "unresolved_rate": _rate(
        "Unresolved rate",
        False,
        "Ended without what the user came for, or the user left",
    ),
    "error_share": _rate("Hit an error", False, "At least one error on the way"),
    "cost_per_session": {
        "label": "Cost per {one}",
        "unit": USD,
        "hib": False,
        "hint": "Average model cost",
        "kind": MEAN,
        "group": "builtin",
    },
    "latency_p50": {
        "label": "Latency p50",
        "unit": MS,
        "hib": False,
        "hint": "Half take less than this",
        "kind": PCTL,
        "percentile": 0.5,
        "group": "builtin",
    },
    "latency_p95": {
        "label": "Latency p95",
        "unit": MS,
        "hib": False,
        "hint": "95 in 100 take less than this",
        "kind": PCTL,
        "percentile": 0.95,
        "group": "builtin",
    },
    "sentiment_avg": {
        "label": "Sentiment",
        "unit": SCORE,
        "hib": True,
        "hint": "Average user sentiment, 1 (very negative) to 5 (very positive).",
        "kind": MEAN,
        "group": "builtin",
    },
    "thumbs_down_rate": _rate(
        "Thumbs-down rate", False, "Share of thumbs-down from your users"
    ),
    "signal_reasked": _rate(
        "Re-asked",
        False,
        "The user sent the same request again in the {one}",
        "signals",
    ),
    "signal_corrected": _rate(
        "Corrected the agent",
        False,
        "The user said the agent got something wrong",
        "signals",
    ),
    "signal_left_mid": _rate(
        "Left mid-conversation",
        False,
        "The user stopped replying before the request was done",
        "signals",
    ),
    "signal_asked_human": _rate(
        "Asked for a human", False, "The user asked for a person", "signals"
    ),
    "frustrated_share": _rate(
        "Frustrated share",
        False,
        "Share of these {many} where the user ended frustrated",
        "feelings",
    ),
    "satisfied_share": _rate(
        "Satisfied share", True, "Share where the user ended satisfied", "feelings"
    ),
    "confused_share": _rate(
        "Confused share", False, "Share where the user ended confused", "feelings"
    ),
}
SIGNAL_OF = {
    "signal_reasked": "reasked",
    "signal_corrected": "corrected",
    "signal_left_mid": "left_mid",
    "signal_asked_human": "asked_human",
}
FEELING_OF = {
    "frustrated_share": "frustrated",
    "satisfied_share": "satisfied",
    "confused_share": "confused",
}
RATE_OUTCOMES = {
    "resolution_rate": RESOLVED,
    "ended_badly": ESCALATED + UNRESOLVED,
    "escalation_rate": ESCALATED,
    "unresolved_rate": UNRESOLVED,
}
# The words a project that counts runs or calls uses instead of the support
# chat's (C2), keyed by the unit's own word ("run", "call"); a measure not
# named keeps its label and hint above. The outcome measures name the
# buckets as OUTCOME_WORDS does, so the Measure menu and the outcome bars
# agree (Returned and Failed on runs, Transferred on calls).
UNIT_WORDS: dict[str, dict[str, dict[str, str]]] = {
    "run": {
        "resolution_rate": {"label": "Task completed"},
        "ended_badly": {
            "hint": "Returned or failed: handed back unfinished, or ended "
            "without the task done.",
        },
        "escalation_rate": {
            "label": "Return rate",
            "hint": "Handed back to the user unfinished",
        },
        "unresolved_rate": {
            "label": "Failure rate",
            "hint": "Ended without the task done, or the user stopped the run",
        },
        "signal_left_mid": {
            "label": "Left mid-run",
            "hint": "The user stopped the run before it finished",
        },
    },
    "call": {
        "resolution_rate": {
            "label": "Call resolved",
            "hint": "Ended with what the caller came for",
        },
        "ended_badly": {
            "hint": "Transferred or unresolved: handed to staff, or ended "
            "without what the caller came for.",
        },
        "escalation_rate": {"label": "Transfer rate", "hint": "Handed to staff"},
        "unresolved_rate": {
            "hint": "Ended without what the caller came for, or the caller hung up",
        },
        "signal_reasked": {
            "hint": "The caller asked for the same thing again in the call",
        },
        "signal_corrected": {
            "hint": "The caller said the agent got something wrong",
        },
        "frustrated_share": {
            "hint": "Share of these calls where the caller ended frustrated",
        },
        "satisfied_share": {
            "hint": "Share where the caller ended satisfied",
        },
        "confused_share": {"hint": "Share where the caller ended confused"},
        "signal_left_mid": {
            "label": "Left mid-call",
            "hint": "The caller hung up before the request was done",
        },
        "signal_asked_human": {
            "label": "Asked for a person",
            "hint": "The caller asked for staff",
        },
    },
}
# Outcome buckets in the project's words, for legends and bars.
OUTCOME_WORDS: dict[str, dict[str, str]] = {
    "session": {
        "resolved": "Resolved",
        "partial": "Partly",
        "escalated": "Escalated",
        "unresolved": "Unresolved",
        "unclear": "Unclear",
    },
    "run": {
        "resolved": "Completed",
        "partial": "Partly",
        "escalated": "Returned",
        "unresolved": "Failed",
        "unclear": "Unclear",
    },
    "call": {
        "resolved": "Resolved",
        "partial": "Partly",
        "escalated": "Transferred",
        "unresolved": "Unresolved",
        "unclear": "Unclear",
    },
}
BUILTIN_ORDER = (
    "resolution_rate",
    "ended_badly",
    "escalation_rate",
    "unresolved_rate",
)
SHORT_ORDER = (
    "ended_badly",
    "resolution_rate",
    "escalation_rate",
    "unresolved_rate",
)
# Falls short's own measure, in its menu's "This grouping".
SHORT_OWN = "ended_badly"


# ── Ids ─────────────────────────────────────────────────────────────────────
def parse_id(measure_id) -> str:
    """The canonical id of a measure, or ValueError for an unknown or
    malformed one. ``eval:<uuid>`` and ``attr:<key>`` (span-style keys only)
    are accepted for any project; the catalog says which apply. An ``attr:``
    id of a key whose values are never read back (``reserved_value_key``:
    skill file-read evidence and its containers) is refused with
    ``RESERVED_KEY_MESSAGE``."""
    if not isinstance(measure_id, str):
        raise ValueError("Choose a measure of this project.")
    text = measure_id.strip()
    text = ALIASES.get(text, text)
    if text in BUILTIN:
        return text
    if text.startswith(EVAL_PREFIX) and _EVAL_ID.match(text[len(EVAL_PREFIX) :]):
        return EVAL_PREFIX + text[len(EVAL_PREFIX) :].lower()
    if text.startswith(ATTR_PREFIX):
        key = text[len(ATTR_PREFIX) :]
        if reserved_value_key(key):
            raise ValueError(RESERVED_KEY_MESSAGE)
        if _ATTR_KEY.match(key) and key.strip() and "--" not in key:
            return text
    raise ValueError("Choose a measure of this project.")


def default_for(lens: str) -> str:
    return "ended_badly" if lens == "short" else "resolution_rate"


def kind_of(measure_id: str) -> str:
    """rate | mean | pctl | eval."""
    measure_id = ALIASES.get(measure_id, measure_id)
    if measure_id in BUILTIN:
        kind: str = BUILTIN[measure_id]["kind"]
        return kind
    if measure_id.startswith(EVAL_PREFIX):
        return EVAL
    if measure_id.startswith(ATTR_PREFIX) or votes_key(measure_id) is not None:
        return MEAN
    raise ValueError("Choose a measure of this project.")


def unit_of(measure_id: str) -> str:
    """pct | usd | ms | score | count. An eval is its pass rate; an
    attribute reads as a rate until the catalog knows it is a number."""
    measure_id = ALIASES.get(measure_id, measure_id)
    if measure_id in BUILTIN:
        unit: str = BUILTIN[measure_id]["unit"]
        return unit
    if measure_id.startswith(EVAL_PREFIX) or measure_id.startswith(ATTR_PREFIX):
        return PCT
    if votes_key(measure_id) is not None:
        return PCT
    raise ValueError("Choose a measure of this project.")


def higher_is_better(measure_id: str) -> bool:
    measure_id = ALIASES.get(measure_id, measure_id)
    if measure_id in BUILTIN:
        return bool(BUILTIN[measure_id]["hib"])
    if measure_id.startswith(EVAL_PREFIX):
        return True
    if measure_id.startswith(ATTR_PREFIX):
        return not _LOWER_IS_BETTER.search(measure_id[len(ATTR_PREFIX) :])
    if votes_key(measure_id) is not None:
        return False
    raise ValueError("Choose a measure of this project.")


def is_rate(measure_id: str) -> bool:
    return kind_of(measure_id) in (RATE, EVAL) and unit_of(measure_id) == PCT


# ── SQL pieces ──────────────────────────────────────────────────────────────
class PercentileCont(Aggregate):
    """PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY expr): the continuous
    percentile, as numpy's default linear interpolation."""

    function = "PERCENTILE_CONT"
    name = "PercentileCont"
    template = "%(function)s(%(percentile)s) WITHIN GROUP (ORDER BY %(expressions)s)"
    output_field = FloatField()

    def __init__(self, expression, percentile, **extra):
        percentile = float(percentile)
        if not 0.0 <= percentile <= 1.0:
            raise ValueError("A percentile is between 0 and 1.")
        super().__init__(expression, percentile=repr(percentile), **extra)


class JsonbTypeof(Func):
    function = "jsonb_typeof"
    output_field = CharField()


def _f(prefix: str, name: str) -> str:
    return f"{prefix}{name}"


def _typeof(expr):
    return JsonbTypeof(expr)


def _number(value_expr, text_expr):
    """The JSON value as a float when it is a number, else NULL."""
    return Case(
        When(
            Exact(_typeof(value_expr), Value("number")),
            then=Cast(text_expr, FloatField()),
        ),
        default=Value(None),
        output_field=FloatField(),
    )


def _json_number(key: str, field: str):
    return _number(KeyTransform(key, field), KeyTextTransform(key, field))


def _flag(value_expr, text_expr):
    """1.0 for JSON true, 0.0 for JSON false, else NULL."""
    return Case(
        When(
            Exact(_typeof(value_expr), Value("boolean")),
            then=Case(
                When(Exact(text_expr, Value("true")), then=Value(1.0)),
                default=Value(0.0),
                output_field=FloatField(),
            ),
        ),
        default=Value(None),
        output_field=FloatField(),
    )


def _count_typed(value_expr, *types: str):
    """How many units hold a JSON value of one of the ``types``: the units
    ``_number`` (a number) and ``_flag`` (a boolean) give a reading of, told
    from its type alone, as reading each value again to count it took a
    grouped read of a million units 6 to 12% longer."""
    kind = _typeof(value_expr)
    return Count(
        Case(
            *(When(Exact(kind, Value(name)), then=Value(1)) for name in types),
            default=Value(None),
            output_field=IntegerField(),
        )
    )


def _attr_value(key: str, prefix: str):
    """A unit's value of an attribute: a yes/no as 1 or 0, a number as
    itself, anything else NULL (split.py's reading)."""
    field = _f(prefix, "attrs")
    value, text = KeyTransform(key, field), KeyTextTransform(key, field)
    return Case(
        When(
            Exact(_typeof(value), Value("boolean")),
            then=Case(
                When(Exact(text, Value("true")), then=Value(1.0)),
                default=Value(0.0),
                output_field=FloatField(),
            ),
        ),
        When(Exact(_typeof(value), Value("number")), then=Cast(text, FloatField())),
        default=Value(None),
        output_field=FloatField(),
    )


def vote_value(key: str, prefix: str):
    """A unit's thumbs annotation vote (``vote_of`` in SQL): JSON true or an
    up word 0.0, JSON false or a down word 1.0, anything else NULL."""
    field = _f(prefix, "attrs")
    value, text = KeyTransform(key, field), KeyTextTransform(key, field)
    return Case(
        When(
            Exact(_typeof(value), Value("boolean")),
            then=Case(
                When(Exact(text, Value("true")), then=Value(0.0)),
                default=Value(1.0),
                output_field=FloatField(),
            ),
        ),
        When(
            Exact(_typeof(value), Value("string")),
            then=Case(
                *(
                    When(Exact(_thumbs_word(text), Value(word)), then=Value(vote))
                    for word, vote in VOTE_WORDS.items()
                ),
                default=Value(None),
                output_field=FloatField(),
            ),
        ),
        default=Value(None),
        output_field=FloatField(),
    )


def _thumbs_word(text):
    """``thumbs_word`` in SQL."""
    return Lower(
        Func(text, Value(THUMBS_TRIM), function="BTRIM", output_field=CharField())
    )


def vote_of(raw: Any) -> float | None:
    """One unit's thumbs annotation vote from its stored value: true is up."""
    thumb = thumb_of(raw)
    return None if thumb is None else (1.0 if thumb == "down" else 0.0)


def _eval_entry(eval_id: str, prefix: str):
    return KeyTransform(eval_id, _f(prefix, "evals"))


def _eval_passed(eval_id: str, prefix: str):
    entry = _eval_entry(eval_id, prefix)
    return _flag(KeyTransform("passed", entry), KeyTextTransform("passed", entry))


def _eval_score(eval_id: str, prefix: str):
    entry = _eval_entry(eval_id, prefix)
    return _number(KeyTransform("score", entry), KeyTextTransform("score", entry))


def _count_if(condition):
    return Sum(
        Case(
            When(condition, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        )
    )


def _signal_q(prefix: str, name: str) -> Q:
    path = f"{prefix}signals__{name}"
    return Q(**{path: 1}) | Q(**{path: True}) | Q(**{path: "1"})


# A silent failure (F032): on MIN_N units or more, errors logged on at most
# SILENT_MAX_ERRORS of them, yet a signal at SILENT_LIFT times its baseline
# and SILENT_POINTS above it. The one rule the Topics list, its change
# cards, the topic page and Explore all read.
SILENT_LIFT = 2.0
SILENT_POINTS = 0.10
SILENT_MAX_ERRORS = 0.02
MIN_N = 30


def silent_on(n: int, errored: int, rate: float, base: float) -> bool:
    """Whether one signal at ``rate`` makes ``n`` units with ``errored``
    of them erroring a silent failure against the baseline ``base``. A rate
    exactly on an edge (2x, or +10 points) counts, float noise aside."""
    if n < MIN_N or errored / n > SILENT_MAX_ERRORS:
        return False
    return rate >= SILENT_LIFT * base - 1e-9 and rate >= base + SILENT_POINTS - 1e-9


def handoff_expected(expected_handoff: bool, signal: str) -> bool:
    """Asking for a person is the right outcome on a hand-off topic, so that
    signal is never a silent failure there."""
    return bool(expected_handoff) and signal == "asked_human"


def _error_q(prefix: str) -> Q:
    """error_count > 0; with no error count, any failure the reading saw."""
    count = f"{prefix}metrics__error_count"
    missing = Q(**{f"{count}__isnull": True}) | Q(**{count: None})
    return Q(**{f"{count}__gt": 0}) | (
        missing & Q(**{_f(prefix, "failure_present"): True})
    )


def no_problem_q(prefix: str = "") -> Q:
    """The reading found nothing the agent did wrong: Where it falls short is
    answered with nothing, or with the word the reader is told to say then
    ('None.' and "'none'" too), whichever a stored reading kept.
    ``hour_counts._CLEAN`` is the same in SQL."""
    answer = f"{prefix}lens_readings__short__answer"
    word = rf"^\W*{NO_PROBLEM_ANSWER}\W*$"
    return Q(**{answer: ""}) | Q(**{f"{answer}__iregex": word})


# Shared with analytics' grouped reads.
count_if = _count_if
signal_q = _signal_q
error_q = _error_q
json_number = _json_number


def _rate_parts(measure_id: str, prefix: str) -> tuple[Q, Q | None]:
    """(counted, out of) for a rate; None means every unit."""
    if measure_id in RATE_OUTCOMES:
        return Q(**{f"{prefix}outcome__in": list(RATE_OUTCOMES[measure_id])}), None
    if measure_id == "error_share":
        return _error_q(prefix), None
    if measure_id in SIGNAL_OF:
        return _signal_q(prefix, SIGNAL_OF[measure_id]), None
    if measure_id in FEELING_OF:
        feeling = _f(prefix, "feeling")
        return Q(**{feeling: FEELING_OF[measure_id]}), ~Q(**{feeling: ""})
    raise ValueError(f"{measure_id} is not a rate")


def aggregates(measure_id: str, prefix: str = "") -> dict:
    """The measure as named aggregate expressions over facts reached through
    ``prefix`` ("" on a fact queryset, "fact__" from assignments):

    - rate: ``m_k`` counted and ``m_n`` out of;
    - eval: ``m_k``/``m_n`` (passed), ``m_s`` (mean score) and ``m_sn`` (scored);
    - mean and percentile: ``m_v``, over the ``m_n`` units with a reading;
    - attribute: ``m_v`` and ``m_n``, and how many of those answer yes or no
      (``m_b``).

    ``readings`` and ``rate_counts`` say how many units a value is over.
    ``thumbs_down_rate`` names no attribute by itself: resolve it to its
    ``attr:`` or ``thumbs:`` id first (``resolve_thumbs``); a ``thumbs:`` id
    reads as an attribute that only answers yes or no."""
    measure_id = _known(measure_id)
    kind = kind_of(measure_id)
    if measure_id == "thumbs_down_rate":
        raise ValueError("Resolve thumbs_down_rate to its attribute first.")
    if kind == RATE:
        counted, out_of = _rate_parts(measure_id, prefix)
        n = _count_if(out_of) if out_of is not None else Count(_f(prefix, "id"))
        return {"m_k": _count_if(counted), "m_n": n}
    if kind == EVAL:
        eval_id = measure_id[len(EVAL_PREFIX) :]
        passed = _eval_passed(eval_id, prefix)
        score = KeyTransform("score", _eval_entry(eval_id, prefix))
        return {
            "m_k": Sum(passed),
            "m_n": Count(passed),
            "m_s": Avg(_eval_score(eval_id, prefix)),
            "m_sn": _count_typed(score, "number"),
        }
    if measure_id == "cost_per_session":
        # Counted as every grouped read counts it: one aggregate for both.
        cost = _json_number("cost_usd", _f(prefix, "metrics"))
        return {"m_v": Avg(cost), "m_n": Count(cost)}
    if measure_id == "sentiment_avg":
        sentiment = Cast(F(_f(prefix, "sentiment")), FloatField())
        return {"m_v": Avg(sentiment), "m_n": Count(sentiment)}
    if kind == PCTL:
        percentile = BUILTIN[measure_id]["percentile"]
        metrics = _f(prefix, "metrics")
        return {
            "m_v": PercentileCont(_json_number("latency_ms", metrics), percentile),
            "m_n": _count_typed(KeyTransform("latency_ms", metrics), "number"),
        }
    voted = votes_key(measure_id)
    if voted is not None:
        vote = vote_value(voted, prefix)
        return {"m_v": Avg(vote), "m_n": Count(vote), "m_b": Count(vote)}
    if measure_id.startswith(ATTR_PREFIX):
        key = measure_id[len(ATTR_PREFIX) :]
        held = KeyTransform(key, _f(prefix, "attrs"))
        return {
            "m_v": Avg(_attr_value(key, prefix)),
            "m_n": _count_typed(held, "boolean", "number"),
            "m_b": _count_typed(held, "boolean"),
        }
    raise ValueError("Choose a measure of this project.")


def held_under(measure_id: str) -> tuple[str, str] | None:
    """The fact's field, and the key in it, that a measure's reading of a
    unit is stored under (an attribute's, an eval's): a unit without the key
    has no reading of it, and counts for none of ``aggregates``. None for a
    measure every unit may have a reading of."""
    voted = votes_key(measure_id)
    if voted is not None:
        return "attrs", voted
    for prefix, field in ((ATTR_PREFIX, "attrs"), (EVAL_PREFIX, "evals")):
        if measure_id.startswith(prefix):
            return field, measure_id[len(prefix) :]
    return None


def _finite(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def from_aggregates(measure_id: str, row: dict) -> float | None:
    """The measure's value from a row that holds its ``aggregates``."""
    kind = kind_of(measure_id)
    if kind in (RATE, EVAL):
        n = int(row.get("m_n") or 0)
        if n > 0:
            return float(row.get("m_k") or 0) / n
        return _finite(row.get("m_s")) if kind == EVAL else None
    return _finite(row.get("m_v"))


def readings(measure_id: str, row: dict) -> int:
    """How many units ``from_aggregates`` of the row is over: those with a
    reading of the measure, which may be few of the row's units (a vote, an
    eval, a cost). What a change is tested on and a minimum size counts. 0
    for a row that does not say (a copy kept before it did)."""
    n = int(row.get("m_n") or 0)
    if n == 0 and kind_of(measure_id) == EVAL:
        return int(row.get("m_sn") or 0)
    return n


def rate_counts(measure_id: str, row: dict) -> tuple[int, int] | None:
    """(k, n) of a rate from its aggregates: a rate measure, an eval's passes
    or an attribute that only answers yes or no (a thumbs-down vote). None
    for any other (an eval read by its mean score, a number)."""
    kind = kind_of(measure_id)
    n = int(row.get("m_n") or 0)
    if measure_id.startswith(ATTR_PREFIX) or votes_key(measure_id) is not None:
        if not n or int(row.get("m_b") or 0) != n:
            return None
        return int(round(float(row.get("m_v") or 0) * n)), n
    if kind not in (RATE, EVAL):
        return None
    if kind == EVAL and n == 0:
        return None
    return int(round(float(row.get("m_k") or 0))), n


# ── thumbs_down_rate ────────────────────────────────────────────────────────
# The rate's ``attr:`` id for every read inside ``one_votes_measure``, found
# when first asked for.
_shared_votes: ContextVar[Callable[[], str | None] | None] = ContextVar(
    "topics_shared_votes", default=None
)
# The days the reads of the page being read reach over (``page_days``).
_page_days: ContextVar[tuple[datetime, datetime] | None] = ContextVar(
    "topics_page_days", default=None
)


def thumbs_key(attrs_rows) -> str | None:
    """The attribute key that holds thumbs-down votes, from a sample of facts'
    ``attrs``; None when the project sends none. Only values read as votes
    count (``_holds_vote``). A key whose values are never read back
    (``reserved_value_key``) is never picked."""
    seen: Counter[str] = Counter()
    for attrs in attrs_rows or []:
        if not isinstance(attrs, dict):
            continue
        for key, value in attrs.items():
            if isinstance(key, str) and _holds_vote(key, _vote_form(value)):
                seen[key] += 1
    return _most_held(seen)


def _annotation_votes(key: str) -> bool:
    """Whether a key holds a thumbs annotation's votes (true is up), and may
    be read: an ``annotation.`` key naming a thumb."""
    if not isinstance(key, str) or reserved_value_key(key):
        return False
    lowered = key.lower()
    return (
        lowered.startswith("annotation.")
        and "thumb" in lowered
        and bool(_ATTR_KEY.match(key))
    )


def _sdk_votes(key: str) -> bool:
    """Whether a key an SDK sends names thumbs-down votes (true is down)."""
    if reserved_value_key(key) or key.lower().startswith("annotation."):
        return False
    return bool(_THUMBS_DOWN.search(key))


def _vote_form(value: Any) -> str | None:
    """A value's vote form: "bool" for a yes/no, "word" for a vote word,
    else None."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, str) and thumbs_word(value) in VOTE_WORDS:
        return "word"
    return None


def _holds_vote(key: str, form: str | None) -> bool:
    """Whether a value of this form under this key is a vote: an annotation
    vote key takes either form, an SDK key only yes/no."""
    if form is None:
        return False
    if _annotation_votes(key):
        return True
    return form == "bool" and _sdk_votes(key)


def _most_held(seen: Mapping[str, int]) -> str | None:
    if not seen:
        return None
    return sorted(seen.items(), key=lambda pair: (-pair[1], pair[0]))[0][0]


def resolve_thumbs(measure_id: str, facts_qs) -> str | None:
    """``thumbs_down_rate`` as the id it reads (``votes_id``; None when the
    project has no thumbs-down attribute); any other id unchanged. Inside
    ``one_votes_measure`` it is the window's, else the one these facts hold
    (``votes_measure``)."""
    if measure_id != "thumbs_down_rate":
        return measure_id
    shared = _shared_votes.get()
    return votes_measure(facts_qs) if shared is None else shared()


def shared_votes() -> str | None:
    """The id ``one_votes_measure`` found; None outside it, or for none."""
    shared = _shared_votes.get()
    return None if shared is None else shared()


def one_votes_measure(read: _Read) -> _Read:
    """A read of a window's topics whose thumbs-down rates all come from the
    one attribute found for the whole window (``analytics.window_votes``),
    whichever topic, subtopic, side of a release or window before it a rate
    is over. Each would otherwise look for its own, and where few sessions
    vote that is a pass over up to VOTES_MAX_UNITS facts. Every copy a rate
    is kept in is as old as the attribute it reads (``freshness``), though
    only the first of them looked for it. The read takes the project first,
    and ``window`` and ``measure_id`` by name (and ``compare``, where it has
    one). On any measure, its reads also know the days they reach over
    together (``page_days``)."""

    @functools.wraps(read)
    def reading(project, *args, window, measure_id, **kwargs):
        from tracer.services.topics import analytics

        def body():
            days = _page_days.get() or analytics.days_of(window, kwargs.get("compare"))
            token = _page_days.set(days)
            try:
                return read(
                    project, *args, window=window, measure_id=measure_id, **kwargs
                )
            finally:
                _page_days.reset(token)

        if measure_id != "thumbs_down_rate" or _shared_votes.get() is not None:
            return body()

        @functools.cache
        def found() -> dict:
            with freshness.building() as made_of:
                votes = analytics.window_votes(project, window)
            entry: dict = made_of.entry(value=votes)
            return entry

        def shared() -> str | None:
            votes = found()
            freshness.note_kept(votes, freshness.MAX_AGE_S)
            return cast(str | None, votes["value"])

        token = _shared_votes.set(shared)
        try:
            return body()
        finally:
            _shared_votes.reset(token)

    return cast(_Read, reading)


def page_days(window) -> tuple[datetime, datetime]:
    """The days of the page being read when they hold ``window``, else the
    window: what its reads can each narrow a look over them to."""
    days = _page_days.get()
    if days is None or window[0] < days[0] or window[1] > days[1]:
        return window[0], window[1]
    return days


def votes_id(key: str) -> str:
    """The resolved id of the votes under ``key``: ``thumbs:`` for a thumbs
    annotation's, else ``attr:``."""
    return f"{VOTES_PREFIX if _annotation_votes(key) else ATTR_PREFIX}{key}"


def votes_key(measure_id: Any) -> str | None:
    """The thumbs annotation key a ``thumbs:`` id reads; None for any other
    id, or for one whose key is not such a key."""
    if not isinstance(measure_id, str) or not measure_id.startswith(VOTES_PREFIX):
        return None
    key = measure_id[len(VOTES_PREFIX) :]
    return key if _annotation_votes(key) else None


def _known(measure_id: Any) -> str:
    """A resolved ``thumbs:`` id as it is, else ``parse_id``'s."""
    return measure_id if votes_key(measure_id) is not None else parse_id(measure_id)


def votes_measure(facts_qs) -> str | None:
    """The resolved id (``votes_id``) of the attribute the facts' thumbs-down
    votes are under. It is found in the newest facts, as the catalog that offers the
    measure finds it: rows taken in no order come in the table's, which puts
    a session written again since it was read, as a voted one is, after
    every other. When few sessions vote, and none of those does, it is
    looked for in the newest VOTES_MAX_UNITS."""
    newest = facts_qs.order_by("-started_at")
    key = thumbs_key(newest.values_list("attrs", flat=True)[:SAMPLE_SIZE])
    if key is None:
        key = _voted_key(newest)
    return votes_id(key) if key and _ATTR_KEY.match(key) else None


def _voted_key(newest) -> str | None:
    """``thumbs_key`` of the first VOTES_MAX_UNITS facts of ``newest`` (and
    of any that began with the last of them), their keys counted in the
    database. The facts are bounded by when they began, not by a LIMIT, so
    Postgres shares them between its workers, and only those whose attributes
    name a thumb anywhere are taken apart: 0.7 s for all of them, where the
    LIMIT and every key of each took 2.8, measured."""
    from django.db import connections

    from tracer.services.topics import store

    last = VOTES_MAX_UNITS - 1
    edge = list(newest.values_list("started_at", flat=True)[last : last + 1])
    looked = newest.filter(started_at__gte=edge[0]) if edge else newest
    sql, params = store.sql_of(looked.order_by().values(v_attrs=F("attrs")))
    thumb = "%thumb%"
    # The value's form, as ``_vote_form`` gives it (the trim and the words
    # come first: they are bound in the select list, before the facts' query).
    form = (
        "CASE WHEN jsonb_typeof(e.value) = 'boolean' THEN 'bool' "
        "WHEN jsonb_typeof(e.value) = 'string' "
        "AND LOWER(BTRIM(e.value #>> '{}', %s)) = ANY(%s) THEN 'word' END"
    )
    with connections[newest.db].cursor() as cursor:
        cursor.execute(
            f"SELECT e.key, {form}, COUNT(*) FROM ({sql}) AS u CROSS JOIN LATERAL "  # noqa: S608 - Django's compiled subquery; values are bound
            """jsonb_each(CASE WHEN jsonb_typeof(u."v_attrs") = 'object' """
            """THEN u."v_attrs" ELSE '{}'::jsonb END) AS e """
            """WHERE u."v_attrs"::text ILIKE %s """
            "AND jsonb_typeof(e.value) IN ('boolean', 'string') "
            "AND e.key ILIKE %s "
            "GROUP BY 1, 2",
            (THUMBS_TRIM, list(VOTE_WORDS), *params, thumb, thumb),
        )
        found = cursor.fetchall()
    # A key's two forms are two rows: summed, never one kept over the other.
    seen: Counter[str] = Counter()
    for key, held, n in found:
        if _holds_vote(key, held):
            seen[key] += int(n)
    return _most_held(seen)


# ── One number ──────────────────────────────────────────────────────────────
def reading(measure_id: str, facts_qs) -> tuple[float | None, int]:
    """``value`` over a queryset of facts, with how many of them have a
    reading of the measure (``readings``)."""
    resolved = resolve_thumbs(_known(measure_id), facts_qs)
    if resolved is None:
        return None, 0
    row = facts_qs.order_by().aggregate(**aggregates(resolved, ""))
    return from_aggregates(resolved, row), readings(resolved, row)


def value(measure_id: str, facts_qs) -> float | None:
    """The measure over a queryset of facts, or None when nothing counts
    (no units, or none carries what it reads)."""
    return reading(measure_id, facts_qs)[0]


# ── The same over dicts (the bridge) ───────────────────────────────────────
def _bucket(fact: dict) -> str | None:
    return BUCKET_OF.get(str(fact.get("outcome") or "").strip().lower())


def _metric(fact: dict, name: str) -> float | None:
    metrics = fact.get("metrics")
    return _finite(metrics.get(name)) if isinstance(metrics, dict) else None


def _unit_value(measure_id: str, fact: dict):
    """One unit's reading, as split.py reads it."""
    if measure_id in RATE_OUTCOMES:
        wanted = {BUCKET_OF[o] for o in RATE_OUTCOMES[measure_id]}
        return 1.0 if _bucket(fact) in wanted else 0.0
    if measure_id == "error_share":
        errors = _metric(fact, "error_count")
        if errors is not None:
            return 1.0 if errors > 0 else 0.0
        return 1.0 if fact.get("failure_present") else 0.0
    if measure_id in SIGNAL_OF:
        signals = fact.get("signals")
        hit = isinstance(signals, dict) and signals.get(SIGNAL_OF[measure_id]) in (
            1,
            True,
            "1",
        )
        return 1.0 if hit else 0.0
    if measure_id in FEELING_OF:
        felt = str(fact.get("feeling") or "").strip().lower()
        if not felt:
            return None
        return 1.0 if felt == FEELING_OF[measure_id] else 0.0
    if measure_id == "cost_per_session":
        return _metric(fact, "cost_usd")
    if measure_id in ("latency_p50", "latency_p95"):
        return _metric(fact, "latency_ms")
    if measure_id == "sentiment_avg":
        return _finite(fact.get("sentiment"))
    if measure_id.startswith(EVAL_PREFIX):
        entry = (fact.get("evals") or {}).get(measure_id[len(EVAL_PREFIX) :])
        if not isinstance(entry, dict):
            return (None, None)
        passed = entry.get("passed")
        flag = 1.0 if passed is True else 0.0 if passed is False else None
        return (flag, _finite(entry.get("score")))
    voted = votes_key(measure_id)
    if voted is not None:
        return vote_of((fact.get("attrs") or {}).get(voted))
    if measure_id.startswith(ATTR_PREFIX):
        # Every caller passes an id parse_id accepted (or thumbs_key's key),
        # so the key is never one whose values are not read back.
        raw = (fact.get("attrs") or {}).get(measure_id[len(ATTR_PREFIX) :])
        if isinstance(raw, bool):
            return 1.0 if raw else 0.0
        return _finite(raw)
    return None


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def reading_python(measure_id: str, rows: list[dict]) -> tuple[float | None, int]:
    """``reading`` over plain fact-like dicts (``store.report_facts``)."""
    measure_id = _known(measure_id)
    if measure_id == "thumbs_down_rate":
        key = thumbs_key(row.get("attrs") for row in rows or [])
        if not key:
            return None, 0
        measure_id = votes_id(key)
    read = [_unit_value(measure_id, row) for row in rows or []]
    if measure_id.startswith(EVAL_PREFIX):
        passed = [r[0] for r in read if r and r[0] is not None]
        numbers = passed or [r[1] for r in read if r and r[1] is not None]
    else:
        numbers = [r for r in read if r is not None]
    if not numbers:
        return None, 0
    if measure_id in ("latency_p50", "latency_p95"):
        percentile = BUILTIN[measure_id]["percentile"]
        return _percentile(numbers, percentile), len(numbers)
    return math.fsum(numbers) / len(numbers), len(numbers)


def reduce_python(measure_id: str, rows: list[dict]) -> float | None:
    """The measure over plain fact-like dicts (``store.report_facts``)."""
    return reading_python(measure_id, rows)[0]


def rate_counts_python(measure_id: str, rows: list[dict]) -> tuple[int, int] | None:
    """(k, n) of a rate over dicts; None for other kinds."""
    measure_id = parse_id(measure_id)
    if kind_of(measure_id) != RATE or measure_id == "thumbs_down_rate":
        return None
    readings = [_unit_value(measure_id, row) for row in rows or []]
    counted = [r for r in readings if r is not None]
    return int(sum(counted)), len(counted)


# ── Words ───────────────────────────────────────────────────────────────────
def unit_words(project, unit: str | None) -> dict:
    """{"one", "many"}: session/sessions for sessions; call/calls for a voice
    (simulator) project; run/runs for any other trace project (C2)."""
    if (unit or "sessions") == "sessions":
        return {"one": "session", "many": "sessions"}
    if getattr(project, "source", None) == "simulator":
        return {"one": "call", "many": "calls"}
    return {"one": "run", "many": "runs"}


def builtin_words(measure_id: str, words: dict) -> tuple[str, str]:
    """(label, hint) of a built-in measure in the project's words: "Task
    completed" on a project that counts runs, "Call resolved" on calls."""
    spec = BUILTIN[measure_id]
    own = UNIT_WORDS.get(str(words.get("one") or ""), {}).get(measure_id, {})
    label = str(own.get("label") or spec["label"]).format(one=words["one"])
    # A hint that names the unit takes the project's word too ("again in
    # the run", "these calls").
    hint = str(own.get("hint") or spec["hint"]).format(
        one=words["one"], many=words.get("many") or f"{words['one']}s"
    )
    return label, hint


def outcome_words(project, unit: str | None) -> dict[str, str]:
    """{bucket: word} for the outcome buckets in the project's words:
    Completed / Partly / Returned / Failed on runs, Transferred on calls."""
    one = unit_words(project, unit)["one"]
    return dict(OUTCOME_WORDS.get(one) or OUTCOME_WORDS["session"])


def signal_labels(project, unit: str | None) -> dict[str, str]:
    """{signal: label} for the behaviour signals, as the measure menu names
    them in the project's words ("Left mid-call" on calls)."""
    words = unit_words(project, unit)
    return {
        signal: builtin_words(measure_id, words)[0]
        for measure_id, signal in SIGNAL_OF.items()
    }


def humanise(key: str) -> str:
    text = str(key).replace("_", " ").replace(".", " ").strip()
    text = re.sub(r"\s+", " ", text)
    return text[:1].upper() + text[1:] if text else ""


def _item(measure_id: str, label: str, unit: str, hib: bool, hint, default_id) -> dict:
    return {
        "id": measure_id,
        "label": label,
        "unit": unit,
        "higher_is_better": bool(hib),
        "hint": hint,
        "default": measure_id == default_id,
    }


def _builtin_item(measure_id: str, words: dict, default_id: str) -> dict:
    spec = BUILTIN[measure_id]
    label, hint = builtin_words(measure_id, words)
    return _item(
        measure_id,
        label,
        spec["unit"],
        spec["hib"],
        hint,
        default_id,
    )


# ── The catalog (E08) ───────────────────────────────────────────────────────
def _sample(project) -> list[dict]:
    """Up to 2,000 of the newest facts of the last 30 days, the fields the
    catalog reads; empty where the store is not installed."""
    try:
        from tracer.services.topics import store
    except ImportError:
        return []
    now = timezone.now()
    try:
        rows = (
            store.facts(project, window=(now - timedelta(days=SAMPLE_DAYS), now))
            .order_by("-started_at")
            .values(
                "metrics", "sentiment", "attrs", "evals", "reading_mode", "feeling"
            )[:SAMPLE_SIZE]
        )
        return list(rows)
    except (AttributeError, LookupError, TypeError, ValueError):
        logger.warning("topics_measures_sample_unreadable", project_id=str(project.id))
        return []


def _project_unit(project) -> str:
    from tracer.models.topics import TopicConfig

    config = TopicConfig.objects.filter(project=project).first()
    return getattr(config, "unit", None) or "sessions"


def _eval_names(project, ids: set[str]) -> dict[str, str]:
    from tracer.models.custom_eval_config import CustomEvalConfig

    valid = [i for i in ids if _EVAL_ID.match(i)]
    if not valid:
        return {}
    configs = CustomEvalConfig.objects.filter(
        project_id=project.id, deleted=False, id__in=valid
    ).values("id", "name")
    return {str(c["id"]).lower(): (c["name"] or "").strip() or "Eval" for c in configs}


def _attribute_items(sample: list[dict], skip: set[str], default_id: str) -> list[dict]:
    kinds: dict[str, Counter] = {}
    for row in sample:
        attrs = row.get("attrs")
        if not isinstance(attrs, dict):
            continue
        for key, raw in attrs.items():
            if (
                not isinstance(key, str)
                or key in SYSTEM_DIMS
                or key in skip
                or not _ATTR_KEY.match(key)
                or reserved_value_key(key)
            ):
                continue
            if isinstance(raw, bool):
                kinds.setdefault(key, Counter())["bool"] += 1
            elif isinstance(raw, int | float) and _finite(raw) is not None:
                kinds.setdefault(key, Counter())["number"] += 1
    ranked = sorted(kinds.items(), key=lambda pair: (-sum(pair[1].values()), pair[0]))
    items = []
    for key, counts in ranked[:MAX_ATTRIBUTES]:
        is_bool = counts["bool"] >= counts["number"]
        measure_id = f"{ATTR_PREFIX}{key}"
        if key.lower().startswith("annotation."):
            label = f"Annotation · {key[len('annotation.') :]}"
        else:
            label = f"{humanise(key)} rate" if is_bool else humanise(key)
        items.append(
            _item(
                measure_id,
                label,
                PCT if is_bool else SCORE,
                higher_is_better(measure_id),
                None,
                default_id,
            )
        )
    return items


def build_catalog(project, lens: str, sample: list[dict], unit: str) -> dict:
    """The catalog from a sample of facts (pure apart from eval names)."""
    words = unit_words(project, unit)
    default_id = default_for(lens)
    has = {
        "cost": any(_metric(row, "cost_usd") is not None for row in sample),
        "latency": any(_metric(row, "latency_ms") is not None for row in sample),
        "sentiment": any(_finite(row.get("sentiment")) is not None for row in sample),
        "model_reading": any(row.get("reading_mode") == "model" for row in sample),
    }
    thumbs = thumbs_key(row.get("attrs") for row in sample)

    order = SHORT_ORDER if lens == "short" else BUILTIN_ORDER
    builtin = [_builtin_item(m, words, default_id) for m in order]
    builtin.append(_builtin_item("error_share", words, default_id))
    if has["cost"]:
        builtin.append(_builtin_item("cost_per_session", words, default_id))
    if has["latency"]:
        builtin.append(_builtin_item("latency_p50", words, default_id))
        builtin.append(_builtin_item("latency_p95", words, default_id))
    if has["sentiment"]:
        builtin.append(_builtin_item("sentiment_avg", words, default_id))
    if thumbs:
        builtin.append(_builtin_item("thumbs_down_rate", words, default_id))

    groups = []
    feelings = {
        "id": "feelings",
        "label": GROUP_LABELS["feelings"],
        "items": [_builtin_item(m, words, default_id) for m in FEELING_OF],
    }
    if lens == "feel":
        groups.append(feelings)
    if lens == "short":
        # Falls short's own measure leads alone, as the design's menu does;
        # the rest are built in.
        own = [item for item in builtin if item["id"] == SHORT_OWN]
        builtin = [item for item in builtin if item["id"] != SHORT_OWN]
        groups.append(
            {"id": "grouping", "label": GROUP_LABELS["grouping"], "items": own}
        )
    groups.append({"id": "builtin", "label": GROUP_LABELS["builtin"], "items": builtin})
    # Basic reading writes every signal as 0: shown only once a model read
    # some units, never as false zeros (C8). The design lists them last.
    signals = (
        {
            "id": "signals",
            "label": GROUP_LABELS["signals"],
            "items": [_builtin_item(m, words, default_id) for m in SIGNAL_OF],
        }
        if has["model_reading"]
        else None
    )

    eval_ids: set[str] = set()
    for row in sample:
        evals = row.get("evals")
        if isinstance(evals, dict):
            eval_ids.update(str(k).lower() for k in evals if isinstance(k, str))
    names = _eval_names(project, eval_ids) if eval_ids else {}
    eval_items = [
        _item(f"{EVAL_PREFIX}{eid}", f"Eval · {name}", PCT, True, None, default_id)
        for eid, name in sorted(
            names.items(), key=lambda pair: (pair[1].lower(), pair[0])
        )
    ][:MAX_EVALS]
    if eval_items:
        groups.append(
            {"id": "evals", "label": GROUP_LABELS["evals"], "items": eval_items}
        )

    attribute_items = _attribute_items(
        sample, {thumbs} if thumbs else set(), default_id
    )
    if attribute_items:
        groups.append(
            {
                "id": "attributes",
                "label": GROUP_LABELS["attributes"],
                "items": attribute_items,
            }
        )
    if signals:
        groups.append(signals)
    return {"default": default_id, "caption": CAPTION, "groups": groups}


def catalog(project, lens: str) -> dict:
    """E08: the measures a lens can show, grouped, with the default and the
    menu's caption. Cached 5 minutes per project and lens."""
    key = f"{CACHE_PREFIX}:{project.id}:{lens}"
    try:
        cached: dict | None = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topics_measures_cache_unreadable", exc_info=True)
        cached = None
    if cached is not None:
        return cached
    result = build_catalog(project, lens, _sample(project), _project_unit(project))
    try:
        cache.set(key, result, CACHE_SECONDS)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topics_measures_cache_unwritable", exc_info=True)
    return result


def describe(project, measure_id: str, lens: str = "want") -> dict:
    """{id, label, unit, higher_is_better} of a measure: from the catalog
    when it lists it, else from the built-in table."""
    measure_id = parse_id(measure_id)
    try:
        listed = catalog(project, lens)
    except (LookupError, TypeError, ValueError):
        listed = {"groups": []}
    for group in listed.get("groups") or []:
        for item in group.get("items") or []:
            if item.get("id") == measure_id:
                return {
                    "id": measure_id,
                    "label": item["label"],
                    "unit": item["unit"],
                    "higher_is_better": bool(item["higher_is_better"]),
                }
    if measure_id in BUILTIN:
        # In the project's words, as the catalog would name it ("Left
        # mid-run" on runs), not the support chat's.
        try:
            unit: str | None = _project_unit(project)
        except (LookupError, TypeError, ValueError):
            unit = None
        label = builtin_words(measure_id, unit_words(project, unit))[0]
    elif measure_id.startswith(EVAL_PREFIX):
        label = "Eval"
    else:
        label = humanise(measure_id[len(ATTR_PREFIX) :])
    return {
        "id": measure_id,
        "label": label,
        "unit": unit_of(measure_id),
        "higher_is_better": higher_is_better(measure_id),
    }

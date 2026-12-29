"""Which requests hit which failures: one lens's topics crossed with
another's (E17), and one pair of them (E18).

Rows are the topics of ``rows_lens`` ("What users want"), columns the topics
of ``cols_lens`` ("Where it falls short"). A cell counts the units sorted
into both, as a share of the row's units. Topic ids are remapped here to the
topic that is live now (``live_targets``), whatever the store does about
merges: a merged topic counts into its target, a subtopic into its parent,
and a hidden or candidate topic into Other (rows) or nowhere (columns). A
column assignment with no topic is never counted, so a cell only counts units
that really fell short that way.

No model calls, no billing: everything is read from what Topics stored.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime
from typing import cast

import structlog
from django.db.models import Case, Count, IntegerField, OuterRef, Subquery, Value, When

from tracer.models.topics import Topic, TopicStatus
from tracer.services.topics import store
from tracer.services.topics.map_read import short_summary

logger = structlog.get_logger(__name__)

Window = tuple[datetime, datetime]

# A cell under this share of its row stays blank.
MIN_SHARE = 0.04
# A pair is a "top pair" tile from this share of its row and this many units.
HOT_SHARE = 0.12
TOP_MIN_SESSIONS = 10
TOP_PAIRS = 3
MAX_ROWS = 40
MAX_COLS = 20
EXAMPLES = 3
# Following merges stops here, so a cycle can't loop; a subtopic's parent is
# one level up.
MAX_MERGE_HOPS = 5
MAX_PARENT_HOPS = 2
OTHER_NAME = "Other"
QUOTE_CHARS = 200
SUMMARY_CHARS = 400

# A fact's outcome as the API's outcome bucket (CONTRACT §2.2).
OUTCOME_BUCKET = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
# Outcomes an example is picked first for.
FAILING_OUTCOMES = ("unresolved", "abandoned", "escalated", "partially_resolved")
# The attributes an example card shows as chips, in this order.
CHIP_KEYS = (
    ("prompt_version", "Prompt version"),
    ("model", "Model"),
    ("service_version", "Version"),
    ("environment", "Environment"),
)
MAX_CHIPS = 3


# ─── Pure helpers ───────────────────────────────────────────────────────────
def bucket(outcome) -> str:
    """The API outcome bucket of a fact outcome; ``unclear`` for anything
    unknown."""
    return OUTCOME_BUCKET.get(str(outcome or ""), "unclear")


def _live_target(topic_id, by_id: dict) -> str | None:
    merges = parents = 0
    current = by_id.get(str(topic_id))
    while current is not None:
        status = str(current.get("status") or "")
        if status == TopicStatus.MERGED:
            merges += 1
            if merges > MAX_MERGE_HOPS:
                return None
            following = current.get("merged_into_id")
        elif status == TopicStatus.ACTIVE:
            parent = current.get("parent_id")
            if not parent:
                return str(current["id"])
            parents += 1
            if parents > MAX_PARENT_HOPS:
                return None
            following = parent
        else:
            # Hidden and candidate topics are not on the list.
            return None
        if not following:
            return None
        current = by_id.get(str(following))
    return None


def _topic_rows(project, lens: str) -> list[dict]:
    rows = (
        Topic.objects.filter(project=project, lens=lens)
        .order_by()
        .values("id", "name", "status", "parent_id", "merged_into_id")
    )
    # values() yields plain dicts; the stubs type each row as a TypedDict.
    return cast(list[dict], list(rows))


def live_targets(project, lens: str, *, rows: list[dict] | None = None) -> dict:
    """``{topic_id: live topic id | None}`` for every topic of the lens: an
    active top-level topic is itself, a subtopic its parent, a merged topic
    the active topic its merges end at (at most 5 hops), and a hidden or
    candidate topic None. One query, or none when ``rows`` (dicts with
    ``id``, ``status``, ``parent_id``, ``merged_into_id``) are given."""
    if rows is None:
        rows = _topic_rows(project, lens)
    by_id = {str(row["id"]): row for row in rows}
    return {topic_id: _live_target(topic_id, by_id) for topic_id in by_id}


def _target(targets: dict, topic_id) -> str | None:
    if topic_id is None:
        return None
    return targets.get(str(topic_id))


def hot_pairs(
    cells: list[dict],
    *,
    share: float = HOT_SHARE,
    min_sessions: int = TOP_MIN_SESSIONS,
    limit: int = TOP_PAIRS,
) -> list[dict]:
    """The pairs that stand out most: a named row, at least ``share`` of the
    row and ``min_sessions`` units; most units first, then the larger share
    (ties keep their order); the first ``limit``."""
    hot = [
        cell
        for cell in cells
        if cell.get("row") is not None
        and cell["share_of_row"] >= share
        and cell["sessions"] >= min_sessions
    ]
    hot.sort(key=lambda cell: (-cell["sessions"], -cell["share_of_row"]))
    return hot[:limit]


def no_standout(
    rows: list[dict], cells: list[dict], min_share: float = MIN_SHARE
) -> int:
    """How many named rows have no cell at or above ``min_share``."""
    standing = {
        cell["row"]
        for cell in cells
        if cell.get("row") is not None and cell["share_of_row"] >= min_share
    }
    return sum(
        1
        for row in rows
        if row.get("topic_id") is not None and row["topic_id"] not in standing
    )


def _counts(queryset) -> dict:
    """``{topic_id | None: n}`` of an assignment queryset."""
    counts: dict = defaultdict(int)
    for item in queryset.order_by().values("topic_id").annotate(n=Count("id")):
        topic_id = item["topic_id"]
        counts[str(topic_id) if topic_id else None] += int(item["n"])
    return counts


def _ranked(totals: dict, names: dict, limit: int) -> list[tuple[str, int]]:
    named = [
        (topic_id, n)
        for topic_id, n in totals.items()
        if topic_id is not None and n > 0
    ]
    named.sort(key=lambda pair: (-pair[1], names.get(pair[0], ""), pair[0]))
    return named[:limit]


def _share(n: int, of: int) -> float:
    if of <= 0:
        return 0.0
    return min(1.0, round(n / of, 4))


# ─── E17 ────────────────────────────────────────────────────────────────────
def cross(project, *, rows_lens: str, cols_lens: str, window: Window, unit_ids) -> dict:
    """E17's result: ``{rows, cols, cells, top_pairs, no_standout_rows,
    min_share}``. ``unit_ids`` (None for no filter) narrows every count."""
    rows_r = _topic_rows(project, rows_lens)
    rows_c = _topic_rows(project, cols_lens)
    targets_r = live_targets(project, rows_lens, rows=rows_r)
    targets_c = live_targets(project, cols_lens, rows=rows_c)
    names_r = {str(row["id"]): row["name"] for row in rows_r}
    names_c = {str(row["id"]): row["name"] for row in rows_c}

    row_qs = store.assignments(
        project, rows_lens, window=window, unit_ids=unit_ids, include_other=True
    )
    col_qs = store.assignments(
        project, cols_lens, window=window, unit_ids=unit_ids, include_other=False
    )

    # Hidden topics count under Other, as the hide toast says.
    row_totals: dict = defaultdict(int)
    for topic_id, n in _counts(row_qs).items():
        row_totals[_target(targets_r, topic_id)] += n
    col_totals: dict = defaultdict(int)
    for topic_id, n in _counts(col_qs).items():
        target = _target(targets_c, topic_id)
        if target is not None:
            col_totals[target] += n

    # One aggregate: each column assignment with the same unit's row topic.
    row_topic = Subquery(
        store.assignments(project, rows_lens)
        .filter(fact_id=OuterRef("fact_id"))
        .order_by()
        .values("topic_id")[:1]
    )
    pairs: dict = defaultdict(int)
    paired = (
        col_qs.order_by()
        .annotate(row_topic=row_topic)
        .values("row_topic", "topic_id")
        .annotate(n=Count("id"))
    )
    for item in paired:
        col_id = _target(targets_c, item["topic_id"])
        if col_id is None:
            continue
        pairs[(_target(targets_r, item["row_topic"]), col_id)] += int(item["n"])

    rows = [
        {"topic_id": topic_id, "name": names_r.get(topic_id, ""), "sessions": n}
        for topic_id, n in _ranked(row_totals, names_r, MAX_ROWS)
    ]
    # A unit with no row assignment at all still counts under Other.
    other = max(
        row_totals.get(None, 0),
        sum(n for (row, _), n in pairs.items() if row is None),
    )
    if other > 0:
        rows.append({"topic_id": None, "name": OTHER_NAME, "sessions": other})
    cols = [
        {"topic_id": topic_id, "name": names_c.get(topic_id, ""), "sessions": n}
        for topic_id, n in _ranked(col_totals, names_c, MAX_COLS)
    ]

    cells = []
    for row in rows:
        for col in cols:
            n = pairs.get((row["topic_id"], col["topic_id"]), 0)
            if n > 0:
                cells.append(
                    {
                        "row": row["topic_id"],
                        "col": col["topic_id"],
                        "sessions": n,
                        "share_of_row": _share(n, row["sessions"]),
                    }
                )
    return {
        "rows": rows,
        "cols": cols,
        "cells": cells,
        "top_pairs": hot_pairs(cells),
        "no_standout_rows": no_standout(rows, cells),
        "min_share": MIN_SHARE,
    }


# ─── E18 ────────────────────────────────────────────────────────────────────
def _members(project, topic: Topic) -> list[str]:
    """Every topic id of the lens that counts into ``topic`` (itself, its
    subtopics, topics merged into it), so the pair counts as its cell does."""
    own = str(topic.id)
    targets = live_targets(project, topic.lens)
    members = [topic_id for topic_id, target in targets.items() if target == own]
    if own not in members:
        members.insert(0, own)
    return members


def _key(unit_id) -> str:
    """A unit id as the facts key it: a dashed lower-case UUID when it
    parses, else as it is."""
    try:
        return str(uuid.UUID(str(unit_id)))
    except (ValueError, AttributeError, TypeError):
        return str(unit_id)


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _chips(attrs) -> list[dict]:
    values = attrs if isinstance(attrs, dict) else {}
    chips = []
    for key, label in CHIP_KEYS:
        value = values.get(key)
        if value is None or value == "" or isinstance(value, dict | list):
            continue
        chips.append({"key": key, "label": label, "value": str(value)})
        if len(chips) == MAX_CHIPS:
            break
    return chips


def _broke_reply(fact) -> str:
    """The agent's reply at the turn where the unit broke, from the fact's
    quotes; '' without one."""
    turn = fact.broke_turn
    if turn is None:
        return ""
    # A run or a call is one exchange: its user's ask and the reply that
    # broke share turn 1, the reply last.
    at_turn = [
        str(quote.get("quote") or "")
        for quote in fact.quotes or []
        if isinstance(quote, dict) and _int(quote.get("turn")) == turn
    ]
    if not at_turn or (turn == 1 and len(at_turn) == 1):
        return ""
    return at_turn[-1][:QUOTE_CHARS]


def _asks(project, unit: str, unit_ids: list[str]) -> dict[str, str]:
    """Each unit's first user message (``UnitText.excerpt``), read for these
    few ids only; {} when the reader is absent or the read fails. A unit
    whose full content could not be read (lost or corrupt deduplicated
    items, the kill switch) has no excerpt to give and is left out, as an
    unread unit is, so its card falls back to its reading."""
    if not unit_ids:
        return {}
    try:
        from ee.agenthub.insights import units as unit_reader

        load = (
            unit_reader.load_traces if unit == "traces" else unit_reader.load_sessions
        )
        texts = load(str(project.id), [str(u) for u in unit_ids], read_steps=False)
    except Exception:  # noqa: BLE001 - best-effort excerpt
        logger.warning("topics cross: example text unavailable", exc_info=True)
        return {}
    asks: dict[str, str] = {}
    unavailable = 0
    for unit_id, text in (texts or {}).items():
        if getattr(text, "content_unavailable", False):
            unavailable += 1
            continue
        asks[_key(unit_id)] = str(getattr(text, "excerpt", "") or "")
    if unavailable:
        logger.info("topics_cross_example_text_unavailable", units=unavailable)
    return asks


def example_cards(project, unit: str, picks) -> list[dict]:
    """ExampleCards (CONTRACT §2.7.0) for the picked facts."""
    facts = list(picks)
    asks = _asks(project, unit, [fact.unit_id for fact in facts])
    return [
        {
            "unit_id": fact.unit_id,
            "started_at": fact.started_at.isoformat() if fact.started_at else None,
            "outcome": bucket(fact.outcome),
            "user_id": fact.user_id or "",
            "chips": _chips(fact.attrs),
            "ask": asks.get(_key(fact.unit_id), ""),
            "broke_reply": _broke_reply(fact),
            "broke_turn": fact.broke_turn,
            "summary": short_summary(fact.summary, SUMMARY_CHARS),
            "moved_out": False,
        }
        for fact in facts
    ]


def cell(
    project,
    row: Topic,
    col: Topic,
    *,
    window: Window,
    unit_ids,
    unit: str = "sessions",
) -> dict:
    """E18's result for one pair of live topics of two lenses: how many units
    are in both, how they ended, and up to 3 examples (those with a turn
    where it broke first, then the ones that ended badly, then the newest)."""
    row_facts = (
        store.assignments(
            project,
            row.lens,
            window=window,
            unit_ids=unit_ids,
            topic_ids=_members(project, row),
            include_other=False,
        )
        .order_by()
        .values("fact_id")
    )
    pair = store.assignments(
        project,
        col.lens,
        window=window,
        unit_ids=unit_ids,
        topic_ids=_members(project, col),
        include_other=False,
    ).filter(fact_id__in=Subquery(row_facts))
    facts = store.facts(project, window=window).filter(
        id__in=pair.order_by().values("fact_id")
    )
    sessions = facts.count()
    outcomes = dict.fromkeys(BUCKETS, 0)
    for item in facts.order_by().values("outcome").annotate(n=Count("id")):
        outcomes[bucket(item["outcome"])] += int(item["n"])
    picks = facts.annotate(
        has_break=Case(
            When(broke_turn__isnull=False, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        ),
        failing=Case(
            When(outcome__in=FAILING_OUTCOMES, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        ),
    ).order_by("-has_break", "-failing", "-started_at")[:EXAMPLES]
    return {
        "row": {"topic_id": str(row.id), "name": row.name},
        "col": {"topic_id": str(col.id), "name": col.name},
        "sessions": sessions,
        "outcomes": outcomes,
        "examples": example_cards(project, unit, picks),
    }

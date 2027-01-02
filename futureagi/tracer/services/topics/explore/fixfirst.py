"""Explore view ``fixfirst`` (E19, F151, F156-F158): what to fix first.

Topics ranked by the sessions they lost: ended unresolved, plus escalations
on topics the agent has no tool for (explore.js:318-322). Each row carries
the running share of everything lost, the kind of fix as at most two chips,
and one action. The words call the total "unresolved", as the design does
(explore.js:835-839); ``extra.lost_note`` says it holds those escalations
too. The fields keep the name ``lost``.

Everything unresolved holds the sessions in no topic too (unsorted, in a
hidden topic, or in one still sorting): nothing here can fix them as a group,
so they are never ranked, but a share of "everything unresolved" is a share of
theirs as well, and they have a row of their own (``extra.other_lost``). It
holds the ones that ended unresolved: whether the agent has no tool is told of
a topic, so none of their escalations counts, and ``extra.lost_note`` says so.

Topics where handing over to a person is expected (``Topic.expected_handoff``)
are never ranked and never count toward the total; they come back after the
ranked rows with ``ranked: false`` and in ``extra.not_ranked``.

Measure and Compare do not change this view (SPEC-v6-views.md:163); the
``got_worse`` chip still follows the hub's compare window. On a report
sample (the bridge) the kinds are new, always low or high volume only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import structlog

from tracer.models.insights import InsightRun
from tracer.models.topics import Topic
from tracer.services.topics import analytics, measures, store
from tracer.services.topics.explore.moved import (
    BRIDGE,
    OFF_NOTE,
    OFF_STATES,
    SHORT,
    default_measure,
    envelope,
    lens_name,
    load_config,
    rows_lens,
    unit_words,
)

logger = structlog.get_logger(__name__)

TITLE = "What to fix first"
NO_RUN_NOTE = "No finished report to rank"
NOTHING = "Nothing unresolved in this window"
LOST_NOTE = (
    "Unresolved here: ended unresolved, plus escalated where the agent has no tool"
)
# With a row of the sessions in no topic: none of those was escalated.
LOST_NOTE_WITH_OTHER = (
    f"{LOST_NOTE}. {analytics.OTHER_LABEL} holds only those that ended unresolved"
)
NOT_RANKED_REASON = "hand-off expected"
# The top topic alone is named in the answer from this share up.
ALONE_PCT = 45

# The only place fix_kind is used: kind -> (fix_kind, chip, action).
KIND = {
    "new": ("new", "new", {"id": "open_topic", "label": "Open topic"}),
    "notool": (
        "tool",
        "no_tool",
        {"id": "copy_request", "label": "Copy feature request"},
    ),
    "worse": ("prompt", "got_worse", {"id": "simulate_fix", "label": "Simulate fix"}),
    "low": ("eval", "always_low", {"id": "open_topic", "label": "Open topic"}),
    "volume": ("route", "high_volume", {"id": "open_topic", "label": "Open topic"}),
}

# A fact outcome or an API bucket -> the API bucket (CONTRACT §2.2).
OUTCOME_BUCKET = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "partial": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def fix_kind(
    row: dict, project_value: float | None, row_lens: str, *, hib: bool = True
) -> str:
    """The kind of fix, first match wins (explore.js:325-336): new, no tool,
    got worse; then, on want rows, high volume when the topic is served at
    least as well as the project; else low."""
    chips = row.get("chips") or []
    if "new" in chips:
        return "new"
    if "no_tool" in chips:
        return "notool"
    if "got_worse" in chips:
        return "worse"
    value = (row.get("measure") or {}).get("value")
    if row_lens != SHORT and value is not None and project_value is not None:
        if (value >= project_value) if hib else (value <= project_value):
            return "volume"
    return "low"


def lost_of(row: dict) -> tuple[int, int, int]:
    """(lost, unresolved, escalated with no tool): escalations count only on
    topics the agent has no tool for."""
    outcomes = row.get("outcomes") or {}
    unresolved = int(outcomes.get("unresolved") or 0)
    escalated = (
        int(outcomes.get("escalated") or 0)
        if "no_tool" in (row.get("chips") or [])
        else 0
    )
    return unresolved + escalated, unresolved, escalated


def is_below(row: dict, project_value: float | None, *, hib: bool = True) -> bool:
    """Whether the topic does worse than the project in this window, as the
    "Below average" chip (``always_low``) says."""
    value = (row.get("measure") or {}).get("value")
    if value is None or project_value is None:
        return False
    return bool(value < project_value if hib else value > project_value)


def item_for(row: dict, kind: str, *, unit_many: str, below: bool = True) -> dict:
    fix, chip, action = KIND[kind]
    chips = [chip]
    if kind == "volume" and int(row.get("sessions") or 0) < analytics.MIN_N:
        # Served as well as the project, and not big: neither chip is true.
        chips = []
    if kind == "low" and not below:
        # The last kind there is, also for a topic with nothing to compare.
        chips = []
    if "silent_failure" in (row.get("chips") or []):
        chips.append("silent_failure")
        action = {"id": "ask", "label": f"Ask these {unit_many}"}
    lost, unresolved, escalated = lost_of(row)
    # Any: mypy's hasattr() narrowing below keeps None in the union.
    since: Any = row.get("first_seen_at") if kind == "new" else None
    return {
        "topic_id": str(row["id"]),
        "name": row.get("name") or "Topic",
        "lost": lost,
        "unresolved": unresolved,
        "no_tool_escalated": escalated,
        "running_share": None,
        "fix_kind": fix,
        "chips": chips,
        "action": dict(action),
        "ranked": True,
        "sessions": int(row.get("sessions") or 0),
        "since": since.date().isoformat() if hasattr(since, "date") else since,
        "expected_handoff": bool(row.get("expected_handoff")),
    }


def not_ranked_note(greyed: list[dict]) -> str | None:
    """The line under the ranking, as "Not ranked: Talk to a human (hand-off
    expected)", or None when every topic is ranked."""
    names = [str(i.get("name") or "Topic") for i in greyed]
    if not names:
        return None
    return f"Not ranked: {', '.join(names)} ({NOT_RANKED_REASON})"


def rank(items: list[dict], other_lost: int = 0) -> tuple[list[dict], dict]:
    """Ranked items first (by lost, then sessions, then name), each with its
    running share of everything lost; then the expected hand-offs, not
    ranked. Returns (items, extra numbers): the total lost and its two parts
    (unresolved, those in no topic included, and escalated with no tool)."""
    ranked = sorted(
        [i for i in items if not i.get("expected_handoff") and i["lost"] > 0],
        key=lambda i: (-i["lost"], -i["sessions"], i["name"]),
    )
    greyed = [i for i in items if i.get("expected_handoff")]
    total = sum(i["lost"] for i in ranked) + (other_lost or 0)
    running = 0
    out = []
    for item in ranked:
        running += item["lost"]
        out.append(
            {
                **item,
                "ranked": True,
                "running_share": round(running / total, 4) if total else 0.0,
            }
        )
    for item in greyed:
        out.append({**item, "ranked": False, "running_share": None})
    top3 = sum(i["lost"] for i in ranked[:3])
    unresolved = sum(int(i.get("unresolved") or 0) for i in ranked)
    escalated = sum(int(i.get("no_tool_escalated") or 0) for i in ranked)
    extra = {
        "total_lost": total,
        "total_unresolved": unresolved + (other_lost or 0),
        "total_no_tool_escalated": escalated,
        "top3_share": round(top3 / total, 4) if total else 0.0,
        "not_ranked": [{"topic_id": i["topic_id"], "name": i["name"]} for i in greyed],
        "not_ranked_note": not_ranked_note(greyed),
        "lost_note": LOST_NOTE_WITH_OTHER if other_lost else LOST_NOTE,
    }
    return out, extra


def compact(n) -> str:
    """4100 -> "4.1k", 1250000 -> "1.3M", 820 -> "820"."""
    n = float(n or 0)
    for size, suffix in ((1_000_000, "M"), (1_000, "k")):
        if abs(n) >= size:
            text = f"{n / size:.1f}"
            return (text[:-2] if text.endswith(".0") else text) + suffix
    return f"{round(n):,}"


def rule_k(row_lens: str) -> int:
    """How many rows the answer adds up, and the dashed rule sits under:
    the top 2 on falls-short, else the top 3."""
    return 2 if row_lens == SHORT else 3


def answer_for(
    ranked: list[dict],
    total: int,
    row_lens: str,
    *,
    many: str = "sessions",
) -> dict:
    """The answer (explore.js:832-837): the top topic when it is 45% or more
    of everything lost, else the top 3 (top 2 on falls-short). When every
    lost unit is in no topic, their Other row is the answer."""
    ranked = [i for i in ranked if i.get("ranked", True)]
    if not total:
        return {"text": NOTHING, "value": 0, "tone": "neutral"}
    if not ranked:
        return {
            "text": f"{analytics.OTHER_LABEL} · {compact(total)} {many} unresolved",
            "value": total,
            "tone": "neutral",
        }

    def share(k: int) -> int:
        lost: int = sum(i["lost"] for i in ranked[:k])
        return round(lost / total * 100)

    p1 = share(1)
    if p1 >= ALONE_PCT:
        text = f"{ranked[0]['name']} · {p1}% of {compact(total)} unresolved"
    elif row_lens == SHORT and len(ranked) >= 2:
        text = f"Top 2 · {share(2)}% of {compact(total)} unresolved"
    else:
        text = f"Top 3 · {share(3)}% of {compact(total)} unresolved"
    return {"text": text, "value": total, "tone": "neutral"}


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------


def gather_live(
    project, config, row_lens, window, compare, unit_ids, filters=None
) -> dict:
    """TopicRows of the lens (sorting topics and the lens's own Other left
    out), the project's value of the lens measure, and the sessions and the
    unresolved ones in none of those topics, off the same grouped read.
    ``filters`` (the hub filters behind ``unit_ids``) narrow the compare
    window too; the read is lean, as no row here shows users or a series."""
    m = default_measure(row_lens)
    context: dict = {"lean": True}
    rows = analytics.topic_rows(
        project,
        row_lens,
        window=window,
        compare=compare,
        measure_id=m,
        unit_ids=unit_ids,
        filters=list(filters or []),
        _context=context,
    )
    rows = [
        r
        for r in rows or []
        if (r.get("status") or "active") == "active"
        and not r.get("sorting")
        and "sorting" not in (r.get("chips") or [])
        and not analytics._is_other(r)
    ]
    ids = [r["id"] for r in rows]
    info = {
        str(t["id"]): t
        for t in Topic.objects.filter(project=project, id__in=ids).values(
            "id", "expected_handoff"
        )
    }
    seen = context.get("seen")
    for r in rows:
        t: Mapping[str, Any] = info.get(str(r["id"])) or {}
        r["expected_handoff"] = bool(t.get("expected_handoff"))
        r["first_seen_at"] = seen.of(r["id"]) if seen else None
    unit = getattr(config, "unit", None) or "sessions"
    project_value = measures.value(
        m, store.facts(project, unit=unit, window=window, unit_ids=unit_ids)
    )
    groups = context.get("now") or {}
    rest = [group for key, group in groups.items() if key not in info]
    return {
        "rows": rows,
        "project_value": None if project_value is None else float(project_value),
        "hib": bool(measures.higher_is_better(m)),
        "other_lost": sum(int(g.get("o_unresolved") or 0) for g in rest),
        "sessions": sum(int(g.get("n") or 0) for g in groups.values()),
    }


def bridge_rows(facts: list[dict], result: dict) -> dict:
    """TopicRow-like rows from a report sample: the run's level-1 categories
    (not hidden, merged or muted) with their outcome counts; ``new`` when
    the run's changes mark the category new; and ``other_lost``, the
    unresolved sessions in none of them. Pure."""
    result = result or {}
    names = {}
    for category in result.get("categories") or []:
        if category.get("level") != 1:
            continue
        status = category.get("status") or "active"
        name = str(category.get("name") or "")
        if (
            status in ("hidden", "merged", "unmatched")
            or name.strip().lower() == "other"
        ):
            continue
        names[str(category.get("id"))] = name
    new_ids = {
        str(c.get("category_id"))
        for c in (result.get("changes") or {}).get("categories") or []
        if c.get("is_new")
    }
    groups: dict = {}
    resolved_all = 0
    other_lost = 0
    for fact in facts:
        bucket = OUTCOME_BUCKET.get(str(fact.get("outcome") or "").lower(), "unclear")
        resolved_all += bucket == "resolved"
        key = str(fact.get("topic_id")) if fact.get("topic_id") is not None else None
        if key not in names:
            other_lost += bucket == "unresolved"
            continue
        group = groups.setdefault(
            key,
            {
                "resolved": 0,
                "partial": 0,
                "escalated": 0,
                "unresolved": 0,
                "unclear": 0,
            },
        )
        group[bucket] += 1
    rows = []
    for key, outcomes in groups.items():
        n = sum(outcomes.values())
        rows.append(
            {
                "id": key,
                "name": names[key],
                "sessions": n,
                "outcomes": outcomes,
                "measure": {"value": outcomes["resolved"] / n if n else None},
                "chips": ["new"] if key in new_ids else [],
                "expected_handoff": False,
                "first_seen_at": None,
            }
        )
    mean = resolved_all / len(facts) if facts else None
    return {"rows": rows, "project_value": mean, "other_lost": other_lost}


def load_run(project, params: dict):
    run = params.get("run")
    if run is not None:
        return run
    run_id = params.get("run_id")
    if not run_id:
        return None
    return InsightRun.objects.filter(id=run_id, project=project, deleted=False).first()


def gather_bridge(project, run, lens: str) -> dict:
    facts = list(store.report_facts(run, lens) or [])
    data = bridge_rows(facts, getattr(run, "result", None) or {})
    data.update(
        {
            "hib": True,
            "sessions": len(facts),
            "sample": {"n": len(facts), "run_id": str(run.id)},
        }
    )
    return data


# --------------------------------------------------------------------------
# compute
# --------------------------------------------------------------------------


def compute(
    project, *, lens, window, compare, measure_id, unit_ids, topic_id, params, source
) -> dict:
    # Not cached: "Expected hand-off" is set from this card, and the ranking
    # must leave the topic out on the very next read (E19 has no server cache).
    return _compute(
        project,
        lens=lens,
        window=window,
        compare=compare,
        unit_ids=unit_ids,
        params=params or {},
        source=source,
    )


def _compute(project, *, lens, window, compare, unit_ids, params, source) -> dict:
    row_lens = rows_lens(lens)
    config = load_config(project)
    _one, many = unit_words(project, config)
    state = "ok"
    if source == BRIDGE:
        run = load_run(project, params)
        if run is None:
            return envelope(title=TITLE, state="cannot_draw", note=NO_RUN_NOTE)
        data = gather_bridge(project, run, lens)
    else:
        if config is None or getattr(config, "status", "off") in OFF_STATES:
            return envelope(title=TITLE, state="cannot_draw", note=OFF_NOTE)
        if config.status == "backfilling":
            state = "sorting"
        data = gather_live(
            project,
            config,
            row_lens,
            window,
            compare,
            unit_ids,
            params.get("filters") or [],
        )

    items = [
        item_for(
            row,
            fix_kind(row, data["project_value"], row_lens, hib=data["hib"]),
            unit_many=many,
            below=is_below(row, data["project_value"], hib=data["hib"]),
        )
        for row in data["rows"]
    ]
    items, numbers = rank(items, data["other_lost"])
    total = numbers["total_lost"]
    k = rule_k(row_lens)
    ranked_lost = [i["lost"] for i in items if i.get("ranked", True)]
    extra = {
        **numbers,
        "other_lost": data["other_lost"],
        "sessions": data["sessions"],
        "row_lens": row_lens,
        # The dashed rule under the rows the answer adds up.
        "rule_k": k,
        "rule_share": round(sum(ranked_lost[:k]) / total, 4) if total else 0.0,
    }
    if "sample" in data:
        extra["sample"] = data["sample"]
    for item in items:
        item.pop("expected_handoff", None)
    return envelope(
        title=TITLE,
        scope_tag=f"{lens_name(config, row_lens)} · {total:,} {many} unresolved",
        answer=answer_for(items, total, row_lens, many=many),
        state=state,
        note=None,
        items=items,
        extra=extra,
    )

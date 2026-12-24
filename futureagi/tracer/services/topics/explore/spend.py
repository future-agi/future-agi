"""Explore view ``spend`` (E19, F170): which topics take more of the spend
(or, on voice projects, of the call time) than their share of traffic, and
how much went on sessions left unresolved.

Live: one grouped query per topic over the store's assignments, plus totals
over every fact, so Other and hidden topics still count in the shares.
Bridge: the run's kept units' ``metrics.cost_usd`` (never voice). Nothing
calls a model.
"""

from __future__ import annotations

from typing import Any

from tracer.services.topics.explore.trends import (
    BRIDGE,
    answer,
    bridge_facts,
    bridge_names,
    fold,
    is_voice,
    lens_name,
    outcome_bucket,
    pct,
    result,
    row_lens,
    shown_topics,
    strong,
    topic_config,
    topic_index,
    unit_label,
    unit_of,
)

TITLE = "Where the money goes"
VOICE_TITLE = "Where call time goes"
OVERSPEND_RATIO = 1.5
OVERSPEND_SHARE = 0.02
BIG_SHARE = 0.03
CHEAP_RANK = 3
CHEAP_RESOLVED = 0.85
CHEAP_NO_TOOL = 0.10
MIN_N = 30
MS_PER_HOUR = 3_600_000
FIELDS = (
    "n",
    "cost",
    "cost_n",
    "dur",
    "dur_n",
    "resolved",
    "escalated",
    "no_tool",
    "unserved_cost",
    "unserved_dur",
)


def _share(part, whole) -> float:
    return (part or 0) / whole if whole else 0.0


def share_text(share: float) -> str:
    """7.3% under 10% (one decimal, no trailing .0), else a whole percent."""
    if share < 0.10:
        text = f"{share * 100:.1f}".rstrip("0").rstrip(".")
        return f"{text}%"
    return pct(share)


def shape_spend(
    *,
    per_topic: dict[str, dict],
    totals: dict,
    topics: dict[str, dict],
    voice: bool,
    row_lens_id: str,
    lens_label: str,
    units: dict,
) -> dict:
    """The spend result. ``per_topic`` and ``totals`` hold the FIELDS sums
    (cost in USD, dur in ms); ``totals`` covers every fact, Other and hidden
    topics included. Pure."""
    title = VOICE_TITLE if voice else TITLE
    many = units.get("many") or "sessions"
    spend_key, spend_n_key = ("dur", "dur_n") if voice else ("cost", "cost_n")
    total_n = totals.get("n") or 0
    total_spend = totals.get(spend_key) or 0
    scope_tag = f"{lens_label} · {'Call time' if voice else 'Spend'}"
    base_extra = {
        "spend_usd": None if voice else total_spend,
        "unresolved_spend_usd": None,
        "unresolved_share": None,
        "voice": voice,
        "call_hours": total_spend / MS_PER_HOUR if voice else None,
        "row_lens": row_lens_id,
        "total": total_n,
        # A unit's spend is over those whose cost (or time) is known, as the
        # Topics list's cost per session is.
        "avg_per_unit": _share(total_spend, totals.get(spend_n_key))
        if total_n
        else None,
        "most_escalated": None,
        # The units in none of the rows' topics, and their share of the spend.
        "other": None,
    }
    if not totals.get(spend_n_key) or total_spend <= 0:
        return result(
            title=title,
            answer_=answer(
                [f"No {'call time' if voice else 'cost'} recorded for these {many}"]
            ),
            scope_tag=scope_tag,
            state="cannot_draw",
            extra=base_extra,
        )

    items: list[dict[str, Any]] = []
    for tid, row in per_topic.items():
        topic = topics.get(tid)
        n = row.get("n") or 0
        if topic is None or not n:
            continue
        handoff = bool(topic.get("expected_handoff"))
        spend = row.get(spend_key) or 0
        unserved = (
            0
            if handoff
            else (row.get("unserved_dur" if voice else "unserved_cost") or 0)
        )
        spend_share = _share(spend, total_spend)
        session_share = _share(n, total_n)
        ratio = spend_share / session_share if session_share else 0.0
        items.append(
            {
                "topic_id": tid,
                "name": topic.get("name") or "",
                "sessions": n,
                "session_share": session_share,
                "spend_share": spend_share,
                "spend_usd": None if voice else spend,
                "unserved_spend_usd": None if voice else unserved,
                "call_hours": spend / MS_PER_HOUR if voice else None,
                "unserved_call_hours": unserved / MS_PER_HOUR if voice else None,
                "ratio": ratio,
                "overspend": ratio >= OVERSPEND_RATIO
                and spend_share >= OVERSPEND_SHARE,
                "could_run_cheaper": False,
                "resolution_rate": _share(row.get("resolved"), n),
                "escalated_rate": _share(row.get("escalated"), n),
                "escalated": row.get("escalated") or 0,
                "no_tool_rate": _share(row.get("no_tool"), n),
                "handoff_expected": handoff,
                "per_unit": _share(spend, row.get(spend_n_key)),
            }
        )
    items.sort(
        key=lambda i: (
            -(i["call_hours"] if voice else i["spend_usd"]),
            i["name"].lower(),
        )
    )
    for rank, item in enumerate(items, start=1):
        item["could_run_cheaper"] = (
            not voice
            and rank <= CHEAP_RANK
            and item["resolution_rate"] >= CHEAP_RESOLVED
            and item["no_tool_rate"] < CHEAP_NO_TOOL
            and item["sessions"] >= MIN_N
            and not item["overspend"]
        )

    # What everything unresolved cost, as the total beside it is what everything
    # did: those in no topic too, all but the topics a hand-over is expected in.
    unserved_key = "unserved_dur" if voice else "unserved_cost"
    expected = sum(
        row.get(unserved_key) or 0
        for tid, row in per_topic.items()
        if (topics.get(tid) or {}).get("expected_handoff")
    )
    unserved_total = max(0, (totals.get(unserved_key) or 0) - expected)
    extra = dict(base_extra)
    extra["unresolved_spend_usd"] = None if voice else unserved_total
    extra["unresolved_share"] = _share(unserved_total, total_spend)
    rest_n = total_n - sum(i["sessions"] for i in items)
    if rest_n > 0:
        in_topics = sum(i["call_hours" if voice else "spend_usd"] for i in items)
        rest_spend = total_spend - in_topics * (MS_PER_HOUR if voice else 1)
        extra["other"] = {
            "sessions": rest_n,
            "session_share": _share(rest_n, total_n),
            "spend_share": _share(max(0, rest_spend), total_spend),
        }
    if voice:
        candidates = [i for i in items if not i["handoff_expected"]]
        top = max(candidates, key=lambda i: i["escalated_rate"], default=None)
        if top is not None:
            extra["most_escalated"] = {
                "topic_id": top["topic_id"],
                "name": top["name"],
                "rate": top["escalated_rate"],
                "no_tool": top["no_tool_rate"] >= 0.5,
            }

    over = sorted((i for i in items if i["overspend"]), key=lambda i: -i["ratio"])
    big = next((i for i in over if i["spend_share"] >= BIG_SHARE), None)
    state = "ok"
    if not items:
        answer_ = answer(["No topic has spend yet"])
        state = "weak"
    elif voice:
        if big:
            answer_ = answer(
                [
                    strong(big["name"]),
                    " · ",
                    strong(pct(big["spend_share"])),
                    f" of call time, {pct(big['session_share'])} of {many}",
                ],
                value=big["spend_share"],
                tone="bad",
            )
        else:
            lead = items[0]
            answer_ = answer(
                [
                    strong(lead["name"]),
                    f" · most call time ({pct(lead['spend_share'])})",
                ],
                value=lead["spend_share"],
            )
    else:
        hot = big or (over[0] if over else None)
        if hot:
            answer_ = answer(
                [
                    strong(hot["name"]),
                    " · ",
                    strong(pct(hot["spend_share"])),
                    f" of spend · {share_text(hot['session_share'])} of {many}",
                ],
                value=hot["spend_share"],
                tone="bad",
            )
        else:
            answer_ = answer(["Spend follows traffic"], tone="good")
    return result(
        title=title,
        answer_=answer_,
        scope_tag=scope_tag,
        state=state,
        items=items,
        extra=extra,
    )


def _sums(prefix: str) -> dict:
    """The FIELDS annotations; ``prefix`` is "fact__" on assignments."""
    from django.db.models import Count, FloatField, Q, Sum
    from django.db.models.fields.json import KeyTextTransform
    from django.db.models.functions import Cast

    def metric(name):
        return Cast(KeyTextTransform(name, f"{prefix}metrics"), FloatField())

    unserved = Q(**{f"{prefix}outcome__in": ("unresolved", "abandoned")}) | Q(
        **{f"{prefix}outcome": "escalated", f"{prefix}no_tool": True}
    )
    return {
        "n": Count("id"),
        "cost": Sum(metric("cost_usd")),
        "cost_n": Count(metric("cost_usd")),
        "dur": Sum(metric("duration_ms")),
        "dur_n": Count(metric("duration_ms")),
        "resolved": Count("id", filter=Q(**{f"{prefix}outcome": "resolved"})),
        "escalated": Count("id", filter=Q(**{f"{prefix}outcome": "escalated"})),
        "no_tool": Count("id", filter=Q(**{f"{prefix}no_tool": True})),
        "unserved_cost": Sum(metric("cost_usd"), filter=unserved),
        "unserved_dur": Sum(metric("duration_ms"), filter=unserved),
    }


def _number(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _bridge(project, rl, lens_label, unit_ids, params, units) -> dict:
    run, facts = bridge_facts(project, rl, params, unit_ids)
    if run is None:
        return result(
            title=TITLE,
            answer_=answer(["No finished report to read"]),
            scope_tag=lens_label,
            state="cannot_draw",
        )
    names = bridge_names(run)
    topics = {
        tid: {"name": name, "expected_handoff": False} for tid, name in names.items()
    }
    totals: dict[str, float] = dict.fromkeys(FIELDS, 0)
    per_topic: dict[str, dict] = {}
    for fact in facts:
        cost = _number((fact.get("metrics") or {}).get("cost_usd"))
        bucket = outcome_bucket(fact.get("outcome"))
        tid = str(fact.get("topic_id")) if fact.get("topic_id") is not None else None
        slots = [totals]
        if tid in topics:
            slots.append(per_topic.setdefault(tid, dict.fromkeys(FIELDS, 0)))
        for slot in slots:
            slot["n"] += 1
            slot["resolved"] += int(bucket == "resolved")
            slot["escalated"] += int(bucket == "escalated")
            if cost is not None:
                slot["cost"] += cost
                slot["cost_n"] += 1
                if bucket == "unresolved":
                    slot["unserved_cost"] += cost
    out = shape_spend(
        per_topic=per_topic,
        totals=totals,
        topics=topics,
        voice=False,
        row_lens_id=rl,
        lens_label=lens_label,
        units=units,
    )
    out["extra"]["sample"] = {"n": len(facts), "run_id": str(run.id)}
    return out


def compute(
    project,
    *,
    lens,
    window,
    compare,
    measure_id,
    unit_ids,
    topic_id,
    params,
    source,
) -> dict:
    """E19 ``spend``. A fixed money measure (call time on voice projects);
    the toolbar measure and compare are ignored."""
    rl = row_lens(lens)
    config = topic_config(project)
    lens_label = lens_name(project, rl, config)
    units = unit_label(project, config)
    if source == BRIDGE:
        return _bridge(project, rl, lens_label, unit_ids, params, units)

    from tracer.services.topics import store

    index = topic_index(project, rl)
    rows = (
        store.assignments(
            project, rl, window=window, unit_ids=unit_ids, include_other=False
        )
        .order_by()
        .values("topic_id")
        .annotate(**_sums("fact__"))
    )
    per_topic = fold(rows, index, FIELDS)
    totals = (
        store.facts(project, unit=unit_of(config), window=window, unit_ids=unit_ids)
        .order_by()
        .aggregate(**{f"agg_{k}": v for k, v in _sums("").items()})
    )
    totals = {k: totals.get(f"agg_{k}") or 0 for k in FIELDS}
    out = shape_spend(
        per_topic=per_topic,
        totals=totals,
        topics=shown_topics(index),
        voice=is_voice(project, config),
        row_lens_id=rl,
        lens_label=lens_label,
        units=units,
    )
    if not (out.get("extra") or {}).get("voice"):
        _route_rule(project, rl, window, unit_ids, out.get("items") or [])
    if topic_id:
        out["items"] = [i for i in out["items"] if i["topic_id"] == str(topic_id)]
        out["extra"]["other"] = None
    return out


def _route_rule(project, lens: str, window, unit_ids, items: list) -> None:
    """The Could run cheaper tag by the topic page's own route rule, so it
    always lands on a plan with its Cheaper model step: a request topic
    resolved 85% or more, with 10% or more of the units, that a cheaper
    model already serving it resolves as well for at least 20% less. At most
    ten topics hold 10% each; one read each."""
    from tracer.services.topics import changes
    from tracer.services.topics.topic_detail import ROUTE_MIN_SAVING

    for item in items:
        per_unit = item.get("per_unit") or 0
        resolution = item.get("resolution_rate") or 0
        cheaper = None
        if (
            lens == "want"
            and per_unit > 0
            and resolution >= changes.COST_RESOLUTION
            and (item.get("session_share") or 0) >= changes.COST_SHARE
        ):
            cheaper = changes.cheaper_model(
                project,
                lens,
                item["topic_id"],
                window,
                unit_ids,
                resolution,
                per_unit,
            )
        item["could_run_cheaper"] = bool(
            cheaper and 1 - float(cheaper["cost"]) / per_unit >= ROUTE_MIN_SAVING
        )

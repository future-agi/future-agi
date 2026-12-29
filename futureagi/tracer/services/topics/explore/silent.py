"""Explore view ``silent`` (E19, F166, F167): topics where users struggle
(re-ask, correct the agent, leave early, ask for a person) while few errors
are logged, by the Topics list's own rule (``measures.silent_on``).

Live only: a report sample records no behaviour, so the bridge answers
``cannot_draw``. Reads are the Topics list's grouped reads of the store's
assignments, and one of its facts; nothing calls a model.
"""

from __future__ import annotations

from typing import Any

import structlog
from django.core.cache import cache

from tracer.services.topics import analytics, freshness, measures
from tracer.services.topics.explore import data_stamp
from tracer.services.topics.explore.moved import cache_key
from tracer.services.topics.explore.trends import (
    BRIDGE,
    SHORT,
    WANT,
    answer,
    fold,
    lens_name,
    pct,
    previous_window,
    result,
    row_lens,
    shown_topics,
    strong,
    topic_config,
    topic_index,
    unit_label,
    unit_of,
)

TITLE = "Struggles with few errors"
SIGNALS = ("reasked", "corrected", "left_mid", "asked_human")
# The signals as the Measure menu names them (measures.py), in session words;
# compute() passes the project's own ("Left mid-call" on calls).
SIGNAL_LABELS = measures.signal_labels(None, "sessions")
# Heads the topics after the quiet ones, which lead the list.
OTHERS_LABEL = "Other topics"
BASIC_SHARE = 0.8
NO_TOOL_SHARE = 0.5
BASIC_NOTE = "Behaviour isn't read in basic mode"
FIELDS = ("n", "err", "no_tool", *SIGNALS)
# How long a Signal switch re-reads the same counts from a copy.
CACHE_S = 120
# v2: the rows are the Topics list's, with each grouping's baseline.
CACHE_PREFIX = "topics-explore-silent-v2"

logger = structlog.get_logger(__name__)


def _rate(part, whole) -> float:
    return (part or 0) / whole if whole else 0.0


def signal_noun(label: str) -> str:
    """A signal's menu label as the answer line says it ("Left mid-call" is
    "left mid-call"), so the answer, the scope tag and the Signal menu name
    one signal the same way."""
    return label[:1].lower() + label[1:]


def is_silent(stats: dict, signal: str, base_rates: dict) -> bool:
    """The Topics list's rule (``measures.silent_on``) for one signal against
    the grouping's baseline rates."""
    n = int(stats.get("n") or 0)
    return measures.silent_on(
        n,
        int(stats.get("err") or 0),
        _rate(stats.get(signal), n),
        base_rates.get(signal) or 0.0,
    )


def is_expected(topic: dict | None, signal: str) -> bool:
    """Asking for a person is the right outcome on a hand-off topic, so it
    is never a quiet failure there (``measures.handoff_expected``)."""
    return measures.handoff_expected(
        bool(topic and topic.get("expected_handoff")), signal
    )


def _others_label(items: list[dict], lead: dict, many: str) -> str:
    """Heads the topics after the quiet ones; where one of them has a higher
    rate than the answer, on fewer than MIN_N units (``many``: "calls"), it
    says why that one is not the answer."""
    small = any(
        r["sessions"] < measures.MIN_N and r["signal_rate"] > lead["signal_rate"]
        for r in items
        if not r["silent"] and not r["expected"]
    )
    if small:
        return (
            f"{OTHERS_LABEL} · fewer than {measures.MIN_N} {many} is too few to judge"
        )
    return OTHERS_LABEL


def _silent_rows(stats_by_topic: dict, topics: dict, signal: str, base_rates: dict):
    return [
        tid
        for tid, stats in stats_by_topic.items()
        if tid in topics
        and not is_expected(topics[tid], signal)
        and is_silent(stats, signal, base_rates)
    ]


def default_signal(stats: dict, topics: dict, bases: dict) -> str:
    """The signal with the most silent rows across want and short, each
    against its own baseline, ties in SIGNALS order, else re-asked
    (explore.js:357-361)."""
    best, best_count = "reasked", 0
    for signal in SIGNALS:
        count = sum(
            len(
                _silent_rows(
                    stats.get(lens, {}),
                    topics.get(lens, {}),
                    signal,
                    bases.get(lens) or {},
                )
            )
            for lens in (WANT, SHORT)
        )
        if count > best_count:
            best, best_count = signal, count
    return best


def shape_silent(
    *,
    stats: dict[str, dict[str, dict]],
    previous: dict[str, dict[str, dict]],
    averages: dict,
    bases: dict[str, dict],
    topics: dict[str, dict[str, dict]],
    requested_lens: str,
    signal: str | None,
    lens_names: dict[str, str],
    signal_labels: dict[str, str] | None = None,
    unit_many: str = "sessions",
) -> dict:
    """The silent result. ``stats`` and ``previous`` are {lens: {topic_id:
    {n, err, no_tool, <signals>}}} for want and short, this window and the
    one before; ``averages`` holds {n, err, basic} over every fact;
    ``bases`` is {lens: {signal: rate}}, the baseline the Topics list reads
    each grouping's silent failures against (``analytics.silent_base``);
    ``topics`` is {lens: {topic_id: {name, expected_handoff}}};
    ``signal_labels`` names the signals, and ``unit_many`` the units, in the
    project's words. Pure.

    Every topic is listed (errors set against the signal), the quiet ones
    first: ``extra.silent_count`` says how many lead, and the rest go under
    ``extra.others_label``."""
    labels = {**SIGNAL_LABELS, **(signal_labels or {})}
    rl = row_lens(requested_lens)
    other = WANT if rl == SHORT else SHORT
    chosen = signal if signal in SIGNALS else default_signal(stats, topics, bases)

    def silent_in(lens, sig):
        return _silent_rows(
            stats.get(lens, {}), topics.get(lens, {}), sig, bases.get(lens) or {}
        )

    used, borrowed = rl, None
    if not silent_in(rl, chosen) and silent_in(other, chosen):
        used, borrowed = other, other

    see_topic = None
    if not silent_in(WANT, chosen) and not silent_in(SHORT, chosen):
        for lens in (other, rl):
            for sig in SIGNALS:
                hits = silent_in(lens, sig)
                if sig == chosen or not hits:
                    continue
                in_lens = stats[lens]

                def hit_rate(
                    t: str, rows: dict[str, dict] = in_lens, s: str = sig
                ) -> float:
                    return _rate(rows[t].get(s), rows[t]["n"])

                best = max(hits, key=hit_rate)
                row = in_lens[best]
                see_topic = {
                    "lens": lens,
                    "lens_name": lens_names.get(lens, lens),
                    "topic_id": best,
                    "name": topics[lens][best].get("name") or "",
                    "signal": sig,
                    "signal_label": labels[sig],
                    "rate": _rate(row.get(sig), row.get("n")),
                }
                break
            if see_topic:
                break

    avg_err = _rate(averages.get("err"), averages.get("n"))
    # The baseline the verdicts used: the Topics list row's ``project_rate``.
    used_base = bases.get(used) or {}
    avg_sig = used_base.get(chosen) or 0.0
    rows: list[dict[str, Any]] = []
    for tid, row in stats.get(used, {}).items():
        topic = topics.get(used, {}).get(tid)
        n = row.get("n") or 0
        if topic is None or not n:
            continue
        prev = previous.get(used, {}).get(tid) or {}
        err_rate = _rate(row.get("err"), n)
        expected = is_expected(topic, chosen)
        rows.append(
            {
                "topic_id": tid,
                "name": topic.get("name") or "",
                "sessions": n,
                "errors": row.get("err") or 0,
                "error_rate": err_rate,
                "signal": chosen,
                "signal_rate": _rate(row.get(chosen), n),
                "previous_signal_rate": (
                    _rate(prev.get(chosen), prev.get("n")) if prev.get("n") else None
                ),
                # Exactly none, kept for the contract; ``silent`` allows a few.
                "no_errors": (row.get("err") or 0) == 0,
                "silent": not expected and is_silent(row, chosen, used_base),
                "expected": expected,
                "no_tool": _rate(row.get("no_tool"), n) >= NO_TOOL_SHARE,
            }
        )

    def lift(item):
        return item["signal_rate"] / avg_sig if avg_sig else item["signal_rate"]

    normal = sorted(
        (r for r in rows if not r["expected"]),
        key=lambda r: (not r["silent"], -lift(r), r["name"].lower()),
    )
    expected_rows = sorted(
        (r for r in rows if r["expected"]), key=lambda r: (-lift(r), r["name"].lower())
    )
    items = normal + expected_rows
    silent_count = sum(1 for r in normal if r["silent"])

    used_name = lens_names.get(used, used)
    lead = next((r for r in normal if r["silent"]), None)
    note = None
    state = "ok"
    if lead:
        errors = lead["errors"]
        answer_ = answer(
            [
                strong(lead["name"]),
                " · ",
                strong(f"{pct(lead['signal_rate'])} {signal_noun(labels[chosen])}"),
                f" · {errors} error{'' if errors == 1 else 's'}",
            ],
            value=lead["signal_rate"],
            tone="bad",
        )
    else:
        answer_ = answer([f"None quiet in {used_name}"])
        state = "weak"
    if not items:
        state = "cannot_draw"
        answer_ = answer(["Nothing read in this window"])
    basic_share = _rate(averages.get("basic"), averages.get("n"))
    if averages.get("n") and basic_share >= BASIC_SHARE:
        state = "weak" if items else state
        note = BASIC_NOTE

    return result(
        title=TITLE,
        answer_=answer_,
        scope_tag=f"{used_name} · {labels[chosen]}",
        state=state,
        note=note,
        items=items,
        extra={
            "signal": chosen,
            "avg_error_rate": avg_err,
            "avg_signal_rate": avg_sig,
            "borrowed_from_lens": borrowed,
            "see_topic": see_topic,
            "row_lens": used,
            "requested_lens": rl,
            "signals": [
                {"id": s, "label": labels[s], "default": s == chosen} for s in SIGNALS
            ],
            "silent_count": silent_count,
            "others_label": (
                _others_label(items, lead, unit_many)
                if lead and len(items) > silent_count
                else None
            ),
        },
    )


def counts(prefix: str = "") -> dict:
    """The window's facts the card notes beside the rows: how many, how many
    logged an error and how many were read in basic mode. ``prefix`` is
    "fact__" on assignments and "" on facts."""
    from django.db.models import Count, Q

    return {
        "n": Count("id"),
        "err": Count("id", filter=Q(**{f"{prefix}metrics__error_count__gt": 0})),
        "basic": Count("id", filter=Q(**{f"{prefix}reading_mode": "basic"})),
    }


def _rows(groups: dict) -> list[dict]:
    """``analytics.topic_aggregates`` groups as plain rows under ``FIELDS``'
    names, for ``fold``."""
    return [
        {
            "topic_id": tid,
            "n": int(group.get("n") or 0),
            "err": int(group.get("errored") or 0),
            "no_tool": int(group.get("no_tool") or 0),
            **{s: int(group.get(f"s_{s}") or 0) for s in SIGNALS},
        }
        for tid, group in groups.items()
    ]


def read_counts(store, project, config, window, before, unit_ids) -> dict:
    """The counts the card draws from, for both groupings, this window and
    the one before, each grouping's baseline, and the window's facts. The
    rows are the Topics list's own grouped reads (``topic_aggregates``,
    sharing its kept copies), and the baselines the ones its rows read
    silent failures against (``analytics.silent_base``). They hold every
    signal, so a Signal switch reads them again from a copy kept CACHE_S
    seconds, until a batch is read or a topic or session of either grouping
    is edited (``explore.data_stamp``). Shown topics are picked on every
    read (``fold`` with a fresh topic index)."""
    stamps = {lens_id: data_stamp(project, lens_id) for lens_id in (WANT, SHORT)}
    key = cache_key(
        CACHE_PREFIX,
        project,
        window=[w.isoformat() for w in window],
        before=[w.isoformat() for w in before],
        unit=unit_of(config),
        unit_ids=unit_ids,
        stamp=[stamps[WANT], stamps[SHORT]],
    )
    try:
        hit = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        hit = None
    if isinstance(hit, dict):
        freshness.note_within(CACHE_S)
        return hit

    def grouped(lens_id: str, span) -> dict:
        return analytics.topic_aggregates(
            project,
            lens_id,
            window=span,
            unit_ids=unit_ids,
            measure_id=None,
            with_users=False,
            _stamp=stamps[lens_id],
        )

    now = {lens_id: grouped(lens_id, window) for lens_id in (WANT, SHORT)}
    totals = analytics.window_totals(
        project,
        SHORT,
        unit_of(config),
        window,
        unit_ids,
        None,
        stamp=stamps[SHORT],
    )
    bases = {
        WANT: analytics.silent_base(None, now[WANT]),
        SHORT: analytics.silent_base(
            analytics.window_signal_rates(totals, SHORT), now[SHORT]
        ),
    }
    rows = {
        lens_id: {
            "now": _rows(now[lens_id]),
            "before": _rows(grouped(lens_id, before)),
        }
        for lens_id in (WANT, SHORT)
    }
    averages = dict(
        store.facts(project, unit=unit_of(config), window=window, unit_ids=unit_ids)
        .order_by()
        .aggregate(**counts(""))
    )
    value = {"rows": rows, "bases": bases, "averages": averages}
    try:
        cache.set(key, value, CACHE_S)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topics_explore_silent_cache_unwritable", exc_info=True)
    return value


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
    """E19 ``silent``. Reads ``params["signal"]``."""
    if source == BRIDGE:
        return result(
            title=TITLE,
            answer_=answer(["Turn on Topics to see quiet struggles"]),
            state="cannot_draw",
        )
    from tracer.services.topics import store

    config = topic_config(project)
    before = previous_window(window)
    read = read_counts(store, project, config, window, before, unit_ids)
    stats, previous, topics, names = {}, {}, {}, {}
    for lens_id in (WANT, SHORT):
        index = topic_index(project, lens_id)
        rows = read["rows"][lens_id]
        stats[lens_id] = fold(rows["now"], index, FIELDS)
        previous[lens_id] = fold(rows["before"], index, FIELDS)
        topics[lens_id] = shown_topics(index)
        names[lens_id] = lens_name(project, lens_id, config)
    averages = read["averages"]
    out = shape_silent(
        stats=stats,
        previous=previous,
        averages=averages,
        bases=read["bases"],
        topics=topics,
        requested_lens=lens,
        signal=(params or {}).get("signal"),
        lens_names=names,
        signal_labels=measures.signal_labels(project, unit_of(config)),
        unit_many=unit_label(project, config)["many"],
    )
    if topic_id:
        out["items"] = [i for i in out["items"] if i["topic_id"] == str(topic_id)]
        out["extra"]["silent_count"] = sum(1 for i in out["items"] if i["silent"])
        out["extra"]["others_label"] = None
    return out

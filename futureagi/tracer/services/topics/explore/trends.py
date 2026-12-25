"""Explore view ``trends`` (E19, F165): which topics are new, growing or
fading, read from 14 days of volume per topic.

This module also holds the helpers explore-3's other views (``silent``,
``evals``, ``spend`` and ``hurt_grid``) share, because the contract gives
explore-3 no other module. Every read is one grouped Postgres query through
``tracer.services.topics.store``; nothing here calls a model.
"""

from __future__ import annotations

import math
import zlib
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast

import structlog

from tracer.services.topics import growth

logger = structlog.get_logger(__name__)

TITLE = "New, growing or fading"
DAYS = 14
WEEK = 7
SHORT = "short"
WANT = "want"
BRIDGE = "insights_report"
SIMULATOR = "simulator"
LINK_HOPS = 20

# A fact's outcome (or an API bucket: report facts already use buckets) ->
# the API bucket (CONTRACT §2.2).
OUTCOME_BUCKET = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "partial": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
# Fact outcomes that land in the API bucket "unresolved".
UNRESOLVED_OUTCOMES = ("unresolved", "abandoned")

# Trend kinds, in the order the card lists them; ``few``: too few sessions
# last week to say.
KIND_ORDER = {"new": 0, "grow": 1, "fade": 2, "steady": 3, "few": 4}


# --------------------------------------------------------------------------
# Shared helpers (silent, evals, spend and hurt_grid import these)
# --------------------------------------------------------------------------


def row_lens(lens: str | None) -> str:
    """The lens whose topics a card lists: "Where it falls short" keeps its
    own topics, every other lens shows what users want (explore.js:343)."""
    return SHORT if lens == SHORT else WANT


def outcome_bucket(outcome: Any) -> str:
    """The API outcome bucket of a fact outcome or of a bucket."""
    return OUTCOME_BUCKET.get(str(outcome or "").strip().lower(), "unclear")


def topic_config(project):
    """The project's Topics config, or None."""
    from tracer.models.topics import TopicConfig

    return TopicConfig.objects.filter(project_id=project.id).first()


def unit_of(config) -> str:
    """The unit the project's facts are keyed by (C2): sessions or traces."""
    unit = getattr(config, "unit", None) or "sessions"
    return unit if unit in ("sessions", "traces") else "sessions"


def is_voice(project, config) -> bool:
    """A voice project: its units are calls (traces of a simulator project)."""
    return unit_of(config) == "traces" and getattr(project, "source", None) == SIMULATOR


def unit_label(project, config) -> dict:
    """The words for one and many units (C2, E01 ``unit_label``)."""
    if getattr(project, "source", None) == SIMULATOR:
        return {"one": "call", "many": "calls"}
    if unit_of(config) == "traces":
        return {"one": "run", "many": "runs"}
    return {"one": "session", "many": "sessions"}


def lens_name(project, lens_id: str, config=None) -> str:
    """A lens's display name: built-in names, else the custom lens's name."""
    from tracer.serializers.topics import BUILTIN_LENSES

    if lens_id in BUILTIN_LENSES:
        return BUILTIN_LENSES[lens_id]
    if config is None:
        config = topic_config(project)
    for entry in getattr(config, "lenses", None) or []:
        if isinstance(entry, dict) and str(entry.get("id")) == str(lens_id):
            return str(entry.get("name") or lens_id)
    return str(lens_id)


def as_utc(value: Any) -> datetime | None:
    """An aware UTC datetime from a datetime, a date or an ISO string."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    return None


def iso(value: Any) -> str | None:
    """ISO-8601 text for a datetime or date, else None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        # as_utc of a datetime is never None.
        return cast(datetime, as_utc(value)).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def series_days(window) -> list[date]:
    """The 14 UTC dates ending at the date of the window's end (the window
    is [start, end), so an end at midnight closes the day before)."""
    # A window's end is a date or datetime, so this is never None.
    end = cast(datetime, as_utc(window[1]))
    last = (end - timedelta(microseconds=1)).date()
    return [last - timedelta(days=DAYS - 1 - i) for i in range(DAYS)]


def day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def window_buckets(window) -> tuple[timedelta, list[date], list[date]]:
    """The 14 buckets of 24 hours that end exactly at the window's end, so
    the last 7 are the window's own week and never an empty or partial day
    after midnight. Returns the shift (the end's time of day), each bucket's
    key (the UTC date of its start less the shift, as a query groups it) and
    its label (the date that holds most of it). An end at midnight gives the
    calendar days of ``series_days``."""
    # A window's end is a date or datetime, so this is never None.
    end = cast(datetime, as_utc(window[1]))
    shift = end - day_start(end.date())
    keys = series_days((None, end - shift))
    half_day = timedelta(hours=12)
    labels = [(day_start(key) + shift + half_day).date() for key in keys]
    return shift, keys, labels


def units_from(project, unit, params, unit_ids, window, start) -> tuple[Any, bool]:
    """The units the hub filters keep from ``start`` to the window's end, for
    a read of more days than the window has: ``unit_ids`` holds the window's
    alone. With whether they could be read; if not, ``unit_ids`` as it is."""
    filters = (params or {}).get("filters")
    # A window's bounds are dates or datetimes, so neither is None.
    opens = cast(datetime, as_utc(window[0]))
    if unit_ids is None or not filters or opens <= start:
        return unit_ids, True
    from tracer.services.topics import freshness, scope

    span = (start, cast(datetime, as_utc(window[1])))
    try:
        return scope.matching_unit_ids(str(project.id), unit, filters, span), True
    except (ValueError, TimeoutError) as exc:  # ScopeUnavailable is a ValueError
        logger.warning(
            "topics_explore_earlier_scope_failed", project_id=str(project.id)
        )
        freshness.note_unread(exc)
        return unit_ids, False


def previous_window(window) -> tuple[datetime, datetime]:
    """The window of the same length just before ``window``."""
    # A window's bounds are dates or datetimes, so neither is None.
    start, end = cast(datetime, as_utc(window[0])), cast(datetime, as_utc(window[1]))
    return start - (end - start), start


def topic_index(project, lens: str) -> dict[str, dict]:
    """Every topic of the lens (any status), keyed by id, with what the
    cards need: name, status, links and the hand-off flag."""
    from tracer.models.topics import Topic

    index: dict[str, dict] = {}
    for topic in Topic.objects.filter(project_id=project.id, lens=lens, deleted=False):
        index[str(topic.id)] = {
            "id": str(topic.id),
            "name": topic.name,
            "status": topic.status,
            "parent_id": str(topic.parent_id) if topic.parent_id else None,
            "merged_into_id": (
                str(topic.merged_into_id) if topic.merged_into_id else None
            ),
            "first_seen_at": topic.first_seen_at,
            "expected_handoff": bool(getattr(topic, "expected_handoff", False)),
        }
    return index


def live_id(index: dict[str, dict], topic_id: Any) -> str | None:
    """Where a topic's units count: a merged topic's live target, and a
    sub-topic's top-level topic. None for Other or an unknown id."""
    current = str(topic_id) if topic_id else None
    seen: set[str] = set()
    for _ in range(LINK_HOPS):
        row = index.get(current) if current else None
        if current is None or row is None or current in seen:
            return None
        seen.add(current)
        if row["status"] == "merged" and row["merged_into_id"]:
            current = row["merged_into_id"]
            continue
        if row["parent_id"]:
            current = row["parent_id"]
            continue
        return current
    return None


def shown_topics(index: dict[str, dict]) -> dict[str, dict]:
    """The topics a card lists: active and top level. Candidates (still
    sorting), hidden and merged topics and Other are left out."""
    return {
        tid: row
        for tid, row in index.items()
        if row["status"] == "active" and not row["parent_id"]
    }


def fold(
    rows, index: dict[str, dict], fields, key: str = "topic_id"
) -> dict[str, dict]:
    """Sums grouped rows ({topic_id, <fields>}) into the live topics they
    count for. Rows of hidden, candidate or unknown topics are dropped."""
    shown = shown_topics(index)
    out: dict[str, dict] = {}
    for row in rows:
        tid = live_id(index, row.get(key))
        if tid is None or tid not in shown:
            continue
        acc = out.setdefault(tid, dict.fromkeys(fields, 0))
        for field in fields:
            value = row.get(field)
            if value is not None:
                acc[field] += value
    return out


def narrow_topic(index: dict[str, dict], topic_id: Any) -> str | None:
    """The live id a requested ``topic_id`` stands for, or None."""
    if not topic_id:
        return None
    return live_id(index, topic_id) or str(topic_id)


def canon(unit_id: Any) -> str:
    return str(unit_id).strip().lower()


def stable_sample(unit_id: Any, keep: float) -> bool:
    """A deterministic sample: the same unit is always in or out (crc32, not
    the per-process salted ``hash``)."""
    if keep >= 1:
        return True
    return zlib.crc32(canon(unit_id).encode()) % 10_000 < int(keep * 10_000)


def bridge_run(project, params: dict | None):
    """The report run of a bridge request: ``params["run"]`` as the
    dispatcher passes it, else ``params["run_id"]``. None when missing or of
    another project."""
    from django.core.exceptions import ValidationError

    params = params or {}
    run = params.get("run")
    if run is None and params.get("run_id"):
        from tracer.models.insights import InsightRun

        try:
            run = InsightRun.objects.filter(
                id=params["run_id"], project_id=project.id, deleted=False
            ).first()
        except (ValueError, ValidationError):
            run = None
    if run is None or str(getattr(run, "project_id", "")) != str(project.id):
        return None
    return run


def bridge_names(run) -> dict[str, str]:
    """The run's top-level categories, id -> name."""
    categories = ((getattr(run, "result", None) or {}).get("categories")) or []
    return {
        str(c.get("id")): str(c.get("name") or "")
        for c in categories
        if isinstance(c, dict) and c.get("id") is not None and c.get("level", 1) == 1
    }


def bridge_facts(project, lens: str, params: dict | None, unit_ids) -> tuple[Any, list]:
    """(run, the run's kept units as fact-like dicts), narrowed to
    ``unit_ids`` when given. (None, []) without a readable run."""
    run = bridge_run(project, params)
    if run is None:
        return None, []
    from tracer.services.topics import store

    facts = [f for f in (store.report_facts(run, lens) or []) if isinstance(f, dict)]
    if unit_ids is not None:
        wanted = {canon(u) for u in unit_ids}
        facts = [f for f in facts if canon(f.get("unit_id")) in wanted]
    return run, facts


def strong(text: Any, tone: str | None = None) -> dict:
    part = {"text": str(text), "strong": True}
    if tone:
        part["tone"] = tone
    return part


def answer(parts, *, value: float | None = None, tone: str = "neutral") -> dict:
    """The E19 answer: the plain ``text`` always, plus ``parts`` (bold runs
    marked ``strong``) for a client that keeps them."""
    pieces = [p if isinstance(p, dict) else {"text": str(p)} for p in parts]
    return {
        "text": "".join(p["text"] for p in pieces),
        "value": value,
        "tone": tone if tone in ("bad", "good", "neutral") else "neutral",
        "parts": pieces,
    }


def round_half(value: float) -> int:
    """Rounds half away from zero, as the UI's Math.round does for these."""
    return (
        int(math.floor(value + 0.5)) if value >= 0 else -int(math.floor(-value + 0.5))
    )


def pct(rate: float | None, digits: int = 0) -> str:
    """0.214 -> "21%"; digits=1 -> "21.4%"."""
    if rate is None:
        return "–"
    if digits:
        return f"{rate * 100:.{digits}f}%"
    return f"{round_half(rate * 100)}%"


def result(
    *,
    title: str,
    answer_: dict | None = None,
    scope_tag: str = "",
    state: str = "ok",
    note: str | None = None,
    items: list | None = None,
    extra: dict | None = None,
) -> dict:
    """The per-view result the registry wraps in the E19 envelope."""
    return {
        "answer": answer_,
        "title": title,
        "scope_tag": scope_tag,
        "state": state,
        "note": note,
        "items": items or [],
        "extra": extra or {},
    }


# --------------------------------------------------------------------------
# Trends
# --------------------------------------------------------------------------


def trend_kind(
    this_week: int,
    last_week: int,
    is_new: bool | None = None,
    *,
    units: tuple[int, int] = (1, 1),
    whole: bool = True,
) -> str:
    """new | grow | fade | steady | few: growing and fading by the rule of the
    Topics list's chips (``growth``), against ``units``, every unit of this
    week and of last week; ``few`` with too few last week to say. ``is_new``
    None: when the topic was first seen is not known, so one with nothing last
    week is taken for new. ``whole``: whether last week is held
    (``growth.kind``)."""
    if is_new or (is_new is None and not last_week):
        return "new"
    found = growth.kind(this_week, last_week, *units, whole=whole)
    if found == growth.GROWN:
        return "grow"
    if found == growth.FADING:
        return "fade"
    return "few" if found == growth.FEW else "steady"


def shape_trends(
    per_topic_daily: dict[str, list[int]],
    topics: dict[str, dict],
    days: list[date],
    row_lens_id: str,
    lens_label: str,
    *,
    new_since: datetime | None = None,
    comparable: bool = True,
    whole: bool = True,
    units: tuple[int, int] = (1, 1),
    many: str = "sessions",
    starts_at: datetime | None = None,
    sample: dict | None = None,
    before_read: bool = True,
) -> dict:
    """The trends result from per-topic daily counts (14 ints, oldest first)
    and the topics to list ({id: {name, first_seen_at}}). Pure.

    A topic first seen from ``new_since`` on is new; one whose first session is
    not known is new when it has none last week. With no volume at all in the
    first 7 days (a report sample of one week) there is no last week to
    compare, so no topic is called new or moving; with too little of that week
    (``comparable`` False), none is called new or growing and no change has a
    size; nor growing where a part of it is missing (``whole`` False).
    ``units`` counts every unit, called ``many``, of this week and of last
    week: a topic grows and fades against those.
    ``before_read`` False: the filters could not be read for last week."""
    short = row_lens_id == SHORT
    has_before = any(sum((d or [])[:WEEK]) for d in per_topic_daily.values())
    items: list[dict[str, Any]] = []
    for tid, topic in topics.items():
        daily = [int(v or 0) for v in (per_topic_daily.get(tid) or [])][:DAYS]
        daily += [0] * (DAYS - len(daily))
        last_week, this_week = sum(daily[:WEEK]), sum(daily[WEEK:])
        if not last_week and not this_week:
            continue
        first_seen = as_utc(topic.get("first_seen_at"))
        is_new = first_seen >= new_since if new_since and first_seen else None
        if not has_before:
            kind = "steady"
        else:
            # More than in the part of last week that is held is no growth, and
            # nothing in it says nothing; fewer than in it is fewer all the same.
            kind = trend_kind(
                this_week,
                last_week,
                is_new if comparable else False,
                units=units,
                whole=comparable and whole,
            )
            if kind == "few" and not comparable:
                # Too little of last week is held to say how many it had.
                kind = "steady"
        items.append(
            {
                "topic_id": tid,
                "name": topic.get("name") or "",
                "daily": daily,
                "this_week": this_week,
                "last_week": last_week,
                "pct_change": (
                    (this_week - last_week) / last_week
                    if last_week and comparable
                    else None
                ),
                "is_new": kind == "new",
                "rising_bad": short and kind in ("new", "grow"),
                "steady": kind == "steady",
                "first_seen_at": iso(first_seen),
                "kind": kind,
            }
        )
    items.sort(
        key=lambda i: (
            KIND_ORDER[i["kind"]],
            -abs(i["this_week"] - i["last_week"]),
            i["name"].lower(),
        )
    )
    by_kind = {k: [i for i in items if i["kind"] == k] for k in KIND_ORDER}
    counts = {
        "new": len(by_kind["new"]),
        "growing": len(by_kind["grow"]),
        "fading": len(by_kind["fade"]),
        "steady": len(by_kind["steady"]),
        "too_few": len(by_kind["few"]),
    }
    extra = {
        "row_lens": row_lens_id,
        "days": [d.isoformat() for d in days],
        # When the first day begins: each is 24 hours, which a date alone names
        # only when the window ends at midnight. None: calendar days.
        "starts_at": iso(starts_at),
        "counts": counts,
        "sample": sample,
    }
    scope_tag = (
        f"{lens_label} · {counts['new']} new · {counts['growing']} growing"
        f" · {counts['fading']} fading · {counts['steady']} steady"
    )
    if counts["too_few"]:
        scope_tag += f" · {counts['too_few']} too few to judge"
    if not items:
        return result(
            title=TITLE,
            answer_=answer(["No topic volume in these 14 days"]),
            scope_tag=lens_label,
            state="cannot_draw",
            extra=extra,
        )
    if not has_before:
        return result(
            title=TITLE,
            answer_=answer(["No earlier week to compare with"]),
            scope_tag=lens_label,
            state="weak",
            note=(
                "These sessions cover one week, so nothing can be new or growing yet."
                if before_read
                else "These filters could not be read for the week before."
            ),
            items=items,
            extra=extra,
        )

    bits: list[list] = []
    if by_kind["new"]:
        bits.append([strong(by_kind["new"][0]["name"]), " new"])
    grower = by_kind["grow"][0] if by_kind["grow"] else None
    if grower:
        # Its own change, which is a fall where every other unit fell further.
        own = round_half(grower["pct_change"] * 100)
        change = f"{'−' if own < 0 else '+'}{abs(own)}%"
        bits.append(
            [strong(grower["name"]), " ", strong(change, "bad" if short else None)]
        )
    if by_kind["fade"] and len(bits) < 2:
        bits.append([strong(by_kind["fade"][0]["name"]), " fading"])
    # What every unit did meanwhile, beside the topics' own changes.
    all_change = growth.all_change(*units) if comparable and whole else None
    meanwhile = growth.all_words(all_change, many)
    if bits and meanwhile:
        bits.append([meanwhile])
    if bits:
        parts: list = []
        for i, bit in enumerate(bits):
            if i:
                parts.append(" · ")
            parts.extend(bit)
        rising = any(i["rising_bad"] for i in items)
        answer_ = answer(
            parts,
            value=grower["pct_change"] if grower else None,
            tone="bad" if rising else "neutral",
        )
        state = "ok"
    else:
        steady, few = counts["steady"], counts["too_few"]
        held = "Every topic about as busy as last week"
        if not comparable:
            held = "Too little of last week to compare with"
        elif few and not steady:
            held = f"Too few {many} to judge: every topic had under {growth.MIN_BEFORE} last week"
        elif all_change is not None:
            held = "No topic moved more than the rest"
        elif few:
            held = f"{steady} {'topic' if steady == 1 else 'topics'} about as busy as last week"
        parts = [held]
        if comparable and few and steady:
            parts.append(f"{few} with too few {many} to judge")
        if comparable and meanwhile:
            parts.append(meanwhile)
        answer_ = answer([" · ".join(parts)])
        state = "weak"
    return result(
        title=TITLE,
        answer_=answer_,
        scope_tag=scope_tag,
        state=state,
        items=items,
        extra=extra,
    )


def daily_by_topic(
    rows, index: dict[str, dict], days: list[date]
) -> dict[str, list[int]]:
    """Grouped (topic_id, day, n) rows -> {live topic id: 14 ints}."""
    position = {d: i for i, d in enumerate(days)}
    shown = shown_topics(index)
    out: dict[str, list[int]] = {}
    for row in rows:
        tid = live_id(index, row.get("topic_id"))
        if tid is None or tid not in shown:
            continue
        day = row.get("day")
        if isinstance(day, datetime):
            # as_utc of a datetime is never None.
            day = cast(datetime, as_utc(day)).date()
        i = position.get(day)
        if i is None:
            continue
        out.setdefault(tid, [0] * DAYS)[i] += int(row.get("n") or 0)
    return out


def _bridge_trends(project, rl: str, lens_label: str, params, unit_ids) -> dict:
    run, facts = bridge_facts(project, rl, params, unit_ids)
    if run is None:
        return result(
            title=TITLE,
            answer_=answer(["No finished report to read"]),
            scope_tag=lens_label,
            state="cannot_draw",
        )
    names = bridge_names(run)
    stamped = [(as_utc(f.get("started_at")), f) for f in facts]
    dated = [(at, f) for at, f in stamped if at is not None]
    if not dated:
        return shape_trends({}, {}, [], rl, lens_label)
    latest = max(at for at, _ in dated)
    days = series_days((None, latest + timedelta(microseconds=1)))
    position = {d: i for i, d in enumerate(days)}
    daily: dict[str, list[int]] = {}
    this_week = last_week = 0
    for at, fact in dated:
        tid = str(fact.get("topic_id")) if fact.get("topic_id") is not None else None
        i = position.get(at.date())
        if i is None:
            continue
        if i < WEEK:
            last_week += 1
        else:
            this_week += 1
        if tid in names:
            daily.setdefault(tid, [0] * DAYS)[i] += 1
    topics = {tid: {"name": name, "first_seen_at": None} for tid, name in names.items()}
    return shape_trends(
        daily,
        topics,
        days,
        rl,
        lens_label,
        units=(this_week, last_week),
        sample={"n": len(facts), "run_id": str(run.id)},
    )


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
    """E19 ``trends``. Ignores the measure and compare (SPEC-v6-views.md:158);
    the window only fixes the end of the 14 days. The days are 24-hour steps
    back from the window's end (``window_buckets``), so this week is the
    window's own week: its counts match the topic table's for the same
    window at any hour."""
    rl = row_lens(lens)
    lens_label = lens_name(project, rl)
    if source == BRIDGE:
        return _bridge_trends(project, rl, lens_label, params, unit_ids)

    from django.db.models import Count, F
    from django.db.models.functions import TruncDate

    from tracer.services.topics import analytics, first_seen, store

    shift, keys, days = window_buckets(window)
    # window_buckets has already read window[1] as a date or datetime.
    end = cast(datetime, as_utc(window[1]))
    first = day_start(keys[0]) + shift
    config = topic_config(project)
    unit = unit_of(config)
    kept, before_read = units_from(project, unit, params, unit_ids, window, first)
    # Grouped by the UTC date of (start - shift): one bucket per 24 hours
    # ending at the window's end, in the same single grouped query.
    started = F("started_at") - shift if shift else F("started_at")
    rows = (
        store.assignments(
            project,
            rl,
            window=(first, end),
            unit_ids=kept,
            include_other=False,
        )
        .order_by()
        .annotate(day=TruncDate(started, tzinfo=UTC))
        .values("topic_id", "day")
        .annotate(n=Count("id"))
    )
    index = topic_index(project, rl)
    daily = daily_by_topic(rows, index, keys)
    topics = shown_topics(index)
    only = narrow_topic(index, topic_id)
    if only:
        topics = {tid: row for tid, row in topics.items() if tid == only}
    week = (end - timedelta(days=WEEK), end)
    before = (first, week[0])
    seen = first_seen.read(project, rl, topics)
    # Every unit of the two weeks, in a topic or not, under the same filters.
    this_week, last_week = (
        int(analytics.unit_counts(project, unit, span, kept)["_units"] or 0)
        for span in (week, before)
    )
    return shape_trends(
        daily,
        {tid: {**row, "first_seen_at": seen.of(tid)} for tid, row in topics.items()},
        days,
        rl,
        lens_label,
        new_since=week[0],
        comparable=seen.comparable(week),
        whole=seen.tells_growth({"start": before[0], "end": before[1]}),
        units=(this_week, last_week),
        many=unit_label(project, config)["many"],
        starts_at=first,
        before_read=before_read,
    )

"""Explore view ``evals`` (E19, F168, F169; F092 through ``topic_id``): per
topic, what users got (resolution rate) against what an eval says, and where
the eval missed a drop users felt.

Live: grouped Postgres queries on the store's assignments, with JSON key
filters on ``fact.evals``. Bridge: the run's kept units with eval results
read through ``unit_data.evals_for_units``. Nothing calls a model.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import structlog

from tracer.services.topics import freshness
from tracer.services.topics.explore import data_stamp
from tracer.services.topics.explore.trends import (
    BRIDGE,
    DAYS,
    answer,
    as_utc,
    bridge_facts,
    bridge_names,
    canon,
    day_start,
    fold,
    iso,
    lens_name,
    live_id,
    outcome_bucket,
    pct,
    result,
    row_lens,
    series_days,
    shown_topics,
    strong,
    topic_config,
    topic_index,
    unit_of,
    units_from,
)

logger = structlog.get_logger(__name__)

TITLE = "Evals vs users"
MISS_POINTS = 0.05
MISS_SHARE = 0.3
BOTH_LOW = 0.10
MIN_N = 30
SHORT_NAME_WORDS = 3
UNIT_DATA_BATCH = 500
CHIP_MISSED = "eval_missed"
CHIP_BOTH_LOW = "both_low"
CHIP_HANDOFF = "handoff_expected"
FIELDS = ("n", "resolved", "scored", "passed", "score_sum")
OTHER_NAME = "other"
# The project's figures a topic page's chart is judged against, kept for
# the next topic of the same window.
PROJECT_KEPT_S = 120
PROJECT_PREFIX = "topics:explore:evals:project"


def norm_score(value) -> float | None:
    """A score as a 0–1 share; a value above 1 is read as a percent."""
    if value is None:
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score / 100 if score > 1 else score


def eval_options(project) -> list[dict]:
    """The project's evals that score pass/fail or a number, without the
    re-score copies: [{id, label, output}]."""
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.services.clickhouse.query_builders.eval_metrics import (
        PASS_FAIL,
        SCORE,
        normalize_eval_output_type,
    )
    from tracer.utils.helper import eval_output_type_for_config

    configs = CustomEvalConfig.objects.filter(
        project_id=project.id, deleted=False
    ).select_related("eval_template")
    try:
        from tracer.models.why import RESCORE_CONFIG_KEY

        configs = configs.exclude(config__has_key=RESCORE_CONFIG_KEY)
    except ImportError:
        pass
    out = []
    for config in configs:
        output = normalize_eval_output_type(eval_output_type_for_config(config))
        if output not in (PASS_FAIL, SCORE):
            continue
        template = getattr(config, "eval_template", None)
        label = (config.name or "").strip() or (
            (getattr(template, "name", "") or "").strip() if template else ""
        )
        out.append(
            {
                "id": str(config.id),
                "label": label or "Eval",
                "output": "pass_fail" if output == PASS_FAIL else "score",
            }
        )
    return out


def choose_eval(
    options: list[dict], scored: dict[str, int], wanted
) -> tuple[str | None, str | None]:
    """(chosen id, default id). The default has the most scored facts, ties
    by label; an unknown ``wanted`` falls back to it."""
    if not options:
        return None, None
    default = sorted(
        options, key=lambda o: (-(scored.get(o["id"]) or 0), o["label"].lower())
    )[0]
    ids = {o["id"] for o in options}
    chosen = str(wanted) if wanted and str(wanted) in ids else default["id"]
    return chosen, default["id"]


def chip_for(*, handoff: bool, ud: float, ed: float, n: int, scored: int) -> str | None:
    """handoff_expected | eval_missed | both_low | None (explore.js:1352)."""
    if handoff:
        return CHIP_HANDOFF
    if ud <= -MISS_POINTS and ed > MISS_SHARE * ud and n >= MIN_N and scored >= MIN_N:
        return CHIP_MISSED
    if ud <= -BOTH_LOW and ed <= -BOTH_LOW:
        return CHIP_BOTH_LOW
    return None


def is_other(name) -> bool:
    """The catch-all topic ("Other", any case). It is not a kind of request,
    so it never gets a chip and never leads the card."""
    return str(name or "").strip().casefold() == OTHER_NAME


def sort_key(item: dict):
    """Other and hand-offs last, misses first, then the biggest gap
    (explore.js:1434)."""
    return (
        is_other(item["name"]),
        item["chip"] == CHIP_HANDOFF,
        item["chip"] != CHIP_MISSED,
        -(item["gap"] if item["gap"] is not None else -1e9),
        item["name"].lower(),
    )


def topic_answer(item: dict) -> dict:
    """A topic page's answer for its one topic, as the design words it: an
    expected hand-off, the two numbers when the eval missed what users got,
    else that the eval tracks outcomes. The page adds the release users
    stepped down on, which it reads with the chart's markers."""
    if item.get("chip") == CHIP_HANDOFF:
        return answer(["Hand-off expected · eval drawn faded"])
    if item.get("chip") == CHIP_MISSED:
        return answer(
            [
                "Resolved ",
                strong(pct(item.get("outcome_rate"))),
                " · eval ",
                strong(pct(item.get("eval_rate"))),
            ],
            value=item.get("gap"),
            tone="bad",
        )
    return answer(["No gap · eval tracks outcomes"], tone="good")


def shape_evals(
    *,
    per_topic: dict[str, dict],
    project_totals: dict,
    topics: dict[str, dict],
    options: list[dict],
    eval_id: str | None,
    default_id: str | None,
    series: dict[str, list[dict]],
    days: list,
    row_lens_id: str,
    lens_label: str,
    eval_changed: dict | None = None,
    total: int | None = None,
    topic_scoped: bool = False,
) -> dict:
    """The evals result. ``per_topic`` and ``project_totals`` hold {n,
    resolved, scored, eval_rate}; ``eval_rate`` is the pass rate or the mean
    score (0–1). ``topic_scoped`` (a topic page's chart) answers for that
    one topic in the design's words. Pure."""
    day_list = [iso(d) for d in days]
    extra = {
        "evals": [
            {"id": o["id"], "label": o["label"], "default": o["id"] == default_id}
            for o in options
        ],
        "eval_id": eval_id,
        "more_tracking": 0,
        "row_lens": row_lens_id,
        "project": {"outcome_rate": None, "eval_rate": None},
        "days": day_list,
        "total": total if total is not None else project_totals.get("n") or 0,
        "eval_changed": eval_changed,
    }
    if not options:
        return result(
            title=TITLE,
            answer_=answer(["No evals score these sessions"]),
            scope_tag=lens_label,
            state="cannot_draw",
            note="Add an eval in Evals to compare it with users.",
            extra=extra,
        )
    label = next((o["label"] for o in options if o["id"] == eval_id), "Eval")
    res_proj = (
        project_totals["resolved"] / project_totals["n"]
        if project_totals.get("n")
        else None
    )
    eval_proj = project_totals.get("eval_rate")
    extra["project"] = {"outcome_rate": res_proj, "eval_rate": eval_proj}
    if not project_totals.get("scored") or eval_proj is None:
        return result(
            title=TITLE,
            answer_=answer(["No eval results in this window"]),
            scope_tag=f"{lens_label} · {label}",
            state="cannot_draw",
            extra=extra,
        )

    items = []
    for tid, row in per_topic.items():
        topic = topics.get(tid)
        n = row.get("n") or 0
        if topic is None or not n or row.get("eval_rate") is None:
            continue
        outcome_rate = (row.get("resolved") or 0) / n
        ud = outcome_rate - (res_proj or 0)
        ed = row["eval_rate"] - eval_proj
        # The catch-all Other is not a kind of request: no chip, never the
        # lead (sort_key).
        chip = (
            None
            if is_other(topic.get("name"))
            else chip_for(
                handoff=bool(topic.get("expected_handoff")),
                ud=ud,
                ed=ed,
                n=n,
                scored=row.get("scored") or 0,
            )
        )
        items.append(
            {
                "topic_id": tid,
                "name": topic.get("name") or "",
                "eval_id": eval_id,
                "eval_label": label,
                "eval_rate": row["eval_rate"],
                "outcome_rate": outcome_rate,
                "gap": ed - ud,
                "sessions": n,
                "scored": row.get("scored") or 0,
                "series": series.get(tid)
                or [{"date": d, "outcome": None, "eval": None} for d in day_list],
                "chip": chip,
                "eval_changed": eval_changed,
            }
        )
    items.sort(key=sort_key)
    missed = [i for i in items if i["chip"] == CHIP_MISSED]
    extra["more_tracking"] = sum(1 for i in items[1:] if i["chip"] != CHIP_MISSED)

    if topic_scoped:
        answer_ = (
            topic_answer(items[0])
            if items
            else answer([strong(label), " · no results for this topic"])
        )
        state = "ok" if items else "weak"
    elif missed:
        lead = missed[0]
        parts = [
            strong(lead["name"]),
            " · eval ",
            strong(pct(lead["eval_rate"])),
            " vs resolved ",
            strong(pct(lead["outcome_rate"])),
        ]
        if len(missed) > 1 and len(lead["name"].split()) <= SHORT_NAME_WORDS:
            parts.append(f" · +{len(missed) - 1} more")
        answer_ = answer(parts, value=lead["gap"], tone="bad")
        state = "ok"
    else:
        answer_ = answer([strong(label), " · no blind spots"], tone="good")
        state = "ok" if items else "weak"
    return result(
        title=TITLE,
        answer_=answer_,
        scope_tag=f"{lens_label} · {label}",
        state=state,
        items=items,
        extra=extra,
    )


# --------------------------------------------------------------------------
# Live reads
# --------------------------------------------------------------------------


def _eval_counts(prefix: str, option: dict | None) -> dict:
    """Annotations for n, resolved and the chosen eval's scored/passed or
    score sum. ``prefix`` is "fact__" on assignments, "" on facts."""
    from django.db.models import Count, Q, Sum

    out: dict[str, Count | Sum] = {
        "n": Count("id"),
        "resolved": Count("id", filter=Q(**{f"{prefix}outcome": "resolved"})),
    }
    if option is None:
        return out
    key = option["id"]
    if option["output"] == "pass_fail":
        out["scored"] = Count("id", filter=_passed_q(prefix, key))
        out["passed"] = Count("id", filter=Q(**{f"{prefix}evals__{key}__passed": True}))
    else:
        # A JSON null score reads as SQL NULL, so neither counts nor sums.
        out["scored"] = Count(_score_expr(prefix, key))
        out["score_sum"] = Sum(_score_expr(prefix, key))
    return out


def _passed_q(prefix: str, key: str):
    """Facts whose eval result has a pass or a fail."""
    from django.db.models import Q

    field = f"{prefix}evals__{key}__passed"
    return Q(**{field: True}) | Q(**{field: False})


def _score_expr(prefix: str, key: str):
    """The fact's eval score as a float (NULL when absent)."""
    from django.db.models import FloatField
    from django.db.models.fields.json import KeyTextTransform, KeyTransform
    from django.db.models.functions import Cast

    return Cast(
        KeyTextTransform("score", KeyTransform(key, f"{prefix}evals")), FloatField()
    )


def _rate_of(row: dict, option: dict) -> float | None:
    scored = row.get("scored") or 0
    if not scored:
        return None
    if option["output"] == "pass_fail":
        return (row.get("passed") or 0) / scored
    return norm_score((row.get("score_sum") or 0) / scored)


def _scored_per_option(
    store, project, unit, window, unit_ids, options
) -> dict[str, int]:
    from django.db.models import Count

    if not options:
        return {}
    annotations = {}
    for i, option in enumerate(options):
        key = option["id"]
        if option["output"] == "pass_fail":
            annotations[f"o{i}"] = Count("id", filter=_passed_q("", key))
        else:
            annotations[f"o{i}"] = Count(_score_expr("", key))
    row = (
        store.facts(project, unit=unit, window=window, unit_ids=unit_ids)
        .order_by()
        .aggregate(**annotations)
    )
    return {o["id"]: row.get(f"o{i}") or 0 for i, o in enumerate(options)}


def eval_changed_for(project, start, end, eval_id) -> dict | None:
    """The latest version change of the eval in the window, from the why
    eval lane, as {label, at}; None when there is none or the why code is
    absent or fails."""
    if not eval_id:
        return None
    try:
        from tracer.services.why import events

        found = events.collect(project, start, end, kinds={"eval"}).get("events") or []
    except Exception:  # noqa: BLE001 - the why lanes are optional here; any failure means no line
        logger.info(
            "topics_explore_eval_changed_unavailable", project_id=str(project.id)
        )
        return None
    mine = [
        e
        for e in found
        if isinstance(e, dict)
        and str((e.get("diff") or {}).get("config_id")) == str(eval_id)
    ]
    if not mine:
        return None
    latest = max(
        mine, key=lambda e: as_utc(e.get("at")) or datetime(1970, 1, 1, tzinfo=UTC)
    )
    return {
        "label": str(latest.get("label") or ""),
        "at": iso(as_utc(latest.get("at"))),
    }


def _live_series(
    store,
    project,
    rl,
    days,
    end,
    unit_ids,
    index,
    option,
    topic_ids=None,
    as_id: str | None = None,
) -> dict[str, list[dict]]:
    """Per-topic daily figures; with ``as_id`` (a sub-topic's page) every
    row counts under that topic."""
    from django.db.models.functions import TruncDate

    rows = (
        store.assignments(
            project,
            rl,
            window=(day_start(days[0]), end),
            topic_ids=topic_ids,
            unit_ids=unit_ids,
            include_other=False,
        )
        .order_by()
        .annotate(day=TruncDate("started_at", tzinfo=UTC))
        .values("topic_id", "day")
        .annotate(**_eval_counts("fact__", option))
    )
    shown = shown_topics(index)
    acc: dict[str, dict] = {}
    for row in rows:
        tid = as_id or live_id(index, row.get("topic_id"))
        if tid is None or (not as_id and tid not in shown):
            continue
        slot = acc.setdefault(tid, {}).setdefault(
            row.get("day"), dict.fromkeys(FIELDS, 0)
        )
        for field in FIELDS:
            slot[field] += row.get(field) or 0
    return {tid: _series_from(per_day, days, option) for tid, per_day in acc.items()}


def _series_from(per_day: dict, days: list, option: dict) -> list[dict]:
    out = []
    for day in days:
        slot = per_day.get(day) or {}
        n = slot.get("n") or 0
        out.append(
            {
                "date": iso(day),
                "outcome": (slot.get("resolved") or 0) / n if n else None,
                "eval": _rate_of(slot, option) if n else None,
            }
        )
    return out


def _kept_for_topics(topic_id, body: dict, read: Callable[[], dict]) -> dict:
    """``read()``, kept PROJECT_KEPT_S under ``body`` when a topic page asks
    (``topic_id``): the project's figures every topic is judged against are
    the same for each topic of one window, so the next topic's chart reads
    only its own rows. The project's own card reads them afresh."""
    if not topic_id:
        return read()
    from django.core.cache import cache

    digest = hashlib.sha1(
        json.dumps(body, sort_keys=True, default=str).encode(),
        usedforsecurity=False,
    ).hexdigest()
    key = f"{PROJECT_PREFIX}:{digest}"
    try:
        kept = cache.get(key)
    except Exception:  # noqa: BLE001 - without the cache the figures are read
        kept = None
    if isinstance(kept, dict):
        freshness.note_within(PROJECT_KEPT_S)
        return kept
    found = read()
    try:
        cache.set(key, found, PROJECT_KEPT_S)
    except Exception:  # noqa: BLE001 - keeping them is only a saving
        logger.info("topics_explore_evals_not_kept")
    return found


def _units_digest(unit_ids) -> str | None:
    if unit_ids is None:
        return None
    return hashlib.sha1(
        "\n".join(sorted(str(u) for u in unit_ids)).encode(), usedforsecurity=False
    ).hexdigest()


def _live(project, rl, lens_label, window, unit_ids, topic_id, params) -> dict:
    from tracer.services.topics import store

    config = topic_config(project)
    unit = unit_of(config)
    options = eval_options(project)
    end = as_utc(window[1])
    days = series_days(window)
    # The project's scope, as the kept figures are named (``_kept_for_topics``:
    # a topic page's alone are): with what they rest on, or a topic would be
    # set against the project as it was before its last batch.
    scope = {
        "project": str(project.id),
        "unit": unit,
        "window": [str(window[0]), str(window[1])],
        "units": _units_digest(unit_ids),
        "options": [[o["id"], o["output"]] for o in options],
        "stamp": data_stamp(project, rl) if topic_id else None,
    }
    scored = _kept_for_topics(
        topic_id,
        {**scope, "read": "scored"},
        lambda: _scored_per_option(store, project, unit, window, unit_ids, options),
    )
    eval_id, default_id = choose_eval(options, scored, (params or {}).get("eval_id"))
    option = next((o for o in options if o["id"] == eval_id), None)
    index = topic_index(project, rl)
    topics = shown_topics(index)
    if option is None:
        return shape_evals(
            per_topic={},
            project_totals={},
            topics=topics,
            options=options,
            eval_id=None,
            default_id=None,
            series={},
            days=days,
            row_lens_id=rl,
            lens_label=lens_label,
        )
    # A sub-topic's page answers for the sub-topic, not its parent.
    own = live_id(index, topic_id, to_top=False) if topic_id else None
    sub = own if own and index[own]["parent_id"] else None
    only = sub or (live_id(index, topic_id) if topic_id else None)
    if sub and index[sub]["status"] == "active":
        topics = {**topics, sub: index[sub]}
    # A topic page reads its own topic's rows and days only (with every
    # topic merged into it); the project's totals stay whole, as its chip
    # is judged against them.
    narrowed = [only or str(topic_id)] if topic_id else None
    assigned = store.assignments(
        project,
        rl,
        window=window,
        topic_ids=narrowed,
        unit_ids=unit_ids,
        include_other=False,
    ).order_by()
    if sub:
        found = assigned.aggregate(**_eval_counts("fact__", option))
        per_topic = {sub: {k: found.get(k) or 0 for k in FIELDS}}
    else:
        rows = assigned.values("topic_id").annotate(**_eval_counts("fact__", option))
        per_topic = fold(rows, index, FIELDS)
    for row in per_topic.values():
        row["eval_rate"] = _rate_of(row, option)

    def read_totals() -> dict:
        found = (
            store.facts(project, unit=unit, window=window, unit_ids=unit_ids)
            .order_by()
            .aggregate(**_eval_counts("", option))
        )
        return {k: found.get(k) or 0 for k in FIELDS}

    kept_totals = {**scope, "read": "totals", "eval": eval_id}
    totals = dict(_kept_for_topics(topic_id, kept_totals, read_totals))
    totals["eval_rate"] = _rate_of(totals, option)
    if topic_id:
        per_topic = {
            tid: row for tid, row in per_topic.items() if tid == (only or str(topic_id))
        }
    # The days before the window are drawn too: the filters' units of those.
    first = day_start(days[0])
    drawn, _ = units_from(project, unit, params, unit_ids, window, first)
    series = _live_series(
        store,
        project,
        rl,
        days,
        end,
        drawn,
        index,
        option,
        topic_ids=narrowed,
        as_id=sub,
    )
    changed = eval_changed_for(project, day_start(days[0]), end, eval_id)
    return shape_evals(
        per_topic=per_topic,
        project_totals=totals,
        topics=topics,
        options=options,
        eval_id=eval_id,
        default_id=default_id,
        series=series,
        days=days,
        row_lens_id=rl,
        lens_label=lens_label,
        eval_changed=changed,
        total=totals["n"],
        topic_scoped=bool(topic_id),
    )


# --------------------------------------------------------------------------
# Bridge
# --------------------------------------------------------------------------


def _fact_eval(evals: dict | None, eval_id: str) -> tuple[bool | None, float | None]:
    entry = (evals or {}).get(eval_id) or {}
    if not isinstance(entry, dict):
        return None, None
    passed = entry.get("passed")
    return (passed if isinstance(passed, bool) else None), norm_score(
        entry.get("score")
    )


def _bridge(project, rl, lens_label, unit_ids, topic_id, params) -> dict:
    run, facts = bridge_facts(project, rl, params, unit_ids)
    if run is None:
        return result(
            title=TITLE,
            answer_=answer(["No finished report to read"]),
            scope_tag=lens_label,
            state="cannot_draw",
        )
    options = eval_options(project)
    names = bridge_names(run)
    pairs = [(as_utc(f.get("started_at")), f) for f in facts]
    dated: list[tuple[datetime, dict]] = [(at, f) for at, f in pairs if at is not None]
    evals_by_unit: dict[str, dict] = {}
    if options and dated:
        from tracer.services.topics import unit_data

        first = min(at for at, _ in dated)
        last = max(at for at, _ in dated)
        window = (day_start(first.date()), day_start(last.date()) + timedelta(days=1))
        ids = [str(f.get("unit_id")) for _, f in dated if f.get("unit_id")]
        # unit_data reads at most 500 ids per call.
        for i in range(0, len(ids), UNIT_DATA_BATCH):
            found = unit_data.evals_for_units(
                str(project.id), "sessions", ids[i : i + UNIT_DATA_BATCH], window
            )
            evals_by_unit.update({canon(k): v for k, v in (found or {}).items()})

    scored_counts: dict[str, int] = {}
    for candidate in options:
        scored_counts[candidate["id"]] = sum(
            1
            for _, f in dated
            if any(
                v is not None
                for v in _fact_eval(
                    evals_by_unit.get(canon(f.get("unit_id"))), candidate["id"]
                )
            )
        )
    eval_id, default_id = choose_eval(
        options, scored_counts, (params or {}).get("eval_id")
    )
    option = next((o for o in options if o["id"] == eval_id), None)
    days = (
        series_days((None, max(at for at, _ in dated) + timedelta(microseconds=1)))
        if dated
        else []
    )
    topics = {
        tid: {"name": name, "expected_handoff": False} for tid, name in names.items()
    }

    def blank():
        return dict.fromkeys(FIELDS, 0)

    per_topic: dict[str, dict] = {}
    totals = blank()
    per_day: dict[str, dict] = {}
    position = set(days)
    for at, fact in dated:
        tid = str(fact.get("topic_id")) if fact.get("topic_id") is not None else None
        resolved = outcome_bucket(fact.get("outcome")) == "resolved"
        passed, score = (None, None)
        if option is not None:
            passed, score = _fact_eval(
                evals_by_unit.get(canon(fact.get("unit_id"))), option["id"]
            )
        slots = [totals]
        if tid in topics:
            slots.append(per_topic.setdefault(tid, blank()))
            if at.date() in position:
                slots.append(per_day.setdefault(tid, {}).setdefault(at.date(), blank()))
        for slot in slots:
            slot["n"] += 1
            slot["resolved"] += int(resolved)
            if option is None:
                continue
            if option["output"] == "pass_fail" and passed is not None:
                slot["scored"] += 1
                slot["passed"] += int(passed)
            elif option["output"] == "score" and score is not None:
                slot["scored"] += 1
                slot["score_sum"] += score
    if option is not None:
        for row in [totals, *per_topic.values()]:
            row["eval_rate"] = _rate_of(row, option)
    if topic_id:
        per_topic = {tid: row for tid, row in per_topic.items() if tid == str(topic_id)}
    series = (
        {tid: _series_from(slots, days, option) for tid, slots in per_day.items()}
        if option is not None
        else {}
    )
    out = shape_evals(
        per_topic=per_topic,
        project_totals=totals,
        topics=topics,
        options=options,
        eval_id=eval_id,
        default_id=default_id,
        series=series,
        days=days,
        row_lens_id=rl,
        lens_label=lens_label,
        total=totals["n"],
        topic_scoped=bool(topic_id),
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
    """E19 ``evals``. Reads ``params["eval_id"]`` and honours ``topic_id``
    (the topic page's eval chart, F092)."""
    rl = row_lens(lens)
    lens_label = lens_name(project, rl)
    if source == BRIDGE:
        return _bridge(project, rl, lens_label, unit_ids, topic_id, params)
    return _live(project, rl, lens_label, window, unit_ids, topic_id, params)


__all__ = [
    "DAYS",
    "chip_for",
    "choose_eval",
    "compute",
    "eval_changed_for",
    "eval_options",
    "norm_score",
    "shape_evals",
]

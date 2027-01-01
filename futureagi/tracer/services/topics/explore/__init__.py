"""The Explore views of a lens's topics (E19): one registry, one envelope.

Each view lives in its own module next to this one (``moved``, ``fixfirst``
and ``hurt`` are explore-2's; ``trends``, ``silent``, ``evals`` and
``spend`` are explore-3's) and exposes::

    compute(project, *, lens, window, compare, measure_id, unit_ids,
            topic_id, params, source) -> dict

returning any of ``{"answer", "title", "scope_tag", "state", "note",
"sorting_note", "items", "extra"}``. ``run`` imports the module lazily, calls
it and wraps what it returns in the common envelope, so a view that is missing
or fails answers "could not be drawn" instead of failing the request.

Only the standard library is imported at module level: the request
serializers import the constants below, and models load inside the functions.
"""

import hashlib
import importlib
import json
import math
from datetime import UTC, datetime

import structlog

from tracer.services.topics import freshness, night, pg_memory

logger = structlog.get_logger(__name__)

# A live view's drawn answer is kept per request and data stamp (the newest
# read, the grouping's taxonomy version and its rows' topics stamp, as the
# Topics list keys its copy), so a reopen within the hour, or a read the
# sweep worked out ahead (``explore.ahead``), is served without reading the
# rows again. New reads, an edit or a new taxonomy give a new stamp. As every
# Topics copy, it shows nothing read longer ago than ``freshness`` allows.
# v2: the copy says when the oldest of the answer was read.
RESULT_PREFIX = "topics-explore-result:v2"
RESULT_TTL_S = freshness.MAX_AGE_S
KEPT_STATES = ("ok", "weak")
# The request's own parameters that change a view's answer.
KEYED_PARAMS = ("signal", "eval_id", "attributes", "split", "grid", "filters", "unit")

VIEWS = ("moved", "fixfirst", "hurt", "trends", "silent", "evals", "spend")
# What a report sample (the Phase 1 bridge) can draw. "Who is hit hardest"
# runs on live Topics only (D6); the others have no data on a sample.
BRIDGE_VIEWS = frozenset({"trends", "spend", "evals", "fixfirst"})
STATES = ("ok", "weak", "cannot_draw", "sorting", "bridge_unavailable")
TONES = ("bad", "good", "neutral")
SOURCE_LIVE = "live"
SOURCE_REPORT = "insights_report"
# The map-only lens (C4): never a grouping Explore draws.
MAP_ONLY_LENS = "did"
ANSWER_MAX = 200

VIEW_TITLES = {
    "moved": "What moved this week",
    "fixfirst": "What to fix first",
    "hurt": "Who is hit hardest",
    "trends": "New, growing or fading",
    "silent": "Struggles with few errors",
    "evals": "Evals vs users",
    "spend": "Where the money goes",
}
BRIDGE_NOTES = {
    "moved": "A report sample has no earlier week to compare.",
    "silent": "A report sample doesn't record what users did.",
}
# Views whose scope tag names the toolbar measure: the others ignore it.
MEASURED_VIEWS = ("moved", "hurt")
MEASURE_LABELS = {
    "resolution_rate": "Resolution rate",
    "ended_badly": "Ended badly",
    "escalation_rate": "Escalation rate",
    "unresolved_rate": "Unresolved rate",
    "error_share": "Error share",
    "cost_per_session": "Cost per session",
    "latency_p50": "Latency p50",
    "latency_p95": "Latency p95",
    "sentiment_avg": "Sentiment",
    "thumbs_down_rate": "Thumbs-down rate",
    "signal_reasked": "Re-asked",
    "signal_corrected": "Corrected the agent",
    "signal_left_mid": "Left mid-way",
    "signal_asked_human": "Asked for a person",
    "frustrated_share": "Frustrated",
    "satisfied_share": "Satisfied",
    "confused_share": "Confused",
}


def _builtin_lenses() -> dict[str, str]:
    from tracer.serializers.topics import BUILTIN_LENSES

    return BUILTIN_LENSES


def rows_lens(lens: str) -> str:
    """The lens whose topics a card's rows show: falls-short keeps its own,
    every other grouping shows what users want."""
    return "short" if lens == "short" else "want"


def measure_label(project, lens: str, measure_id: str) -> str:
    """A measure's name. Built-in ids are named here; an eval or attribute
    measure is looked up in the project's measure catalog, else named
    "Eval" or by its attribute key."""
    if measure_id in MEASURE_LABELS:
        return MEASURE_LABELS[measure_id]
    try:
        from tracer.services.topics import measures
    except ImportError:
        pass
    else:
        try:
            catalog = measures.catalog(project, lens) or {}
        except Exception:  # noqa: BLE001 - a label must never fail the read
            logger.exception("topics_explore_measure_label_failed")
            catalog = {}
        for group in catalog.get("groups") or []:
            for item in group.get("items") or []:
                if item.get("id") == measure_id and item.get("label"):
                    return str(item["label"])
    if measure_id.startswith("eval:"):
        return "Eval"
    if measure_id.startswith("attr:"):
        return measure_id[len("attr:") :]
    return measure_id


def scope_tag(project, lens: str, measure_id: str | None, view: str) -> str:
    """The grouping a card's rows come from, plus the measure for the views
    that read it, as in "What users want · Resolution rate"."""
    names = _builtin_lenses()
    tag = names[rows_lens(lens)]
    if view in MEASURED_VIEWS and measure_id:
        tag = f"{tag} · {measure_label(project, lens, measure_id)}"
    return tag


def lens_sorting(project, lens: str) -> bool:
    """A project's own grouping is sorting until its first taxonomy version:
    nothing can be drawn from it yet."""
    if lens in _builtin_lenses() or lens == MAP_ONLY_LENS:
        return False
    from tracer.views.topics._common import current_version

    return current_version(project, lens) == 0


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def sorting_note(project, lens: str, *, source: str) -> str | None:
    """The footnote naming the open topics of the rows' grouping whose
    sessions are still being sorted into them, as in "2 topics still sorting
    are not counted yet". Live only; a report sample sorts nothing."""
    if source != SOURCE_LIVE:
        return None
    from django.core.exceptions import FieldDoesNotExist

    from tracer.models.topics import Topic
    from tracer.views.topics._common import OPEN_TOPICS

    try:
        Topic._meta.get_field("sort_progress")
    except FieldDoesNotExist:
        return None
    progress_rows = Topic.objects.filter(
        project=project, lens=rows_lens(lens), status__in=OPEN_TOPICS
    ).values_list("sort_progress", flat=True)
    count = 0
    for progress in progress_rows:
        if not isinstance(progress, dict) or progress.get("finished_at"):
            continue
        total = _number(progress.get("total"))
        done = _number(progress.get("done")) or 0.0
        if total and total > 0 and done < total:
            count += 1
    if count == 0:
        return None
    if count == 1:
        return "1 topic still sorting is not counted yet"
    return f"{count} topics still sorting are not counted yet"


def envelope(view: str, project, lens: str, measure_id: str | None) -> dict:
    """The answer every view starts from: its title and scope, nothing
    drawn yet."""
    return {
        "view": view,
        "lens": lens,
        "title": VIEW_TITLES[view],
        "scope_tag": scope_tag(project, lens, measure_id, view),
        "answer": None,
        "state": "ok",
        "note": None,
        "sorting_note": None,
        "items": [],
        "extra": {},
    }


def _finite(value):
    """The value with every NaN or infinite float replaced by None, at any
    depth: JSON can't carry them."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_finite(item) for item in value]
    return value


def _answer(value) -> dict | None:
    if isinstance(value, str):
        value = {"text": value}
    if not isinstance(value, dict):
        return None
    text = value.get("text")
    tone = value.get("tone")
    return {
        "text": "" if text is None else str(text)[:ANSWER_MAX],
        "value": _number(value.get("value")),
        "tone": tone if tone in TONES else "neutral",
    }


def _no_sessions(item: dict) -> bool:
    sessions = item.get("sessions")
    return (
        "sessions" in item
        and not isinstance(sessions, bool)
        and isinstance(sessions, int | float)
        and sessions == 0
    )


def normalize(base: dict, result, *, filtered: bool) -> dict:
    """A view's result in the envelope's shape. Anything a view leaves out or
    gets wrong falls back to the envelope; with the hub filters on, items
    the filters emptied (0 sessions) drop out (F150)."""
    if not isinstance(result, dict):
        return {**base, "state": "cannot_draw"}
    out = dict(base)
    for key in ("title", "scope_tag"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value
    out["answer"] = _answer(result.get("answer"))
    state = result.get("state")
    out["state"] = state if state in STATES else "ok"
    for key in ("note", "sorting_note"):
        value = result.get(key)
        out[key] = value if isinstance(value, str) and value else None
    raw_items = result.get("items")
    items = (
        [item for item in raw_items if isinstance(item, dict)]
        if isinstance(raw_items, list | tuple)
        else []
    )
    if filtered:
        items = [item for item in items if not _no_sessions(item)]
    out["items"] = items
    extra = result.get("extra")
    out["extra"] = extra if isinstance(extra, dict) else {}
    finite: dict = _finite(out)
    return finite


def _cannot_draw(base: dict) -> dict:
    return {**base, "state": "cannot_draw"}


def no_match_note(project, params: dict | None) -> str:
    """What a card says when the hub filters keep no unit: calls on a voice
    project, runs on other trace projects, else sessions (C2)."""
    unit = (params or {}).get("unit") or "sessions"
    if getattr(project, "source", None) == "simulator":
        many = "calls"
    elif unit == "traces":
        many = "runs"
    else:
        many = "sessions"
    return f"No {many} match these filters"


def _iso(value) -> str:
    if isinstance(value, datetime):
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()
    return str(value)


def data_stamp(project, lens: str) -> str:
    """What a live answer about ``lens`` rests on besides its request: the
    newest read, the grouping's taxonomy version and its rows' topics
    (``analytics.data_stamp``). A view's own copy of what it read is keyed on
    it as the answer is (``result_key``): one kept from before a batch or an
    edit would be kept again, under the new stamp, for as long as an answer
    lives."""
    from tracer.services.topics import analytics

    return analytics.data_stamp(
        analytics._latest_read(project),
        analytics._taxonomy_version(project, lens),
        analytics.topics_stamp(project, rows_lens(lens)),
    )


def result_key(
    view: str,
    project,
    *,
    lens: str,
    window,
    compare: str,
    measure_id: str,
    topic_id: str | None,
    params: dict,
) -> str | None:
    """The key a live read's answer is kept under: the request (the hub
    filters as asked, not the units they match, so a kept answer is found
    before they are resolved) and the data stamp. None when the stamp can't
    be read: the read then runs as before and is not kept."""
    try:
        stamp = data_stamp(project, lens)
    except Exception:  # noqa: BLE001 - an unreadable stamp only costs a read
        logger.warning(
            "topics_explore_stamp_unreadable",
            view=view,
            project_id=str(project.pk),
            exc_info=True,
        )
        return None
    payload = {
        "view": view,
        "lens": lens,
        "window": [_iso(value) for value in window],
        "compare": compare,
        "measure": measure_id,
        "topic": topic_id,
        "params": {name: params.get(name) for name in KEYED_PARAMS},
        "stamp": stamp,
    }
    raw = json.dumps(payload, sort_keys=True, default=str)
    digest = hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    return f"{RESULT_PREFIX}:{project.pk}:{view}:{digest}"


def kept(key: str | None, project=None) -> dict | None:
    """The answer kept under ``key``; None when there is none (or the cache
    is down). While the nightly run of its ``project`` is under way it is kept
    until that ends, unless it is short of a part; once that is over, no longer
    than any other (``night.left_over``)."""
    if not key:
        return None
    from django.core.cache import cache

    try:
        found = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topics_explore_result_unreadable", exc_info=True)
        return None
    if not isinstance(found, dict) or "answer" not in found:
        return None
    read_at = found["at"]
    held = not found.get("degraded") and night.keep_on(
        key, night.standing(project), read_at
    )
    if not held and night.left_over(key, read_at, RESULT_TTL_S):
        return None
    answer: dict = found["answer"]
    return answer


def storable(out: dict) -> bool:
    """Only a drawn, complete answer is kept: never one cut short by a time
    budget, one still sorting, or one that could not be drawn."""
    extra = out.get("extra")
    partial = isinstance(extra, dict) and bool(extra.get("partial"))
    return out.get("state") in KEPT_STATES and not partial


def keep(key: str | None, out: dict, made_of: freshness.Build) -> bool:
    """Keeps a storable answer under ``key`` for RESULT_TTL_S from when the
    oldest of what it was drawn from (``made_of``) was read, or only briefly
    when it was drawn without a part that could not be read
    (``freshness.mark_degraded``); whether it was kept. No answer takes its
    place once it goes, so it is kept for all that is left of it."""
    if not key or not storable(out):
        return False
    ttl = made_of.life(RESULT_TTL_S, part=1)
    if ttl <= 0:
        return False
    from django.core.cache import cache

    try:
        cache.set(key, made_of.entry(answer=out), ttl)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topics_explore_result_unwritable", exc_info=True)
        return False
    return True


@pg_memory.parallel_fallback()
def run(
    view: str,
    project,
    *,
    lens: str,
    window,
    compare: str,
    measure_id: str,
    unit_ids: set[str] | None,
    topic_id: str | None,
    params: dict,
    source: str,
    keep_as: str | None = None,
) -> dict:
    """One Explore view in the common envelope (E19). Never raises for a
    view's own failure: that answers ``state: "cannot_draw"``. With
    ``keep_as`` (a ``result_key``), a storable answer is kept under it."""
    if view not in VIEWS:
        raise ValueError(f"Unknown Explore view: {view}")
    # Who is hit hardest tests tables with scipy: its import starts beside
    # this view's reads (once per process), not inside its first test.
    from tracer.services.topics import stats

    stats.warm()
    base = envelope(view, project, lens, measure_id)
    if source == SOURCE_REPORT:
        if view == "hurt":
            return {**base, "state": "bridge_unavailable"}
        if view not in BRIDGE_VIEWS:
            return {**base, "state": "cannot_draw", "note": BRIDGE_NOTES.get(view)}
    elif lens_sorting(project, lens):
        return {**base, "state": "sorting"}
    # Hub filters that keep no unit leave nothing to read: every card says
    # so (F150), instead of reading an empty set it may not be able to draw.
    if unit_ids is not None and not unit_ids:
        return {**base, "note": no_match_note(project, params)}

    try:
        module = importlib.import_module(f"{__name__}.{view}")
    except ImportError:
        logger.warning("topics_explore_view_missing", view=view)
        return _cannot_draw(base)
    except Exception:  # noqa: BLE001 - a broken view module must not fail E19
        logger.exception(
            "topics_explore_view_failed", view=view, project_id=str(project.id)
        )
        return _cannot_draw(base)
    compute = getattr(module, "compute", None)
    if not callable(compute):
        logger.warning("topics_explore_view_missing", view=view)
        return _cannot_draw(base)
    try:
        from tracer.services.topics import faults

        # The E2E fault switch (locked everywhere else) fails the calculation
        # on purpose, so "could not be drawn" can be recorded.
        faults.trip("explore", project.id, view=view)
        with freshness.building() as made_of:
            # The answer is kept under the filters as asked, not their units.
            freshness.note_units(unit_ids)
            result = compute(
                project,
                lens=lens,
                window=window,
                compare=compare,
                measure_id=measure_id,
                unit_ids=unit_ids,
                topic_id=topic_id,
                params=params,
                source=source,
            )
    except Exception:  # noqa: BLE001 - a view's failure answers "could not be drawn"
        logger.exception(
            "topics_explore_view_failed", view=view, project_id=str(project.id)
        )
        return _cannot_draw(base)

    out = normalize(base, result, filtered=unit_ids is not None)
    if out["sorting_note"] is None:
        out["sorting_note"] = sorting_note(project, lens, source=source)
    if keep_as and source == SOURCE_LIVE:
        keep(keep_as, out, made_of)
    return out

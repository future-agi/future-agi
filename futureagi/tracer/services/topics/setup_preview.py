"""A Topics setup preview: what Topics finds on a sample of a project's
sessions before it is turned on, kept in the Django cache for a day under the
preview's id. Nothing is written to the database.

An entry holds what the setup page shows (topic names, session and outcome
counts, how many sessions the scope holds, units per day over the last 30
days) and the ids of the sessions each topic holds. It never holds session
text, quotes, summaries or vectors; a topic's description is left out too, as
the model writes it from the sessions.

The same entries hold the preview of a new grouping (``kind="lens"``), whose
topics carry the lens id ``preview``. A setup preview of the same project,
scope and unit started in the last six hours is reused (``recent``), so the
setup page never pays for the same preview twice.
"""

import hashlib
import json
import math
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from typing import cast

import structlog
from django.conf import settings
from django.core.cache import cache

logger = structlog.get_logger(__name__)

TTL_S = 24 * 3600
RUNNING = "running"
DONE = "done"
FAILED = "failed"
FAILED_CODE = "failed"
SETUP = "setup"
LENS = "lens"
SESSIONS = "sessions"
TRACES = "traces"
# The most units the first sort reads (CONTRACT C1).
BACKFILL_MAX_UNITS = 20000
DAILY_DAYS = 30
DAILY_WORKERS = 5
DAILY_BUDGET_S = 20
DAILY_LOCK_S = 120
RECENT_TTL_S = 6 * 3600
DEFAULT_UNIT_TTL_S = 3600
# Where ``default_unit`` keeps a project's unit for DEFAULT_UNIT_TTL_S; the
# project list reads the same key (``tracer.services.project_kind``).
DEFAULT_UNIT_CACHE_KEY = "topics-default-unit:{project_id}"
# A topic needs this many sessions in the sample before its rate is trusted.
FIRST_FINDING_MIN = 30
OTHER = "Other"
# Fact outcomes as the API's outcome buckets (CONTRACT §2.2).
OUTCOME_BUCKETS = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "partial": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
# The models refuse this install (Future AGI's managed models with no
# license, a gateway that rejects the key): no retry can help, so the
# preview fails at once and says what to change.
NO_MODEL_CODE = "no_model"
# A grouping split by an attribute none of the units read holds: it would
# make no group but Other, so it can't be created; trying again won't help.
NO_VALUES_CODE = "no_values"
# Why a preview failed, as the setup page shows it. The worker records one of
# these codes, never an error's own text.
FAILURES: dict[str | None, str] = {
    "license": "Topics isn't available to this organization.",
    "project_missing": "This project no longer exists.",
    "embeddings_unavailable": "Topics can't be found right now. Try again shortly.",
    "model_unavailable": "The sessions couldn't be read right now. Try again shortly.",
    "scope_unavailable": "These sessions can't be counted right now. Try again.",
    NO_MODEL_CODE: (
        "The preview needs a model, and this deployment can't reach one. Add "
        "a license in Settings → License, or point Insights at your own models."
    ),
    NO_VALUES_CODE: "No values of this attribute were read in the last 30 days.",
    FAILED_CODE: "The preview couldn't finish. Try again.",
}


def models_refused(config) -> bool:
    """Whether a preview read with a model can never run on this install
    (its managed models with no license key), known without asking Future
    AGI's managed service; False for Basic reading (no config yet, or a
    Basic one), for the deployment's own models and without ee."""
    if config is None or getattr(config, "basic_only", False):
        return False
    if getattr(config, "reading_mode", "") != "model":
        return False
    try:
        from ee.agenthub.insights.llm import setup_refusal
    except ImportError:
        return False
    try:
        return setup_refusal() is not None
    except Exception:  # noqa: BLE001 - the worker finds out instead
        logger.warning("topics_preview_model_check_failed", exc_info=True)
        return False


SHOWN_KEYS = ("lens", "name", "sessions", "outcomes")


def _key(preview_id) -> str:
    return f"topics-setup-preview:{preview_id}"


def _recent_key(project_id, key: str) -> str:
    return f"topics-setup-preview:recent:{project_id}:{key}"


def default_unit_cache_key(project_id) -> str:
    """The cache key of a project's default unit (``default_unit``)."""
    return DEFAULT_UNIT_CACHE_KEY.format(project_id=project_id)


def start(
    *,
    organization_id,
    project_id,
    unit: str = SESSIONS,
    scope_filters=(),
    kind: str = SETUP,
    recent_key: str | None = None,
    sessions_per_month: int | None = None,
    question: str = "",
    environment: str = "",
) -> str:
    """Records a new running preview of the project; returns its id. A
    setup preview fills its units per day on its first read (``daily``); a
    grouping preview never does, and keeps its ``question`` so what it finds
    is noted for New grouping's picks (``found_groupings``). With
    ``recent_key`` the preview is found again by ``recent`` for
    RECENT_TTL_S. ``environment`` is the one its scope was read in ("" for
    every environment; see ``same_environment``)."""
    preview_id = str(uuid.uuid4())
    entry = {
        "status": RUNNING,
        "organization_id": str(organization_id),
        "project_id": str(project_id),
        "unit": unit if unit in (SESSIONS, TRACES) else SESSIONS,
        "scope_filters": [dict(item) for item in scope_filters or [] if item],
        "kind": kind if kind in (SETUP, LENS) else SETUP,
        "population": None,
        "sampled": None,
        "sessions_per_month": sessions_per_month,
        "topics": [],
        "daily": [],
        "daily_state": "pending" if kind == SETUP else "skip",
        "error_code": "",
        "question": str(question or "")[:QUESTION_CHARS],
        "environment": str(environment or "").strip(),
    }
    cache.set(_key(preview_id), entry, TTL_S)
    if recent_key:
        cache.set(_recent_key(project_id, recent_key), preview_id, RECENT_TTL_S)
    return preview_id


# ─── Picks for a new grouping ────────────────────────────────────────────────
# A grouping preview's question is kept at most this long.
QUESTION_CHARS = 500
# What the groupings previewed lately found, per project, is kept this long.
FOUND_TTL_S = 7 * 24 * 3600
# A language read in at least this share of the units (and this many) is a
# group of its own.
LANGUAGE_MIN_SHARE = 0.01
LANGUAGE_MIN_UNITS = 3
LANGUAGES_TTL_S = 600
# Where a pick's groups were found: the units' own readings, or a preview.
READINGS = "readings"
PREVIEWED = "preview"


def _found_key(project_id) -> str:
    return f"topics-setup-preview:found:{project_id}"


def question_key(question) -> str:
    """A grouping's question as picks are matched by it: single spaces, no
    closing question mark, any case."""
    return " ".join(str(question or "").split()).rstrip("?").strip().casefold()


def _note_found(entry: dict) -> None:
    """Keeps how many groups a finished grouping preview found (Other left
    out), under its question, for New grouping's picks."""
    question = question_key(entry.get("question"))
    if entry.get("kind") != LENS or not question:
        return
    groups = sum(
        1
        for topic in entry.get("topics") or []
        if str(topic.get("name") or "").strip().casefold() != OTHER.casefold()
    )
    key = _found_key(entry.get("project_id"))
    try:
        found = cache.get(key) or {}
        found[question] = {"groups": groups, "at": _now().isoformat()}
        cache.set(key, found, FOUND_TTL_S)
    except Exception:  # noqa: BLE001 - only the pick's count is lost
        logger.warning("topics_grouping_found_unkept", exc_info=True)


def _languages(project, unit: str, window) -> int:
    """How many languages the units in ``window`` were read in, each with at
    least LANGUAGE_MIN_SHARE of the units that have one (and
    LANGUAGE_MIN_UNITS); one grouped read, kept LANGUAGES_TTL_S per project,
    unit and day."""
    from django.db.models import Count

    from tracer.services.topics import store

    key = f"topics-setup-preview:languages:{project.id}:{unit}:{window[1]:%Y-%m-%d}"
    kept = cache.get(key)
    if isinstance(kept, int):
        return kept
    rows = (
        store.facts(project, unit=unit, window=window)
        .exclude(language="")
        .order_by()
        .values("language")
        .annotate(n=Count("id"))
    )
    counts = [int(row["n"]) for row in rows]
    least = max(LANGUAGE_MIN_UNITS, LANGUAGE_MIN_SHARE * sum(counts))
    languages = sum(1 for n in counts if n >= least)
    cache.set(key, languages, LANGUAGES_TTL_S)
    return languages


def found_groupings(project, unit: str, window) -> list[dict]:
    """New grouping's picks found in the project's own data, each with how
    many groups it makes, ``[{key, question, groups, source}]``:

    - ``language``: the languages users wrote in, from the readings of the
      units in ``window`` (one with at least 1% of the units that have a
      language, and 3 of them, is a group); none when no unit has one;
    - each grouping previewed in the last week, by its question, with the
      groups its sample found."""
    picks: list[dict] = []
    languages = _languages(project, unit, window)
    if languages:
        picks.append(
            {
                "key": "language",
                "question": "",
                "groups": languages,
                "source": READINGS,
            }
        )
    found = cache.get(_found_key(project.id)) or {}
    for question, item in sorted(found.items()):
        picks.append(
            {
                "key": "",
                "question": question,
                "groups": int((item or {}).get("groups") or 0),
                "source": PREVIEWED,
            }
        )
    return picks


def recent(project_id, key: str) -> str | None:
    """The id of a preview of the same project and ``key`` started in the
    last RECENT_TTL_S, while it runs or once done; a failed or expired one
    is not reused."""
    preview_id = cache.get(_recent_key(project_id, key))
    if not preview_id:
        return None
    entry = get(preview_id)
    if entry is None or entry.get("status") not in (RUNNING, DONE):
        return None
    return str(preview_id)


def same_environment(entry: dict, config) -> bool:
    """Whether a preview was read in the config's saved environment; an
    entry without one, and a missing config, mean every environment."""
    kept = str(entry.get("environment") or "").strip()
    saved = str(getattr(config, "environment", "") or "").strip()
    return kept == saved


def scope_key(scope, unit: str, reading=None) -> str:
    """What makes two setup previews the same: their scope and unit and, when
    a model reads them, how it does (``reading``)."""
    same = {"scope": scope or [], "unit": unit}
    if reading:
        same["reading"] = reading
    text = json.dumps(same, sort_keys=True, default=str)
    return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()


# ─── Units ───────────────────────────────────────────────────────────────────
def _is_simulator(project) -> bool:
    return str(getattr(project, "source", "") or "") == "simulator"


def _window_filter(start: datetime, end: datetime) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


def _now() -> datetime:
    from django.utils import timezone

    return timezone.now()


def default_unit(project) -> str:
    """The unit Topics reads for a project that never chose one (CONTRACT
    C2): traces for a voice (simulator) project or one with no sessions in
    the last 30 days, else sessions. Cached for an hour; a GET never writes
    the database."""
    if _is_simulator(project):
        return TRACES
    cache_key = default_unit_cache_key(project.id)
    cached = cache.get(cache_key)
    if cached in (SESSIONS, TRACES):
        return cast(str, cached)
    from tracer.services import instant_eval_rows as rows

    end = _now()
    try:
        population = rows.count_population(
            str(project.id),
            SESSIONS,
            [_window_filter(end - timedelta(days=DAILY_DAYS), end)],
        )
        unit = TRACES if int(population.count or 0) == 0 else SESSIONS
    except rows.PopulationUnavailable:
        unit = SESSIONS
    except Exception:
        logger.exception("topics_default_unit_unread", project_id=str(project.id))
        return SESSIONS
    cache.set(cache_key, unit, DEFAULT_UNIT_TTL_S)
    return unit


def unit_for(project) -> str:
    """The unit Topics reads for the project: its saved one (a simulator
    project always reads traces), else ``default_unit``."""
    if _is_simulator(project):
        return TRACES
    from tracer.models.topics import TopicConfig

    config = TopicConfig.no_workspace_objects.filter(project_id=project.id).first()
    unit = getattr(config, "unit", None) if config is not None else None
    if unit in (SESSIONS, TRACES):
        return cast(str, unit)
    return default_unit(project)


def unit_for_id(project_id) -> str:
    """``unit_for`` by project id, for callers without a request. An id that
    is not a project's reads sessions."""
    from tracer.models.project import Project

    try:
        uuid.UUID(str(project_id))
    except ValueError:
        return SESSIONS
    project = Project.no_workspace_objects.filter(id=project_id).first()
    if project is None:
        return SESSIONS
    return unit_for(project)


def unit_label(project, unit: str) -> dict:
    """The words for one and many units (CONTRACT C2)."""
    if unit == SESSIONS:
        return {"one": "session", "many": "sessions"}
    if _is_simulator(project):
        return {"one": "call", "many": "calls"}
    return {"one": "run", "many": "runs"}


def get(preview_id) -> dict | None:
    entry = cache.get(_key(preview_id))
    return entry if isinstance(entry, dict) else None


def _topic(topic: dict, lens: str) -> dict:
    """A found topic as the entry keeps it: display fields and session ids."""
    outcomes = topic.get("outcomes") or {}
    return {
        "lens": lens,
        "name": str(topic.get("name") or ""),
        "sessions": int(topic.get("sessions") or 0),
        "outcomes": {str(key): int(count) for key, count in outcomes.items()},
        "session_ids": [str(sid) for sid in topic.get("session_ids") or []],
    }


def _outcomes_judged(topics: list[dict]) -> bool:
    """Whether the sample's readings say how any session ended: one with
    nothing but unclear sessions was read by no model."""
    return any(
        count and str(key) != "unclear"
        for topic in topics
        for key, count in (topic.get("outcomes") or {}).items()
    )


def finish(
    preview_id, found: dict, *, sessions_per_month: int | None, judged: bool = True
) -> None:
    """Records what discovery found (``ee.agenthub.topics.discover``). A
    preview that expired, or already ended, is left as it is. ``judged``
    False, or a sample that says it was (``reading_mode``): it was read
    without a model, which only sees a step that failed, so how its sessions
    ended is not known."""
    entry = get(preview_id)
    if entry is None or entry["status"] != RUNNING:
        return
    topics = []
    for topic in found.get("topics") or []:
        lens = str(topic.get("lens") or "")
        kept = _topic(topic, lens)
        kept["subtopics"] = [_topic(sub, lens) for sub in topic.get("subtopics") or []]
        topics.append(kept)
    if sessions_per_month is None:
        # The month the daily counts found, when they were read first.
        sessions_per_month = entry.get("sessions_per_month")
    entry.update(
        status=DONE,
        population=int(found.get("population") or 0),
        sampled=int(found.get("sampled") or 0),
        sessions_per_month=sessions_per_month,
        topics=topics,
        judged=judged
        and found.get("reading_mode") != "basic"
        and _outcomes_judged(topics),
    )
    cache.set(_key(preview_id), entry, TTL_S)
    _note_found(entry)


def fail(preview_id, code: str) -> None:
    """Ends a running preview with one of the FAILURES codes."""
    entry = get(preview_id)
    if entry is None or entry["status"] != RUNNING:
        return
    entry.update(
        status=FAILED,
        topics=[],
        error_code=code if code in FAILURES else FAILED_CODE,
    )
    cache.set(_key(preview_id), entry, TTL_S)


def shown(entry: dict) -> dict:
    """An entry as the API returns it."""
    error = ""
    failed: dict[str, str] = {}
    if entry["status"] == FAILED:
        error = FAILURES.get(entry.get("error_code"), FAILURES[FAILED_CODE])
        # Why, as a code ("no_model": trying again won't help).
        code = entry.get("error_code")
        failed["error_code"] = str(code) if code in FAILURES else FAILED_CODE
    return {
        "status": entry["status"],
        "population": entry.get("population"),
        "sampled": entry.get("sampled"),
        "topics": [
            {key: topic[key] for key in SHOWN_KEYS}
            for topic in entry.get("topics") or []
        ],
        "estimate": {
            "sessions_per_month": entry.get("sessions_per_month"),
            "credits_per_month": None,
        },
        "error": error,
        **failed,
    }


# ─── Units per day (F240 step 1) ─────────────────────────────────────────────
def _is_date_item(item: dict) -> bool:
    """Whether ``item`` bounds the dates, read as the list queries read it
    (the same rule as ``ee.agenthub.topics.discover._is_date_item``)."""
    from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder

    if not BaseQueryBuilder.is_datetime_filter(item):
        return False
    config = item.get("filter_config") or item.get("filterConfig") or {}
    filter_type = config.get("filter_type") or config.get("filterType")
    if filter_type and str(filter_type).lower() not in (
        "date",
        "datetime",
        "timestamp",
    ):
        return False
    return (config.get("filter_op") or config.get("filterOp")) in (
        "between",
        "equals",
        "greater_than",
        "greater_than_or_equal",
        "less_than",
        "less_than_or_equal",
    )


def daily_population(
    project_id, unit: str, scope_filters, *, days: int = DAILY_DAYS, end=None
) -> list[dict]:
    """``[{date, sessions}]``, oldest first: how many units of the scope each
    UTC day of the last ``days`` days holds, one bounded count per day. The
    scope's own dates are replaced by the day. Returns [] when any day can't
    be counted within DAILY_BUDGET_S."""
    from django.db import close_old_connections

    from tracer.services import instant_eval_rows as rows

    end = end or _now()
    today = end.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    first = today - timedelta(days=days - 1)
    scope = [
        dict(item) for item in scope_filters or [] if item and not _is_date_item(item)
    ]
    day_starts = [first + timedelta(days=i) for i in range(days)]

    def one(day: datetime) -> int:
        try:
            filters = [*scope, _window_filter(day, day + timedelta(days=1))]
            return int(rows.count_population(str(project_id), unit, filters).count or 0)
        finally:
            close_old_connections()

    pool = ThreadPoolExecutor(max_workers=DAILY_WORKERS)
    try:
        futures = [pool.submit(one, day) for day in day_starts]
        _finished, pending = wait(futures, timeout=DAILY_BUDGET_S)
        if pending:
            logger.warning("topics_daily_population_slow", project_id=str(project_id))
            return []
        counts = [future.result() for future in futures]
    except rows.PopulationUnavailable:
        return []
    except Exception:
        logger.exception("topics_daily_population_unread", project_id=str(project_id))
        return []
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return [
        {"date": day.date().isoformat(), "sessions": count}
        for day, count in zip(day_starts, counts, strict=True)
    ]


def ensure_daily(preview_id) -> dict | None:
    """The entry, with its units per day filled on the first read of a setup
    preview (once, under a lock). A fill that fails stays [] and is not
    tried again."""
    entry = get(preview_id)
    if (
        entry is None
        or entry.get("kind", SETUP) != SETUP
        or entry.get("daily_state") != "pending"
    ):
        return entry
    if not cache.add(f"{_key(preview_id)}:daily-lock", 1, DAILY_LOCK_S):
        return entry
    try:
        daily = daily_population(
            entry["project_id"],
            entry.get("unit") or SESSIONS,
            entry.get("scope_filters") or [],
        )
    except Exception:
        logger.exception("topics_daily_fill_failed", preview_id=str(preview_id))
        daily = []
    # Read again: the workflow may have finished meanwhile, and only the
    # daily keys are this read's to write.
    fresh = get(preview_id)
    if fresh is None:
        return entry
    fresh["daily"] = daily
    fresh["daily_state"] = "done" if daily else "failed"
    if fresh.get("sessions_per_month") is None and daily:
        fresh["sessions_per_month"] = sum(day["sessions"] for day in daily)
    cache.set(_key(preview_id), fresh, TTL_S)
    return fresh


# ─── What the setup page shows (E04 V2) ──────────────────────────────────────
def outcome_buckets(outcomes) -> dict[str, int]:
    """Fact outcomes summed into the API's buckets; empty buckets left out."""
    buckets: dict[str, int] = {}
    for key, count in (outcomes or {}).items():
        bucket = OUTCOME_BUCKETS.get(str(key))
        if bucket is None or not count:
            continue
        buckets[bucket] = buckets.get(bucket, 0) + int(count)
    return buckets


def _ended_badly(topic: dict) -> int:
    buckets = outcome_buckets(topic.get("outcomes"))
    return buckets.get("unresolved", 0) + buckets.get("escalated", 0)


def is_judged(entry: dict) -> bool:
    """Whether the preview says how its sessions ended. An entry kept before
    it did is read from its outcomes."""
    known = entry.get("judged")
    if known is None:
        return _outcomes_judged(entry.get("topics") or [])
    return bool(known)


def first_finding(entry: dict) -> dict | None:
    """The first thing Topics would flag: the "What users want" topic that
    ends badly most often, among those with FIRST_FINDING_MIN or more
    sessions in the sample (any size when none has that many). None when how
    they ended was not judged."""
    if entry.get("kind", SETUP) != SETUP or not is_judged(entry):
        return None
    topics = [
        topic
        for topic in entry.get("topics") or []
        if topic.get("lens") == "want"
        and topic.get("name") != OTHER
        and int(topic.get("sessions") or 0) > 0
    ]
    if not topics:
        return None
    big = [t for t in topics if int(t["sessions"]) >= FIRST_FINDING_MIN] or topics
    pick = max(
        big,
        key=lambda t: (_ended_badly(t), int(t["sessions"]), str(t["name"]).casefold()),
    )
    sessions = int(pick["sessions"])
    resolved = outcome_buckets(pick.get("outcomes")).get("resolved", 0)
    sampled = int(entry.get("sampled") or 0) or sum(int(t["sessions"]) for t in topics)
    return {
        "lens": "want",
        "name": str(pick["name"]),
        "sessions": sessions,
        "share": sessions / sampled if sampled else 0.0,
        "text": f"{pick['name']} · {round(100 * resolved / sessions)}% resolved",
    }


def credits_for(units, organization, reading_model: str) -> float | None:
    """AI credits to read ``units`` units on ``reading_model``; None when
    nothing is billed here (self-hosted, OSS, or no price)."""
    if units is None or organization is None:
        return None
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return None
    try:
        if not billing.applies(organization):
            return None
        price = billing.price_per_1k(reading_model, organization.pk)
    except Exception:
        logger.exception("topics_price_unread")
        return None
    if price is None:
        return None
    return float(math.ceil(float(price) * float(units) / 1000))


def estimate(entry: dict, *, organization, reading_model: str, coverage_rate) -> dict:
    """How many units a month the scope holds, and what sorting them costs:
    the last 30 days once (capped at BACKFILL_MAX_UNITS), then a week."""
    spm = entry.get("sessions_per_month")
    daily = entry.get("daily") or []
    if daily:
        week = sum(int(day.get("sessions") or 0) for day in daily[-7:])
    elif spm is not None:
        week = round(spm * 7 / 30)
    else:
        week = None
    rate = 1.0 if coverage_rate is None else max(0.0, min(1.0, float(coverage_rate)))
    per_day = getattr(settings, "TOPICS_MAX_UNITS_PER_DAY", 20000) or 20000
    credits_30_days = (
        credits_for(min(spm * rate, BACKFILL_MAX_UNITS), organization, reading_model)
        if spm is not None
        else None
    )
    credits_per_week = (
        credits_for(min(week * rate, 7 * per_day), organization, reading_model)
        if week is not None
        else None
    )
    return {
        "sessions_per_month": spm,
        "credits_per_month": credits_30_days,
        "credits_per_week": credits_per_week,
        "credits_30_days": credits_30_days,
    }


def shown_v2(
    entry: dict, *, organization, reading_model: str = "fast", coverage_rate=1.0
) -> dict:
    """An entry as E04 returns it: ``shown`` plus the outcome buckets, the
    units per day, the first finding and the credit estimate."""
    result = shown(entry)
    result["topics"] = [
        {**topic, "outcomes": outcome_buckets(topic.get("outcomes"))}
        for topic in result["topics"]
    ]
    result.update(
        kind=entry.get("kind") or SETUP,
        daily=list(entry.get("daily") or []),
        judged=is_judged(entry),
        first_finding=first_finding(entry),
        estimate=estimate(
            entry,
            organization=organization,
            reading_model=reading_model,
            coverage_rate=coverage_rate,
        ),
    )
    return result

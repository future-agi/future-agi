"""Which units the live drain reads next (CONTRACT §2.2.13).

Every 90 seconds the sweep asks, per live project: which units finished
(quiet for ``readiness_s``) since the last sweep and have no reading yet, and
which came back with new activity after their reading (read again at most
``max_rereads`` times). Units are taken in the list's own hash order, so a
project sorting a share of its traffic (``coverage_rate``) always reads the
same share, and at most ``TOPICS_MAX_UNITS_PER_DAY`` a day (CONTRACT C1).
Units older than MAX_BACKLOG are left out, in a project with more than it may
read a day and after a long pause: its topics follow what happens now.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

import structlog
from django.conf import settings
from django.core.cache import cache

logger = structlog.get_logger(__name__)

# Each page reads the whole window in ClickHouse, so pages are few and large.
PAGE = 10_000
# How far one scan pages on, past units already read.
MAX_SCAN_PAGES = 50
# Units older than this are not waited for: a window that only grows would hold
# more units already read than a scan can pass.
MAX_BACKLOG = timedelta(days=2)
# How long a unit without text is left out: longer than MAX_BACKLOG.
NO_TEXT_S = 3 * 24 * 3600
DEFAULT_LOOKBACK = timedelta(hours=1)
DEFAULT_MAX_UNITS_PER_DAY = 20000
HASH_SPACE = 2**64
# The span attribute an environment is read from (OpenTelemetry's name).
ENVIRONMENT_ATTRIBUTE = "deployment.environment"
_DATE_TYPES = ("date", "datetime", "timestamp")


def max_units_per_day() -> int:
    value = getattr(settings, "TOPICS_MAX_UNITS_PER_DAY", DEFAULT_MAX_UNITS_PER_DAY)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_MAX_UNITS_PER_DAY


def environment_scope(environment) -> list[dict]:
    """The list filter for one environment (``deployment.environment`` on
    the spans), in the Observe wire format; none for every environment."""
    value = str(environment or "").strip()
    if not value:
        return []
    return [
        {
            "column_id": ENVIRONMENT_ATTRIBUTE,
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": value,
                "col_type": "SPAN_ATTRIBUTE",
            },
        }
    ]


def read_scope(config, scope: list | None = None) -> list[dict]:
    """The filters of the units Topics reads: ``scope`` (the config's own
    scope when none is given), then the config's environment. Without a
    config, ``scope`` as it is."""
    if scope is None:
        scope = getattr(config, "scope_filters", None)
    items = list(scope or [])
    if config is None:
        return items
    return [*items, *environment_scope(getattr(config, "environment", ""))]


def _is_date_item(item) -> bool:
    """Whether a filter bounds the dates, read as the list queries read it."""
    from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder

    if not isinstance(item, dict) or not BaseQueryBuilder.is_datetime_filter(item):
        return False
    config = item.get("filter_config") or item.get("filterConfig") or {}
    kind = config.get("filter_type") or config.get("filterType")
    return not kind or str(kind).lower() in _DATE_TYPES


def window_filter(lo: datetime, hi: datetime) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [lo.isoformat(), hi.isoformat()],
        },
    }


def sweep_filters(config, lo: datetime, hi: datetime) -> list[dict]:
    """The config's scope without its own dates, its environment, and the
    sweep window."""
    scope = [
        dict(item) for item in read_scope(config) if item and not _is_date_item(item)
    ]
    return [*scope, window_filter(lo, hi)]


def _kept_below(coverage_rate) -> int | None:
    """The hash under which a unit is in the sorted share; None for all."""
    try:
        rate = float(coverage_rate)
    except (TypeError, ValueError):
        return None
    if rate >= 1:
        return None
    return int(max(0.0, rate) * HASH_SPACE)


def _day_start(now: datetime) -> datetime:
    return datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)


def read_today(config, now: datetime) -> int:
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact._base_manager.filter(
        project_id=config.project_id, deleted=False, read_at__gte=_day_start(now)
    ).count()


def _no_text_key(project_id, unit_id) -> str:
    return f"topics-no-text:{project_id}:{unit_id}"


def note_no_text(project_id, unit_id, last_seen: datetime) -> None:
    """Remembers that a unit had no text to read up to ``last_seen``. It gets
    no reading, so a window that stays open would offer it on every pass."""
    try:
        cache.set(
            _no_text_key(project_id, unit_id), last_seen.timestamp(), timeout=NO_TEXT_S
        )
    except Exception:  # noqa: BLE001 - without the note it is offered again
        logger.warning("topics_sweep_no_text_unnoted")


def _without_text(project_id, unit_ids, since: datetime) -> set[str]:
    """Of these units, the ones noted without text after ``since``."""
    keys = {_no_text_key(project_id, unit_id): unit_id for unit_id in unit_ids}
    if not keys:
        return set()
    try:
        noted = cache.get_many(list(keys))
    except Exception:  # noqa: BLE001 - without the notes they are offered again
        logger.warning("topics_sweep_no_text_unread")
        return set()
    return {keys[key] for key, seen in noted.items() if seen > since.timestamp()}


def scan(config, now: datetime, limit: int = 2000) -> tuple[list[str], bool]:
    """``(unit ids, complete)``: the units the drain reads next (see
    ``candidates``), and whether the whole sweep window was scanned. A scan
    cut short (the limit, the day's allowance, the page cap, or a scope the
    list can't read) is not complete: the watermark must then stay, so the
    rest of the window is read on a later pass. Paging goes on until the
    limit is picked, also past pages of units already read with a few new
    ones among them: new units arrive on every page, so a scan that stopped
    early would never get to the rest."""
    from tracer.services import instant_eval_rows as rows
    from tracer.services.topics import session_source, store

    lo = config.last_swept_at or config.enabled_at or (now - DEFAULT_LOOKBACK)
    lo = max(lo, now - MAX_BACKLOG)
    hi = now - timedelta(seconds=int(config.readiness_s or 0))
    if hi <= lo:
        return [], True
    allowance = min(int(limit), max_units_per_day() - read_today(config, now))
    if allowance <= 0:
        return [], False
    unit = getattr(config, "unit", None) or store.SESSIONS
    filters = sweep_filters(config, lo, hi)
    below = _kept_below(config.coverage_rate)
    max_rereads = int(getattr(config, "max_rereads", 2) or 0)
    picked: list[str] = []
    after = None
    # MAX_BACKLOG spans three days' allowances of units already read at most.
    for _ in range(max(MAX_SCAN_PAGES, 3 * max_units_per_day() // PAGE + 2)):
        try:
            page = session_source.pick_rows(
                str(config.project_id), unit, filters, n=PAGE, after=after
            )
        except rows.PopulationUnavailable:
            logger.warning(
                "topics_sweep_scope_unreadable", project_id=str(config.project_id)
            )
            return picked, False
        if not page:
            return picked, True
        passed = False
        batch = []
        for unit_id, hashed in page:
            if below is not None and int(hashed) >= below:
                passed = True
                break
            batch.append(store.canonical_unit_id(unit_id))
        read = {}
        if batch:
            read = {
                fact_unit: (last_seen, reads)
                for fact_unit, last_seen, reads in store.facts(
                    config.project_id, unit=unit, unit_ids=set(batch)
                ).values_list("unit_id", "last_seen_at", "reads")
            }
        no_text = _without_text(
            config.project_id, [uid for uid in batch if uid not in read], lo
        )
        for index, unit_id in enumerate(batch):
            if unit_id in no_text:
                continue
            if unit_id in read:
                last_seen, reads = read[unit_id]
                if (last_seen and last_seen > lo) or int(reads or 0) >= max_rereads:
                    continue
            picked.append(unit_id)
            if len(picked) >= allowance:
                rest_of_page = index + 1 < len(batch) or not (
                    passed or len(page) < PAGE
                )
                return picked, not rest_of_page
        if passed or len(page) < PAGE:
            return picked, True
        after = int(page[-1][1])
    return picked, False


def candidates(config, now: datetime, limit: int = 2000) -> list[str]:
    """Unit ids for the drain: units with activity in the sweep window (from
    the last sweep to ``now - readiness_s``) in the project's scope and
    environment, within the coverage share, minus units already read, or found
    without text, after the window opened or read ``max_rereads`` times, cut
    to the day's allowance. Hash order."""
    return scan(config, now, limit)[0]


def advance_watermark(config, to: datetime) -> bool:
    """Records that units up to ``to`` were swept."""
    from django.db.models import Q

    from tracer.models.topics import TopicConfig

    updated = TopicConfig._base_manager.filter(
        Q(last_swept_at__isnull=True) | Q(last_swept_at__lt=to),
        pk=config.pk,
        deleted=False,
    ).update(last_swept_at=to)
    if updated:
        config.last_swept_at = to
    return bool(updated)

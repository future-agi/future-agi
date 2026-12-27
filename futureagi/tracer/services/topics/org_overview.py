"""The All projects page (E21): every Observe project the caller can see,
side by side, with what Topics found in each.

Per project: its units in the window (and before it), the last 7 days, how
its conversations ended, its resolution rate and change, the one thing worth
a look, and its new topics. Across projects: the topics that show up in more
than one (same name, case and spaces aside) and the topics whose resolution
rate moved most.

Everything is read through the Topics store and the overview's analytics,
recomputed on the units the filters keep. At most 50 live projects are read
(the busiest); the rest are listed without numbers. An answer is kept for
five minutes.

While a project's nightly run is under way (``night``) its own row stays as it
was: the reads it is made of are kept until the run ends
(``analytics.shared_read``). The page is built as ever, so every other
project's row, and what a person sets for any of them, follows as on any other
day.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import structlog
from django.core.cache import cache
from django.db.models import Count, Q

from tracer.services.topics import freshness, night, pg_memory, scope

logger = structlog.get_logger(__name__)

MAX_LIVE_PROJECTS = 50
# What a read answers (``overview``): the whole page, or its counts first.
ALL = "all"
COUNTS = "counts"
COUNTS_PREFIX = "counts:"
# How many projects' rows are read at once (each reads its parts at once).
PROJECT_WORKERS = 3
CACHE_SECONDS = 300
# The sweep's read ahead (``warm``): kept past the next warm, about every 5
# minutes (for WARM_TTL_S, or what ``freshness.life`` leaves of it, and as
# the page's last build after that); the project sets read in the last
# SEEN_DAYS, at most SEEN_MAX; the next hour read too this close to it.
WARM_TTL_S = 900
SEEN_PREFIX = "topics-org-seen:v1"
SEEN_DAYS = 7
SEEN_MAX = 20
WARM_NEXT_HOUR = timedelta(minutes=10)
# Filters applied on All projects lately are read ahead too, after the
# unfiltered pages (``warm``): at most FILTERED_MAX per organization, applied
# in the last FILTERED_HOURS over the page's own window, and only while the
# warm has read for less than FILTERED_BUDGET_S (each is a cold read of
# several seconds).
FILTERED_PREFIX = "topics-org-filtered:v1"
FILTERED_MAX = 3
FILTERED_HOURS = 1
FILTERED_BUDGET_S = 60
SHARED_GROUPS = 6
# Two projects' topics are one need when their centroids (one embedding
# model) are at least this alike; each project's largest topics per lens
# are compared.
SHARED_MIN_SIM = 0.8
SHARED_PER_PROJECT = 25
MOVERS = 5
DAYS = 7
SPARKLINE_DAYS = 14
MEASURE_ID = "resolution_rate"
MEASURE_LABEL = "Resolution rate"
WANT = "want"
SHORT = "short"
LENS_NAMES = {WANT: "What users want", SHORT: "Where AI falls short"}
OUTCOME_BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
# Fact outcomes as the API's buckets (CONTRACT §2.2).
BUCKET_OF = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
OTHER_NAME = "other"
# A mover moved at least a point, on at least this many units (the design's
# floor); a smaller change is noise, a smaller topic too thin to rank.
MOVER_MIN_UNITS = 300
MOVER_MIN_DELTA = 0.01
LIVE_STATUSES = ("live", "paused_credits")
BACKFILLING = "backfilling"
DEFAULT_LENSES = ("want", "short", "feel")


# ─── Small helpers ───────────────────────────────────────────────────────────
def unit_label_for(project, config) -> dict:
    """The words for one and many units (CONTRACT C2): sessions, calls on a
    voice project, runs on any other trace project."""
    unit = getattr(config, "unit", None) or "sessions"
    if unit == "sessions":
        return {"one": "session", "many": "sessions"}
    if str(getattr(project, "source", "") or "") == "simulator":
        return {"one": "call", "many": "calls"}
    return {"one": "run", "many": "runs"}


def measure_label_for(units: dict | None) -> str:
    """The resolution rate in the project's own words, as its Topics names
    it: "Task completed" on runs, "Call resolved" on calls."""
    try:
        from tracer.services.topics.measures import UNIT_WORDS
    except ImportError:
        return MEASURE_LABEL
    words = UNIT_WORDS.get(str((units or {}).get("one") or "")) or {}
    return str((words.get(MEASURE_ID) or {}).get("label") or MEASURE_LABEL)


def empty() -> dict:
    return {
        "projects": [],
        "total": {"sessions": 0, "matched_sessions": 0},
        "shared_topics": [],
        "movers": [],
    }


def _modules():
    """The overview's analytics, or None in a build without them."""
    try:
        from tracer.services.topics import analytics, changes, measures, stats
    except ImportError:
        return None
    return SimpleNamespace(
        analytics=analytics, changes=changes, measures=measures, stats=stats
    )


def _store():
    try:
        from tracer.services.topics import store
    except ImportError:
        return None
    return store


def _accepts(func, name: str) -> bool:
    """Whether ``func`` takes the keyword ``name``."""
    try:
        return name in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


def _as_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _status(config) -> str:
    return getattr(config, "status", None) or "off"


def _unit(config) -> str:
    return getattr(config, "unit", None) or "sessions"


def _lens_enabled(config, lens_id: str) -> bool:
    """Whether the project sorts by ``lens_id``: its saved lenses (a bare id
    or an entry not turned off), else the built-in ones."""
    lenses = (getattr(config, "lenses", None) or []) or list(DEFAULT_LENSES)
    for lens in lenses:
        if isinstance(lens, str) and lens == lens_id:
            return True
        if isinstance(lens, dict) and str(lens.get("id")) == lens_id:
            return lens.get("enabled", True) is not False
    return False


def _outcomes(facts) -> dict:
    counts = dict.fromkeys(OUTCOME_BUCKETS, 0)
    for row in facts.order_by().values("outcome").annotate(n=Count("pk")):
        counts[BUCKET_OF.get(row["outcome"], "unclear")] += int(row["n"])
    return counts


def _totals_outcomes(totals: dict | None, units: int) -> dict | None:
    """The outcome buckets off a window's totals (``analytics.window_totals``
    keeps them for a rate read off the outcomes, as Resolution rate is),
    when they account for every one of its ``units``; else None, and they
    are counted by themselves (``_outcomes``). Under a filter each count
    narrows to the filtered units, so one read fewer is one fewer pass
    over them."""
    counts = (totals or {}).get("counts") or {}
    keys = [f"o_{bucket}" for bucket in OUTCOME_BUCKETS]
    if not all(key in counts for key in keys):
        return None
    found = {bucket: int(counts[f"o_{bucket}"] or 0) for bucket in OUTCOME_BUCKETS}
    return found if sum(found.values()) == units else None


def _totals_days(totals: dict | None) -> list[int] | None:
    """The row's bars off the window's totals: the units in each of the DAYS
    whole days ending at the window's end, which ``analytics.window_totals``
    counts in its one pass (``"days"``) as ``_daily`` would. None when the
    totals don't carry them (a copy kept before they did): ``_daily`` reads
    them then."""
    days = (totals or {}).get("days")
    if not isinstance(days, list) or len(days) != DAYS:
        return None
    return [int(day or 0) for day in days]


def _row_outcomes(row: dict) -> dict:
    raw = row.get("outcomes") or {}
    return {bucket: int(raw.get(bucket) or 0) for bucket in OUTCOME_BUCKETS}


def _daily(facts, end: datetime) -> list[int]:
    """Units in each of the 7 whole 24-hour spans ending at ``end``,
    zero-filled: the same rolling week the count reads, so the bars add up
    to it and the last bar is a full day, not the few hours of today."""
    start = end - timedelta(days=DAYS)
    spans = [
        (start + timedelta(days=index), start + timedelta(days=index + 1))
        for index in range(DAYS)
    ]
    rows = facts.filter(started_at__gte=start, started_at__lt=end).aggregate(
        **{
            f"d{index}": Count(
                "pk", filter=Q(started_at__gte=since, started_at__lt=until)
            )
            for index, (since, until) in enumerate(spans)
        }
    )
    return [int(rows.get(f"d{index}") or 0) for index in range(DAYS)]


def _shifted(window, compare):
    shift = {"prev7": timedelta(days=7), "prev30": timedelta(days=30)}.get(compare)
    if shift is None:
        return None
    return window[0] - shift, window[1] - shift


def _compare_scale(window, previous) -> float:
    """The window's length over its compare window's: what a count of the
    compare window is multiplied by to be set against the window's."""
    if not previous:
        return 1.0
    length = (window[1] - window[0]).total_seconds()
    before = (previous[1] - previous[0]).total_seconds()
    return length / before if before > 0 and before > length else 1.0


def _project_compare(mods, project, window, compare) -> tuple[str, tuple | None]:
    """The compare a project is read with, and its compared window (None for
    compare none). A release belongs to one project: any other project, or a
    release out of range, is compared with the week before."""
    if mods is None:
        if compare.startswith("release:"):
            compare = "prev7"
        return compare, _shifted(window, compare)
    try:
        info = mods.analytics.compare_window(project, window, compare) or {}
    except ValueError:
        compare = "prev7"
        info = mods.analytics.compare_window(project, window, compare) or {}
    start, end = _as_datetime(info.get("start")), _as_datetime(info.get("end"))
    return compare, ((start, end) if start and end and start < end else None)


def _resolution(outcomes: dict, total: int) -> float | None:
    return outcomes["resolved"] / total if total else None


def _cache_key(projects, window, compare, filters, *, shown: bool = False) -> str:
    """Where the page's copy is kept. No lens's data stamp is in it, so what
    the page shows of a new batch or an edit follows once its copy goes;
    sessions a job moved between topics do at once (``analytics.note_moved``).
    ``shown`` is for its last build (``_page``), which is still shown when
    they were moved by a nightly run, while the next is read."""
    moved_stamp = getattr(getattr(_modules(), "analytics", None), "moved_stamp", None)
    raw = json.dumps(
        [
            str(getattr(projects[0], "organization_id", "") or ""),
            sorted(str(project.id) for project in projects),
            # Minute precision: a page's requests within the minute share one read.
            window[0].isoformat()[:16],
            window[1].isoformat()[:16],
            compare,
            sorted(json.dumps(item, sort_keys=True, default=str) for item in filters),
            moved_stamp(projects, shown=shown) if moved_stamp is not None else None,
        ]
    )
    return "topics-org:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _cache_get(key):
    try:
        return cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topics_org_cache_unreadable", exc_info=True)
        return None


def _cache_set(key, value, timeout: int = CACHE_SECONDS) -> None:
    try:
        cache.set(key, value, timeout)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topics_org_cache_unwritable", exc_info=True)


# ─── Read ahead ──────────────────────────────────────────────────────────────
# The page's window ends on the next whole hour (the hub's headlineWindow),
# so one read serves a whole hour. The sweep's warm reads it ahead for each
# set of projects All projects was read for in the last 7 days, every few
# minutes, and keeps it past the next warm: the page never reads it cold.
# A filter applied on it is read ahead the same way for the next hour, so
# only its first apply is read cold.
def _seen_key(organization_id) -> str:
    return f"{SEEN_PREFIX}:{organization_id}"


def _filtered_key(organization_id) -> str:
    return f"{FILTERED_PREFIX}:{organization_id}"


def _page_window(window) -> bool:
    """Whether ``window`` is the page's own: DAYS days to a whole hour (the
    hub's headlineWindow), the window ``hour_windows`` reads ahead."""
    try:
        start, end = window
        hour = end.replace(minute=0, second=0, microsecond=0)
        whole: bool = end - start == timedelta(days=DAYS) and end == hour
        return whole
    except (TypeError, ValueError, AttributeError):
        return False


def note_read(projects, compare: str, filters, window=None) -> None:
    """Remembers which projects All projects was read for, so the sweep can
    read their next hour ahead: without filters (``seen``), and with the
    filters applied over the page's window (``seen_filtered``)."""
    if not projects:
        return
    organization_id = getattr(projects[0], "organization_id", None)
    if organization_id is None:
        return
    ids = sorted(str(project.id) for project in projects)
    if filters:
        if _page_window(window):
            _note_filtered(organization_id, ids, compare, list(filters))
        return
    digest = hashlib.sha1("\n".join(ids).encode(), usedforsecurity=False).hexdigest()
    now = datetime.now(UTC)
    try:
        found = cache.get(_seen_key(organization_id)) or {}
        kept = {
            key: entry
            for key, entry in found.items()
            if isinstance(entry, dict)
            and now - _parsed(entry.get("at")) < timedelta(days=SEEN_DAYS)
        }
        kept[digest] = {"ids": ids, "compare": compare, "at": now.isoformat()}
        newest = sorted(kept.items(), key=lambda item: item[1]["at"])[-SEEN_MAX:]
        cache.set(_seen_key(organization_id), dict(newest), SEEN_DAYS * 86400)
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_org_seen_unwritable", exc_info=True)


def _filters_digest(ids: list[str], compare: str, filters: list) -> str:
    raw = json.dumps(
        [
            ids,
            compare,
            sorted(json.dumps(item, sort_keys=True, default=str) for item in filters),
        ]
    )
    return hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()


def _note_filtered(organization_id, ids: list[str], compare: str, filters) -> None:
    """Remembers filters applied on All projects, newest FILTERED_MAX of the
    last FILTERED_HOURS, so the sweep reads them ahead (``warm``)."""
    now = datetime.now(UTC)
    key = _filtered_key(organization_id)
    try:
        found = cache.get(key) or {}
        kept = {
            name: entry
            for name, entry in found.items()
            if isinstance(entry, dict)
            and now - _parsed(entry.get("at")) < timedelta(hours=FILTERED_HOURS)
        }
        kept[_filters_digest(ids, compare, filters)] = {
            "ids": ids,
            "compare": compare,
            "filters": filters,
            "at": now.isoformat(),
        }
        newest = sorted(kept.items(), key=lambda item: item[1]["at"])[-FILTERED_MAX:]
        cache.set(key, dict(newest), FILTERED_HOURS * 3600)
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_org_filtered_unwritable", exc_info=True)


def _forget_filtered(organization_id, entry: dict) -> None:
    """Drops filters the server can't read from the read ahead."""
    key = _filtered_key(organization_id)
    name = _filters_digest(
        list(entry.get("ids") or []),
        str(entry.get("compare") or ""),
        list(entry.get("filters") or []),
    )
    try:
        found = cache.get(key) or {}
        if found.pop(name, None) is not None:
            cache.set(key, found, FILTERED_HOURS * 3600)
    except Exception:  # noqa: BLE001 - it ages out within the hour
        logger.warning("topics_org_filtered_unwritable", exc_info=True)


def seen_filtered(organization_id) -> list[dict]:
    """The filters applied on All projects in the last FILTERED_HOURS (at
    most FILTERED_MAX), newest first."""
    now = datetime.now(UTC)
    try:
        found = cache.get(_filtered_key(organization_id)) or {}
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_org_filtered_unreadable", exc_info=True)
        return []
    entries = [
        entry
        for entry in found.values()
        if isinstance(entry, dict)
        and entry.get("filters")
        and now - _parsed(entry.get("at")) < timedelta(hours=FILTERED_HOURS)
    ]
    entries.sort(key=lambda entry: str(entry.get("at")), reverse=True)
    return entries[:FILTERED_MAX]


def _parsed(value) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def seen(organization_id) -> list[dict]:
    """The project sets All projects was read for in the last 7 days."""
    try:
        found = cache.get(_seen_key(organization_id)) or {}
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_org_seen_unreadable", exc_info=True)
        return []
    return [entry for entry in found.values() if isinstance(entry, dict)]


def hour_windows(now: datetime) -> list[tuple[datetime, datetime]]:
    """The windows the page reads now: the 7 days to the next whole hour,
    and within WARM_NEXT_HOUR of it the following hour's too."""
    hour = now.replace(minute=0, second=0, microsecond=0)
    end = hour + timedelta(hours=1) if now > hour else hour
    windows = [(end - timedelta(days=DAYS), end)]
    if end - now <= WARM_NEXT_HOUR:
        later = end + timedelta(hours=1)
        windows.append((later - timedelta(days=DAYS), later))
    return windows


def _seen_projects(organization_id, entry: dict) -> list | None:
    """The projects ``entry`` was read for, by name; None when one was
    deleted or moved since (that page reads on request)."""
    from tracer.models.project import Project

    ids = [str(pk) for pk in entry.get("ids") or []]
    projects = list(
        Project.no_workspace_objects.filter(
            id__in=ids, organization_id=organization_id, deleted=False
        ).order_by("name")
    )
    return projects if len(projects) == len(ids) else None


def _page(key: str, projects, *, window, compare, filters, keep_for: int) -> tuple:
    """Where the page's last build is kept (None in a build without the
    analytics), and the read that builds the page and keeps its copy under
    ``key`` (``_cache_key``) for ``keep_for``, or less when some of it was
    read a while ago or could not be read (``freshness.life``); not at all
    when its last build holds what this one could not read
    (``analytics.short_of_last``)."""
    analytics = getattr(_modules(), "analytics", None)
    last_key = getattr(analytics, "last_key", None)
    last = None
    if last_key is not None:
        shown = _cache_key(projects, window, compare, filters, shown=True)
        last = last_key("org", "all", {"key": shown})
    short_of_last = getattr(analytics, "short_of_last", None)

    def build() -> tuple[dict, bool]:
        built = _compute(projects, window=window, compare=compare, filters=filters)
        if short_of_last is None or not short_of_last(last):
            _cache_set(key, built, freshness.life(keep_for))
        return built, True

    return last, build


def _read_ahead(projects, *, window, compare, filters) -> None:
    """Reads the page as it is now and keeps it, as the page's copy (past
    the next warm) and as its last build, whatever is kept already."""
    last, build = _page(
        _cache_key(projects, window, compare, filters),
        projects,
        window=window,
        compare=compare,
        filters=filters,
        keep_for=WARM_TTL_S,
    )
    if last is None:
        with freshness.building():
            build()
        return
    _modules().analytics.build_and_keep(last, build)


@pg_memory.parallel_fallback()
def warm(organization_id, now: datetime) -> int:
    """Reads All projects ahead for every project set it was read for
    lately, over the hour's window (``hour_windows``), and keeps each read
    past the next warm; then the filters applied on it lately
    (``seen_filtered``), newest first, while the warm has read for less than
    FILTERED_BUDGET_S. Returns how many were kept."""
    import time

    started = time.monotonic()
    kept = 0
    for entry in seen(organization_id):
        projects = _seen_projects(organization_id, entry)
        if projects is None:
            continue
        compare = str(entry.get("compare") or "prev7")
        for window in hour_windows(now):
            try:
                _read_ahead(projects, window=window, compare=compare, filters=[])
            except Exception:  # noqa: BLE001 - that page reads on request
                logger.warning(
                    "topics_org_warm_failed",
                    organization_id=str(organization_id),
                    exc_info=True,
                )
                continue
            kept += 1
    for entry in seen_filtered(organization_id):
        projects = _seen_projects(organization_id, entry)
        if projects is None:
            continue
        compare = str(entry.get("compare") or "prev7")
        filters = list(entry.get("filters") or [])
        for window in hour_windows(now):
            if time.monotonic() - started >= FILTERED_BUDGET_S:
                return kept
            try:
                _read_ahead(projects, window=window, compare=compare, filters=filters)
            except scope.ScopeUnavailable:
                # The server can't read them: the page answers on request.
                _forget_filtered(organization_id, entry)
                break
            except Exception:  # noqa: BLE001 - that page reads on request
                logger.warning(
                    "topics_org_filtered_warm_failed",
                    organization_id=str(organization_id),
                    exc_info=True,
                )
                continue
            kept += 1
    return kept


def warm_filter_fields(organization_id, now: datetime) -> int:
    """Reads the Filter panel's fields (E22) ahead for every project set All
    projects was read for lately, over the hour's window, under the key the
    view reads (``scope.org_filter_fields_key``): its first read of the hour
    is not a cold read of every span of the week. A copy already kept is
    left as it is, so each window is read once. Returns how many were
    read."""
    from tracer.models.project import Project

    kept = 0
    for entry in seen(organization_id):
        ids = {str(pk) for pk in entry.get("ids") or []}
        # The view's projects: the caller's Observe projects, by name.
        found = [
            str(pk)
            for pk in Project.no_workspace_objects.filter(
                id__in=ids,
                organization_id=organization_id,
                deleted=False,
                trace_type="observe",
            )
            .order_by("name")
            .values_list("id", flat=True)
        ]
        # A project deleted or moved since: the panel reads on request.
        if not found or len(found) != len(ids):
            continue
        project_ids = found[: scope.ORG_FIELDS_MAX_PROJECTS]
        for start, end in hour_windows(now):
            key = scope.org_filter_fields_key(organization_id, project_ids, start, end)
            try:
                if cache.get(key) is not None:
                    continue
                # Read as the panel reads them (one read at a time, and kept
                # for a later read that fails).
                answer = scope.org_filter_fields_read(
                    organization_id, project_ids, (start, end)
                )
                if answer.get("stale"):
                    # Fields of an earlier window: this one was not read.
                    continue
            except Exception:  # noqa: BLE001 - the panel reads on request
                logger.warning(
                    "topics_org_filter_fields_warm_failed",
                    organization_id=str(organization_id),
                    exc_info=True,
                )
                continue
            kept += 1
    return kept


# ─── One project ─────────────────────────────────────────────────────────────
def _blank_row(project, config) -> dict:
    status = _status(config)
    return {
        "project_id": str(project.id),
        "name": project.name,
        "source": str(getattr(project, "source", "") or ""),
        "unit_label": unit_label_for(project, config),
        "status": status,
        "topics_live": status in LIVE_STATUSES,
        "paused": status == "paused_credits",
        "matched": True,
        "sessions": None,
        "sessions_all": None,
        "previous_sessions": None,
        "coverage_rate": getattr(config, "coverage_rate", None),
        "daily": None,
        "outcomes": None,
        "measure": None,
        "worth_a_look": None,
        "new_topics": None,
        "suggested": None,
        "sorting_pct": None,
    }


def _sorting_pct(store, project) -> float | None:
    if store is None:
        return None
    sorting = (store.coverage(project) or {}).get("sorting") or {}
    pct = sorting.get("pct")
    return float(pct) if pct is not None else None


def _worth(card: dict | None, filters: list) -> dict | None:
    if not card or not card.get("title"):
        return None
    kind = str(card.get("kind") or "")
    delta = None
    if kind == "regression" and not filters:
        delta = (card.get("value") or {}).get("delta")
    return {
        "text": card["title"],
        "topic_id": card.get("topic_id"),
        "lens": WANT,
        "kind": kind,
        "tooltip": str(card.get("tooltip") or ""),
        "delta": delta,
    }


def _hero(cards: dict | None) -> dict | None:
    items = list((cards or {}).get("cards") or [])
    hero_id = (cards or {}).get("hero_id")
    return next((card for card in items if card.get("id") == hero_id), None) or (
        items[0] if items else None
    )


def _at_once(mods, calls: dict) -> dict:
    """``{name: fn()}`` for independent reads, at once (the overview's
    ``prefetch``: each in its own thread and connection, one after another
    inside a transaction), every one from the start: a filtered row's six
    reads past the prefetch's usual five left the week before's totals
    waiting for a reader until the others were done, the page's last read.
    The request's and the process's reader limits still hold. A read whose
    thread failed is read again here, so its error is raised as before."""
    out: dict = {}
    prefetch = getattr(getattr(mods, "analytics", None), "prefetch", None)
    if prefetch is not None and len(calls) > 1:

        def keep(name, fn):
            return lambda: out.__setitem__(name, fn())

        wide = {"workers": len(calls)} if _accepts(prefetch, "workers") else {}
        prefetch([keep(name, fn) for name, fn in calls.items()], **wide)
    for name, fn in calls.items():
        if name not in out:
            out[name] = fn()
    return out


def _lens_context(mods, project, config, lens: str) -> dict:
    """What ``topic_rows`` takes beside its request: the project's config,
    and the lens's data stamp, so its grouped reads share the Topics list's
    copies (``analytics.shared_read``) on the same window."""
    analytics = mods.analytics
    context: dict[str, Any] = {"config": config}
    try:
        context["stamp"] = analytics.data_stamp(
            analytics._latest_read(project),
            analytics._taxonomy_version(project, lens),
            analytics.topics_stamp(project, lens),
        )
    except Exception:  # noqa: BLE001 - read without the shared copies
        logger.warning("topics_org_stamp_unread", project_id=str(project.id))
    return context


def _totals_of(mods, project, unit: str, window, matching, stamp) -> Callable | None:
    """The What users want lens's window totals (its units and resolution
    rate, ``analytics.window_totals``), kept under the lens's stamp as the
    Topics list and the cards keep theirs: a project's row, its lists and
    its card read them once. None without the analytics or a stamp."""
    analytics = getattr(mods, "analytics", None)
    if stamp is None or analytics is None or not hasattr(analytics, "window_totals"):
        return None
    measure = analytics.resolved_measure(project, MEASURE_ID, window)
    return lambda: analytics.window_totals(
        project, WANT, unit, window, matching, measure, stamp=stamp
    )


def _totals_counted(mods, project, window) -> bool:
    """Whether the window's totals are sums of hour counts
    (``analytics.totals_counted``) rather than a pass over its units."""
    counted = getattr(getattr(mods, "analytics", None), "totals_counted", None)
    return counted is not None and bool(counted(project, window))


def _all_units_of(mods, project, unit: str, window, stamp, store) -> Callable[[], int]:
    """The window's units before any filter (a filtered row's
    ``sessions_all``), kept under the lens's stamp as its window totals are
    (``analytics.shared_read``): the counts (``COUNTS``) and the full read
    sent beside them count them once and print the same number, as they
    print the same matched units. Without a stamp or the analytics they
    are counted here, in each read."""

    def count() -> int:
        return int(store.facts(project, unit=unit, window=window).count())

    shared = getattr(getattr(mods, "analytics", None), "shared_read", None)
    if stamp is None or shared is None:
        return count
    payload = {"unit": unit, "window": list(window)}
    return lambda: int(
        shared("org_units_all", project, WANT, payload, count, stamp=stamp)
    )


# The 14 days' ids, left to be joined from the two weeks' (``_scopes``).
_JOIN = object()


def _scopes(
    mods,
    project,
    unit: str,
    filters,
    window,
    previous,
    *,
    span_too: bool = True,
    beside: list[Callable] | None = None,
    into: dict | None = None,
) -> tuple:
    """The units ``filters`` keep in the window and in its compare window
    (``previous``; None for no compare), each None when nothing narrows.
    ``span_too`` False (the counts, ``COUNTS``) reads the two alone.

    With filters the two are read at once, beside the SPARKLINE_DAYS the
    topics' series, the hero card and the movers' sparklines read
    (``scope.matching_unit_ids`` keeps each answer, so those reads find
    it): a broad filter's three ClickHouse reads take the longest of them,
    not their sum. When the compare window is the week before and the
    filters' reads tile, the 14 days are the two weeks' ids joined, kept as
    the 14 days' own read would be: two reads, not three, and the rows'
    reads start once the two weeks are in. A ScopeUnavailable from the
    window or its compare window answers the request, read once; the 14
    days' is left to the reads that need them, which leave their series
    out as before.

    ``beside``: reads of the row that no filter narrows, started with these
    into their own copies where readers are left over (the database waits on
    ClickHouse otherwise; ``analytics.beside``). They are waited for only once
    the filters keep their units: refused filters answer at once.
    ``into`` gets the 14 days' ids as ``"span"``, when they were read."""
    project_id = str(project.id)
    if not filters:
        return scope.matching_unit_ids(project_id, unit, filters, window), None
    end = window[1]
    span = (end - timedelta(days=SPARKLINE_DAYS), end)
    out: dict[str, tuple[bool, Any]] = {}

    def keep(name: str, read_window) -> Callable:
        def run() -> None:
            try:
                out[name] = (
                    True,
                    scope.matching_unit_ids(project_id, unit, filters, read_window),
                )
            except Exception as exc:  # noqa: BLE001 - raised below, read once
                out[name] = (False, exc)

        return run

    # The week before and the week are the 14 days (prev7): when the
    # filters' reads tile (``scope.reads_tile``) the 14 days' ids are the
    # two weeks' joined (``scope.joined_unit_ids``), not a third read.
    adjoining = (
        previous is not None and previous[1] == window[0] and previous[0] == span[0]
    )

    def read_span() -> None:
        if adjoining and scope.reads_tile(project_id, unit, filters, span):
            out["span"] = (True, _JOIN)
            return
        keep("span", span)()

    calls = {"now": keep("now", window)}
    if previous is not None:
        calls["before"] = keep("before", previous)
    if span_too:
        calls["span"] = read_span
    analytics = getattr(mods, "analytics", None)
    found: dict[str, Any] = {}
    with getattr(analytics, "beside", nullcontext)() as ahead:
        reads = list(calls.values())
        if beside and ahead is not None:

            def now_and_beside() -> None:
                # The filters' own reads have their readers by now.
                ahead.start(*beside)
                calls["now"]()

            reads[0] = now_and_beside
        prefetch = getattr(analytics, "prefetch", None)
        if prefetch is not None:
            prefetch(reads)
        for name, call in calls.items():
            if name not in out:
                call()
        for name in ("now", "before"):
            if name not in out:
                continue
            done, value = out[name]
            if not done:
                raise value
            found[name] = value
        if ahead is not None:
            # The row's own reads want the database's parallel workers these
            # hold: they start once these are done.
            ahead.wait()
    if not span_too:
        return found["now"], found.get("before")
    if out["span"][1] is _JOIN:
        joined = scope.joined_unit_ids(
            project_id,
            unit,
            filters,
            span,
            [(previous, found["before"]), (window, found["now"])],
        )
        if joined is None:
            # They did not tile after all (an answer kept from before):
            # read the 14 days, as the reads that need them would.
            keep("span", span)()
        else:
            out["span"] = (True, joined)
    if not out["span"][0]:
        logger.warning(
            "topics_org_span_scope_unread",
            project_id=project_id,
            error=str(out["span"][1])[:200],
        )
        freshness.note_unread(out["span"][1])
    elif into is not None:
        into["span"] = out["span"][1]
    return found["now"], found.get("before")


def _series_ahead(
    mods, project, unit: str, filters, window, stamp, spans: dict | None = None
) -> Callable | None:
    """Under filters, a call reading What users want's daily series over the
    SPARKLINE_DAYS, as the hero card reads it and kept as it keeps it
    (``analytics.daily`` under the lens's stamp): read beside the rows, the
    card finds it rather than reading it after them, and the movers'
    sparklines are drawn from it (``_sparklines``). ``spans`` holds the ids
    the filters keep over them where the row has them at hand (``_scopes``).
    None without filters (the card reads it ahead itself) or a stamp."""
    analytics = getattr(mods, "analytics", None)
    if (
        not filters
        or stamp is None
        or analytics is None
        or not hasattr(analytics, "_open_topics")
        or not _accepts(analytics.daily, "_stamp")
    ):
        return None
    end = window[1]
    span = (end - timedelta(days=SPARKLINE_DAYS), end)

    def read() -> None:
        try:
            ids = [
                str(pk)
                for pk in analytics._open_topics(project, WANT).values_list(
                    "id", flat=True
                )
            ]
            if not ids:
                return
            unit_ids = (spans or {}).get("span")
            if unit_ids is None:
                unit_ids = scope.matching_unit_ids(str(project.id), unit, filters, span)
            analytics.daily(
                project,
                WANT,
                ids,
                window=window,
                measure_id=MEASURE_ID,
                unit_ids=unit_ids,
                _stamp=stamp,
            )
        except Exception:  # noqa: BLE001 - only a read ahead: read where needed
            logger.warning("topics_org_series_ahead_unread", project_id=str(project.id))

    return read


# A project's topics that could not be read (the row shows without them).
_UNREAD = object()


def _no_card() -> None:
    """The counts' card read (``COUNTS``): none."""
    return None


def _missed_as(kind: str, project, filters) -> str:
    """What a part of the project's row is remembered as when it could not be
    read (``freshness.mark_missed``): each filter's by itself, as one the
    database has no time for says nothing of the page without it."""
    name = f"{kind}:{project.id}"
    return f"{name}:{_filters_digest([], '', filters)}" if filters else name


def _guarded(project, fn: Callable, filters=None) -> Callable:
    """``fn``, answering _UNREAD (logged) when it fails: one project's topics
    never blank the page, which is then kept only briefly, so they are read
    again soon (``freshness.mark_missed``, until the row's topics are read
    whole, ``_live_row``). Scope errors still answer the request. A query the
    database had no shared memory for was already read again with parallel
    workers off where it failed (``pg_memory.parallel_fallback``, which
    ``overview`` reads under), so a project that still fails is left without
    numbers at once."""

    def run():
        try:
            return fn()
        except scope.ScopeUnavailable:
            raise
        except Exception:  # noqa: BLE001 - never blanks the page
            logger.exception("topics_org_project_unread", project_id=str(project.id))
            freshness.mark_missed(_missed_as("project", project, filters))
            return _UNREAD

    return run


def _topic_reads(
    project,
    config,
    *,
    window,
    compare,
    filters,
    matching,
    previous_ids,
    mods,
    want_context=None,
    totals_of=None,
    before_of=None,
) -> tuple[dict, Callable]:
    """The row's Topics reads (What users want, Where it falls short and the
    hero card) as calls to run beside its counts, and the card's call. The
    card is read beside them too (it shares What users want's grouped
    reads), unless the filters keep no unit at all: then none is read. A
    card read for filters whose units Topics never read is dropped once the
    counts say so. ``want_context`` is What users want's (``_lens_context``)
    when read already; ``totals_of`` (``_totals_of``) gives both lists the
    window's units, and ``before_of`` them and the card the compare window's:
    each would else pass over those the filters keep once more. Both lists,
    and the card's own list, are read without
    the users and the daily series (``_context["lean"]``): neither the row
    nor the card shows them, and the users are a pass over every unit of
    the window (the 14 days' series the card and the sparklines draw is
    read by itself, under filters by ``_series_ahead``)."""
    if mods is None:
        return {}, lambda: None
    # The filters narrow the compared window too: hand over its units, read
    # above, where topic_rows takes them (beyond the contract's signature).
    narrowed: dict[str, Any] = {}
    rows_of = mods.analytics.topic_rows
    if filters and _accepts(rows_of, "filters"):
        narrowed["filters"] = filters
    if previous_ids is not None and _accepts(rows_of, "prev_unit_ids"):
        narrowed["prev_unit_ids"] = previous_ids
    shared = _accepts(rows_of, "_context")

    def units_before() -> int:
        return int(before_of()["matched"])

    def rows(lens: str) -> Callable:
        def read() -> list:
            kwargs = dict(narrowed)
            if shared:
                context = (
                    dict(want_context)
                    if lens == WANT and want_context is not None
                    else _lens_context(mods, project, config, lens)
                )
                if totals_of is not None:
                    context["matched_of"] = lambda: totals_of()["matched"]
                if before_of is not None:
                    context["before_of"] = units_before
                context["lean"] = True
                kwargs["_context"] = context
            return list(
                rows_of(
                    project,
                    lens,
                    window=window,
                    compare=compare,
                    measure_id=MEASURE_ID,
                    unit_ids=matching,
                    **kwargs,
                )
                or []
            )

        return read

    # The card is kept with the row it stands in, so it is of the row's own
    # grouped reads (its stamp), and never the project's last cards from
    # before them.
    cards_of = mods.changes.cards
    same: dict[str, Any] = {}
    if want_context is not None and _accepts(cards_of, "_stamp"):
        same["_stamp"] = want_context.get("stamp")
    if before_of is not None and _accepts(cards_of, "_before_of"):
        same["_before_of"] = units_before

    def card():
        with freshness.fresh():
            found = cards_of(
                project,
                WANT,
                window=window,
                compare=compare,
                measure_id=MEASURE_ID,
                unit_ids=matching,
                filters=filters,
                **same,
            )
        return _hero(found)

    calls: dict[str, Callable] = {"want": _guarded(project, rows(WANT), filters)}
    calls["short"] = (
        _guarded(project, rows(SHORT), filters)
        if _lens_enabled(config, SHORT)
        else list
    )
    card_call = _guarded(project, card, filters)
    if not filters or matching is None or len(matching) > 0:
        calls["card"] = card_call
    return calls, card_call


def _live_row(
    project, config, *, window, compare, filters, store, mods, counts_only=False
) -> tuple[dict, dict]:
    """The row of a live project, and what the cross-project parts need. Its
    reads that need none of the others run at once. ``counts_only`` (the
    page's first answer, ``COUNTS``) reads the row's numbers alone, as the
    full row reads them and under the same keeps, and leaves its topics
    (Worth a look, New topics) None."""
    from tracer.models.topics import TopicReviewItem

    row = _blank_row(project, config)
    unit = _unit(config)
    compare, previous = _project_compare(mods, project, window, compare)
    want_context = (
        _lens_context(mods, project, config, WANT) if mods is not None else None
    )
    stamp = (want_context or {}).get("stamp")
    all_units = _all_units_of(mods, project, unit, window, stamp, store)
    # What a filtered row reads of every unit, whatever the filters keep: the
    # window's units, and which units carry each release the card may name.
    unnarrowed: list[Callable] = []
    if (
        filters
        and stamp is not None
        # Refused at once then: nothing of the row is read.
        and not scope.is_refused(str(project.id), unit, filters, window)
    ):
        unnarrowed.append(all_units)
        warm_releases = getattr(mods.changes, "warm_releases", None)
        if warm_releases is not None and not counts_only:
            unnarrowed.append(lambda: warm_releases(project, WANT, window))
    spans: dict[str, Any] = {}
    matching, previous_ids = _scopes(
        mods,
        project,
        unit,
        filters,
        window,
        previous,
        span_too=not counts_only,
        beside=unnarrowed,
        into=spans,
    )
    facts = store.facts(project, unit=unit, window=window, unit_ids=matching)
    previous_facts = (
        store.facts(project, unit=unit, window=previous, unit_ids=previous_ids)
        if previous is not None
        else None
    )
    totals_of = _totals_of(mods, project, unit, window, matching, stamp)
    # Under filters, the compare window's units, outcomes and rate: one read
    # of its totals (kept as the window's are), not three passes over the
    # filtered units. Without filters, its totals too when the hour counts
    # hold them; else the three counts read the window index alone, faster
    # than the totals' one pass over every field.
    before_of = None
    if previous is not None and (filters or _totals_counted(mods, project, previous)):
        before_of = _totals_of(mods, project, unit, previous, previous_ids, stamp)

    def read_now() -> dict:
        # The units and their resolution rate: from the window totals the
        # lists and the card read too (one pass, kept), else counted here.
        totals = totals_of() if totals_of is not None else None
        sessions = int(totals["matched"]) if totals is not None else facts.count()
        outcomes = _totals_outcomes(totals, sessions)
        days = _totals_days(totals)
        found = {
            "sessions": sessions,
            "sessions_all": sessions if matching is None else all_units(),
            "outcomes": outcomes if outcomes is not None else _outcomes(facts),
            "daily": days if days is not None else _daily(facts, window[1]),
            "value": None,
        }
        if mods is not None and sessions:
            found["value"] = (
                totals["measure"]
                if totals is not None
                else mods.measures.value(MEASURE_ID, facts)
            )
        return found

    def read_before() -> dict:
        found: dict[str, Any] = {
            "sessions": 0,
            "outcomes": dict.fromkeys(OUTCOME_BUCKETS, 0),
            "value": None,
        }
        if previous_facts is None:
            return found
        totals = before_of() if before_of is not None else None
        if totals is not None:
            found["sessions"] = int(totals["matched"])
            outcomes = _totals_outcomes(totals, found["sessions"])
            found["outcomes"] = (
                outcomes if outcomes is not None else _outcomes(previous_facts)
            )
            if mods is not None and found["sessions"]:
                found["value"] = totals["measure"]
            return found
        found["sessions"] = previous_facts.count()
        found["outcomes"] = _outcomes(previous_facts)
        if mods is not None and found["sessions"]:
            found["value"] = mods.measures.value(MEASURE_ID, previous_facts)
        return found

    topic_calls: dict = {}
    card_call: Callable = _no_card
    series: Callable | None = None
    if not counts_only:
        topic_calls, card_call = _topic_reads(
            project,
            config,
            window=window,
            compare=compare,
            filters=filters,
            matching=matching,
            previous_ids=previous_ids,
            mods=mods,
            want_context=want_context,
            totals_of=totals_of,
            before_of=before_of,
        )
        series = _series_ahead(mods, project, unit, filters, window, stamp, spans)
    # The longest first: a reader short of threads starts on the card.
    calls = {**topic_calls, "now": read_now, "before": read_before}
    if series is not None and "card" in topic_calls:
        # Second: the card reads it once its rows are in.
        calls = {"series": series, **calls}
    if "card" in calls:
        calls = {"card": calls.pop("card"), **calls}
    if filters and "want" in calls and "short" in calls:
        # The falls-short list after the other, which the card waits for: at
        # once, their grouped reads and the series asked for more parallel
        # workers than the database has (8 by default), and the one left
        # without, the series, took 7 s where it takes 3.
        first, then = calls.pop("want"), calls.pop("short")
        calls["lists"] = lambda: {"want": first(), "short": then()}
    read = _at_once(mods, calls)
    read.update(read.pop("lists", {}))
    sessions = read["now"]["sessions"]
    sessions_all = read["now"]["sessions_all"]
    outcomes = read["now"]["outcomes"]
    previous_sessions = read["before"]["sessions"]
    previous_outcomes = read["before"]["outcomes"]
    # A compare longer than the window (the 30 days before a week) is set
    # against it at the window's length; the rate keeps its own counts.
    scale = _compare_scale(window, previous)

    if mods is not None:
        value = read["now"]["value"]
        before = read["before"]["value"]
    else:
        value = _resolution(outcomes, sessions)
        before = _resolution(previous_outcomes, previous_sessions)
    delta = value - before if value is not None and before is not None else None
    significant = False
    if mods is not None and delta is not None:
        # A whole project's week is large: a point's move can be real, so
        # the floor is one point, and the test decides.
        significant = bool(
            mods.stats.significant_rate_change(
                outcomes["resolved"],
                sessions,
                previous_outcomes["resolved"],
                previous_sessions,
                min_points=0.01,
            )
        )
    suggested = None
    if not counts_only:
        items = TopicReviewItem._base_manager.filter(
            project_id=project.id, deleted=False, state="open"
        )
        suggested = night.from_before(project, items).count()
    row.update(
        {
            "matched": (not filters) or sessions > 0,
            "sessions": sessions,
            "sessions_all": sessions_all,
            "previous_sessions": (
                round(previous_sessions * scale) if scale != 1 else previous_sessions
            ),
            "daily": read["now"]["daily"],
            "outcomes": outcomes,
            "measure": {
                "id": MEASURE_ID,
                "label": measure_label_for(row["unit_label"]),
                "value": value,
                "previous": before,
                "delta": delta,
                "significant": significant,
            },
            # The counts leave the topics to the full read.
            "new_topics": None if counts_only else 0,
            "suggested": suggested,
        }
    )
    extra: dict[str, Any] = {
        "want": [],
        "short": [],
        "matching": matching,
        "unit": unit,
    }
    if mods is None or counts_only:
        return row, extra
    want, short = read["want"], read["short"]
    if want is _UNREAD or short is _UNREAD:
        return row, extra
    if filters and sessions == 0:
        # Filters that keep no unit: no card (one read beside is dropped).
        card = None
    elif "card" in read:
        card = read["card"]
    else:
        card = card_call()
    if card is _UNREAD:
        return row, extra
    # All of them were read, not one beside another that always fails.
    freshness.not_missed(_missed_as("project", project, filters))
    row["new_topics"] = sum(
        1 for topic in [*want, *short] if "new" in (topic.get("chips") or [])
    )
    row["worth_a_look"] = _worth(card, filters)
    extra.update({"want": want, "short": short, "stamp": stamp})
    return row, extra


# ─── Across projects ─────────────────────────────────────────────────────────
def _is_topic(topic: dict) -> bool:
    """A kind of request or failure: not the catch-all Other, which has an
    id of its own in a live lens but is not a topic anyone shares."""
    topic_id = topic.get("id")
    name = str(topic.get("name") or "").strip().casefold()
    return bool(topic_id) and str(topic_id) != "other" and name != OTHER_NAME


def _shared_parts(live: list[tuple]) -> list[dict]:
    """Every project's open top-level topics with units, as shared-topic
    parts, its SHARED_PER_PROJECT largest per lens."""
    parts = []
    for project, row, extra in live:
        for lens_id in (WANT, SHORT):
            kept = []
            for topic in extra.get(lens_id) or []:
                if not _is_topic(topic) or topic.get("status", "active") != "active":
                    continue
                sessions = int(topic.get("sessions") or 0)
                name = str(topic.get("name") or "").strip()
                if not name or sessions <= 0:
                    continue
                outcomes = _row_outcomes(topic)
                kept.append(
                    {
                        "project_id": str(project.id),
                        "project_name": project.name,
                        "topic_id": str(topic["id"]),
                        "lens": str(topic.get("lens") or lens_id),
                        "name": name,
                        "sessions": sessions,
                        "outcomes": outcomes,
                        "resolved_rate": outcomes["resolved"] / sessions,
                        "unit_label": row["unit_label"],
                    }
                )
            kept.sort(key=lambda part: -part["sessions"])
            parts.extend(kept[:SHARED_PER_PROJECT])
    return parts


def _centres(topic_ids: list[str]) -> dict[str, tuple[str, list[float]]]:
    """Each topic's newest centroid: ``{topic id: (embed model, vector)}``,
    for the topics that have one."""
    from tracer.models.topics import TopicCentroid

    if not topic_ids:
        return {}
    rows = (
        TopicCentroid.no_workspace_objects.filter(topic_id__in=topic_ids)
        .exclude(embed_model="")
        .order_by("topic_id", "-taxonomy_version")
        .distinct("topic_id")
        .values_list("topic_id", "embed_model", "vector")
    )
    return {
        str(topic_id): (model, vector)
        for topic_id, model, vector in rows
        if isinstance(vector, list) and vector
    }


def _same_meaning(parts: list[dict]) -> list[tuple[int, int]]:
    """The pairs of parts (by index) of different projects in one lens whose
    centroids, built with one embedding model, are at least SHARED_MIN_SIM
    alike: the same need, named differently by each project."""
    import numpy as np

    centres = _centres([part["topic_id"] for part in parts])
    by_space: dict[tuple[str, str, int], list[int]] = {}
    for index, part in enumerate(parts):
        found = centres.get(part["topic_id"])
        if found is not None:
            model, vector = found
            by_space.setdefault((part["lens"], model, len(vector)), []).append(index)
    pairs = []
    for indexes in by_space.values():
        if len(indexes) < 2:
            continue
        matrix = np.asarray(
            [centres[parts[i]["topic_id"]][1] for i in indexes], dtype=float
        )
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        matrix = matrix / np.where(norms == 0, 1, norms)
        sims = matrix @ matrix.T
        for a in range(len(indexes)):
            for b in range(a + 1, len(indexes)):
                first, second = parts[indexes[a]], parts[indexes[b]]
                if first["project_id"] == second["project_id"]:
                    continue
                if sims[a, b] >= SHARED_MIN_SIM:
                    pairs.append((indexes[a], indexes[b]))
    return pairs


def _shared_topics(live: list[tuple]) -> list[dict]:
    """Topics that show up in two or more projects, within one lens: the same
    name (case and outer spaces aside), or the same need named differently,
    known by their centroids (``_same_meaning``). One part per project (its
    largest), the 6 largest groups, each named by its largest part. A
    request is never grouped with a failure of the same name."""
    from tracer.models.topics import Topic

    parts = _shared_parts(live)
    joined = list(range(len(parts)))

    def root(index: int) -> int:
        while joined[index] != index:
            joined[index] = joined[joined[index]]
            index = joined[index]
        return index

    def join(a: int, b: int) -> None:
        joined[root(a)] = root(b)

    by_name: dict[tuple[str, str], int] = {}
    for index, part in enumerate(parts):
        key = (part["lens"], part["name"].casefold())
        if key in by_name:
            join(index, by_name[key])
        else:
            by_name[key] = index
    for a, b in _same_meaning(parts):
        join(a, b)
    groups: dict[int, dict[str, dict]] = {}
    for index, part in enumerate(parts):
        members = groups.setdefault(root(index), {})
        kept = members.get(part["project_id"])
        if kept is None or part["sessions"] > kept["sessions"]:
            members[part["project_id"]] = part
    shared = []
    for members in groups.values():
        if len(members) < 2:
            continue
        ordered = sorted(members.values(), key=lambda part: -part["sessions"])
        shared.append(
            (sum(part["sessions"] for part in ordered), ordered[0]["name"], ordered)
        )
    shared.sort(key=lambda group: (-group[0], group[1].casefold()))
    shared = shared[:SHARED_GROUPS]
    biggest = [ordered[0]["topic_id"] for _, _, ordered in shared]
    descriptions = {
        str(pk): description or ""
        for pk, description in Topic._base_manager.filter(id__in=biggest).values_list(
            "id", "description"
        )
    }
    return [
        {
            "name": name,
            "description": descriptions.get(ordered[0]["topic_id"], ""),
            "per_project": ordered,
        }
        for _, name, ordered in shared
    ]


def _handoff_ids(live: list[tuple]) -> set[str]:
    """Topics where handing over to a person is expected. Rows carry at most
    two chips, so the chip alone can be crowded out; the topic says it too."""
    from tracer.models.topics import Topic

    ids = [
        str(topic["id"])
        for _, _, extra in live
        for topic in extra.get(WANT) or []
        if _is_topic(topic)
    ]
    if not ids:
        return set()
    return {
        str(pk)
        for pk in Topic._base_manager.filter(
            id__in=ids, expected_handoff=True
        ).values_list("id", flat=True)
    }


def _mover_candidates(live: list[tuple]) -> list[dict]:
    handoffs = _handoff_ids(live)
    candidates = []
    for project, row, extra in live:
        for topic in extra.get(WANT) or []:
            measure = topic.get("measure") or {}
            value, before = measure.get("value"), measure.get("previous")
            if not _is_topic(topic) or value is None or before is None:
                continue
            # The design's floor, not significance: a point or more, on a
            # topic of 300 units or more.
            if int(topic.get("sessions") or 0) < MOVER_MIN_UNITS:
                continue
            if abs(float(value) - float(before)) < MOVER_MIN_DELTA - 1e-9:
                continue
            # Handing over to a person is expected there: never ranked.
            if "expected_handoff" in (topic.get("chips") or []):
                continue
            if str(topic["id"]) in handoffs:
                continue
            delta = measure.get("delta")
            delta = float(delta) if delta is not None else float(value) - float(before)
            candidates.append(
                {
                    "project": project,
                    "matching": extra.get("matching"),
                    "unit": extra.get("unit") or "sessions",
                    "stamp": extra.get("stamp"),
                    "want_ids": [str(row["id"]) for row in extra.get(WANT) or []],
                    "project_id": str(project.id),
                    "project_name": project.name,
                    "topic_id": str(topic["id"]),
                    "lens": WANT,
                    "lens_name": LENS_NAMES[WANT],
                    "name": str(topic.get("name") or ""),
                    "sessions": int(topic.get("sessions") or 0),
                    "unit_label": row["unit_label"],
                    "measure_label": measure_label_for(row["unit_label"]),
                    "from": float(before),
                    "to": float(value),
                    "delta": delta,
                    "improved": delta > 0,
                    # Ranked whether or not it is; coloured only when it is.
                    "significant": bool(measure.get("significant")),
                    "sparkline": [],
                }
            )
    return candidates


def _pick_movers(candidates: list[dict]) -> list[dict]:
    """The 5 largest moves, weighted towards big topics (the change times the
    square root of the units), with at least one improvement when one
    exists."""
    ranked = sorted(
        candidates,
        key=lambda mover: -abs(mover["delta"]) * math.sqrt(max(mover["sessions"], 0)),
    )
    top = ranked[:MOVERS]
    if top and not any(mover["improved"] for mover in top):
        better = next((mover for mover in ranked if mover["improved"]), None)
        if better is not None:
            if len(top) < MOVERS:
                top.append(better)
            else:
                top[MOVERS - 1] = better
    return top


def _sparklines(movers: list[dict], *, window, filters, mods) -> None:
    end = window[1]
    spark_window = (end - timedelta(days=SPARKLINE_DAYS), end)
    by_project: dict[str, list[dict]] = {}
    for mover in movers:
        by_project.setdefault(mover["project_id"], []).append(mover)
    for group in by_project.values():
        project = group[0]["project"]
        try:
            unit_ids = (
                scope.matching_unit_ids(
                    str(project.id), group[0]["unit"], filters, spark_window
                )
                if filters
                else None
            )
            daily = mods.analytics.daily
            stamp = group[0].get("stamp")
            if stamp is not None and _accepts(daily, "_stamp"):
                # Every topic of the lens, kept under its stamp: the hero
                # card's series (``_series_ahead``), read already. A topic's
                # days are the same whichever others are read beside it.
                series = daily(
                    project,
                    WANT,
                    group[0]["want_ids"],
                    window=spark_window,
                    measure_id=MEASURE_ID,
                    unit_ids=unit_ids,
                    _stamp=stamp,
                )
            else:
                series = daily(
                    project,
                    WANT,
                    [mover["topic_id"] for mover in group],
                    window=spark_window,
                    measure_id=MEASURE_ID,
                    unit_ids=unit_ids,
                )
        except scope.ScopeUnavailable as exc:
            logger.warning(
                "topics_org_sparkline_unread",
                project_id=str(project.id),
                error=str(exc)[:200],
            )
            freshness.note_unread(exc)
            continue
        except Exception:  # noqa: BLE001 - a mover without its line still shows
            logger.exception("topics_org_sparkline_unread", project_id=str(project.id))
            freshness.mark_missed(_missed_as("sparkline", project, filters))
            continue
        freshness.not_missed(_missed_as("sparkline", project, filters))
        for mover in group:
            days = (series or {}).get(mover["topic_id"]) or []
            mover["sparkline"] = [day.get("measure") for day in days][-SPARKLINE_DAYS:]


def _movers(live: list[tuple], *, window, filters, mods) -> list[dict]:
    top = _pick_movers(_mover_candidates(live))
    if mods is not None and top:
        _sparklines(top, window=window, filters=filters, mods=mods)
    for mover in top:
        mover.pop("project", None)
        mover.pop("matching", None)
        mover.pop("unit", None)
        mover.pop("stamp", None)
        mover.pop("want_ids", None)
    return top


def _order(row: dict) -> tuple:
    name = str(row["name"]).casefold()
    if row["topics_live"]:
        sessions = row["sessions"] if row["sessions"] is not None else -1
        return (0, -sessions, name)
    if row["status"] == BACKFILLING:
        return (1, 0, name)
    return (2, 0, name)


# ─── The page ────────────────────────────────────────────────────────────────
def _busiest(store, live_projects, configs, window) -> set[str]:
    """The ids of the live projects read in full: all of them, or the 50
    with the most units in the window."""
    if len(live_projects) <= MAX_LIVE_PROJECTS:
        return {str(project.id) for project in live_projects}
    counted = []
    for project in live_projects:
        config = configs.get(str(project.id))
        counted.append(
            (store.facts(project, unit=_unit(config), window=window).count(), project)
        )
    counted.sort(key=lambda pair: (-pair[0], str(pair[1].name).casefold()))
    return {str(project.id) for _, project in counted[:MAX_LIVE_PROJECTS]}


def _compute(projects, *, window, compare, filters, counts_only=False) -> dict:
    from tracer.models.topics import TopicConfig

    configs = {
        str(config.project_id): config
        for config in TopicConfig._base_manager.filter(
            project_id__in=[project.id for project in projects], deleted=False
        )
    }
    store = _store()
    mods = _modules()
    if mods is not None and hasattr(mods.stats, "warm"):
        # The rows test their changes with scipy: imported beside the reads.
        mods.stats.warm()
    live_projects = [
        project
        for project in projects
        if _status(configs.get(str(project.id))) in LIVE_STATUSES
    ]
    read = _busiest(store, live_projects, configs, window) if store else set()

    def row_of(project) -> Callable:
        return lambda: _live_row(
            project,
            configs.get(str(project.id)),
            window=window,
            compare=compare,
            filters=filters,
            store=store,
            mods=mods,
            counts_only=counts_only,
        )

    # The live projects' rows, PROJECT_WORKERS at a time (each reads its own
    # parts at once too).
    jobs = {
        str(project.id): row_of(project)
        for project in live_projects
        if str(project.id) in read
    }
    names = list(jobs)
    found: dict = {}
    for start in range(0, len(names), PROJECT_WORKERS):
        chunk = names[start : start + PROJECT_WORKERS]
        found.update(_at_once(mods, {name: jobs[name] for name in chunk}))
    rows = []
    live = []
    for project in projects:
        config = configs.get(str(project.id))
        status = _status(config)
        if str(project.id) in found:
            row, extra = found[str(project.id)]
            live.append((project, row, extra))
        else:
            row = _blank_row(project, config)
            if status == BACKFILLING:
                row["sorting_pct"] = _sorting_pct(store, project)
        rows.append(row)
    rows.sort(key=_order)
    counted = [row for _, row, _ in live]
    across = mods is not None and not counts_only
    return {
        "projects": rows,
        "total": {
            "sessions": sum(row["sessions_all"] or 0 for row in counted),
            "matched_sessions": sum(row["sessions"] or 0 for row in counted),
        },
        "shared_topics": _shared_topics(live) if across else [],
        "movers": _movers(live, window=window, filters=filters, mods=mods)
        if across
        else [],
    }


@pg_memory.parallel_fallback()
def overview(
    projects, *, window, compare: str = "prev7", filters=None, part: str = ALL
) -> dict:
    """The E21 result for ``projects`` (the caller's Observe projects) over
    ``window``, compared as ``compare``, on the units ``filters`` keep.
    Raises scope.ScopeUnavailable when the filters can't be read.

    ``part`` COUNTS is the page's first answer under a new filter: every
    row's numbers (its units, the week before, its bars, how its
    conversations ended, its rate and change) and the totals, without its
    topics (Worth a look and New topics None) or the shared topics and the
    movers. The page asks for it beside the full answer (ALL) and paints
    it first. Both read the filters' units once between them
    (``scope.matching_unit_ids`` waits for a read under way), and the
    counts' window totals and units before any filter are the ones the full
    rows read (kept under the lens's stamp, ``analytics.shared_read``), so
    each number is the same in both, though sessions land between them. A
    project with no stamp (its topics never read) counts each in each read.
    A full answer kept already answers the counts too."""
    projects = list(projects)
    filters = list(filters or [])
    if not projects:
        return empty()
    note_read(projects, compare, filters, window)
    key = _cache_key(projects, window, compare, filters)
    hit: dict | None = _cache_get(key)
    if hit is not None:
        return hit
    if part == COUNTS:
        counts_key = COUNTS_PREFIX + key
        hit = _cache_get(counts_key)
        if hit is not None:
            return hit
        with freshness.building():
            result = _compute(
                projects,
                window=window,
                compare=compare,
                filters=filters,
                counts_only=True,
            )
            _cache_set(counts_key, result, freshness.life(CACHE_SECONDS))
        return result

    last, build = _page(
        key,
        projects,
        window=window,
        compare=compare,
        filters=filters,
        keep_for=CACHE_SECONDS,
    )
    if last is None:
        with freshness.building():
            built: dict = build()[0]
        return built
    # Once its copy has lived CACHE_SECONDS, the page's last build is served
    # while one read in the background builds the next, also once the nightly
    # run of a project has ended that had something to show.
    analytics = _modules().analytics
    page: dict = analytics.serve_last(
        last,
        lambda: _cache_get(key),
        build,
        analytics.refreshing,
        since=night.last_end(projects),
    )
    return page

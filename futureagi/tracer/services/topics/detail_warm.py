"""Topic pages read ahead for the hour (``warm``), so a topic opened again
after the hour turns is not read cold.

The page's default window is the 7 days to the next whole hour, so its
copy (``topic_detail``'s cache key holds the window) goes cold every hour.
A topic page read without filters over that window is remembered here, per
project, with its compare and measure (at most SEEN_MAX, for SEEN_HOURS).
The topic sweep's read ahead (``tracer.services.topics.warm``) then reads
each one over the hour's windows (``org_overview.hour_windows``: this hour,
and the next one within 10 minutes of it), at most every EVERY_S per
project. Copies live in the shared cache only; a cache outage only skips the
warm. With them it reads the project's biggest topics (``biggest``), whose
first read is the slowest, though nobody has opened them yet.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog
from django.core.cache import cache

from tracer.services.topics import freshness

logger = structlog.get_logger(__name__)

SEEN_PREFIX = "topics-detail-seen:v1"
BIG_PREFIX = "topics-detail-big:v1"
# The biggest topics read ahead per lens, beside the pages read lately.
BIG_PER_LENS = 3
BIG_LENSES = ("want", "short")
SEEN_MAX = 12
SEEN_HOURS = 24
PAGE_DAYS = 7


def _seen_key(project_id) -> str:
    return f"{SEEN_PREFIX}:{project_id}"


def _parsed(value) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _page_window(window) -> bool:
    """Whether ``window`` is the page's default: 7 days to a whole hour."""
    try:
        start, end = window
        default: bool = (
            end - start == timedelta(days=PAGE_DAYS)
            and end.minute == 0
            and end.second == 0
            and end.microsecond == 0
        )
        return default
    except (TypeError, ValueError, AttributeError):
        return False


def note_read(project, topic, *, window, compare: str, measure_id: str, unit_ids):
    """Remembers a topic page read without filters over the page's default
    window, so the sweep reads it ahead for the next hour. Never raises."""
    if unit_ids is not None or not _page_window(window):
        return
    now = datetime.now(UTC)
    key = _seen_key(project.id)
    try:
        found = cache.get(key) or {}
        kept = {
            name: entry
            for name, entry in found.items()
            if isinstance(entry, dict)
            and now - _parsed(entry.get("at")) < timedelta(hours=SEEN_HOURS)
        }
        kept[f"{topic.id}|{compare}|{measure_id}"] = {
            "topic": str(topic.id),
            "compare": compare,
            "measure": measure_id,
            "at": now.isoformat(),
        }
        newest = sorted(kept.items(), key=lambda item: item[1]["at"])[-SEEN_MAX:]
        cache.set(key, dict(newest), SEEN_HOURS * 3600)
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_detail_seen_unwritable", exc_info=True)


def seen(project) -> list[dict]:
    """The topic pages of ``project`` read lately, newest last."""
    now = datetime.now(UTC)
    try:
        found = cache.get(_seen_key(project.id)) or {}
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_detail_seen_unreadable", exc_info=True)
        return []
    entries = [
        entry
        for entry in found.values()
        if isinstance(entry, dict)
        and entry.get("topic")
        and now - _parsed(entry.get("at")) < timedelta(hours=SEEN_HOURS)
    ]
    return sorted(entries, key=lambda entry: entry["at"])


def biggest(project, now: datetime) -> list[dict]:
    """The biggest open topics of the built-in lenses over the page's window
    (BIG_PER_LENS each), as ``seen`` entries on the page's defaults. Their
    first read is the slowest (a 44,000-session topic reads in about 6 s
    cold, a small one in about 1 s), so the sweep reads them ahead with the
    pages read lately, though nobody opened them yet. One grouped count per
    lens, kept for the hour; a cache outage reads it again."""
    from django.db.models import Count

    from tracer.models.topics import TopicConfig, TopicStatus
    from tracer.services.topics import org_overview, store, topic_detail

    window = org_overview.hour_windows(now)[0]
    config = TopicConfig.objects.filter(project=project).first()
    # A project read without a model opens its pages on the error share.
    basic = getattr(config, "reading_mode", "") == "basic"
    key = f"{BIG_PREFIX}:{project.id}:{window[1].isoformat()}"
    try:
        found = cache.get(key)
    except Exception:  # noqa: BLE001 - read it again
        found = None
    if isinstance(found, list):
        return found
    out: list[dict] = []
    for lens in BIG_LENSES:
        other = store.catch_all_ids(project, lens)
        rows = (
            store.assignments(project, lens, window=window, include_other=False)
            .filter(
                topic__parent__isnull=True,
                topic__status__in=(TopicStatus.ACTIVE, TopicStatus.CANDIDATE),
            )
            .exclude(topic_id__in=other)
            .values("topic_id")
            .annotate(n=Count("id"))
            .order_by("-n", "topic_id")[:BIG_PER_LENS]
        )
        out.extend(
            {
                "topic": str(row["topic_id"]),
                "compare": "prev7",
                "measure": (
                    "error_share" if basic else topic_detail.default_measure(lens)
                ),
            }
            for row in rows
        )
    try:
        cache.set(key, out, 3600)
    except Exception:  # noqa: BLE001 - read it again next turn
        logger.warning("topics_detail_big_unwritable", exc_info=True)
    return out


@freshness.fresh()
def warm(project, now: datetime) -> int:
    """Reads every topic page of ``project`` read lately, and its biggest
    topics' pages (``biggest``), over the hour's windows; how many reads
    ran. Each read leaves the page as it is now in the cache, never the
    build before it (``freshness.fresh``). A topic gone, hidden into another
    or merged since is skipped, and one read that fails skips only
    itself."""
    from tracer.models.topics import Topic, TopicStatus
    from tracer.services.topics import org_overview, topic_detail

    entries = seen(project)
    if not entries:
        return 0
    try:
        big = biggest(project, now)
    except Exception:  # noqa: BLE001 - the pages read lately still warm
        logger.warning("topics_detail_big_unread", exc_info=True)
        big = []
    keys = {(e["topic"], e.get("compare"), e.get("measure")) for e in entries}
    entries += [
        entry
        for entry in big
        if (entry["topic"], entry["compare"], entry["measure"]) not in keys
    ]
    topics = {
        str(found.id): found
        for found in Topic.objects.filter(
            project=project, id__in=[entry["topic"] for entry in entries]
        )
    }
    windows = org_overview.hour_windows(now)
    read = 0
    for entry in entries:
        topic = topics.get(entry["topic"])
        if topic is None or topic.status == TopicStatus.MERGED:
            continue
        compare = entry.get("compare") or "prev7"
        measure_id = entry.get("measure") or topic_detail.default_measure(topic.lens)
        for window in windows:
            try:
                topic_detail.detail(
                    project,
                    topic,
                    window=window,
                    compare=compare,
                    measure_id=measure_id,
                    unit_ids=None,
                )
                read += 1
            except Exception:  # noqa: BLE001 - the page reads it on request
                logger.warning(
                    "topics_detail_warm_failed",
                    project_id=str(project.pk),
                    exc_info=True,
                )
    return read

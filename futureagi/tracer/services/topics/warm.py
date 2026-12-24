"""What the topic sweep reads ahead besides Who is hit hardest
(``explore.hurt_snapshot``), so the first read of the hour is never cold:

- every grouping's map build for the hour (``map_read.warm_project``), for
  a live project with the map on whose Topics landing was read in the last
  7 days;
- All projects for the hour (``org_overview.warm``), and its Filter
  panel's fields (``org_overview.warm_filter_fields``), for every set of
  projects it was read for in the last 7 days, then the filters applied on
  it in the last hour (a few, within a time budget);
- the topic pages read lately without filters (``detail_warm.warm``), so
  a topic opened again after the hour turns is not read cold.

Each runs at most every EVERY_S per project (maps) or organization (All
projects): the sweep asks ``maps_due`` and ``org_due`` before it starts a
warm, and the warm claims its turn before it reads, so two passes never
read the same thing twice. Copies live in the shared cache only; a cache
outage only skips the warm.
"""

from __future__ import annotations

from datetime import datetime

import structlog
from django.core.cache import cache

logger = structlog.get_logger(__name__)

EVERY_S = 300
MAPS_PREFIX = "topics-map-warmed:v1"
ORG_PREFIX = "topics-org-warmed:v1"
DETAILS_PREFIX = "topics-detail-warmed:v1"
LIVE = "live"


def _maps_key(project_id) -> str:
    return f"{MAPS_PREFIX}:{project_id}"


def _org_key(organization_id) -> str:
    return f"{ORG_PREFIX}:{organization_id}"


def _details_key(project_id) -> str:
    return f"{DETAILS_PREFIX}:{project_id}"


def _free(key: str) -> bool:
    try:
        return cache.get(key) is None
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_warm_stamp_unreadable", exc_info=True)
        return False


def _claim(key: str, now: datetime) -> bool:
    """Takes the turn: False when another warm took it in the last EVERY_S
    (or the cache refuses)."""
    try:
        return bool(cache.add(key, now.isoformat(), EVERY_S))
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_warm_stamp_unwritable", exc_info=True)
        return False


def maps_due(project, config) -> bool:
    """Whether the project's map builds should be read ahead now."""
    from tracer.services.topics import map_gate
    from tracer.services.topics.explore import hurt_snapshot

    if config is None or not config.enabled or config.status != LIVE:
        return False
    if not hurt_snapshot.viewed(project.pk) or not _free(_maps_key(project.pk)):
        return False
    return map_gate.map_enabled(project.organization)


def org_due(project) -> bool:
    """Whether All projects should be read ahead for the project's
    organization now."""
    from tracer.services.topics import org_overview

    organization_id = project.organization_id
    return _free(_org_key(organization_id)) and bool(
        org_overview.seen(organization_id)
        or org_overview.seen_filtered(organization_id)
    )


def details_due(project) -> bool:
    """Whether the project's topic pages read lately should be read ahead
    now (``detail_warm``)."""
    from tracer.services.topics import detail_warm

    return bool(detail_warm.seen(project)) and _free(_details_key(project.pk))


def due(project, config) -> bool:
    """Whether any read ahead is due. Never raises."""
    try:
        return maps_due(project, config) or org_due(project) or details_due(project)
    except Exception:  # noqa: BLE001 - only the warm is skipped
        logger.warning(
            "topics_warm_ahead_check_failed",
            project_id=str(project.pk),
            exc_info=True,
        )
        return False


def warm_ahead(project, config, now: datetime) -> int:
    """Reads the project's maps, its organization's All projects and its
    topic pages read lately ahead when due; how many reads were kept."""
    from tracer.services.topics import detail_warm, map_read, org_overview

    kept = 0
    if maps_due(project, config) and _claim(_maps_key(project.pk), now):
        # The hub's window ends on the next whole hour, as All projects'.
        for _, end in org_overview.hour_windows(now):
            kept += map_read.warm_project(project, config, end)
    organization_id = project.organization_id
    if org_due(project) and _claim(_org_key(organization_id), now):
        kept += org_overview.warm(organization_id, now)
        kept += org_overview.warm_filter_fields(organization_id, now)
    if details_due(project) and _claim(_details_key(project.pk), now):
        kept += detail_warm.warm(project, now)
    return kept

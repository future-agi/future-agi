"""What kind of project an Observe project is, as the Insights hub names it:
Chat, Agent or Voice.

A simulator project is a voice one. Any other takes its kind from the unit
Topics reads for it, in the words Topics already uses: sessions make a chat
project, traces an agent one. The unit is the project's saved Topics setting,
else the default unit the setup preview has already worked out and cached
(``setup_preview.default_unit``). A project with neither has no kind rather
than a guess: working the default out is a ClickHouse count per project, which
the project list must never pay.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

import structlog
from django.core.cache import cache

from tracer.models.project import ProjectSourceChoices
from tracer.services.topics import setup_preview

logger = structlog.get_logger(__name__)

ProjectKind = Literal["chat", "agent", "voice"]
PROJECT_KINDS: tuple[ProjectKind, ...] = ("chat", "agent", "voice")

_UNIT_KINDS: dict[str, ProjectKind] = {
    setup_preview.SESSIONS: "chat",
    setup_preview.TRACES: "agent",
}


def _unit_kind(unit: object) -> ProjectKind | None:
    return _UNIT_KINDS.get(unit) if isinstance(unit, str) else None


def project_kinds(
    rows: Iterable[Mapping[str, Any]], *, using: str
) -> dict[str, ProjectKind | None]:
    """Each project's kind, or None, by its id as text. ``rows`` are
    ``{id, source}``, such as the project list's own rows.

    Costs at most one read of Topics settings on ``using`` and one cache read,
    and never a ClickHouse query. The ids must come from a project queryset
    already scoped to the caller's organization and workspace, as the project
    list's are: the settings are then read by those ids alone, as
    ``setup_preview.unit_for`` reads them."""
    kinds: dict[str, ProjectKind | None] = {}
    for row in rows:
        kind: ProjectKind | None = None
        if str(row.get("source") or "") == ProjectSourceChoices.SIMULATOR.value:
            kind = "voice"
        kinds[str(row["id"])] = kind
    pending = [project_id for project_id, kind in kinds.items() if kind is None]
    if not pending:
        return kinds

    from tracer.models.topics import TopicConfig

    saved = (
        TopicConfig.no_workspace_objects.using(using)
        .filter(project_id__in=pending)
        .order_by()
        .values_list("project_id", "unit")
    )
    for saved_id, saved_unit in saved:
        saved_kind = _unit_kind(saved_unit)
        if saved_kind is not None:
            kinds[str(saved_id)] = saved_kind

    pending = [project_id for project_id in pending if kinds[project_id] is None]
    if not pending:
        return kinds
    keys = {
        setup_preview.default_unit_cache_key(project_id): project_id
        for project_id in pending
    }
    try:
        cached = cache.get_many(list(keys))
    except Exception:  # noqa: BLE001 - any cache outage, whatever the backend
        # A cache that cannot be read leaves these projects without a kind;
        # the kinds the settings gave stand.
        logger.warning("project_kind_cache_unread", projects=len(keys))
        return kinds
    for key, cached_unit in cached.items():
        cached_id = keys.get(key)
        if cached_id is not None:
            kinds[cached_id] = _unit_kind(cached_unit)
    return kinds

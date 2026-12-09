"""
Per-project PII redaction settings with Django cache.

The setting is name-wide: a name is redacted when any live project with that
name in the same organization and workspace has redaction on, whatever its
trace type. A batch without a workspace is resolved in the organization's
default workspace. A stored project without a workspace is resolved among the
other projects without one and in the default workspace (see
``project_workspace``), so it is never redacted less than before.

The collector resolves a name the same way, except that for a project without
a workspace it reads only the other projects without one. It also reads a
hidden simulation project's setting from its agent's production and provider
projects. That rule is not needed here because no backend ingest path writes
spans into a hidden simulation project: ``get_or_create_project`` refuses
reserved simulation names, every ingest path resolves projects through the
managers that leave simulation projects out, and the keys that send simulation
spans (``ingest`` and ``platform_emit``) are refused by the API. Simulation
spans reach storage only through the collector.

If lookup fails, redact projects whose settings could not be resolved.
"""

from collections.abc import Iterable
from enum import Enum
from typing import Final
from uuid import UUID

import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q

from tracer.models.project import PROJECT_TYPES, Project

logger = structlog.get_logger(__name__)

_CACHE_TTL = 300  # 5 minutes, for a name that is redacted
# A name that is not redacted is cached briefly. A change that turns redaction
# on can miss its cache delete (a read that raced the write, or a process that
# does not know this key), and this bounds how long such an entry is served.
_OFF_CACHE_TTL = 30
_TRACE_TYPES = tuple(choice for choice, _label in PROJECT_TYPES)
# A batch without a workspace is stored in the organization's default workspace.
_DEFAULT_WORKSPACE = "default"
_NULL_WORKSPACE_KEY = "null"
# The workspace fields that decide which workspace is the active default one.
_WORKSPACE_FLAGS = frozenset({"is_default", "is_active"})
_INVALIDATION_CHUNK = 1000  # cache keys per delete_many call


class _NullWorkspace(Enum):
    NULL = "null"


# The workspace of a stored project that has none (a legacy organization-wide
# row). Its name is read among the projects without a workspace and in the
# default workspace.
NULL_WORKSPACE: Final = _NullWorkspace.NULL


def _cache_key(org_id: str, workspace: str, project_name: str) -> str:
    # The name goes last: it is the only part that can contain ":".
    return f"pii_redaction:v3:{org_id}:{workspace}:{project_name}"


def _typed_cache_key(
    org_id: str, workspace: str, trace_type: str, project_name: str
) -> str:
    # Per-type key that older workers read and write during a rolling deploy. It
    # holds the setting of one trace type only, so it is never read here.
    return f"pii_redaction:v2:{org_id}:{workspace}:{trace_type}:{project_name}"


def _legacy_cache_key(org_id: str, project_name: str) -> str:
    # Name-only key that older workers may still read during a rolling deploy.
    return f"pii_redaction:{org_id}:{project_name}"


def _workspace_key(workspace_id: UUID | str | _NullWorkspace | None) -> str:
    if workspace_id is NULL_WORKSPACE:
        return _NULL_WORKSPACE_KEY
    return str(workspace_id) if workspace_id else _DEFAULT_WORKSPACE


def project_workspace(project: Project) -> UUID | str | _NullWorkspace:
    """The workspace to resolve a stored project's setting in.

    A project without a workspace is resolved among the other projects without
    one and in the organization's default workspace.
    """
    workspace_id = project.workspace_id
    return workspace_id if workspace_id else NULL_WORKSPACE


def _lookup(
    names: set[str],
    org_id: str,
    workspace_id: UUID | str | _NullWorkspace | None,
) -> dict[str, bool]:
    """Read the setting of each name in the batch's workspace, any trace type."""
    # Hidden simulation projects count too: every live project with the name.
    rows = Project.with_simulation.filter(
        deleted=False,
        name__in=names,
        organization_id=org_id,
    )
    if workspace_id is NULL_WORKSPACE:
        # A project without a workspace belongs to the default workspace as well,
        # so a name redacted there or among the other projects without one is
        # redacted. This never redacts less than reading the default workspace.
        rows = rows.filter(
            Q(workspace__isnull=True)
            | Q(workspace__is_default=True, workspace__is_active=True)
        )
    elif workspace_id:
        rows = rows.filter(workspace_id=workspace_id)
    else:
        rows = rows.filter(workspace__is_default=True, workspace__is_active=True)

    # A successful lookup also resolves missing projects (redaction off).
    resolved = dict.fromkeys(names, False)
    for row in rows.values("name", "metadata"):
        name = row["name"]
        if name in resolved:
            metadata = row.get("metadata") or {}
            enabled = bool(metadata.get("pii_redaction_enabled", False))
            # Any project with the name that has redaction on redacts the name.
            resolved[name] = resolved[name] or enabled
    return resolved


def get_pii_settings_for_projects(
    projects: set[tuple[str, str | None]],
    org_id: str,
    workspace_id: UUID | str | _NullWorkspace | None = None,
) -> dict[str, bool]:
    """Return a mapping of project_name → pii_redaction_enabled.

    *projects* holds the batch's (project_name, project_type) pairs and
    *workspace_id* its workspace (``None`` is the organization's default one,
    ``NULL_WORKSPACE`` the projects without a workspace together with the
    default one).
    The project type does not decide: a name is redacted when any live project
    with that name in the organization and workspace has redaction on, of any
    trace type.

    Checks Django cache first, bulk-queries DB for cache misses.
    """
    workspace = _workspace_key(workspace_id)
    # The DB compares names as strings, so a non-string name must match as one too.
    names = {str(name) for name, _kind in projects}
    settings: dict[str, bool] = {}
    uncached: set[str] = set()

    # 1. Check cache
    for name in names:
        cached = cache.get(_cache_key(org_id, workspace, name))
        if cached is not None:
            settings[name] = cached
        else:
            uncached.add(name)

    # 2. Bulk DB lookup for cache misses
    if uncached:
        try:
            resolved = _lookup(uncached, org_id, workspace_id)
        except Exception:  # noqa: BLE001 - failure redacts this batch
            logger.warning("pii_settings_lookup_failed")
            # Redact unresolved projects for this batch only; retry lookup next time.
            resolved = dict.fromkeys(uncached, True)
        else:
            for name, enabled in resolved.items():
                key = _cache_key(org_id, workspace, name)
                ttl = _CACHE_TTL if enabled else _OFF_CACHE_TTL
                try:
                    cache.set(key, enabled, ttl)
                except Exception:  # noqa: BLE001 - cache writes are best effort
                    logger.warning("pii_settings_cache_write_failed")
        settings.update(resolved)

    return settings


def _name_cache_keys(
    org_id: str,
    project_name: str,
    workspace_id: UUID | str | None = None,
) -> list[str]:
    workspaces = [_DEFAULT_WORKSPACE]
    if workspace_id:
        workspaces.append(str(workspace_id))
    # Always cleared: the no-workspace entry also depends on the default
    # workspace, and a project's workspace may or may not be the default one.
    keys = [
        _legacy_cache_key(org_id, project_name),
        _cache_key(org_id, _NULL_WORKSPACE_KEY, project_name),
    ]
    for workspace in workspaces:
        keys.append(_cache_key(org_id, workspace, project_name))
        for trace_type in _TRACE_TYPES:
            keys.append(_typed_cache_key(org_id, workspace, trace_type, project_name))
    return keys


def invalidate_pii_cache(
    org_id: str,
    project_name: str,
    workspace_id: UUID | str | None = None,
) -> None:
    """Invalidate cached PII settings for every project with this name.

    Clears the name's entry in *workspace_id*, the default-workspace entry, which
    batches sent without a workspace use, and the entry for projects without a
    workspace, which also reads the default workspace, along with the per-type
    and name-only entries older workers use.
    """
    cache.delete_many(_name_cache_keys(org_id, project_name, workspace_id))


def invalidate_pii_cache_for_workspace(workspace_id: UUID | str) -> None:
    """Invalidate the entries that read the default workspace, for each name in it.

    Batches without a workspace and projects without one read the organization's
    active default workspace, so a workspace that becomes, or stops being, the
    default or active one changes their setting. Only a name with a live project
    in that workspace can change, so those names are the ones cleared, each under
    its project's organization (the one ``_lookup`` filters on).
    """
    # Deleting the names' keys keeps the key format, so older workers and
    # ``invalidate_pii_cache`` still see the same entries. One query, bounded by
    # the projects in the workspace; deletes go out in chunks.
    identities = (
        Project.with_simulation.filter(workspace_id=workspace_id, deleted=False)
        .order_by()
        .values_list("organization_id", "name")
        .distinct()
    )
    keys: list[str] = []
    for org_id, project_name in identities:
        keys.extend(_name_cache_keys(str(org_id), project_name))
        if len(keys) >= _INVALIDATION_CHUNK:
            cache.delete_many(keys)
            keys = []
    if keys:
        cache.delete_many(keys)


def invalidate_pii_cache_on_workspace_save(
    sender, instance, created, raw=False, update_fields=None, **kwargs
) -> None:
    """``post_save`` receiver for ``Workspace``: clear its names' entries on commit.

    The previous flags are not known here, so any save that may have changed
    ``is_default`` or ``is_active`` clears them; clearing too much only costs a
    re-read, while a missed clear could serve "not redacted" for up to
    ``_OFF_CACHE_TTL`` after a workspace whose names are redacted became the
    default one.
    """
    # A new workspace holds no projects, so no setting can change yet; a fixture
    # load is not a live write.
    if created or raw:
        return
    if update_fields is not None and not _WORKSPACE_FLAGS & set(update_fields):
        return
    workspace_id = instance.pk

    def invalidate() -> None:
        try:
            invalidate_pii_cache_for_workspace(workspace_id)
        except Exception:  # noqa: BLE001 - cache deletes are best effort
            logger.warning("pii_cache_invalidation_failed")

    transaction.on_commit(invalidate)


def invalidate_pii_cache_on_commit(
    projects: Iterable[tuple[str, str, UUID | str | None]],
) -> None:
    """Invalidate each (org_id, project_name, workspace_id) once the write commits.

    Creating, renaming or deleting a project changes which projects a name refers
    to, so a setting cached for that name before the write must not outlive it.
    Outside a transaction the cache is cleared at once.
    """
    pending = list(dict.fromkeys(projects))
    if not pending:
        return

    def invalidate() -> None:
        for org_id, project_name, workspace_id in pending:
            try:
                invalidate_pii_cache(org_id, project_name, workspace_id)
            except Exception:  # noqa: BLE001 - cache deletes are best effort
                logger.warning("pii_cache_invalidation_failed")

    transaction.on_commit(invalidate)

"""
Per-project PII redaction settings with Django cache.

A project is looked up the way trace ingestion resolves it: by name, trace type,
organization and workspace, since only that whole set is unique.

If lookup fails, redact projects whose settings could not be resolved.
"""

from collections.abc import Iterable
from uuid import UUID

import structlog
from django.core.cache import cache
from django.db import transaction

from tracer.models.project import PROJECT_TYPES, Project

logger = structlog.get_logger(__name__)

_CACHE_TTL = 300  # 5 minutes
_TRACE_TYPES = tuple(choice for choice, _label in PROJECT_TYPES)
# A batch without a workspace is stored in the organization's default workspace.
_DEFAULT_WORKSPACE = "default"


def _trace_type(project_type: str | None) -> str:
    """Return the trace type ingestion stores a span's project type under."""
    if project_type is not None and project_type in _TRACE_TYPES:
        return project_type
    return "experiment"


def _cache_key(org_id: str, workspace: str, trace_type: str, project_name: str) -> str:
    # The name goes last: it is the only part that can contain ":".
    return f"pii_redaction:v2:{org_id}:{workspace}:{trace_type}:{project_name}"


def _legacy_cache_key(org_id: str, project_name: str) -> str:
    # Name-only key that older workers may still read during a rolling deploy.
    return f"pii_redaction:{org_id}:{project_name}"


def _lookup(
    identities: set[tuple[str, str]],
    org_id: str,
    workspace_id: UUID | str | None,
) -> dict[tuple[str, str], bool]:
    """Read the setting of each (name, trace_type) in the batch's workspace."""
    rows = Project.no_workspace_objects.filter(
        name__in={name for name, _type in identities},
        trace_type__in={trace_type for _name, trace_type in identities},
        organization_id=org_id,
    )
    if workspace_id:
        rows = rows.filter(workspace_id=workspace_id)
    else:
        rows = rows.filter(workspace__is_default=True, workspace__is_active=True)

    # A successful lookup also resolves missing projects (redaction off).
    resolved = dict.fromkeys(identities, False)
    for row in rows.values("name", "trace_type", "metadata"):
        identity = (row["name"], row["trace_type"])
        if identity in resolved:
            metadata = row.get("metadata") or {}
            enabled = bool(metadata.get("pii_redaction_enabled", False))
            # More than one match is redacted if any of them has redaction on.
            resolved[identity] = resolved[identity] or enabled
    return resolved


def get_pii_settings_for_projects(
    projects: set[tuple[str, str | None]],
    org_id: str,
    workspace_id: UUID | str | None = None,
) -> dict[str, bool]:
    """Return a mapping of project_name → pii_redaction_enabled.

    *projects* holds the batch's (project_name, project_type) pairs and
    *workspace_id* its workspace (``None`` is the organization's default one), so
    each pair names the project ingestion stores those spans in. A name sent with
    more than one project type is redacted if any of those projects has it on.

    Checks Django cache first, bulk-queries DB for cache misses.
    """
    workspace = str(workspace_id) if workspace_id else _DEFAULT_WORKSPACE
    # The DB compares names as strings, so a non-string name must match as one too.
    identities = {(str(name), _trace_type(kind)) for name, kind in projects}
    settings: dict[tuple[str, str], bool] = {}
    uncached: set[tuple[str, str]] = set()

    # 1. Check cache
    for name, trace_type in identities:
        cached = cache.get(_cache_key(org_id, workspace, trace_type, name))
        if cached is not None:
            settings[(name, trace_type)] = cached
        else:
            uncached.add((name, trace_type))

    # 2. Bulk DB lookup for cache misses
    if uncached:
        try:
            resolved = _lookup(uncached, org_id, workspace_id)
        except Exception:  # noqa: BLE001 - failure redacts this batch
            logger.warning("pii_settings_lookup_failed")
            # Redact unresolved projects for this batch only; retry lookup next time.
            resolved = dict.fromkeys(uncached, True)
        else:
            for (name, trace_type), enabled in resolved.items():
                key = _cache_key(org_id, workspace, trace_type, name)
                try:
                    cache.set(key, enabled, _CACHE_TTL)
                except Exception:  # noqa: BLE001 - cache writes are best effort
                    logger.warning("pii_settings_cache_write_failed")
        settings.update(resolved)

    result: dict[str, bool] = {}
    for (name, _type), enabled in settings.items():
        result[name] = result.get(name, False) or enabled
    return result


def invalidate_pii_cache(
    org_id: str,
    project_name: str,
    workspace_id: UUID | str | None = None,
) -> None:
    """Invalidate cached PII settings for every project with this name.

    Clears both trace types in *workspace_id* and in the default-workspace entry,
    which batches sent without a workspace use.
    """
    workspaces = [_DEFAULT_WORKSPACE]
    if workspace_id:
        workspaces.append(str(workspace_id))
    keys = [_legacy_cache_key(org_id, project_name)]
    for workspace in workspaces:
        for trace_type in _TRACE_TYPES:
            keys.append(_cache_key(org_id, workspace, trace_type, project_name))
    cache.delete_many(keys)


def invalidate_pii_cache_on_commit(
    projects: Iterable[tuple[str, str, UUID | str | None]],
) -> None:
    """Invalidate each (org_id, project_name, workspace_id) once the write commits.

    Creating, renaming or deleting a project changes which project a name refers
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

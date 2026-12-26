"""Emit spans to the fi-collector.

The collector's ClickHouse exporter is the sole writer of CH ``spans`` (legacy
PG->CH CDC chain dropped by default), so any span that must appear in observe
exports through it. Resolves the org's system key for the platform's own
emission, and an agent's write-only ``ingest`` key for its sandbox, and ships
OTLP spans.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, NamedTuple

import structlog

logger = structlog.get_logger(__name__)

# Per-org system key reused to authenticate span emission to the collector.
_SYSTEM_KEY_NAME = "system_org_key"

# Names an agent's sandbox key for operators reading the table or the logs.
_EXPORT_KEY_NAME = "simulation_export_key"

# Per-workspace key the platform sends one workspace's spans with.
_WORKSPACE_EMIT_KEY_NAME = "platform_emit_key"
_WORKSPACE_EMIT_KEY_TYPE = "platform_emit"


_COLLECTOR_GRANTS_SETTING = "COLLECTOR_SERVICE_GRANTS_ENABLED"


def _parse_bool_flag(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return True
        if normalized in ("false", "0", "no", "off"):
            return False
    return None


def _configured_collector_grants() -> bool | None:
    """The configured ``COLLECTOR_SERVICE_GRANTS_ENABLED`` value, None when unset.

    Django settings win over the process environment.
    """
    raw: Any = None
    try:
        from django.conf import settings
        from django.core.exceptions import ImproperlyConfigured
    except ImportError:
        pass
    else:
        try:
            raw = getattr(settings, _COLLECTOR_GRANTS_SETTING, None)
        except (ImportError, ImproperlyConfigured):
            raw = None

    parsed = _parse_bool_flag(raw)
    if parsed is not None:
        return parsed

    return _parse_bool_flag(os.getenv(_COLLECTOR_GRANTS_SETTING))


def collector_grants_enabled() -> bool:
    """Whether managed provider call-log export into Observe is enabled.

    Reads ``COLLECTOR_SERVICE_GRANTS_ENABLED`` from Django settings first,
    then the process environment. When unset, Cloud deployments enable
    managed provider export automatically while self-hosted installs default
    to off until ``COLLECTOR_SERVICE_GRANTS_ENABLED=true`` is configured.

    This gates turning provider import on. Polling the providers that are
    already on uses ``provider_import_poll_enabled``.
    """
    configured = _configured_collector_grants()
    if configured is not None:
        return configured

    from tfc.capabilities import service as capabilities_service
    from tfc.licensing.types import DeploymentLocation

    return capabilities_service.get_deployment_location() == DeploymentLocation.CLOUD


def provider_import_poll_enabled() -> bool:
    """Whether providers already turned on keep pulling calls into Observe.

    Only ``COLLECTOR_SERVICE_GRANTS_ENABLED=false`` stops them. When the flag
    is unset, a self-hosted install that enabled a provider before the flag
    existed keeps importing its calls after an upgrade, as it did before.
    Turning import on for a provider still needs ``collector_grants_enabled``.
    """
    return _configured_collector_grants() is not False


class ExportCredentials(NamedTuple):
    api_key: str
    secret_key: str
    enabled: bool


def _workspace_of_organization(
    organization_id: str, workspace_id: str | uuid.UUID | None
) -> str | None:
    """Return ``workspace_id`` when it names a workspace of ``organization_id``.

    A key is bound to a workspace only inside its own organisation; any other
    id, including one that is not a UUID, gives None.
    """
    if not workspace_id:
        return None
    try:
        workspace_uuid = uuid.UUID(str(workspace_id))
    except ValueError:
        return None
    from accounts.models.workspace import Workspace

    if Workspace.objects.filter(
        id=workspace_uuid, organization_id=organization_id
    ).exists():
        return str(workspace_uuid)
    return None


def resolve_system_emit_credentials(
    organization_id: str, workspace_id: str | None
) -> tuple[str, str] | None:
    """Resolve the org's system (api_key, secret_key) for the platform's own emission.

    Reuses the org's system key (one per org); else creates it carrying the
    workspace so the collector resolves projects there, but only a workspace
    of the same organisation: for any other workspace the key is created
    without one. The system key acts as the organisation: never hand it to
    customer code, which gets ``get_or_create_export_credentials`` instead.
    """
    if not organization_id:
        return None
    from django.db import IntegrityError

    from accounts.models.user import OrgApiKey
    from accounts.waitlist.gate import org_is_gated

    own_workspace_id = _workspace_of_organization(organization_id, workspace_id)
    if workspace_id and own_workspace_id is None:
        logger.warning(
            "collector_emit_workspace_not_in_organization",
            organization_id=organization_id,
            key_type="system",
        )

    # IntegrityError catch re-fetches the winner of a create/create race.
    # Disabled keys are returned as-is so the collector surfaces the misconfig.
    lookup = {
        "organization_id": organization_id,
        "type": "system",
        "deleted": False,
    }
    try:
        key, _ = OrgApiKey.no_workspace_objects.get_or_create(
            defaults={
                "workspace_id": own_workspace_id,
                "name": _SYSTEM_KEY_NAME,
                # Never mint an enabled key for a waitlisted org (checked on create only).
                "enabled": lambda: not org_is_gated(organization_id),
            },
            **lookup,
        )
    except IntegrityError:
        key = (
            OrgApiKey.no_workspace_objects.filter(**lookup)
            .order_by("created_at")
            .first()
        )
    if key is None or not key.secret_key:
        return None
    return key.api_key, key.secret_key


def resolve_workspace_emit_credentials(
    organization_id: str, workspace_id: str | None
) -> tuple[str, str] | None:
    """Resolve the (api_key, secret_key) for one workspace's platform spans.

    The collector files spans under the key's workspace, or the org's default
    workspace when the key has none, and creates a missing project name there.
    The org's system key is one per org, so a project in any other workspace
    needs this key, which names the project's own workspace. It cannot call the
    API and is never listed to users. A workspace of another organisation gets
    no key.
    """
    if not organization_id or not workspace_id:
        return None
    from django.db import IntegrityError

    from accounts.models.user import OrgApiKey

    own_workspace_id = _workspace_of_organization(organization_id, workspace_id)
    if own_workspace_id is None:
        logger.warning(
            "collector_emit_workspace_not_in_organization",
            organization_id=organization_id,
            key_type=_WORKSPACE_EMIT_KEY_TYPE,
        )
        return None
    workspace_id = own_workspace_id

    # IntegrityError catch re-fetches the winner of a create/create race.
    # Disabled keys are returned as-is so the collector surfaces the misconfig.
    lookup = {
        "organization_id": organization_id,
        "workspace_id": workspace_id,
        "type": _WORKSPACE_EMIT_KEY_TYPE,
        "deleted": False,
    }
    key: OrgApiKey | None
    try:
        key, _ = OrgApiKey.no_workspace_objects.get_or_create(
            defaults={"name": _WORKSPACE_EMIT_KEY_NAME, "user": None},
            **lookup,
        )
    except IntegrityError:
        key = (
            OrgApiKey.no_workspace_objects.filter(**lookup)
            .order_by("created_at")
            .first()
        )
    if key is None or not key.secret_key:
        return None
    return key.api_key, key.secret_key


def _default_workspace_id(organization_id: str) -> str | None:
    from accounts.models.workspace import Workspace

    workspace_id = (
        Workspace.objects.filter(
            organization_id=organization_id, is_default=True, is_active=True
        )
        .values_list("id", flat=True)
        .first()
    )
    return str(workspace_id) if workspace_id else None


def get_or_create_export_credentials(
    *,
    organization_id: str | None,
    workspace_id: str | None,
    agent_definition_id: str | uuid.UUID | None,
) -> ExportCredentials | None:
    """Return the write-only key one agent's simulated runs export with.

    The process runs untrusted customer code, so it gets the agent's own
    ``ingest`` key, which the API refuses, never the system key. The collector
    files spans under the key's workspace and routes them by its agent, which
    is why both are required. The key is created on the agent's first launch,
    unless a deleted key exists. A non-UUID agent id raises ``ValueError``.

    When ``enabled`` is False, do not hand the pair to the sandbox: an operator
    stopped the export. Deleting does not rotate the key; to replace a leaked
    pair, delete the row for good or edit the pair.
    """
    if not organization_id or not workspace_id or not agent_definition_id:
        return None
    from accounts.models.user import OrgApiKey

    agent_id = str(uuid.UUID(str(agent_definition_id)))
    # A workspace of another organisation gets no key.
    own_workspace_id = _workspace_of_organization(organization_id, workspace_id)
    if own_workspace_id is None:
        logger.warning(
            "collector_emit_workspace_not_in_organization",
            organization_id=organization_id,
            key_type="ingest",
        )
        return None
    workspace_id = own_workspace_id
    lookup = {
        "organization_id": organization_id,
        "workspace_id": workspace_id,
        "simulation_agent_id": agent_id,
        "type": "ingest",
    }
    # An operator who disabled or deleted the key has stopped the export, and
    # minting a new key would undo that. One read sees live and deleted rows
    # alike (``_base_manager`` also ignores the request's workspace context;
    # the lookup names both ids), so a delete cannot slip between a check and
    # a create. A live row sorts first. A deleted key stays stopped until
    # someone restores it.
    key = (
        OrgApiKey._base_manager.filter(**lookup)
        .order_by("deleted", "-created_at")
        .first()
    )
    if key is None:
        # Two first launches of one agent race on the unique constraint;
        # ``get_or_create`` itself re-reads the winner's row when its insert
        # loses.
        key, _ = OrgApiKey.no_workspace_objects.get_or_create(
            **lookup,
            deleted=False,
            defaults={"name": f"{_EXPORT_KEY_NAME} {agent_id}", "user": None},
        )
    if not key.secret_key:
        return None
    return ExportCredentials(
        key.api_key, key.secret_key, key.enabled and not key.deleted
    )


def emit_spans_to_collector(
    spans: list[dict[str, Any]],
    *,
    project_name: str,
    project_type: str,
    organization_id: str,
    workspace_id: str | None,
    service_name: str = "fi-simulation",
    workspace_key: bool = False,
    resource_attributes: dict[str, Any] | None = None,
) -> int:
    """Export ``spans`` to the collector; returns the count exported, 0 on failure.

    Best-effort. With ``workspace_key``, the spans go with the key of
    ``workspace_id`` (or of the org's default workspace when it is None), so
    the collector resolves ``project_name`` in that workspace; otherwise with
    the org's system key.
    """
    if not spans:
        return 0
    if workspace_key:
        # A project with no workspace belongs to the org's default workspace.
        workspace_id = workspace_id or _default_workspace_id(organization_id)
        credentials = resolve_workspace_emit_credentials(organization_id, workspace_id)
    else:
        credentials = resolve_system_emit_credentials(organization_id, workspace_id)
    if credentials is None:
        logger.warning("collector_emit_no_credentials", organization_id=organization_id)
        return 0
    api_key, secret_key = credentials
    from simulate.services.sim_collector_emit import export_sim_spans

    return export_sim_spans(
        spans,
        project_name=project_name,
        project_type=project_type,
        api_key=api_key,
        secret_key=secret_key,
        service_name=service_name,
        resource_attributes=resource_attributes,
    )

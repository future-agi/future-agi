"""Shared revocation and tenant-access checks for MCP OAuth grants and tokens."""

from __future__ import annotations

import hmac
from datetime import UTC, datetime
from typing import Any

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from mcp_server.models.connection import MCPConnection
from mcp_server.models.tool_config import MCPToolGroupConfig


def _all_connections() -> QuerySet[MCPConnection]:
    """Return every MCPConnection row, ignoring workspace context and soft-delete."""
    qs: QuerySet[MCPConnection] = QuerySet(model=MCPConnection)
    return qs


def _all_api_keys() -> QuerySet[OrgApiKey]:
    """Return every OrgApiKey row, ignoring workspace context and soft-delete."""
    qs: QuerySet[OrgApiKey] = QuerySet(model=OrgApiKey)
    return qs


def resolve_accessible_workspace(
    user: Any,
    organization: Any,
    claimed_workspace_id: Any,
) -> tuple[Workspace | None, bool]:
    """Resolve an active workspace in ``organization`` that ``user`` can access.

    When ``claimed_workspace_id`` is supplied, only that workspace is accepted.
    When omitted, an organization-wide role resolves the active default workspace
    and a workspace-scoped member resolves their first active accessible workspace.
    """
    membership = user.get_membership(organization)
    has_global_access = user.has_global_workspace_access(organization)

    if claimed_workspace_id:
        try:
            workspace: Workspace | None = Workspace.no_workspace_objects.filter(
                id=claimed_workspace_id,
                organization=organization,
                is_active=True,
            ).first()
        except (ValueError, ValidationError):
            return None, False
        if workspace is None:
            return None, False
        if not has_global_access:
            ws_memberships = WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace,
                user=user,
                is_active=True,
            )
            if membership is not None:
                ws_memberships = ws_memberships.filter(
                    Q(organization_membership=membership)
                    | Q(organization_membership__isnull=True)
                )
            if not ws_memberships.exists():
                return None, False
        return workspace, True

    workspaces = Workspace.no_workspace_objects.filter(
        organization=organization,
        is_active=True,
    )
    if has_global_access:
        workspace = workspaces.filter(is_default=True).first()
    else:
        member_filter = (
            Q(memberships__organization_membership=membership)
            | Q(memberships__organization_membership__isnull=True)
            if membership is not None
            else Q()
        )
        workspace = (
            workspaces.filter(
                member_filter,
                memberships__user=user,
                memberships__is_active=True,
                memberships__deleted=False,
            )
            .order_by("-is_default", "created_at", "pk")
            .first()
        )
    if workspace is None:
        return None, False
    return workspace, True


def connection_api_key_is_usable(connection: MCPConnection) -> bool:
    """Whether any OrgApiKey attached to ``connection`` is still active and valid."""
    if connection.api_key_id is None:
        return True
    key = (
        _all_api_keys()
        .filter(
            pk=connection.api_key_id,
            organization_id=connection.organization_id,
            deleted=False,
            enabled=True,
        )
        .first()
    )
    if key is None or key.is_expired:
        return False
    return True


def _connection_deleted_since(
    user: Any,
    workspace: Workspace,
    issued_at: datetime | float | None,
) -> bool:
    """Whether an MCPConnection for ``(user, workspace)`` was soft-deleted
    at or after ``issued_at`` (or soft-deleted without a recorded timestamp)."""
    deleted_qs = _all_connections().filter(
        user=user,
        workspace=workspace,
        deleted=True,
    )
    if issued_at is None:
        return bool(deleted_qs.exists())
    if isinstance(issued_at, (int, float)):
        issued_dt = datetime.fromtimestamp(issued_at, tz=UTC)
    else:
        issued_dt = issued_at
    return bool(
        deleted_qs.filter(
            Q(deleted_at__gte=issued_dt) | Q(deleted_at__isnull=True)
        ).exists()
    )


def connection_is_usable(
    user: Any,
    organization: Any,
    workspace: Workspace,
    *,
    connection_id: Any = None,
    require_row: bool = False,
    expected_db_token: str | None = None,
) -> bool:
    """Whether the MCPConnection backing a grant or token is still active."""
    connection: MCPConnection | None
    if connection_id:
        try:
            connection = MCPConnection.no_workspace_objects.filter(
                pk=connection_id,
                user=user,
                organization=organization,
                workspace=workspace,
                deleted=False,
            ).first()
        except (ValueError, ValidationError):
            return False
        if connection is None:
            return False
    else:
        connection = MCPConnection.no_workspace_objects.filter(
            user=user,
            workspace=workspace,
            deleted=False,
        ).first()
        if connection is None:
            if require_row:
                return False
            return not _connection_deleted_since(user, workspace, None)
        if connection.organization_id != organization.id:
            return False

    if not connection.is_active:
        return False
    if not connection_api_key_is_usable(connection):
        return False
    if expected_db_token is not None:
        stored = connection.oauth_token_encrypted or ""
        if not hmac.compare_digest(stored, expected_db_token):
            return False
    return True


def grant_connection_is_usable(
    user: Any,
    organization: Any,
    workspace: Workspace,
    *,
    connection_id: Any = None,
    issued_at: datetime | float | None = None,
) -> bool:
    """Whether an authorization code's connection has not been disabled or
    deleted since the code was issued."""
    if connection_id:
        return connection_is_usable(
            user,
            organization,
            workspace,
            connection_id=connection_id,
            require_row=True,
        )
    if _connection_deleted_since(user, workspace, issued_at):
        return False
    connection: MCPConnection | None = MCPConnection.no_workspace_objects.filter(
        user=user,
        workspace=workspace,
        deleted=False,
    ).first()
    if connection is None:
        return True
    if connection.organization_id != organization.id:
        return False
    if not connection.is_active:
        return False
    return connection_api_key_is_usable(connection)


def ensure_active_grant_connection(
    user: Any,
    organization: Any,
    workspace: Workspace,
    *,
    connection_id: Any = None,
    issued_at: datetime | float | None = None,
    lock: bool = False,
) -> MCPConnection | None:
    """Resolve or create an active MCPConnection for an authorization-code exchange.

    Refuses disabled, API-key-revoked, missing pinned, or post-issuance-deleted
    connections instead of silently re-enabling or recreating them.
    """
    qs = MCPConnection.no_workspace_objects.all()
    if lock:
        qs = qs.select_for_update(of=("self",))

    connection: MCPConnection | None
    if connection_id:
        try:
            connection = qs.filter(
                pk=connection_id,
                user=user,
                organization=organization,
                workspace=workspace,
                deleted=False,
            ).first()
        except (ValueError, ValidationError):
            return None
        if (
            connection is None
            or not connection.is_active
            or not connection_api_key_is_usable(connection)
        ):
            return None
        MCPToolGroupConfig.no_workspace_objects.get_or_create(connection=connection)
        return connection

    if _connection_deleted_since(user, workspace, issued_at):
        return None

    connection = qs.filter(
        user=user,
        workspace=workspace,
        deleted=False,
    ).first()

    if connection is None:
        try:
            with transaction.atomic():
                connection = MCPConnection.no_workspace_objects.create(
                    user=user,
                    organization=organization,
                    workspace=workspace,
                    is_active=True,
                )
        except IntegrityError:
            connection = qs.filter(
                user=user,
                workspace=workspace,
                deleted=False,
            ).first()
            if connection is None:
                return None

    if (
        connection.organization_id != organization.id
        or not connection.is_active
        or not connection_api_key_is_usable(connection)
    ):
        return None

    MCPToolGroupConfig.no_workspace_objects.get_or_create(connection=connection)
    return connection

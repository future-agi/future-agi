"""Shared revocation and tenant-access checks for MCP OAuth grants and tokens."""

from __future__ import annotations

import hmac
import secrets
from datetime import UTC, datetime
from typing import Any

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from mcp_server.models.connection import MCPConnection
from mcp_server.models.tool_config import MCPToolGroupConfig

# Cache key prefixes for connection disable generations and legacy code bindings.
CONNECTION_GENERATION_PREFIX = "mcp_oauth_conn_gen:"
CONNECTION_DISABLED_AT_PREFIX = "mcp_oauth_conn_disabled_at:"
LEGACY_CODE_BINDING_PREFIX = "mcp_oauth_legacy_code:"
LEGACY_CODE_TTL = 10 * 60


def _tokens_equal(left: str, right: str) -> bool:
    """Constant-time comparison over UTF-8 bytes so non-ASCII input returns False."""
    try:
        return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
    except (TypeError, UnicodeEncodeError):
        return False


def connection_generation_key(connection_id: Any) -> str:
    """Cache key storing the active disable generation for an MCPConnection."""
    return f"{CONNECTION_GENERATION_PREFIX}{connection_id}"


def get_connection_generation(connection_id: Any) -> str | None:
    """Return the current disable generation for ``connection_id``, or None."""
    value = cache.get(connection_generation_key(connection_id))
    return value if isinstance(value, str) and value else None


def ensure_connection_generation(connection_id: Any) -> str:
    """Return the connection's current disable generation, creating one if absent."""
    key = connection_generation_key(connection_id)
    for _ in range(5):
        existing = cache.get(key)
        if isinstance(existing, str) and existing:
            return existing
        candidate = secrets.token_urlsafe(16)
        if cache.add(key, candidate, timeout=None):
            return candidate
    candidate = secrets.token_urlsafe(16)
    cache.set(key, candidate, timeout=None)
    return candidate


def bump_connection_generation(connection_id: Any) -> str:
    """Advance the disable generation for ``connection_id`` to end earlier grants."""
    new_generation = secrets.token_urlsafe(16)
    cache.set(connection_generation_key(connection_id), new_generation, timeout=None)
    cache.set(
        f"{CONNECTION_DISABLED_AT_PREFIX}{connection_id}",
        timezone.now().timestamp(),
        timeout=None,
    )
    return new_generation


def connection_generation_matches(
    connection_id: Any,
    expected_generation: Any,
) -> bool:
    """Whether ``expected_generation`` matches the connection's current generation."""
    if not isinstance(expected_generation, str) or not expected_generation:
        return False
    current = get_connection_generation(connection_id)
    if current is None:
        return False
    return _tokens_equal(current, expected_generation)


def connection_disabled_since(
    connection_id: Any,
    issued_at: datetime | float | None,
) -> bool:
    """Whether ``connection_id`` was disabled at or after ``issued_at``."""
    disabled_at = cache.get(f"{CONNECTION_DISABLED_AT_PREFIX}{connection_id}")
    if not isinstance(disabled_at, (int, float)):
        return False
    if issued_at is None:
        return True
    if isinstance(issued_at, datetime):
        issued_ts = issued_at.timestamp()
    else:
        issued_ts = float(issued_at)
    return float(disabled_at) >= issued_ts


def record_legacy_code_binding(code_id: Any, connection: MCPConnection) -> None:
    """Record the connection generation and linked API key for a legacy auth code."""
    cache.set(
        f"{LEGACY_CODE_BINDING_PREFIX}{code_id}",
        {
            "connection_id": str(connection.pk),
            "connection_generation": ensure_connection_generation(connection.pk),
            "api_key_id": (
                str(connection.api_key_id)
                if connection.api_key_id is not None
                else None
            ),
        },
        timeout=LEGACY_CODE_TTL,
    )


def get_legacy_code_binding(code_id: Any) -> dict[str, Any] | None:
    """Return cached connection binding metadata for a legacy auth code, if present."""
    data = cache.get(f"{LEGACY_CODE_BINDING_PREFIX}{code_id}")
    return data if isinstance(data, dict) else None


def invalidate_connections_for_api_key(api_key_id: Any) -> None:
    """Invalidate grants on connections linked to an OrgApiKey before hard delete."""
    if not api_key_id:
        return
    conn_ids = list(
        _all_connections().filter(api_key_id=api_key_id).values_list("pk", flat=True)
    )
    if not conn_ids:
        return
    _all_connections().filter(pk__in=conn_ids).update(
        oauth_token_encrypted=None,
        oauth_token_expires_at=None,
        oauth_refresh_token_encrypted=None,
    )
    for conn_id in conn_ids:
        bump_connection_generation(conn_id)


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


def connection_api_key_is_usable(
    connection: MCPConnection,
    *,
    expected_api_key_id: Any = None,
) -> bool:
    """Whether any OrgApiKey attached to or bound on ``connection`` is still usable."""
    if expected_api_key_id is not None:
        if connection.api_key_id is None:
            return False
        if str(connection.api_key_id) != str(expected_api_key_id):
            return False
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
    expected_generation: str | None = None,
    require_generation: bool = False,
    expected_api_key_id: Any = None,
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
    if not connection_api_key_is_usable(
        connection, expected_api_key_id=expected_api_key_id
    ):
        return False
    if require_generation or expected_generation is not None:
        if not connection_generation_matches(connection.pk, expected_generation):
            return False
    if expected_db_token is not None:
        stored = connection.oauth_token_encrypted or ""
        if not _tokens_equal(stored, expected_db_token):
            return False
    return True


def grant_connection_is_usable(
    user: Any,
    organization: Any,
    workspace: Workspace,
    *,
    connection_id: Any = None,
    expected_generation: str | None = None,
    expected_api_key_id: Any = None,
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
            expected_generation=expected_generation,
            require_generation=expected_generation is not None,
            expected_api_key_id=expected_api_key_id,
        )
    if _connection_deleted_since(user, workspace, issued_at):
        return False
    connection: MCPConnection | None = MCPConnection.no_workspace_objects.filter(
        user=user,
        workspace=workspace,
        deleted=False,
    ).first()
    if connection is None:
        return expected_api_key_id is None
    if connection.organization_id != organization.id:
        return False
    if not connection.is_active:
        return False
    if not connection_api_key_is_usable(
        connection, expected_api_key_id=expected_api_key_id
    ):
        return False
    if expected_generation is not None and not connection_generation_matches(
        connection.pk, expected_generation
    ):
        return False
    if connection_disabled_since(connection.pk, issued_at):
        return False
    return True


def ensure_active_grant_connection(
    user: Any,
    organization: Any,
    workspace: Workspace,
    *,
    connection_id: Any = None,
    expected_generation: str | None = None,
    expected_api_key_id: Any = None,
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
            or not connection_api_key_is_usable(
                connection, expected_api_key_id=expected_api_key_id
            )
            or (
                expected_generation is not None
                and not connection_generation_matches(
                    connection.pk, expected_generation
                )
            )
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

    created = False
    if connection is None:
        if expected_api_key_id is not None:
            return None
        try:
            with transaction.atomic():
                connection = MCPConnection.no_workspace_objects.create(
                    user=user,
                    organization=organization,
                    workspace=workspace,
                    is_active=True,
                )
                created = True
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
        or not connection_api_key_is_usable(
            connection, expected_api_key_id=expected_api_key_id
        )
        or (
            expected_generation is not None
            and not connection_generation_matches(connection.pk, expected_generation)
        )
        or (not created and connection_disabled_since(connection.pk, issued_at))
    ):
        return None

    MCPToolGroupConfig.no_workspace_objects.get_or_create(connection=connection)
    return connection

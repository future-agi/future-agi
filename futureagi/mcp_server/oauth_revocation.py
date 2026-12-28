"""Shared revocation and tenant-access checks for MCP OAuth grants and tokens."""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import partial
from typing import Any

import structlog
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from mcp_server.models.connection import MCPConnection
from mcp_server.models.tool_config import MCPToolGroupConfig

logger = structlog.get_logger(__name__)

_CACHE_ERRORS = (
    ConnectionInterrupted,
    RedisError,
    ConnectionError,
    TimeoutError,
    OSError,
)

# Cache key prefixes for connection disable generations, deactivation cutoffs,
# and legacy code bindings.
CONNECTION_GENERATION_PREFIX = "mcp_oauth_conn_gen:"
CONNECTION_DISABLED_AT_PREFIX = "mcp_oauth_conn_disabled_at:"
USER_REVOKED_BEFORE_PREFIX = "mcp_oauth_user_revoked_before:"
USER_ORG_REVOKED_BEFORE_PREFIX = "mcp_oauth_user_org_revoked_before:"
PRINCIPAL_CUTOFF_TTL = 30 * 24 * 3600
LEGACY_CODE_BINDING_PREFIX = "mcp_oauth_legacy_code:"
LEGACY_CODE_TTL = 10 * 60

_AT_COMMIT: ContextVar[bool] = ContextVar("mcp_cache_revocation_at_commit")


@contextmanager
def cache_revocation_at_commit() -> Iterator[None]:
    """Inside this block a revocation changes the rows at once and the cache only
    when the transaction commits.

    The cache does not roll back, so an erase that is refused after its deletes
    would end the sign-ins of people who stay. Nobody gets in meanwhile: a request
    also needs the rows, which the commit removes."""
    token = _AT_COMMIT.set(True)
    try:
        yield
    finally:
        _AT_COMMIT.reset(token)


def _revoke_in_cache(revoke: Callable[[], int]) -> int:
    """Run ``revoke`` and return its count, or 0 when it waits for the commit."""
    if _AT_COMMIT.get(False):
        transaction.on_commit(revoke, robust=True)
        return 0
    return revoke()


def _sync_connections(generations: list[tuple[Any, int]], disabled_at: datetime) -> int:
    for connection_id, generation in generations:
        sync_connection_revocation_cache(
            connection_id, str(generation), disabled_at=disabled_at
        )
    return len(generations)


def _tokens_equal(left: str, right: str) -> bool:
    """Constant-time comparison over UTF-8 bytes so non-ASCII input returns False."""
    try:
        return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
    except (TypeError, UnicodeEncodeError):
        return False


def connection_generation_key(connection_id: Any) -> str:
    """Cache key storing the active disable generation for an MCPConnection."""
    return f"{CONNECTION_GENERATION_PREFIX}{connection_id}"


def sync_connection_revocation_cache(
    connection_id: Any,
    generation: str,
    *,
    disabled_at: datetime | None = None,
) -> None:
    """Write the authoritative DB generation and disabled timestamp to cache.

    Best-effort: Postgres already holds the authoritative revocation state, so a
    cache outage must not abort or roll back deactivation.
    """
    try:
        cache.set(connection_generation_key(connection_id), generation, timeout=None)
        if disabled_at is not None:
            cache.set(
                f"{CONNECTION_DISABLED_AT_PREFIX}{connection_id}",
                disabled_at.timestamp(),
                timeout=None,
            )
    except _CACHE_ERRORS as exc:
        logger.warning(
            "mcp_oauth_connection_cache_sync_failed",
            connection_id=str(connection_id),
            error_type=type(exc).__name__,
        )


def record_principal_revocation_cutoff(
    *,
    user_id: Any = None,
    organization_id: Any = None,
    revoked_at: datetime | None = None,
) -> None:
    """Record a best-effort deactivation cutoff timestamp in cache."""
    if user_id is None:
        return
    cutoff_ts = (revoked_at or timezone.now()).timestamp()
    key = (
        f"{USER_ORG_REVOKED_BEFORE_PREFIX}{user_id}:{organization_id}"
        if organization_id is not None
        else f"{USER_REVOKED_BEFORE_PREFIX}{user_id}"
    )
    try:
        existing = cache.get(key)
        if isinstance(existing, (int, float)):
            cutoff_ts = max(float(existing), cutoff_ts)
        cache.set(key, cutoff_ts, timeout=PRINCIPAL_CUTOFF_TTL)
    except _CACHE_ERRORS as exc:
        logger.warning(
            "mcp_oauth_revocation_cutoff_cache_error",
            user_id=str(user_id),
            organization_id=str(organization_id)
            if organization_id is not None
            else None,
            error_type=type(exc).__name__,
        )


def _parse_issued_ts(issued_at: datetime | str | int | float | None) -> float | None:
    """Convert an issuance timestamp to POSIX seconds, or None if missing/invalid."""
    if issued_at is None:
        return None
    if isinstance(issued_at, datetime):
        return issued_at.timestamp()
    if isinstance(issued_at, (int, float)) and not isinstance(issued_at, bool):
        return float(issued_at)
    if isinstance(issued_at, str) and issued_at:
        try:
            dt = datetime.fromisoformat(issued_at)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    return None


def principal_revoked_since(
    user_id: Any,
    organization_id: Any,
    issued_at: datetime | str | int | float | None,
    *,
    fail_open_on_cache_error: bool = False,
) -> bool:
    """Whether ``user_id`` (globally or in ``organization_id``) was deactivated
    at or after ``issued_at``."""
    if user_id is None:
        return False
    keys = [f"{USER_REVOKED_BEFORE_PREFIX}{user_id}"]
    if organization_id is not None:
        keys.append(f"{USER_ORG_REVOKED_BEFORE_PREFIX}{user_id}:{organization_id}")
    cutoffs: list[float] = []
    for key in keys:
        try:
            raw = cache.get(key)
        except _CACHE_ERRORS as exc:
            if fail_open_on_cache_error:
                logger.warning(
                    "mcp_oauth_revocation_cutoff_read_failed",
                    user_id=str(user_id),
                    error_type=type(exc).__name__,
                )
                return False
            raise
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            cutoffs.append(float(raw))
    if not cutoffs:
        return False
    issued_ts = _parse_issued_ts(issued_at)
    if issued_ts is None:
        return True
    return max(cutoffs) >= issued_ts


def _db_connection_generation(connection_id: Any) -> str | None:
    """Read ``oauth_generation`` directly from Postgres, or None if missing."""
    try:
        db_gen = (
            _all_connections()
            .filter(pk=connection_id)
            .values_list("oauth_generation", flat=True)
            .first()
        )
    except (ValueError, ValidationError):
        return None
    if db_gen is None:
        return None
    gen_str = str(db_gen)
    try:
        cache.set(connection_generation_key(connection_id), gen_str, timeout=None)
    except _CACHE_ERRORS as exc:
        logger.warning(
            "mcp_oauth_connection_generation_cache_write_failed",
            connection_id=str(connection_id),
            error_type=type(exc).__name__,
        )
    return gen_str


def _db_connection_disabled_ts(connection_id: Any) -> float | None:
    """Read ``oauth_disabled_at`` directly from Postgres, or None if unset."""
    try:
        disabled_at = (
            _all_connections()
            .filter(pk=connection_id)
            .values_list("oauth_disabled_at", flat=True)
            .first()
        )
    except (ValueError, ValidationError):
        return None
    if disabled_at is None:
        return None
    ts = disabled_at.timestamp()
    try:
        cache.set(f"{CONNECTION_DISABLED_AT_PREFIX}{connection_id}", ts, timeout=None)
    except _CACHE_ERRORS as exc:
        logger.warning(
            "mcp_oauth_connection_disabled_ts_cache_write_failed",
            connection_id=str(connection_id),
            error_type=type(exc).__name__,
        )
    return ts


def get_connection_generation(
    connection_id: Any,
    *,
    connection: MCPConnection | None = None,
) -> str | None:
    """Return the current disable generation for ``connection_id``, or None.

    Postgres ``MCPConnection.oauth_generation`` is the source of truth so
    grants survive cache evictions and standalone Redis restarts. Cache is used
    only as a read-through accelerator when the caller has not already loaded
    the row.
    """
    if connection is not None:
        gen_str = str(connection.oauth_generation)
        try:
            if cache.get(connection_generation_key(connection_id)) != gen_str:
                cache.set(
                    connection_generation_key(connection_id), gen_str, timeout=None
                )
        except _CACHE_ERRORS as exc:
            logger.warning(
                "mcp_oauth_connection_generation_cache_sync_failed",
                connection_id=str(connection_id),
                error_type=type(exc).__name__,
            )
        return gen_str
    try:
        value = cache.get(connection_generation_key(connection_id))
    except _CACHE_ERRORS as exc:
        logger.warning(
            "mcp_oauth_connection_generation_cache_read_failed",
            connection_id=str(connection_id),
            error_type=type(exc).__name__,
        )
        value = None
    if isinstance(value, str) and value:
        return value
    return _db_connection_generation(connection_id)


def ensure_connection_generation(
    connection_id: Any,
    *,
    connection: MCPConnection | None = None,
) -> str:
    """Return the connection's current disable generation, backed by Postgres."""
    existing = get_connection_generation(connection_id, connection=connection)
    if existing is not None:
        return existing
    # Fallback only for synthetic non-database IDs in isolated unit tests.
    key = connection_generation_key(connection_id)
    for _ in range(5):
        cached = cache.get(key)
        if isinstance(cached, str) and cached:
            return cached
        candidate = secrets.token_urlsafe(16)
        if cache.add(key, candidate, timeout=None):
            return candidate
    candidate = secrets.token_urlsafe(16)
    cache.set(key, candidate, timeout=None)
    return candidate


def bump_connection_generation(connection_id: Any) -> str:
    """Advance the disable generation for ``connection_id`` in Postgres and cache."""
    now = timezone.now()
    updated = 0
    try:
        updated = (
            _all_connections()
            .filter(pk=connection_id)
            .update(
                oauth_generation=F("oauth_generation") + 1,
                oauth_disabled_at=now,
            )
        )
    except (ValueError, ValidationError):
        updated = 0

    if updated:
        db_gen = _db_connection_generation(connection_id)
        if db_gen is not None:
            sync_connection_revocation_cache(connection_id, db_gen, disabled_at=now)
            return db_gen

    new_generation = secrets.token_urlsafe(16)
    sync_connection_revocation_cache(connection_id, new_generation, disabled_at=now)
    return new_generation


def connection_generation_matches(
    connection_id: Any,
    expected_generation: Any,
    *,
    connection: MCPConnection | None = None,
) -> bool:
    """Whether ``expected_generation`` matches the connection's current generation."""
    if isinstance(expected_generation, bool) or not isinstance(
        expected_generation, (str, int)
    ):
        return False
    expected_str = str(expected_generation)
    if not expected_str:
        return False
    current = get_connection_generation(connection_id, connection=connection)
    if current is None:
        return False
    return _tokens_equal(current, expected_str)


def connection_disabled_since(
    connection_id: Any,
    issued_at: datetime | float | None,
    *,
    connection: MCPConnection | None = None,
) -> bool:
    """Whether ``connection_id`` was disabled at or after ``issued_at``."""
    db_ts: float | None = None
    if connection is not None:
        if connection.oauth_disabled_at is not None:
            db_ts = connection.oauth_disabled_at.timestamp()
    else:
        db_ts = _db_connection_disabled_ts(connection_id)

    try:
        cached_raw = cache.get(f"{CONNECTION_DISABLED_AT_PREFIX}{connection_id}")
    except _CACHE_ERRORS as exc:
        logger.warning(
            "mcp_oauth_connection_disabled_ts_cache_read_failed",
            connection_id=str(connection_id),
            error_type=type(exc).__name__,
        )
        cached_raw = None
    cache_ts = float(cached_raw) if isinstance(cached_raw, (int, float)) else None

    if db_ts is not None and cache_ts is not None:
        disabled_ts = max(db_ts, cache_ts)
    elif db_ts is not None:
        disabled_ts = db_ts
    elif cache_ts is not None:
        disabled_ts = cache_ts
    else:
        return False

    if issued_at is None:
        return True
    if isinstance(issued_at, datetime):
        issued_ts = issued_at.timestamp()
    else:
        issued_ts = float(issued_at)
    return disabled_ts >= issued_ts


def record_legacy_code_binding(code_id: Any, connection: MCPConnection) -> None:
    """Record the connection generation and linked API key for a legacy auth code."""
    cache.set(
        f"{LEGACY_CODE_BINDING_PREFIX}{code_id}",
        {
            "connection_id": str(connection.pk),
            "connection_generation": ensure_connection_generation(
                connection.pk, connection=connection
            ),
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
    now = timezone.now()
    _all_connections().filter(pk__in=conn_ids).update(
        oauth_token_encrypted=None,
        oauth_token_expires_at=None,
        oauth_refresh_token_encrypted=None,
        oauth_generation=F("oauth_generation") + 1,
        oauth_disabled_at=now,
    )
    from mcp_server.refresh_tokens import revoke_connection_refresh_families

    revoke_connection_refresh_families(conn_ids, reason="api_key_revoked", now=now)
    generations = list(
        _all_connections().filter(pk__in=conn_ids).values_list("pk", "oauth_generation")
    )
    _revoke_in_cache(partial(_sync_connections, generations, now))


def revoke_mcp_oauth_grants(
    *, user_id: Any = None, organization_id: Any = None
) -> dict[str, int]:
    """Revoke DB MCPConnection OAuth tokens and indexed SDK cache grants for a user and/or org."""
    if user_id is None and organization_id is None:
        raise ValueError("Provide at least one of user_id or organization_id.")

    qs = _all_connections()
    if user_id is not None:
        qs = qs.filter(user_id=user_id)
    if organization_id is not None:
        qs = qs.filter(organization_id=organization_id)

    conn_ids = list(qs.values_list("pk", flat=True))
    now = timezone.now()
    if conn_ids:
        _all_connections().filter(pk__in=conn_ids).update(
            oauth_token_encrypted=None,
            oauth_token_expires_at=None,
            oauth_refresh_token_encrypted=None,
            oauth_generation=F("oauth_generation") + 1,
            oauth_disabled_at=now,
        )
        from mcp_server.refresh_tokens import revoke_connection_refresh_families

        revoke_connection_refresh_families(
            conn_ids, reason="principal_revoked", now=now
        )
        generations = list(
            _all_connections()
            .filter(pk__in=conn_ids)
            .values_list("pk", "oauth_generation")
        )
        _revoke_in_cache(partial(_sync_connections, generations, now))

    return {
        "connections_revoked": len(conn_ids),
        "cache_grants_revoked": _revoke_in_cache(
            partial(_revoke_cached_grants, user_id, organization_id)
        ),
    }


def _revoke_cached_grants(user_id: Any, organization_id: Any) -> int:
    """End the grants in the cache and refuse every token issued until now."""
    from mcp_server.oauth_provider import purge_indexed_oauth_grants

    record_principal_revocation_cutoff(user_id=user_id, organization_id=organization_id)
    try:
        return purge_indexed_oauth_grants(
            user_id=user_id, organization_id=organization_id
        )
    except _CACHE_ERRORS as exc:
        logger.warning(
            "mcp_oauth_purge_indexed_grants_failed",
            user_id=str(user_id) if user_id is not None else None,
            organization_id=str(organization_id)
            if organization_id is not None
            else None,
            error_type=type(exc).__name__,
        )
        return 0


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
        if not connection_generation_matches(
            connection.pk, expected_generation, connection=connection
        ):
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
        connection.pk, expected_generation, connection=connection
    ):
        return False
    if connection_disabled_since(connection.pk, issued_at, connection=connection):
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
                    connection.pk, expected_generation, connection=connection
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
            and not connection_generation_matches(
                connection.pk, expected_generation, connection=connection
            )
        )
        or (
            not created
            and connection_disabled_since(
                connection.pk, issued_at, connection=connection
            )
        )
    ):
        return None

    MCPToolGroupConfig.no_workspace_objects.get_or_create(connection=connection)
    return connection

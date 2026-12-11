"""Shared helpers for MCP usage tracking (used by both transport.py and mcp_app.py)."""

import json
import uuid

import structlog
from django.db import IntegrityError, transaction
from rest_framework.exceptions import PermissionDenied

from mcp_server.constants import DEFAULT_TOOL_GROUPS
from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.models.usage import MCPUsageRecord
from tfc.ee_gating import FeatureUnavailable, check_ee_feature

logger = structlog.get_logger(__name__)


def owned_connections(user, organization):
    """Owner + tenant boundary, including legacy NULL-workspace rows.

    Workspace compatibility/default-manager rules are not an ownership check.
    Callers may further narrow this queryset, but may never omit either owner.
    """
    queryset = MCPConnection.no_workspace_objects.all()
    if not user or not user.is_authenticated or not organization:
        return queryset.none()
    return queryset.filter(user=user, organization=organization, deleted=False)


def get_connection(user, organization, workspace):
    """Read an exact workspace without creating or adopting a legacy row."""
    require_connection_scope(user, organization, workspace)
    return owned_connections(user, organization).filter(workspace=workspace).first()


def require_connection_scope(user, organization, workspace):
    """All connection use requires an explicit, internally consistent scope."""
    if (
        not user
        or not user.is_authenticated
        or not organization
        or workspace is None
        or workspace.organization_id != organization.pk
    ):
        raise PermissionDenied(
            "An explicit user, organization and workspace are required"
        )


def get_or_create_connection(user, organization, workspace, *, connection_mode="stdio"):
    """State-changing callers only; never create a NULL-workspace connection."""
    require_connection_scope(user, organization, workspace)
    try:
        with transaction.atomic():
            connection, _ = MCPConnection.no_workspace_objects.get_or_create(
                user=user,
                organization=organization,
                workspace=workspace,
                deleted=False,
                defaults={"connection_mode": connection_mode},
            )
            MCPToolGroupConfig.no_workspace_objects.get_or_create(connection=connection)
    except IntegrityError as exc:
        # The DB uniqueness constraint is user/workspace, not user/org/workspace.
        # An inconsistent legacy row must not be adopted or reassigned on conflict.
        raise PermissionDenied(
            "MCP connection scope conflicts with an existing row"
        ) from exc
    return connection


def get_or_create_session(connection, session_id=None, transport="stdio"):
    """Get or create an MCPSession.

    For stateless transports (streamable_http), reuses the most recent active
    session for the same connection instead of creating a new one per request.
    A session is considered "current" if it was active in the last 30 minutes.
    """
    from datetime import timedelta

    from django.db import transaction
    from django.db.models import Exists, OuterRef, Q
    from django.db.models.functions import Greatest
    from django.utils import timezone

    sessions = MCPSession.objects.filter(connection=connection, transport=transport)
    session = None
    if session_id:
        try:
            session = MCPSession.objects.get(id=session_id, connection=connection)
            if session.status == "revoked":
                raise PermissionDenied(
                    "MCP session has been revoked", code="session_revoked"
                )
            if session.status == "disconnected":
                session.status = "active"
                session.save(update_fields=["status", "last_activity_at"])
            return session
        except MCPSession.DoesNotExist:
            return _create_session(connection, transport)

    if session and session.status not in ("active", "disconnected"):
        return session

    now = timezone.now()
    cutoff = now - timedelta(minutes=30)
    active = sessions.filter(status="active")
    reusable = active.filter(last_activity_at__gte=cutoff)
    with transaction.atomic():
        if session:
            replacement = active.exclude(pk=session.pk).filter(
                started_at__gte=session.started_at
            )
            sessions.filter(
                ~Exists(replacement), pk=session.pk, status=session.status
            ).update(
                status="active",
                ended_at=None,
                last_activity_at=Greatest("last_activity_at", now),
            )

        # Close idle sessions and any duplicates left alongside the newest
        # reusable session. Break start-time ties consistently across callers.
        newer = reusable.filter(
            Q(started_at__gt=OuterRef("started_at"))
            | Q(started_at=OuterRef("started_at"), pk__gt=OuterRef("pk"))
        )
        active.filter(Q(last_activity_at__lt=cutoff) | Exists(newer)).update(
            status="disconnected", ended_at=now
        )
        # A competing admission may have replaced an idle session while the
        # update waited for its row lock.
        recent = reusable.order_by("-started_at", "-pk").first()
        if recent and active.filter(pk=recent.pk).update(
            last_activity_at=Greatest("last_activity_at", now)
        ):
            recent.last_activity_at = max(recent.last_activity_at, now)
            return recent
        return _create_session(connection, transport)


def _create_session(connection, transport):
    return MCPSession.objects.create(
        connection=connection,
        user=connection.user,
        organization=connection.organization,
        workspace=connection.workspace,
        transport=transport,
    )


def get_enabled_tools(connection):
    """Read a scoped connection's config, or unsaved defaults; never write on GET."""
    from mcp_server.generated_registry import registry

    config = None
    if connection is not None:
        try:
            config = connection.tool_config
        except MCPToolGroupConfig.DoesNotExist:
            pass

    enabled_groups = (
        config.enabled_groups if config is not None else DEFAULT_TOOL_GROUPS
    )
    disabled_tools = set(config.disabled_tools or []) if config is not None else set()
    entitled: dict[str, bool] = {}

    def has_entitlement(feature):
        if connection is None:
            return False
        if feature not in entitled:
            try:
                check_ee_feature(feature, org_id=str(connection.organization_id))
                entitled[feature] = True
            except FeatureUnavailable:
                entitled[feature] = False
        return entitled[feature]

    enabled_tool_names = set()
    for tool in registry.list_all():
        if (
            tool.group in enabled_groups
            and tool.name not in disabled_tools
            and tool.is_available()
            and (tool.entitlement is None or has_entitlement(tool.entitlement))
        ):
            enabled_tool_names.add(tool.name)

    return enabled_tool_names


class _UUIDEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, uuid.UUID):
            return str(obj)
        # Tool params may arrive as Pydantic model instances (FastMCP validates
        # nested fields like render_widget's WidgetConfig into model objects),
        # which json can't serialize natively.
        from pydantic import BaseModel as _PydanticBaseModel

        if isinstance(obj, _PydanticBaseModel):
            return obj.model_dump(mode="json")
        # Last-resort fallback so usage recording never crashes a tool call.
        try:
            return super().default(obj)
        except TypeError:
            return str(obj)


REDACTED = "[Filtered]"


def _param_name(key: object) -> str:
    return str(key).lower().replace("-", "_")


def _secret_param(key: object) -> bool:
    from tfc.logging.sentry import SENSITIVE_KEY_SUBSTRINGS

    name = _param_name(key)
    return any(
        part in name
        for part in (*SENSITIVE_KEY_SUBSTRINGS, "credential", "headers", "config_json")
    )


def _is_uuid_string(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _plain_identifier_or_count(key: object, value: object) -> bool:
    """Whether a name Sentry treats as sensitive holds an ordinary MCP value.

    Token counts, candidate ids and the version-id map of a candidate pair are
    not credentials, but only when the value has the expected shape.
    """
    name = _param_name(key)
    if name in ("max_tokens", "min_tokens"):
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "candidate_id":
        return _is_uuid_string(value)
    if name == "candidates":
        return (
            isinstance(value, dict)
            and bool(value)
            and all(_is_uuid_string(item) for item in value.values())
        )
    return False


def _value_map_param(key: object) -> bool:
    # One rule for usage records and Sentry, so neither keeps what the other drops.
    from tfc.logging.sentry import is_value_map_key

    return is_value_map_key(key)


def is_redacted_param(key: object) -> bool:
    """Whether a parameter's value is kept out of audit records and error text."""
    return _value_map_param(key) or _secret_param(key)


def redact_params(value: object) -> object:
    """Filter credentials whole, and every value of an env or values map, at any depth."""
    if isinstance(value, dict):
        redacted: dict[object, object] = {}
        for key, item in value.items():
            if _value_map_param(key):
                redacted[key] = (
                    dict.fromkeys(item, REDACTED)
                    if isinstance(item, dict)
                    else REDACTED
                )
            elif _secret_param(key) and not _plain_identifier_or_count(key, item):
                redacted[key] = REDACTED
            else:
                redacted[key] = redact_params(item)
        return redacted
    if isinstance(value, list):
        return [redact_params(item) for item in value]
    return value


def _sanitize_params(params):
    """Serialize audit parameters without persisting credentials or env values."""
    if params is None:
        return {}
    return redact_params(json.loads(json.dumps(params, cls=_UUIDEncoder)))


def record_usage(session, tool_name, tool_group, params, status, error_msg, latency_ms):
    """Record a tool call in MCPUsageRecord."""
    sanitized = _sanitize_params(params)
    # API/provider errors can echo input credentials. Keep these error details
    # in the caller's response, not the persistent analytics record.
    if error_msg and sanitized != json.loads(
        json.dumps(params or {}, cls=_UUIDEncoder)
    ):
        error_msg = (
            "Tool call failed; credential-bearing details omitted from audit log."
        )
    MCPUsageRecord.objects.create(
        session=session,
        organization=session.organization,
        workspace=session.workspace,
        user=session.user,
        tool_name=tool_name,
        tool_group=tool_group,
        request_params=sanitized,
        response_status=status,
        error_message=error_msg,
        latency_ms=latency_ms,
    )


def update_session_counters(session, is_error: bool):
    """Update session tool_call_count and error_count."""
    from django.db.models import F
    from django.utils import timezone

    MCPSession.objects.filter(pk=session.pk).update(
        tool_call_count=F("tool_call_count") + 1,
        error_count=F("error_count") + int(is_error),
        last_activity_at=timezone.now(),
    )

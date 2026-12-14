"""Platform helper compatibility layer for Falcon AI.

Dynamically delegates to platform modules (``tfc.utils.tenant_scope``,
``tracer.services.background_transport``, ``ai_tools.background``,
``sockets.member_sockets``, ``integrations.services.disconnect``,
``simulate.utils.snapshot_projection``, ``accounts.services.workspace_*``,
``agentic_eval.core.utils.paid_dispatch``) whenever present, and provides the
faithful equivalent behavior when running standalone against ``origin/dev``.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, cast
from uuid import UUID

from django.db.models import F, Model, OuterRef, Q, Subquery

from ai_tools.base import ToolResult
from tfc.constants.levels import Level

logger = logging.getLogger(__name__)


def _load_attr(module_name: str, attr_name: str, default: Any = None) -> Any:
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        return default
    return getattr(module, attr_name, default)


# ---------------------------------------------------------------------------
# Tenant scope (tfc.utils.tenant_scope)
# ---------------------------------------------------------------------------


def _has_membership_rows(user: Any, organization: Any = None) -> bool:
    from accounts.models.organization_membership import OrganizationMembership

    rows = OrganizationMembership._base_manager.filter(user=user)
    if organization is not None:
        rows = rows.filter(organization_id=getattr(organization, "pk", organization))
    return rows.exists()


def _stored_account(user: Any) -> bool:
    return isinstance(user, Model) and user.pk is not None and not user._state.adding


def user_organization(user: Any) -> Any:
    fn = _load_attr("tfc.utils.tenant_scope", "user_organization")
    if callable(fn):
        return fn(user)
    from accounts.models.organization_membership import OrganizationMembership

    if not _stored_account(user):
        return getattr(user, "organization", None)
    memberships = OrganizationMembership.no_workspace_objects.filter(user=user)
    legacy_id = getattr(user, "organization_id", None)
    if legacy_id is not None and (
        memberships.filter(organization_id=legacy_id, is_active=True).exists()
        or not _has_membership_rows(user)
    ):
        return user.organization
    membership = (
        memberships.filter(is_active=True).select_related("organization").first()
    )
    return membership.organization if membership is not None else None


def acts_in_organization(user: Any, organization: Any) -> bool:
    fn = _load_attr("tfc.utils.tenant_scope", "acts_in_organization")
    if callable(fn):
        return bool(fn(user, organization))
    from accounts.models.organization_membership import OrganizationMembership

    if user is None or organization is None:
        return False
    organization_id = getattr(organization, "pk", organization)
    if OrganizationMembership.no_workspace_objects.filter(
        user=user, organization_id=organization_id, is_active=True
    ).exists():
        return True
    return (
        getattr(user, "organization_id", None) is not None
        and str(user.organization_id) == str(organization_id)
        and not _has_membership_rows(user)
    )


def align_legacy_organization(user: Any, organization: Any) -> None:
    fn = _load_attr("tfc.utils.tenant_scope", "align_legacy_organization")
    if callable(fn):
        fn(user, organization)
        return
    if not _stored_account(user):
        return
    legacy_id = getattr(user, "organization_id", None)
    if legacy_id is None:
        return
    if organization is not None and str(organization.pk) == str(legacy_id):
        return
    if acts_in_organization(user, legacy_id):
        return
    user.organization = organization


def workspace_scope_q(workspace: Any, field: str = "workspace") -> Q:
    fn = _load_attr("tfc.utils.tenant_scope", "workspace_scope_q")
    if callable(fn):
        return cast(Q, fn(workspace, field=field))
    if workspace is None:
        return Q()
    if getattr(workspace, "is_default", False):
        scope = Q(**{field: workspace})
        organization_id = getattr(workspace, "organization_id", None)
        if organization_id is not None:
            scope |= Q(
                **{
                    f"{field}__is_default": True,
                    f"{field}__organization_id": organization_id,
                }
            )
        return scope | Q(**{f"{field}__isnull": True})
    return Q(**{field: workspace})


# ---------------------------------------------------------------------------
# Workspace landing & selection (accounts.services.workspace_*)
# ---------------------------------------------------------------------------


def accessible_workspace_selections(user: Any) -> Any:
    from django.db.models import Exists

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace

    fn = _load_attr(
        "accounts.services.workspace_selection", "accessible_workspace_selections"
    )
    if callable(fn):
        qs = fn(user)
    else:
        from accounts.models.workspace import WorkspaceMembership

        organizations = OrganizationMembership.no_workspace_objects.filter(
            user=user, is_active=True
        )
        global_organizations = organizations.filter(
            Q(level__gte=Level.ADMIN)
            | Q(
                level__isnull=True,
                role__in=[
                    role
                    for role, level in Level.STRING_TO_LEVEL.items()
                    if level >= Level.ADMIN
                ],
            )
        )
        joined = WorkspaceMembership.no_workspace_objects.filter(
            user=user, is_active=True
        )
        qs = Workspace.no_workspace_objects.filter(
            Q(organization_id__in=global_organizations.values("organization_id"))
            | Q(pk__in=joined.values("workspace_id")),
            organization_id__in=organizations.values("organization_id"),
            is_active=True,
        ).select_related("organization")

    legacy_org_id = getattr(user, "organization_id", None)
    if legacy_org_id is not None:
        legacy_qs = Workspace.no_workspace_objects.filter(
            ~Exists(OrganizationMembership._base_manager.filter(user=user)),
            organization_id=legacy_org_id,
            is_active=True,
        ).select_related("organization")
        return qs | legacy_qs
    return qs


def resolve_user_workspace(user: Any, organization: Any) -> Any:
    fn = _load_attr("accounts.services.workspace_landing", "resolve_user_workspace")
    if callable(fn):
        return fn(user, organization)
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership

    if user is None or organization is None:
        return None
    if not user.can_access_organization(organization):
        return None
    workspaces = Workspace.no_workspace_objects.filter(
        organization=organization, is_active=True
    ).select_related("organization")

    def accessible(workspace: Any) -> Any:
        if workspace is not None and user.can_access_workspace(workspace):
            return workspace
        return None

    config = User.objects.filter(pk=user.pk).values_list("config", flat=True).first()
    if not isinstance(config, dict):
        config = {}
    org_map = config.get("orgWorkspaceMap")
    org_preference = (
        org_map.get(str(organization.pk)) if isinstance(org_map, dict) else None
    )
    for candidate in (
        org_preference,
        config.get("currentWorkspaceId"),
        config.get("defaultWorkspaceId"),
    ):
        try:
            workspace_id = UUID(str(candidate))
        except (ValueError, TypeError, AttributeError):
            continue
        workspace = accessible(workspaces.filter(pk=workspace_id).first())
        if workspace is not None:
            return workspace

    workspace = accessible(workspaces.filter(is_default=True).first())
    if workspace is not None:
        return workspace

    joined_at = (
        WorkspaceMembership.no_workspace_objects.filter(
            user=user, workspace=OuterRef("pk"), is_active=True
        )
        .order_by("created_at")
        .values("created_at")[:1]
    )
    ordered = workspaces.annotate(joined_at=Subquery(joined_at)).order_by(
        F("joined_at").asc(nulls_last=True), "id"
    )
    for workspace in ordered.iterator():
        if accessible(workspace) is not None:
            return workspace
    return None


# ---------------------------------------------------------------------------
# Background transport & tool capability policy
# ---------------------------------------------------------------------------

_fallback_guard: ContextVar[Any] = ContextVar(
    "falcon_background_analysis_transport", default=None
)

BACKGROUND_TOOL_ALLOWLIST = {
    "explore_trace_legacy": "ai_tools.tools.tracing.explore_trace.ExploreTraceTool",
    "read_trace_span": "ai_tools.tools.tracing.read_trace_span.ReadTraceSpanTool",
    "submit_trace_finding": "ai_tools.tools.tracing.submit_trace_finding.SubmitTraceFindingTool",
    "submit_trace_scores": "ai_tools.tools.tracing.submit_trace_scores.SubmitTraceScoresTool",
}


def current_guard() -> Any:
    fn = _load_attr("tracer.services.background_transport", "current_guard")
    if callable(fn):
        return fn()
    return _fallback_guard.get()


@contextmanager
def analysis_transport_scope(guard: Any) -> Iterator[None]:
    fn = _load_attr("tracer.services.background_transport", "analysis_transport_scope")
    if callable(fn):
        with fn(guard):
            yield
        return
    token = _fallback_guard.set(guard if guard is not None else _fallback_guard.get())
    try:
        yield
    finally:
        _fallback_guard.reset(token)


def _budget(guard: Any, timeout: Any) -> Any:
    remaining = guard.remaining
    if remaining <= 0:
        guard.abort("analysis_deadline_exceeded")
    if isinstance(timeout, tuple):
        return tuple(min(t, remaining) if t is not None else remaining for t in timeout)
    return min(timeout, remaining) if timeout is not None else remaining


async def before_async_send(timeout: Any = None) -> Any:
    fn = _load_attr("tracer.services.background_transport", "before_async_send")
    if callable(fn):
        return await fn(timeout=timeout)
    guard = _fallback_guard.get()
    if guard is None:
        return timeout
    await guard.checkpoint()
    return _budget(guard, timeout)


def _cap_httpx(request: Any, timeout: Any) -> None:
    limits = request.extensions.setdefault("timeout", {})
    for key in ("connect", "read", "write", "pool"):
        value = limits.get(key)
        limits[key] = min(value, timeout) if value is not None else timeout


def _admission_event(name: str) -> bool:
    return name.endswith(".started") and any(
        part in name
        for part in ("send_", "connect_", "start_tls", "receive_response_headers")
    )


async def _httpx_request(request: Any) -> None:
    _cap_httpx(request, await before_async_send())

    async def trace(name: str, info: dict[str, Any]) -> None:
        if _admission_event(name):
            remaining = await before_async_send()
            _cap_httpx(request, remaining)
            if "timeout" in info:
                info["timeout"] = (
                    min(info["timeout"], remaining)
                    if info["timeout"] is not None
                    else remaining
                )

    request.extensions["trace"] = trace


def async_client_options() -> dict[str, Any]:
    fn = _load_attr("tracer.services.background_transport", "async_client_options")
    if callable(fn):
        return cast(dict[str, Any], fn())
    if _fallback_guard.get() is None:
        return {}
    return {"event_hooks": {"request": [_httpx_request]}}


def background_tool_denial(tool: Any, context: Any) -> ToolResult | None:
    fn = _load_attr("ai_tools.background", "background_tool_denial")
    if callable(fn):
        return cast(ToolResult | None, fn(tool, context))
    if (
        getattr(context, "background_analysis", None) is None
        and current_guard() is None
    ):
        return None
    cls = type(tool)
    identity = f"{cls.__module__}.{cls.__name__}"
    tool_name = getattr(tool, "name", None)
    if (
        isinstance(tool_name, str)
        and BACKGROUND_TOOL_ALLOWLIST.get(tool_name) == identity
    ):
        return None
    return ToolResult.error(
        "This tool is not allowed for background trace analysis.",
        error_code="background_tool_not_allowed",
    )


def background_tools(registry: Any, context: Any) -> tuple[Any, ...]:
    fn = _load_attr("ai_tools.background", "background_tools")
    if callable(fn):
        return cast(tuple[Any, ...], fn(registry, context))
    tools = []
    for name in BACKGROUND_TOOL_ALLOWLIST:
        tool = registry.get(name)
        if tool is None or background_tool_denial(tool, context) is not None:
            raise RuntimeError(f"Background analysis capability unavailable: {name}")
        tools.append(tool)
    return tuple(tools)


# ---------------------------------------------------------------------------
# Member socket mixin (sockets.member_sockets)
# ---------------------------------------------------------------------------

WS_CLOSE_SESSION_ENDED: int = _load_attr(
    "tfc.middleware.ws_session_guard", "WS_CLOSE_SESSION_ENDED", 4001
)


def _member_group_name(organization_id: Any, user_id: Any) -> str:
    return f"member_{organization_id}_{user_id}"


class _FallbackMemberSocketMixin:
    member_group: str | None = None
    scope: dict[str, Any]
    channel_layer: Any
    channel_name: str | None

    async def join_member_group(self, organization_id: Any) -> None:
        user = self.scope.get("user")
        if organization_id is None or user is None:
            return
        guard = self.scope.get("session_guard")
        if guard is not None:
            guard.serve_organization(organization_id)
        layer = getattr(self, "channel_layer", None)
        channel = getattr(self, "channel_name", None)
        if layer is None or channel is None:
            return
        group = _member_group_name(organization_id, user.id)
        await layer.group_add(group, channel)
        self.member_group = group

    async def leave_member_group(self) -> None:
        group, self.member_group = self.member_group, None
        if group is not None:
            await self.channel_layer.group_discard(group, self.channel_name)

    async def member_removed(self, event: Any) -> None:
        await self.close(code=WS_CLOSE_SESSION_ENDED)  # type: ignore[attr-defined]


MemberSocketMixin: Any = _load_attr(
    "sockets.member_sockets", "MemberSocketMixin", _FallbackMemberSocketMixin
)


# ---------------------------------------------------------------------------
# Credential disconnect helpers (integrations.services.disconnect)
# ---------------------------------------------------------------------------


def _after_commit(provider: str, revoke: Any) -> None:
    fn = _load_attr("integrations.services.disconnect", "_after_commit")
    if callable(fn):
        fn(provider, revoke)
        return
    try:
        status = revoke()
    except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
        status = "REVOCATION_FAILED"
    try:
        logger.info(
            "credential_revocation",
            extra={"provider": provider, "status": status},
        )
    except Exception:  # noqa: BLE001, S110 - fail closed; the cause is not exposed
        pass


def _unsupported() -> str:
    return "REVOCATION_UNSUPPORTED"


def _failed() -> str:
    return "REVOCATION_FAILED"


def _no_token() -> str:
    return "REVOCATION_NO_TOKEN"


# ---------------------------------------------------------------------------
# Snapshot secret scrubbing (simulate.utils.snapshot_projection)
# ---------------------------------------------------------------------------

_FALLBACK_SNAPSHOT_SECRET_KEYS = frozenset(
    {
        "api_key",
        "api_secret",
        "encrypted_api_key",
        "encrypted_api_secret",
        "livekit_api_key",
        "livekit_api_secret",
        "public_api_key",
        "vapi_public_key",
        "token",
        "password",
        "credentials",
        "credentials_legacy",
    }
)
_SNAPSHOT_DISPLAY_KEYS = frozenset(
    {"livekit_api_key", "livekit_api_secret", "token", "password"}
)

SNAPSHOT_SECRET_KEYS: frozenset[str] = _load_attr(
    "simulate.utils.snapshot_projection",
    "SNAPSHOT_SECRET_KEYS",
    _FALLBACK_SNAPSHOT_SECRET_KEYS,
)


def scrub_snapshot_secrets(snapshot: Any) -> Any:
    fn = _load_attr("simulate.utils.snapshot_projection", "scrub_snapshot_secrets")
    if callable(fn):
        return fn(snapshot)

    def project(value: Any, *, root: bool = False) -> Any:
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, item in value.items():
                if key in SNAPSHOT_SECRET_KEYS:
                    if root and key in _SNAPSHOT_DISPLAY_KEYS:
                        from agentcc.services.credential_manager import mask_key

                        result[key] = mask_key(
                            item if isinstance(item, str) else "****" if item else ""
                        )
                    continue
                result[key] = project(item)
            return result
        if isinstance(value, list):
            return [project(item) for item in value]
        return deepcopy(value)

    return project(snapshot, root=True)


# ---------------------------------------------------------------------------
# Paid dispatch tracking (agentic_eval.core.utils.paid_dispatch)
# ---------------------------------------------------------------------------


def dispatch_worker(function: Any) -> Any:
    fn = _load_attr("agentic_eval.core.utils.paid_dispatch", "dispatch_worker")
    if callable(fn):
        return fn(function)
    return function


def mark_paid_dispatch() -> None:
    fn = _load_attr("agentic_eval.core.utils.paid_dispatch", "mark_paid_dispatch")
    if callable(fn):
        fn()

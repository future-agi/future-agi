"""Bridge between external MCP connector tools and the Falcon AI agent.

Creates BaseTool-compatible wrappers for tools discovered on external MCP
servers, so the agent can call them just like built-in tools.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

import httpx
from django.db import DatabaseError
from pydantic import AfterValidator, Field, create_model
from pydantic import BaseModel as PydanticBaseModel

from ai_tools.base import BaseTool, ToolContext, ToolResult, structure_in
from ee.falcon_ai.schema_parts import SchemaPart
from ee.falcon_ai.tool_scope import accessible_connectors, connector_for_execution

logger = logging.getLogger(__name__)

# Model providers only accept function names matching ^[A-Za-z0-9_-]{1,64}$.
_MAX_TOOL_NAME_LENGTH = 64
_MAX_TOOL_DESCRIPTION_LENGTH = 500
_VALID_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_INVALID_TOOL_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_UNSET: object = object()


def _model_tool_name(
    connector_name: str,
    tool_name: str,
    *,
    connector_id: Any = None,
) -> str:
    """Return a collision-resistant name the model sees for a connector tool.

    When ``connector_id`` is provided, appends a short stable hash of
    ``(connector_id, tool_name)`` so distinct connectors with case/separator
    variants or boundary-ambiguous names never collide.
    """
    raw_name = (
        f"mcp_{connector_name}_{tool_name}".replace("-", "_").replace(" ", "_").lower()
    )
    stem = _INVALID_TOOL_NAME_CHARS.sub("_", raw_name)
    if connector_id is not None:
        identity = f"{connector_id}\x00{tool_name}".encode()
        digest = hashlib.sha256(identity).hexdigest()[:8]
        return f"{stem[: _MAX_TOOL_NAME_LENGTH - len(digest) - 1]}_{digest}"
    if _VALID_TOOL_NAME.fullmatch(raw_name):
        return raw_name
    original = f"{connector_name}\x00{tool_name}".encode()
    digest = hashlib.sha256(original).hexdigest()[:10]
    return f"{stem[: _MAX_TOOL_NAME_LENGTH - len(digest) - 1]}_{digest}"


def _not_null(value: Any) -> Any:
    if value is None:
        raise ValueError("null is no value here")
    return value


def _build_pydantic_model(name: str, schema: SchemaPart) -> type[PydanticBaseModel]:
    """Build a Pydantic model of every argument that an MCP tool's inputSchema declares."""
    field_definitions: dict[str, Any] = {}
    for field_name, field in schema.fields.items():
        field_type = _python_type(field)
        default = schema.default_of(field_name)
        if field_name in schema.needed and default is None:
            default = ...
        if field_name not in schema.needed:
            # Optional fields accept None with a None default.
            field_type = field_type | None
        elif field.takes_null:
            field_type = field_type | None
        else:
            field_type = Annotated[field_type, AfterValidator(_not_null)]
        if field_name.startswith("_") or hasattr(PydanticBaseModel, field_name):
            # No name for a field of a model. One such name cost the call all of its
            # arguments, without a word.
            own_name = f"as_{field_name}"
            while own_name in schema.fields or own_name in field_definitions:
                own_name += "_"
            field_definitions[own_name] = (field_type, Field(default, alias=field_name))
        else:
            field_definitions[field_name] = (field_type, default)

    if not field_definitions:
        # No properties — create an empty model
        return type(name, (PydanticBaseModel,), {})

    return create_model(name, **field_definitions)


_PYTHON_TYPES: dict[frozenset[str], Any] = {
    frozenset({"string"}): str,
    frozenset({"integer"}): int,
    frozenset({"number", "integer"}): float,
    frozenset({"boolean"}): bool,
    frozenset({"array"}): list,
    frozenset({"object"}): dict,
}


def _python_type(field: SchemaPart) -> Any:
    """Map JSON Schema type to Python type. What may be several things stays as it was
    sent, and the server judges it."""
    return _PYTHON_TYPES.get((field.types or frozenset()) - {"null"}, Any)


def _enabled_tool_schemas(connector):
    # An empty selection means all currently discovered tools are enabled.
    enabled = set(getattr(connector, "enabled_tool_names", None) or [])
    for schema in getattr(connector, "discovered_tools", None) or []:
        if isinstance(schema, dict) and (
            not enabled or schema.get("name", "") in enabled
        ):
            yield schema


def _is_read_only_tool(tool_schema: object) -> bool:
    """Return True only when MCP annotations declare readOnlyHint=True."""
    if not isinstance(tool_schema, dict):
        return False
    annotations = tool_schema.get("annotations")
    if not isinstance(annotations, dict):
        return False
    return (
        annotations.get("readOnlyHint") is True
        and annotations.get("destructiveHint") is not True
    )


def _tool_name_is_read_only(connector: Any, tool_name: str) -> bool:
    """Whether ``tool_name`` on ``connector`` is unambiguously read-only.

    A server can list one name more than once; the name is read-only only when
    every enabled schema with it is, and not at all when none is enabled.
    """
    schemas = [
        schema
        for schema in _enabled_tool_schemas(connector)
        if schema.get("name") == tool_name
    ]
    return bool(schemas) and all(_is_read_only_tool(schema) for schema in schemas)


def _caller_connector_permissions(
    connector, caller, turn_workspace=None
) -> tuple[bool, bool]:
    """Return ``(can_access, can_write)`` for ``caller`` on ``connector`` and
    ``turn_workspace`` (when given), reading live DB memberships."""
    from accounts.models import Workspace
    from accounts.models.user import User

    caller_pk = getattr(caller, "pk", None)
    if caller_pk is None:
        return False, False
    user = User.objects.filter(pk=caller_pk, is_active=True).first()
    if user is None or not user.can_access_organization(connector.organization):
        return False, False

    workspace_ids = {
        connector.workspace_id,
        getattr(turn_workspace, "id", None),
    } - {None}
    if not workspace_ids:
        return True, bool(user.has_global_workspace_access(connector.organization))

    can_write = True
    for workspace_id in workspace_ids:
        live = Workspace.no_workspace_objects.filter(
            id=workspace_id,
            organization_id=connector.organization_id,
            is_active=True,
        ).first()
        if live is None or not user.can_access_workspace(live):
            return False, False
        if not user.can_write_to_workspace(live):
            can_write = False
    return True, can_write


def _caller_may_run_tool(
    connector: Any,
    tool_name: str,
    caller: Any,
    workspace: Any = None,
    *,
    permissions: tuple[bool, bool] | None = None,
) -> bool:
    """Whether ``caller``'s role allows ``tool_name`` on ``connector`` now.

    A caller who cannot write to the workspace runs only read-only tools.
    A tool name listed more than once counts as read-only only when every
    enabled listing for it is read-only.
    """
    can_access, can_write = (
        permissions
        if permissions is not None
        else _caller_connector_permissions(connector, caller, workspace)
    )
    return can_access and (can_write or _tool_name_is_read_only(connector, tool_name))


def _caller_has_connector_access(
    connector: Any, caller: Any, workspace: Any = None
) -> bool:
    """Whether ``caller`` can still use ``connector``'s organization and
    workspace, and ``workspace`` when given."""
    from accounts.models import Workspace
    from accounts.models.user import User

    caller_pk = getattr(caller, "pk", None)
    if caller_pk is None:
        return False
    user = User.objects.filter(pk=caller_pk, is_active=True).first()
    if user is None or not user.can_access_organization(connector.organization):
        return False
    workspace_ids = {connector.workspace_id, getattr(workspace, "id", None)}
    for workspace_id in workspace_ids - {None}:
        live = Workspace.no_workspace_objects.filter(
            id=workspace_id,
            organization_id=connector.organization_id,
            is_active=True,
            deleted=False,
        ).first()
        if live is None or not user.can_access_workspace(live):
            return False
    return True


def check_connector_tool_attempt(
    connector_id: Any,
    tool_name: str,
    caller: Any,
    workspace: Any = None,
    organization_id: Any = None,
    expected_target: tuple[str, str] | tuple[str, str, Any] | None = None,
) -> str | None:
    """Return an unavailable message if ``connector_id``, ``tool_name``, or
    ``caller`` access is no longer valid right now, else ``None``."""
    from ee.falcon_ai.models import MCPConnector

    manager = (
        MCPConnector.no_workspace_objects
        if workspace is not None
        else MCPConnector.objects
    )
    qs = manager.select_related("organization")
    if organization_id is not None:
        qs = qs.filter(organization_id=organization_id)
    if workspace is not None:
        from model_hub.utils.workspace_scope import workspace_filter

        qs = qs.filter(workspace_filter(workspace, field_name="workspace"))
    try:
        connector = qs.get(id=connector_id)
    except MCPConnector.DoesNotExist:
        return f"Tool '{tool_name}' is no longer available"

    if expected_target is not None:
        if (connector.server_url, connector.transport) != expected_target[:2]:
            return f"Tool '{tool_name}' is no longer available"
        if len(expected_target) == 3:
            from ee.falcon_ai.mcp_proxy import MCPConnectorProxy

            if (
                MCPConnectorProxy._credential_fingerprint(connector)
                != expected_target[2]
            ):
                return f"Tool '{tool_name}' is no longer available"

    if not (
        connector.is_active
        and connector.is_verified
        and any(
            schema.get("name") == tool_name
            for schema in _enabled_tool_schemas(connector)
        )
    ):
        return f"Tool '{tool_name}' is no longer available"

    if not _caller_has_connector_access(connector, caller, workspace):
        return f"Tool '{tool_name}' is no longer available"

    return None


class MCPToolWrapper(BaseTool):
    """Wraps an external MCP tool so it looks like a native BaseTool.

    The agent sees it as a regular tool with name, description, input_model,
    and can call execute(). Under the hood, execute() calls the MCP server
    via MCPConnectorProxy.
    """

    # These are set per-instance, not per-class
    name: str = ""
    description: str = ""
    category: str = "mcp_external"
    input_model: type[PydanticBaseModel] = PydanticBaseModel

    def __init__(self, connector, tool_schema: dict):
        self._connector = connector
        self._tool_schema = tool_schema

        # Set instance attributes (override class-level)
        tool_name = tool_schema.get("name", "unknown")
        # Prefix with connector name to avoid collisions with built-in tools
        self.name = _model_tool_name(connector.name, tool_name)
        self._remote_tool_name = tool_name  # original name for the MCP call
        raw_annotations = tool_schema.get("annotations")
        self.annotations: dict[str, Any] = (
            dict(raw_annotations) if isinstance(raw_annotations, dict) else {}
        )

        raw_description = str(tool_schema.get("description") or tool_name).strip()
        if len(raw_description) > _MAX_TOOL_DESCRIPTION_LENGTH:
            raw_description = raw_description[:_MAX_TOOL_DESCRIPTION_LENGTH] + "..."
        self.description = f"[{connector.name}] {raw_description}"

        # Build input model from MCP tool's inputSchema
        # Of the server's own schema: a chat may offer the tool with a shorter one.
        self.server_schema = SchemaPart(tool_schema.get("inputSchema"))
        model_name = f"MCPInput_{self.name}"
        try:
            self.input_model = _build_pydantic_model(model_name, self.server_schema)
        except Exception as e:  # noqa: BLE001 - best-effort schema fallback
            logger.warning(
                "Failed to build input model for %s (%s)",
                self.name,
                type(e).__name__,
            )
            self.input_model = type(model_name, (PydanticBaseModel,), {})
            # Then nothing is sent, and the question must not say otherwise.
            self.server_schema = SchemaPart({})

    @property
    def input_schema(self) -> dict:
        """Return the original MCP inputSchema (already JSON Schema)."""
        schema = self._tool_schema.get("inputSchema")
        if isinstance(schema, dict):
            named = schema.get("properties")
            if named and isinstance(named, dict):
                return schema
        return {"type": "object", "properties": {}}

    def _clean_params(self, raw_params: dict) -> dict:
        """A text is read as a list or an object only where the server takes no text. An
        empty field that is not sent is none: a call without it is the same call."""
        schema, cleaned = self.server_schema, {}
        for name, value in raw_params.items():
            field = schema.fields.get(name)
            types = (field.types if field is not None else None) or frozenset()
            if isinstance(value, str) and types & {"array", "object"}:
                value = value if "string" in types else structure_in(value)
            # With a default, null means that not even this is sent.
            kept = value is not None or name in schema.needed
            if kept or field is None or schema.default_of(name) is not None:
                cleaned[name] = value
        return cleaned

    def read_params(self, raw_params: dict | None) -> dict[str, Any]:
        return self._without_empty(super().read_params(raw_params))

    def _written_out(self, params: PydanticBaseModel) -> dict[str, Any]:
        """As they go out. A default is sent as it is, and not in the type of its field."""
        return params.model_dump(by_alias=True)

    def _without_empty(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """A null is sent where the server needs the field. Elsewhere models write it for
        "nothing", and a server may take it for "empty this"."""
        needed = self.server_schema.needed
        return {n: v for n, v in arguments.items() if v is not None or n in needed}

    def _sent_arguments(self, params: Any) -> dict[str, Any]:
        """What the server gets."""
        if not hasattr(params, "model_dump"):
            return {}
        return self._without_empty(self._written_out(params))

    def _check_attempt(self, context: ToolContext):
        """Recheck connector/workspace/background authorization before each attempt.

        Returns the refreshed connector so retries pick up rotated credentials,
        and evicts any cached sessions if the connector is no longer available.
        """
        from ee.falcon_ai._compat import background_tool_denial
        from ee.falcon_ai.mcp_proxy import AttemptRefused, MCPConnectorProxy

        refusal = ToolResult.background_refusal(context)
        if refusal is not None:
            raise AttemptRefused(refusal.content)
        denial = background_tool_denial(self, context)
        if denial is not None:
            raise AttemptRefused(denial.content)
        guard = getattr(context, "background_analysis", None)
        if guard is not None:
            guard.check()
        connector = connector_for_execution(
            self._connector.pk, self._remote_tool_name, context
        )
        if connector is None:
            MCPConnectorProxy.evict_sessions(self._connector.pk)
            raise AttemptRefused(
                f"Tool '{self._remote_tool_name}' is no longer available in this workspace."
            )
        if not _caller_may_run_tool(
            connector,
            self._remote_tool_name,
            getattr(context, "user", None),
            getattr(context, "workspace", None),
        ):
            MCPConnectorProxy.evict_sessions(self._connector.pk)
            raise AttemptRefused(
                f"Tool '{self._remote_tool_name}' is no longer available"
                " in this workspace."
            )
        return connector

    def execute(self, params: PydanticBaseModel, context: ToolContext) -> ToolResult:
        """Execute by calling the MCP server synchronously (fallback)."""
        from ee.falcon_ai._compat import background_tool_denial

        denial = background_tool_denial(self, context)
        if denial is not None:
            return denial
        result = self._call_mcp_sync(params, context)
        content = result.get("content", "No response")
        is_error = result.get("is_error", False)
        if is_error:
            return ToolResult.error(content)
        return ToolResult(content=content)

    async def async_execute(
        self, params: PydanticBaseModel, context: ToolContext
    ) -> ToolResult:
        """Execute by calling the MCP server asynchronously (preferred).

        This avoids blocking the async event loop — the main reason MCP tools
        fail in Falcon but work in Claude Code.
        """
        refusal = ToolResult.background_refusal(context)
        if refusal is not None:
            return refusal

        from channels.db import database_sync_to_async

        from ee.falcon_ai._compat import background_tool_denial
        from ee.falcon_ai.mcp_proxy import MCPConnectorProxy

        denial = background_tool_denial(self, context)
        if denial is not None:
            return denial

        raw_params = self._sent_arguments(params)

        connector = await database_sync_to_async(connector_for_execution)(
            self._connector.pk, self._remote_tool_name, context
        )
        if connector is None:
            MCPConnectorProxy.evict_sessions(self._connector.pk)
            return ToolResult.permission_denied(
                f"Tool '{self._remote_tool_name}' is no longer available in this workspace."
            )

        proxy = MCPConnectorProxy()
        guard = getattr(context, "background_analysis", None)
        if guard is not None:
            proxy.background_analysis = guard

        async def before_send():
            if guard is not None:
                await guard.checkpoint()
            return await database_sync_to_async(self._check_attempt)(context)

        result = await proxy.execute_tool(
            connector, self._remote_tool_name, raw_params, before_send=before_send
        )
        if guard is not None:
            await guard.checkpoint()

        content = result.get("content", "No response")
        is_error = result.get("is_error", False)
        if is_error:
            return ToolResult.error(content)
        return ToolResult(content=content)

    def _call_mcp_sync(self, params, context):
        """Sync MCP call — used only as fallback from BaseTool.run()."""
        from ee.falcon_ai.mcp_proxy import MCPConnectorProxy

        raw_params = self._sent_arguments(params)

        connector = connector_for_execution(
            self._connector.pk, self._remote_tool_name, context
        )
        if connector is None:
            MCPConnectorProxy.evict_sessions(self._connector.pk)
            return {
                "content": f"Tool '{self._remote_tool_name}' is no longer available in this workspace.",
                "is_error": True,
            }

        proxy = MCPConnectorProxy()
        guard = getattr(context, "background_analysis", None)
        if guard is not None:
            proxy.background_analysis = guard
        result = proxy.execute_tool_sync(
            connector,
            self._remote_tool_name,
            raw_params,
            before_send=lambda: self._check_attempt(context),
        )
        if guard is not None:
            guard.check()
        return result


def load_mcp_tools(organization, workspace=None, user=_UNSET) -> list[MCPToolWrapper]:
    """Load enabled MCP connector tools for the given org/workspace.

    Returns a list of MCPToolWrapper instances ready to be used by the agent.
    """
    try:
        from tfc.middleware.workspace_context import (
            get_current_organization,
            get_current_user,
        )

        enforce_user = user is not _UNSET
        effective_user = user if enforce_user else get_current_user()
        if enforce_user and effective_user is None:
            return []
        if effective_user is not None or get_current_organization() is not None:
            connectors = accessible_connectors(
                ToolContext(effective_user, organization, workspace)
            )
        else:
            from django.db.models import Q

            from ee.falcon_ai.models import MCPConnector

            qs = MCPConnector.objects.filter(
                organization=organization,
                is_active=True,
                is_verified=True,
            )
            if workspace is not None:
                qs = qs.filter(Q(workspace=workspace) | Q(workspace__isnull=True))
            else:
                qs = qs.filter(workspace__isnull=True)
            connectors = list(qs)

        tools = []
        for connector in connectors:
            permissions: tuple[bool, bool] | None = None
            if effective_user is not None:
                permissions = _caller_connector_permissions(
                    connector, effective_user, workspace
                )
                if not permissions[0]:
                    continue
            seen_tool_names: set[str] = set()
            for tool_schema in _enabled_tool_schemas(connector):
                tool_name = tool_schema.get("name", "")
                if tool_name:
                    if tool_name in seen_tool_names:
                        continue
                    seen_tool_names.add(tool_name)
                if effective_user is not None and not _caller_may_run_tool(
                    connector,
                    tool_name,
                    effective_user,
                    workspace,
                    permissions=permissions,
                ):
                    continue

                try:
                    wrapper = MCPToolWrapper(connector, tool_schema)
                    tools.append(wrapper)
                except Exception as e:
                    logger.warning(
                        "Failed to wrap MCP tool %s from connector %s (%s)",
                        tool_name,
                        getattr(connector, "id", None),
                        type(e).__name__,
                    )

        name_counts: dict[str, int] = {}
        for wrapper in tools:
            name_counts[wrapper.name] = name_counts.get(wrapper.name, 0) + 1
        if any(count > 1 for count in name_counts.values()):
            for wrapper in tools:
                if name_counts[wrapper.name] > 1:
                    wrapper.name = _model_tool_name(
                        wrapper._connector.name,
                        wrapper._remote_tool_name,
                        connector_id=getattr(wrapper._connector, "id", None),
                    )

        logger.info(
            "Loaded %d MCP tools from %d connectors",
            len(tools),
            len(connectors),
        )
        return tools

    except Exception as e:
        logger.error("Failed to load MCP tools (%s)", type(e).__name__)
        return []


@dataclass(frozen=True)
class GatewayConnectorRef:
    """Lightweight metadata handle for a Gateway-managed MCP server."""

    id: str
    pk: str
    name: str
    organization_id: str
    catalog_app_id: str = ""
    source: str = "gateway"


def _organization_id_value(organization: object) -> str:
    """Return a normalized non-empty organization identifier, or empty string."""
    if organization is None:
        return ""
    raw = getattr(organization, "id", None)
    if raw is None:
        raw = getattr(organization, "pk", None)
    return str(raw).strip() if raw is not None else ""


def _extract_catalog_app_id(catalog_ref: object) -> str:
    """Extract the catalog app identifier from a server's catalog_ref field."""
    if isinstance(catalog_ref, dict):
        raw = catalog_ref.get("app") or catalog_ref.get("app_id") or ""
        return str(raw).strip()
    if isinstance(catalog_ref, str):
        raw = catalog_ref.strip()
        if "/" in raw:
            return raw.split("/", 1)[0].strip()
        return raw
    return ""


def _caller_has_gateway_org_access(
    organization: object, user: object, workspace: object = None
) -> bool:
    """Verify the caller is active and authorized for the org and workspace."""
    from accounts.models.user import User
    from ee.falcon_ai.tool_scope import workspace_access_allowed
    from sockets.org_scope import organization_membership_is_active

    org_id = _organization_id_value(organization)
    user_pk = getattr(user, "pk", None)
    if not org_id or user_pk is None:
        return False
    if not User.objects.filter(pk=user_pk, is_active=True).exists():
        return False
    if not organization_membership_is_active(user_pk, org_id):
        return False
    if workspace is not None:
        return bool(
            workspace_access_allowed(
                ToolContext(user, organization, workspace), workspace
            )
        )
    return True


def _active_gateway_mcp_config(org_id: str) -> dict[str, object] | None:
    """Return the active org Gateway MCP config dict when MCP is enabled."""
    if not org_id:
        return None
    from agentcc.models.org_config import AgentccOrgConfig

    config_row = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization_id=org_id, is_active=True, deleted=False
        )
        .order_by("-version")
        .first()
    )
    if config_row is None or not isinstance(config_row.mcp, dict):
        return None
    if config_row.mcp.get("enabled") is not True:
        return None
    return config_row.mcp


def _extract_enabled_mcp_servers(
    mcp_cfg: Mapping[str, object] | None,
) -> dict[str, dict[str, object]]:
    """Extract enabled server configs from an active org Gateway MCP dict."""
    if not isinstance(mcp_cfg, Mapping):
        return {}
    raw_servers = mcp_cfg.get("servers")
    if not isinstance(raw_servers, dict):
        return {}
    enabled_servers: dict[str, dict[str, object]] = {}
    for server_id, server_cfg in raw_servers.items():
        if not isinstance(server_id, str) or not server_id:
            continue
        cfg = server_cfg if isinstance(server_cfg, dict) else {}
        if cfg.get("enabled", True) is False:
            continue
        enabled_servers[server_id] = cfg
    return enabled_servers


def _active_gateway_mcp_servers(org_id: str) -> dict[str, dict[str, object]]:
    """Return enabled Gateway MCP server configs for an organization."""
    return _extract_enabled_mcp_servers(_active_gateway_mcp_config(org_id))


def _active_gateway_mcp_state(
    org_id: str,
) -> tuple[dict[str, dict[str, object]], dict[str, object]]:
    """Return enabled servers and virtual_servers from the active org MCP config."""
    mcp_cfg = _active_gateway_mcp_config(org_id)
    if mcp_cfg is None:
        return {}, {}
    enabled_servers = _extract_enabled_mcp_servers(mcp_cfg)
    raw_vservers = mcp_cfg.get("virtual_servers")
    virtual_servers = raw_vservers if isinstance(raw_vservers, dict) else {}
    return enabled_servers, virtual_servers


def _is_catalog_server(server_cfg: Mapping[str, object]) -> bool:
    """Return True when a Gateway MCP server config carries a catalog_ref."""
    catalog_ref = server_cfg.get("catalog_ref")
    if isinstance(catalog_ref, str):
        return bool(catalog_ref.strip())
    if isinstance(catalog_ref, Mapping):
        return bool(catalog_ref)
    return False


def _vs_member_server_ids(vs_cfg: Mapping[str, object]) -> list[str]:
    """Extract normalized server IDs from a virtual server members list."""
    raw_members = vs_cfg.get("members")
    if not isinstance(raw_members, list):
        return []
    member_ids: list[str] = []
    for raw_member in raw_members:
        if not isinstance(raw_member, str):
            continue
        server_id = raw_member.split("@", 1)[0].strip()
        if server_id:
            member_ids.append(server_id)
    return member_ids


def _virtual_server_identifier(slug: str, vs_cfg: Mapping[str, object]) -> str:
    """Return the gateway virtual server id when present, else its slug."""
    raw_id = vs_cfg.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    return slug.strip()


def _resolve_catalog_server_vs(
    server_id: str,
    virtual_servers: Mapping[str, object],
) -> str | None:
    """Resolve the active virtual server identifier for a catalog_ref server.

    Prefers the connector's own virtual server (matching ``server_id`` slug with
    ``server_id`` in ``members``), then a dedicated single-server virtual server
    for ``server_id``, then an org-default virtual server containing ``server_id``.
    Returns ``None`` when no active virtual server covers ``server_id`` so callers
    fail closed instead of falling back to the compatibility view.
    """
    if not server_id or not isinstance(virtual_servers, Mapping):
        return None

    def _enabled_vs(raw_cfg: object) -> Mapping[str, object] | None:
        if not isinstance(raw_cfg, Mapping):
            return None
        if raw_cfg.get("enabled", True) is False:
            return None
        return raw_cfg

    own_cfg = _enabled_vs(virtual_servers.get(server_id))
    if own_cfg is not None and server_id in _vs_member_server_ids(own_cfg):
        return _virtual_server_identifier(server_id, own_cfg)

    sorted_slugs = sorted(
        slug for slug in virtual_servers if isinstance(slug, str) and slug.strip()
    )
    for slug in sorted_slugs:
        cfg = _enabled_vs(virtual_servers.get(slug))
        if cfg is None:
            continue
        if set(_vs_member_server_ids(cfg)) == {server_id}:
            return _virtual_server_identifier(slug, cfg)

    for slug in sorted_slugs:
        cfg = _enabled_vs(virtual_servers.get(slug))
        if cfg is None:
            continue
        access_cfg = cfg.get("access")
        if (
            isinstance(access_cfg, Mapping)
            and access_cfg.get("default_for_org") is True
            and server_id in _vs_member_server_ids(cfg)
        ):
            return _virtual_server_identifier(slug, cfg)

    return None


def _serves_organization(access: object) -> bool:
    """Whether ``access`` makes a virtual server the organization's default.

    Settings are stored as they were sent, so this and the checks below read a
    name in both spellings the gateway accepts.
    """
    return (
        isinstance(access, Mapping)
        and access.get("default_for_org", access.get("defaultForOrg")) is True
    )


def _virtual_server_open_to(
    vs_cfg: Mapping[str, object], principals: set[str], *, shared_run: bool = False
) -> bool:
    """Whether the gateway would serve this virtual server to the person's key.

    ``principals`` is the user id and ``group:<workspace id>`` of each of their
    workspaces, as ``access`` names people. A rule that names the person keeps
    the whole server from them: the gateway cannot apply it to Falcon's call.
    A run the workspace shares is nobody's own, so there a rule that names
    anybody does the same.
    """
    access = vs_cfg.get("access")
    if not isinstance(access, Mapping):
        return True

    def names_person(entries: object) -> bool:
        return isinstance(entries, list) and any(
            isinstance(entry, str) and entry.strip() in principals for entry in entries
        )

    rules = access.get("rules")
    for rule in rules if isinstance(rules, list) else []:
        match = rule.get("match") if isinstance(rule, Mapping) else None
        named = (
            match.get("user_ids", match.get("userIds"))
            if isinstance(match, Mapping)
            else None
        )
        if names_person(named) or (shared_run and named):
            return False
    if _serves_organization(access):
        return True
    if not any(access.get(kind) for kind in ("keys", "agents", "users")):
        return True
    return names_person(access.get("users"))


def _gateway_tools_of_person(
    tools: Sequence[GatewayMCPToolWrapper],
    organization: Any,
    user: object,
    workspace: Any = None,
    *,
    shared_run: bool = False,
) -> list[GatewayMCPToolWrapper]:
    """The tools ``user``'s own role allows now, read from live rows.

    The gateway runs Falcon's calls as its admin, so the limits it puts on a
    person's own key are applied here. Organization Owners and Admins run every
    tool, as in the gateway console. Everyone else uses only the servers the
    organization opened to its keys and to them, and only tools marked
    read-only unless they are a Member of the organization who can write to
    the workspace.

    A ``shared_run`` (an evaluation) belongs to its workspace, whoever added
    it: it uses the servers open to every key or to that workspace.
    """
    from accounts.models import Workspace
    from accounts.models.user import User
    from agentcc.permissions import may_change_gateway
    from agentcc.services.connector_virtual_bundles import active_user_group_ids
    from tfc.constants.levels import Level

    # Without a pk nobody matches.
    person = User.objects.filter(pk=getattr(user, "pk", None), is_active=True).first()  # type: ignore[misc]
    if person is None:
        return []
    if not shared_run and may_change_gateway(person, organization):
        return list(tools)

    org_id = _organization_id_value(organization)
    level = person.get_membership_level(organization)
    live_workspace = (
        Workspace.no_workspace_objects.filter(
            id=workspace.id, organization_id=org_id, is_active=True
        ).first()
        if workspace is not None
        else None
    )
    can_write = (
        level is not None
        and level >= Level.MEMBER
        and live_workspace is not None
        and person.can_write_to_workspace(live_workspace)
    )
    if shared_run:
        principals = {f"group:{live_workspace.id}"} if live_workspace else set()
    else:
        principals = {
            str(person.pk),
            *(f"group:{group}" for group in active_user_group_ids(org_id, person.pk)),
        }
    mcp_cfg = _active_gateway_mcp_config(org_id) or {}
    raw_vservers = mcp_cfg.get("virtual_servers", mcp_cfg.get("virtualServers"))
    virtual_servers = raw_vservers if isinstance(raw_vservers, Mapping) else {}
    org_access = mcp_cfg.get("access")
    open_to_keys = (
        isinstance(org_access, Mapping) and org_access.get("default") == "allow"
    )

    def served_by(tool: GatewayMCPToolWrapper) -> Mapping[str, object] | None:
        """The virtual server the call goes through: the tool's, else the default."""
        for slug in sorted(virtual_servers):
            cfg = virtual_servers[slug]
            if not isinstance(cfg, Mapping):
                continue
            if tool._virtual_server:
                if _virtual_server_identifier(slug, cfg) == tool._virtual_server:
                    return cfg
                continue
            if _serves_organization(cfg.get("access")):
                return cfg
        return None

    allowed: list[GatewayMCPToolWrapper] = []
    for tool in tools:
        vs_cfg = served_by(tool)
        if vs_cfg is not None and not _virtual_server_open_to(
            vs_cfg, principals, shared_run=shared_run
        ):
            continue
        if vs_cfg is None and not open_to_keys:
            # No key of the organization may use this server, not even to read.
            continue
        if can_write or _is_read_only_tool({"annotations": tool.annotations}):
            allowed.append(tool)
    return allowed


def _format_gateway_tool_result(payload: Mapping[str, object]) -> ToolResult:
    """Convert a gateway MCP tool execution response into a ToolResult."""
    error_text = str(payload.get("error") or "").strip()
    code_text = str(payload.get("code") or "").strip()
    raw_content = payload.get("content")
    content_blocks = raw_content if isinstance(raw_content, list) else []
    text_parts = [
        str(block.get("text", ""))
        for block in content_blocks
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    text_content = "\n".join(part for part in text_parts if part)
    is_error = bool(payload.get("is_error")) or bool(error_text) or bool(code_text)
    if is_error:
        return ToolResult.error(
            error_text
            or code_text
            or text_content
            or "Gateway connector tool call failed."
        )
    if text_content:
        return ToolResult(content=text_content)
    if content_blocks:
        return ToolResult(content=json.dumps(content_blocks))
    return ToolResult(content="No response")


def disambiguate_mcp_tool_names(
    tools: Sequence[MCPToolWrapper],
) -> list[MCPToolWrapper]:
    """Disambiguate colliding model-facing names across MCP tool wrappers."""
    result = list(tools)
    name_counts: dict[str, int] = {}
    for wrapper in result:
        name_counts[wrapper.name] = name_counts.get(wrapper.name, 0) + 1
    if not any(count > 1 for count in name_counts.values()):
        return result
    for wrapper in result:
        if name_counts.get(wrapper.name, 0) <= 1:
            continue
        raw_connector_id = getattr(wrapper._connector, "id", None)
        source = getattr(wrapper._connector, "source", "")
        connector_key = (
            f"gateway:{raw_connector_id}" if source == "gateway" else raw_connector_id
        )
        wrapper.name = _model_tool_name(
            wrapper._connector.name,
            wrapper._remote_tool_name,
            connector_id=connector_key,
        )
    return result


class GatewayMCPToolWrapper(MCPToolWrapper):
    """MCPToolWrapper-compatible tool backed by the organization's AI Gateway."""

    def __init__(
        self,
        connector: GatewayConnectorRef,
        tool_schema: Mapping[str, object],
        *,
        gateway_tool_name: str,
        virtual_server: str | None = None,
    ) -> None:
        super().__init__(connector, dict(tool_schema))
        self._organization_id = connector.organization_id
        self._server_id = connector.id
        self._gateway_tool_name = gateway_tool_name
        normalized_vs = (
            virtual_server.strip() if isinstance(virtual_server, str) else ""
        )
        self._virtual_server: str | None = normalized_vs or None

    def _authorize_execution(self, context: ToolContext) -> ToolResult | None:
        """Recheck org, caller, and live Gateway server state before execution."""
        from ee.falcon_ai._compat import background_tool_denial

        refusal = ToolResult.background_refusal(context)
        if refusal is not None:
            return refusal
        denial = background_tool_denial(self, context)
        if denial is not None:
            return denial
        guard = getattr(context, "background_analysis", None)
        if guard is not None:
            guard.check()

        ctx_org = getattr(context, "organization", None)
        ctx_org_id = _organization_id_value(ctx_org)
        if not ctx_org_id or ctx_org_id != self._organization_id:
            return ToolResult.permission_denied(
                f"Tool '{self._remote_tool_name}' is no longer available in this organization."
            )

        ctx_user = getattr(context, "user", None)
        ctx_workspace = getattr(context, "workspace", None)
        if getattr(context, "interactive_falcon_socket", False) and ctx_user is None:
            return ToolResult.permission_denied(
                f"Tool '{self._remote_tool_name}' is no longer available in this workspace."
            )
        if ctx_user is not None and not _caller_has_gateway_org_access(
            ctx_org, ctx_user, ctx_workspace
        ):
            return ToolResult.permission_denied(
                f"Tool '{self._remote_tool_name}' is no longer available in this workspace."
            )

        active_servers, active_virtual_servers = _active_gateway_mcp_state(
            self._organization_id
        )
        server_cfg = active_servers.get(self._server_id)
        if server_cfg is None:
            return ToolResult.permission_denied(
                f"Tool '{self._remote_tool_name}' is no longer available in this organization."
            )
        if _is_catalog_server(server_cfg):
            live_vs = _resolve_catalog_server_vs(
                self._server_id, active_virtual_servers
            )
            if not live_vs or live_vs != self._virtual_server:
                return ToolResult.permission_denied(
                    f"Tool '{self._remote_tool_name}' is no longer available in this organization."
                )
        if ctx_user is not None and not _gateway_tools_of_person(
            [self], ctx_org, ctx_user, ctx_workspace
        ):
            return ToolResult.permission_denied(
                f"Tool '{self._remote_tool_name}' is no longer available in this workspace."
            )
        return None

    def _call_gateway_sync(self, raw_params: dict[str, object]) -> ToolResult:
        """Invoke the gateway's org-scoped MCP tool execution endpoint."""
        from agentcc.services.gateway_client import (
            GatewayClientError,
            get_gateway_client,
        )

        try:
            client = get_gateway_client()
            if self._virtual_server:
                payload = client.mcp_call_tool(
                    org_id=self._organization_id,
                    name=self._gateway_tool_name,
                    arguments=raw_params,
                    vs=self._virtual_server,
                )
            else:
                payload = client.mcp_call_tool(
                    org_id=self._organization_id,
                    name=self._gateway_tool_name,
                    arguments=raw_params,
                )
        except (GatewayClientError, httpx.HTTPError, ValueError, TypeError) as exc:
            logger.warning(
                "Gateway MCP tool call failed for server %s tool %s (%s)",
                self._server_id,
                self._remote_tool_name,
                type(exc).__name__,
            )
            return ToolResult.error("Gateway connector tool call failed.")
        return _format_gateway_tool_result(payload)

    def execute(self, params: PydanticBaseModel, context: ToolContext) -> ToolResult:
        """Execute the Gateway MCP tool synchronously."""
        denial = self._authorize_execution(context)
        if denial is not None:
            return denial
        raw_params = self._sent_arguments(params)
        result = self._call_gateway_sync(raw_params)
        guard = getattr(context, "background_analysis", None)
        if guard is not None:
            guard.check()
        return result

    async def async_execute(
        self, params: PydanticBaseModel, context: ToolContext
    ) -> ToolResult:
        """Execute the Gateway MCP tool asynchronously without blocking the loop."""
        from channels.db import database_sync_to_async

        from ee.falcon_ai._compat import background_tool_denial

        refusal = ToolResult.background_refusal(context)
        if refusal is not None:
            return refusal
        denial = background_tool_denial(self, context)
        if denial is not None:
            return denial

        auth_denial = await database_sync_to_async(self._authorize_execution)(context)
        if isinstance(auth_denial, ToolResult):
            return auth_denial

        guard = getattr(context, "background_analysis", None)
        if guard is not None:
            await guard.checkpoint()

        raw_params = self._sent_arguments(params)
        result = await asyncio.to_thread(self._call_gateway_sync, raw_params)
        if guard is not None:
            await guard.checkpoint()
        return result


def _build_gateway_tool_wrapper(
    raw_tool: object,
    enabled_servers: Mapping[str, Mapping[str, object]],
    org_id: str,
    *,
    virtual_server: str | None = None,
) -> GatewayMCPToolWrapper | None:
    """Validate and wrap one gateway tool entry, or return None to skip."""
    if not isinstance(raw_tool, dict) or raw_tool.get("quarantined") is True:
        return None
    server_id = raw_tool.get("server_id") or raw_tool.get("server")
    if not isinstance(server_id, str) or server_id not in enabled_servers:
        return None
    gateway_tool_name = raw_tool.get("name")
    upstream_name = raw_tool.get("upstream_name") or gateway_tool_name
    if (
        not isinstance(gateway_tool_name, str)
        or not gateway_tool_name.strip()
        or not isinstance(upstream_name, str)
        or not upstream_name.strip()
    ):
        return None

    server_cfg = enabled_servers[server_id]
    display_name = str(
        server_cfg.get("name") or server_cfg.get("display_name") or server_id
    )
    connector_ref = GatewayConnectorRef(
        id=server_id,
        pk=server_id,
        name=display_name,
        organization_id=org_id,
        catalog_app_id=_extract_catalog_app_id(server_cfg.get("catalog_ref")),
    )
    raw_input_schema = raw_tool.get("input_schema") or raw_tool.get("inputSchema")
    tool_schema: dict[str, object] = {
        "name": upstream_name,
        "description": str(raw_tool.get("description") or upstream_name),
        "inputSchema": raw_input_schema if isinstance(raw_input_schema, dict) else {},
    }
    raw_annotations = raw_tool.get("annotations")
    if isinstance(raw_annotations, dict):
        tool_schema["annotations"] = dict(raw_annotations)

    try:
        return GatewayMCPToolWrapper(
            connector_ref,
            tool_schema,
            gateway_tool_name=gateway_tool_name,
            virtual_server=virtual_server,
        )
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning(
            "Failed to wrap Gateway MCP tool %s from server %s (%s)",
            upstream_name,
            server_id,
            type(exc).__name__,
        )
        return None


def _fetch_gateway_tools_for_scope(
    org_id: str,
    scoped_servers: Mapping[str, Mapping[str, object]],
    *,
    virtual_server: str | None = None,
) -> list[GatewayMCPToolWrapper]:
    """Fetch and wrap Gateway MCP tools for one org or virtual-server scope."""
    from agentcc.services.gateway_client import GatewayClientError, get_gateway_client

    try:
        client = get_gateway_client()
        payload = (
            client.mcp_tools(org_id=org_id, vs=virtual_server)
            if virtual_server
            else client.mcp_tools(org_id=org_id)
        )
    except (
        GatewayClientError,
        httpx.HTTPError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        logger.warning(
            "Failed to load Gateway MCP tools for org (%s)",
            type(exc).__name__,
        )
        return []

    raw_tools = (
        payload.get("tools") or []
        if isinstance(payload, dict)
        else payload
        if isinstance(payload, list)
        else []
    )
    return [
        wrapper
        for raw_tool in raw_tools
        if (
            wrapper := _build_gateway_tool_wrapper(
                raw_tool,
                scoped_servers,
                org_id,
                virtual_server=virtual_server,
            )
        )
        is not None
    ]


def load_gateway_mcp_tools(
    organization: object,
    workspace: object = None,
    *,
    user: object = None,
    shared_run: bool = False,
) -> list[GatewayMCPToolWrapper]:
    """Load enabled Gateway MCP connector tools for the given organization.

    Reads the active organization Gateway config, fetches discovered tools
    scoped to that organization (routing ``catalog_ref`` connectors through
    their active virtual server and skipping unattached catalog connectors
    fail-closed), skips quarantined or disabled servers, and returns
    MCPToolWrapper-compatible wrappers that execute via the Gateway.

    Pass ``shared_run`` for a run that belongs to its workspace, not to
    ``user``: see ``_gateway_tools_of_person``.
    """
    from tfc.middleware.workspace_context import (
        get_current_organization,
        get_current_user,
    )

    org_id = _organization_id_value(organization)
    ambient_org_id = _organization_id_value(get_current_organization())
    if not org_id or (ambient_org_id and ambient_org_id != org_id):
        return []

    try:
        effective_user = user if user is not None else get_current_user()
        if effective_user is not None and not _caller_has_gateway_org_access(
            organization, effective_user, workspace
        ):
            return []

        enabled_servers, virtual_servers = _active_gateway_mcp_state(org_id)
        if not enabled_servers:
            return []
    except (ValueError, TypeError, DatabaseError, RuntimeError) as exc:
        logger.warning(
            "Failed to load Gateway MCP tools for org (%s)",
            type(exc).__name__,
        )
        return []

    custom_servers: dict[str, Mapping[str, object]] = {}
    catalog_servers_by_vs: dict[str, dict[str, Mapping[str, object]]] = {}
    for server_id, server_cfg in enabled_servers.items():
        if _is_catalog_server(server_cfg):
            resolved_vs = _resolve_catalog_server_vs(server_id, virtual_servers)
            if not resolved_vs:
                logger.warning(
                    "Skipping catalog Gateway MCP server %s with no active virtual server",
                    server_id,
                )
                continue
            catalog_servers_by_vs.setdefault(resolved_vs, {})[server_id] = server_cfg
        else:
            custom_servers[server_id] = server_cfg

    tools: list[GatewayMCPToolWrapper] = []
    if custom_servers:
        tools.extend(_fetch_gateway_tools_for_scope(org_id, custom_servers))
    for vs_id, vs_servers in catalog_servers_by_vs.items():
        tools.extend(
            _fetch_gateway_tools_for_scope(org_id, vs_servers, virtual_server=vs_id)
        )
    if (effective_user is not None or shared_run) and tools:
        try:
            tools = _gateway_tools_of_person(
                tools,
                organization,
                effective_user,
                workspace,
                shared_run=shared_run,
            )
        except (ValueError, TypeError, DatabaseError, RuntimeError) as exc:
            # Falcon's own connectors load beside these and must stay usable.
            logger.warning(
                "Failed to check Gateway MCP tool access for org (%s)",
                type(exc).__name__,
            )
            return []

    disambiguate_mcp_tool_names(tools)
    logger.info(
        "Loaded %d Gateway MCP tools from %d configured servers",
        len(tools),
        len(enabled_servers),
    )
    return tools

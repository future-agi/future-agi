"""Bridge between external MCP connector tools and the Falcon AI agent.

Creates BaseTool-compatible wrappers for tools discovered on external MCP
servers, so the agent can call them just like built-in tools.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

from pydantic import BaseModel as PydanticBaseModel
from pydantic import create_model

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ee.falcon_ai.tool_scope import accessible_connectors, connector_for_execution

logger = logging.getLogger(__name__)

# Model providers only accept function names matching ^[A-Za-z0-9_-]{1,64}$.
_MAX_TOOL_NAME_LENGTH = 64
_VALID_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_INVALID_TOOL_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_UNSET: object = object()


def _model_tool_name(connector_name: str, tool_name: str) -> str:
    """Return the name the model sees for a connector tool.

    Names that providers already accept keep their existing form. Any other
    name has each disallowed character replaced with ``_``, is shortened, and
    ends with a hash of the original connector and tool names, so the alias is
    stable and differs for different original names.
    """
    name = (
        f"mcp_{connector_name}_{tool_name}".replace("-", "_").replace(" ", "_").lower()
    )
    if _VALID_TOOL_NAME.fullmatch(name):
        return name
    original = f"{connector_name}\x00{tool_name}".encode()
    digest = hashlib.sha256(original).hexdigest()[:10]
    stem = _INVALID_TOOL_NAME_CHARS.sub("_", name)
    return f"{stem[: _MAX_TOOL_NAME_LENGTH - len(digest) - 1]}_{digest}"


def _build_pydantic_model(name: str, json_schema: dict) -> type[PydanticBaseModel]:
    """Build a Pydantic model from a JSON Schema dict (MCP tool inputSchema)."""
    properties = json_schema.get("properties", {})
    required = set(json_schema.get("required", []))

    field_definitions: dict[str, Any] = {}
    for field_name, field_spec in properties.items():
        field_type = _json_type_to_python(field_spec)
        if field_name in required:
            field_definitions[field_name] = (field_type, ...)
        else:
            # Optional fields accept None with a None default.
            field_definitions[field_name] = (
                field_type | None,
                field_spec.get("default", None),
            )

    if not field_definitions:
        # No properties — create an empty model
        return type(name, (PydanticBaseModel,), {})

    return create_model(name, **field_definitions)


def _json_type_to_python(spec: dict) -> type:
    """Map JSON Schema type to Python type."""
    t = spec.get("type", "string")
    if t == "integer":
        return int
    if t == "number":
        return float
    if t == "boolean":
        return bool
    if t == "array":
        return list
    if t == "object":
        return dict
    return str  # default to string


def _enabled_tool_schemas(connector):
    # An empty selection means all currently discovered tools are enabled.
    enabled = set(connector.enabled_tool_names or [])
    for schema in connector.discovered_tools or []:
        if isinstance(schema, dict) and (
            not enabled or schema.get("name", "") in enabled
        ):
            yield schema


def _is_read_only_tool(tool_schema: object) -> bool:
    """Return True only when MCP annotations explicitly declare readOnlyHint=True."""
    if not isinstance(tool_schema, dict):
        return False
    annotations = tool_schema.get("annotations")
    if not isinstance(annotations, dict):
        return False
    return (
        annotations.get("readOnlyHint") is True
        and annotations.get("destructiveHint") is not True
    )


def _tool_name_is_read_only(connector, tool_name: str) -> bool:
    """Whether the connector's enabled tool ``tool_name`` is read-only.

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


def _caller_has_connector_access(
    connector: Any, caller: Any, workspace: Any = None
) -> bool:
    """Whether ``caller`` can still use ``connector``'s organization and
    workspace, and ``workspace`` when given."""
    can_access, _ = _caller_connector_permissions(connector, caller, workspace)
    return can_access


def check_connector_tool_attempt(
    connector_id: Any,
    tool_name: str,
    caller: Any,
    workspace: Any = None,
    organization_id: Any = None,
    expected_target: tuple[str, str] | None = None,
) -> str | None:
    """Return an unavailable message if ``connector_id``, ``tool_name``, or
    ``caller`` access is no longer valid right now, else ``None``."""
    from ee.falcon_ai.models import MCPConnector

    qs = MCPConnector.objects.select_related("organization")
    if organization_id is not None:
        qs = qs.filter(organization_id=organization_id)
    if workspace is not None:
        from model_hub.utils.workspace_scope import workspace_filter

        qs = qs.filter(workspace_filter(workspace, field_name="workspace"))
    try:
        connector = qs.get(id=connector_id)
    except MCPConnector.DoesNotExist:
        return f"Tool '{tool_name}' is no longer available"

    if (
        expected_target is not None
        and (connector.server_url, connector.transport) != expected_target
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

    can_access, can_write = _caller_connector_permissions(connector, caller, workspace)
    if not can_access or (
        not can_write and not _tool_name_is_read_only(connector, tool_name)
    ):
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

        self.description = (
            f"[{connector.name}] {tool_schema.get('description', tool_name)}"
        )

        # Build input model from MCP tool's inputSchema
        input_schema = tool_schema.get("inputSchema", {})
        model_name = f"MCPInput_{self.name}"
        try:
            self.input_model = _build_pydantic_model(model_name, input_schema)
        except Exception:
            logger.warning("Failed to build input model for %s", self.name)
            self.input_model = type(model_name, (PydanticBaseModel,), {})

    @property
    def input_schema(self) -> dict:
        """Return the original MCP inputSchema (already JSON Schema)."""
        schema = self._tool_schema.get("inputSchema", {})
        if not schema.get("properties"):
            return {"type": "object", "properties": {}}
        return schema

    def _caller_has_access(self, connector, context) -> bool:
        """Whether the turn's user can still run this tool in the connector's
        workspace and the turn's own workspace."""
        can_access, can_write = _caller_connector_permissions(
            connector,
            getattr(context, "user", None),
            getattr(context, "workspace", None),
        )
        if not can_access:
            return False
        if can_write:
            return True
        return _tool_name_is_read_only(connector, self._remote_tool_name)

    def _check_attempt(self, context: ToolContext) -> None:
        """Recheck connector/workspace/background authorization and the caller's
        role for this tool before each attempt."""
        from ee.falcon_ai._compat import background_tool_denial
        from ee.falcon_ai.mcp_proxy import AttemptRefused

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
        # A user who cannot write to the connector's or the turn's workspace
        # may run only tools whose current schema is annotated read-only.
        if connector is None or not self._caller_has_access(connector, context):
            raise AttemptRefused(
                f"Tool '{self._remote_tool_name}' is no longer available in this workspace."
            )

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

        raw_params = (
            params.model_dump(exclude_none=True)
            if hasattr(params, "model_dump")
            else {}
        )
        raw_params = {k: v for k, v in raw_params.items() if v is not None}

        connector = await database_sync_to_async(connector_for_execution)(
            self._connector.pk, self._remote_tool_name, context
        )
        if connector is not None:
            caller_has_access = database_sync_to_async(self._caller_has_access)
            if not await caller_has_access(connector, context):
                connector = None
        if connector is None:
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
            await database_sync_to_async(self._check_attempt)(context)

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

        raw_params = (
            params.model_dump(exclude_none=True)
            if hasattr(params, "model_dump")
            else {}
        )
        raw_params = {k: v for k, v in raw_params.items() if v is not None}

        connector = connector_for_execution(
            self._connector.pk, self._remote_tool_name, context
        )
        if connector is None or not self._caller_has_access(connector, context):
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


def load_mcp_tools(
    organization, workspace=None, *, user=_UNSET
) -> list[MCPToolWrapper]:
    """Load enabled MCP connector tools for the given org/workspace/user.

    Without a ``user`` argument the user bound in the current workspace context
    is used; an explicit ``user=None`` loads no tools. For a user, connectors the
    user cannot access are omitted, and a user without write access to the
    connector's workspace or ``workspace`` receives only tools whose MCP
    annotations explicitly declare ``readOnlyHint=True``.
    """
    try:
        from tfc.middleware.workspace_context import (
            get_current_organization,
            get_current_user,
        )

        if user is None:
            return []
        effective_user = user if user is not _UNSET else get_current_user()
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

        tools: list[MCPToolWrapper] = []
        for connector in connectors:
            read_only_only = False
            if effective_user is not None:
                can_access, can_write = _caller_connector_permissions(
                    connector, effective_user, workspace
                )
                if not can_access:
                    continue
                read_only_only = not can_write
            for tool_schema in _enabled_tool_schemas(connector):
                if read_only_only and not _tool_name_is_read_only(
                    connector, tool_schema.get("name", "")
                ):
                    continue
                tool_name = tool_schema.get("name", "")
                try:
                    wrapper = MCPToolWrapper(connector, tool_schema)
                    tools.append(wrapper)
                except Exception as e:
                    logger.warning(
                        "Failed to wrap MCP tool %s from %s: %s",
                        tool_name,
                        connector.name,
                        e,
                    )

        logger.info(
            "Loaded %d MCP tools from %d connectors",
            len(tools),
            len(connectors),
        )
        return tools

    except Exception as e:
        logger.error("Failed to load MCP tools: %s", e)
        return []

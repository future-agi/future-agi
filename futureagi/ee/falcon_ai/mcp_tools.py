"""Bridge between external MCP connector tools and the Falcon AI agent.

Creates BaseTool-compatible wrappers for tools discovered on external MCP
servers, so the agent can call them just like built-in tools.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Optional

from pydantic import BaseModel as PydanticBaseModel
from pydantic import create_model

from ai_tools.base import BaseTool, ToolContext, ToolResult

logger = logging.getLogger(__name__)

# Model providers only accept function names matching ^[A-Za-z0-9_-]{1,64}$.
_MAX_TOOL_NAME_LENGTH = 64
_VALID_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_INVALID_TOOL_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")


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

    field_definitions = {}
    for field_name, field_spec in properties.items():
        field_type = _json_type_to_python(field_spec)
        if field_name in required:
            field_definitions[field_name] = (field_type, ...)
        else:
            # Optional fields: use Optional[type] with None default
            field_definitions[field_name] = (
                Optional[field_type],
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

    def _get_connector_for_call(self):
        """Resolve against current settings, not the reply's tool snapshot."""
        from ee.falcon_ai.models import MCPConnector

        try:
            connector = MCPConnector.objects.get(id=self._connector.id)
        except MCPConnector.DoesNotExist:
            return None, f"Connector '{self._connector.name}' no longer exists"

        if (
            connector.is_active
            and connector.is_verified
            and any(
                schema.get("name") == self._remote_tool_name
                for schema in _enabled_tool_schemas(connector)
            )
        ):
            return connector, None
        return None, f"Tool '{self._remote_tool_name}' is no longer available"

    def _caller_has_access(self, connector, context) -> bool:
        """Whether the turn's user can still use the connector's workspace
        and the turn's own workspace."""
        return _caller_has_connector_access(
            connector,
            getattr(context, "user", None),
            getattr(context, "workspace", None),
        )

    def _connector_for_attempt(self, context):
        """The connector settings and the user's access, read now."""
        connector, error = self._get_connector_for_call()
        if error is None and not self._caller_has_access(connector, context):
            return None, f"Tool '{self._remote_tool_name}' is no longer available"
        return connector, error

    def _check_attempt(self, context) -> None:
        from ee.falcon_ai.mcp_proxy import AttemptRefused

        _, error = self._connector_for_attempt(context)
        if error:
            raise AttemptRefused(error)

    def execute(self, params: PydanticBaseModel, context: ToolContext) -> ToolResult:
        """Execute by calling the MCP server synchronously (fallback)."""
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

        from ee.falcon_ai.mcp_proxy import MCPConnectorProxy

        raw_params = (
            params.model_dump(exclude_none=True)
            if hasattr(params, "model_dump")
            else {}
        )
        raw_params = {k: v for k, v in raw_params.items() if v is not None}

        async def before_send():
            await database_sync_to_async(self._check_attempt)(context)

        connector, error = await database_sync_to_async(self._connector_for_attempt)(
            context
        )
        if error:
            return ToolResult.error(error)

        proxy = MCPConnectorProxy()
        result = await proxy.execute_tool(
            connector, self._remote_tool_name, raw_params, before_send=before_send
        )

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

        connector, error = self._connector_for_attempt(context)
        if error:
            return {"content": error, "is_error": True}

        proxy = MCPConnectorProxy()
        return proxy.execute_tool_sync(
            connector,
            self._remote_tool_name,
            raw_params,
            before_send=lambda: self._check_attempt(context),
        )


def load_mcp_tools(organization, workspace=None) -> list[MCPToolWrapper]:
    """Load enabled MCP connector tools for the given org/workspace.

    Returns a list of MCPToolWrapper instances ready to be used by the agent.
    """
    from ee.falcon_ai.models import MCPConnector

    try:
        from django.db.models import Q

        connectors = MCPConnector.objects.filter(
            organization=organization,
            is_active=True,
            is_verified=True,
        )
        if workspace:
            # Filter to workspace-scoped or org-wide connectors
            connectors = connectors.filter(
                Q(workspace=workspace) | Q(workspace__isnull=True),
            )

        tools = []
        for connector in connectors:
            for tool_schema in _enabled_tool_schemas(connector):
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
            connectors.count(),
        )
        return tools

    except Exception as e:
        logger.error("Failed to load MCP tools: %s", e)
        return []

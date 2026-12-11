"""Bridge between external MCP connector tools and the Falcon AI agent.

Creates BaseTool-compatible wrappers for tools discovered on external MCP
servers, so the agent can call them just like built-in tools.
"""

from __future__ import annotations

import hashlib
import json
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
        if not isinstance(schema, dict):
            continue
        if not enabled or schema.get("name", "") in enabled:
            yield schema


def connector_tool_is_read_only(tool_schema: Any) -> bool:
    """True only when the connector's server marks the tool readOnlyHint: true."""
    if not isinstance(tool_schema, dict):
        return False
    annotations = tool_schema.get("annotations")
    return isinstance(annotations, dict) and annotations.get("readOnlyHint") is True


# Every connector field the model sees: the name prefixes each tool name and
# description; the server, transport and auth header name decide where calls
# go; the discovered tools (names, descriptions, input schemas, annotations
# such as readOnlyHint) and the enabled selection decide what is offered.
CONTENT_FIELDS = (
    "name",
    "server_url",
    "transport",
    "auth_header_name",
    "enabled_tool_names",
    "discovered_tools",
)


def connector_content_hash(connector) -> str:
    """SHA-256 of a connector's model-visible content (``CONTENT_FIELDS``).

    Canonical JSON: sorted keys at every level, and the enabled selection
    sorted, since its order does not change what is offered. The connector
    API returns it as ``version``; approving needs the same value. Migration
    0011 calls this too, with a historical model instance.
    """
    content = {name: getattr(connector, name, None) for name in CONTENT_FIELDS}
    enabled = content.get("enabled_tool_names")
    if isinstance(enabled, list):
        content["enabled_tool_names"] = sorted(str(n) for n in enabled)
    encoded = json.dumps(
        content, sort_keys=True, default=str, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def connector_is_trusted(connector, admins: set[str] | None = None) -> bool:
    """True while an Admin or Owner's approval covers the connector as it is.

    Any member can add or edit a connector, and its server chooses the tool
    names, descriptions and readOnlyHint. The connector is trusted only while
    ``approved_hash`` equals the hash of its current content (recomputed
    here, at every load) and ``approved_by`` is an active Admin or Owner of
    its organization now. Any change after the approval, by any path (an
    edit, an OAuth callback's or a running discovery's tool list, a previous
    release's pod), makes it untrusted until an Admin or Owner approves the
    new content; so does the approver's demotion. An approval comes from the
    approve endpoint, or from an Admin or Owner's own signed-in create or edit
    through the API, never from a discovery (ee.falcon_ai.views_connectors).

    ``admins``: ids already known to be active Admins or Owners of the
    organization, so a list of connectors needs one membership query.
    """
    organization = getattr(connector, "organization", None)
    approved = getattr(connector, "approved_hash", "") or ""
    approver_id = getattr(connector, "approved_by_id", None)
    if not approved or approver_id is None or organization is None:
        return False
    if approved != connector_content_hash(connector):
        return False
    if admins is not None:
        return str(approver_id) in admins
    from ee.falcon_ai.memory_access import active_admin_ids

    approver = {str(approver_id)}
    try:
        return approver <= active_admin_ids(organization, approver)
    except Exception:  # noqa: BLE001 - fail closed: the connector is untrusted
        logger.warning(
            "Could not resolve the approver level of connector %s",
            getattr(connector, "id", None),
        )
        return False


def connectors_for_review(connectors, organization) -> list:
    """The connectors in ``connectors`` no current approval covers as they are.

    One membership query for all their approvers. Each needs an approval
    carrying ``connector_content_hash`` of its current content.
    """
    from ee.falcon_ai.memory_access import active_admin_ids

    connectors = list(connectors)
    approvers = {str(c.approved_by_id) for c in connectors if c.approved_by_id}
    admins = active_admin_ids(organization, approvers) if approvers else set()
    return [c for c in connectors if not connector_is_trusted(c, admins)]


class ConnectorVersionChanged(Exception):
    """The connector's content changed after the approver saw it.

    Not ``ee.falcon_ai.models.ConnectorChanged``, which a call to the
    connector's server raises when the connector changes while it runs.
    """


def approve_connector_content(*, connector_id, content_hash, user, **filters):
    """An Admin or Owner approves the connector content they saw.

    Locks the row and records the approval only if the content still has
    ``content_hash``; otherwise raises ``ConnectorVersionChanged`` and changes
    nothing. An approval always records ``user`` and the current time, also
    when the same content was approved before, so a current Admin or Owner
    can renew an approval whose approver lost the role. Returns the
    connector, or None when none matches. The caller checks the user's role.
    """
    from django.db import transaction
    from django.utils import timezone

    from ee.falcon_ai.models import MCPConnector

    with transaction.atomic():
        connector = (
            MCPConnector.no_workspace_objects.select_for_update()
            .filter(id=connector_id, deleted=False, **filters)
            .first()
        )
        if connector is None:
            return None
        if connector_content_hash(connector) != str(content_hash or ""):
            raise ConnectorVersionChanged
        connector.approved_hash = str(content_hash)
        connector.approved_by = user
        connector.approved_at = timezone.now()
        connector.save(
            update_fields=["approved_hash", "approved_by", "approved_at", "updated_at"]
        )
    logger.info(
        "falcon_connector_approved connector=%s approver=%s hash=%s",
        connector.id,
        getattr(user, "id", None),
        content_hash,
    )
    return connector


def connectors_in_scope(organization, workspace=None):
    """Connectors the agent may use for an organization and workspace.

    The one scope shared by ``load_mcp_tools`` (the Falcon turn) and
    ``read_only_connector_tools`` (agent evals and the nested eval
    orchestrator): active and verified connectors of the organization, limited
    to ``workspace`` or no workspace when one is given. Without a workspace
    the organization filter alone applies, plus whatever workspace context the
    default manager binds; ``read_only_connector_tools`` returns nothing then.
    """
    from django.db.models import Q

    from ee.falcon_ai.models import MCPConnector

    connectors = MCPConnector.objects.filter(
        organization=organization,
        is_active=True,
        is_verified=True,
    ).select_related("organization")
    if workspace:
        # Filter to workspace-scoped or org-wide connectors
        connectors = connectors.filter(
            Q(workspace=workspace) | Q(workspace__isnull=True),
        )
    return connectors


def read_only_connector_tools(organization, workspace=None) -> list[tuple]:
    """Read-only connector tools in scope, as (connector, schema).

    ``organization`` is an Organization or its id. The scope is
    ``connectors_in_scope``, the same as ``load_mcp_tools``. A tool counts only
    when an Admin or Owner's approval covers its connector as it is now
    (``connector_is_trusted``) and its server marks it readOnlyHint: true, the
    same rule a Falcon chat applies whatever the review gate says. Callers
    that read stored content (agent evals and the eval orchestrator) therefore
    never call a tool of an unapproved connector, whatever it declares, nor a
    connector write.

    Without a workspace nothing is returned: these callers run for one
    workspace and must never see another workspace's connectors.
    """
    if not workspace:
        return []
    found = []
    for connector in connectors_in_scope(organization, workspace):
        if not connector_is_trusted(connector):
            continue
        for tool_schema in _enabled_tool_schemas(connector):
            if connector_tool_is_read_only(tool_schema):
                found.append((connector, tool_schema))
    return found


def read_only_connector_tool_wrappers(organization, workspace=None) -> list:
    """``read_only_connector_tools`` as agent tools, for agent evals.

    Only approved connectors' tools are listed, so each wrapper is trusted and
    honors its tool's readOnlyHint, as in a chat.
    """
    tools = []
    for connector, tool_schema in read_only_connector_tools(organization, workspace):
        try:
            tools.append(MCPToolWrapper(connector, tool_schema, trusted=True))
        except Exception as e:  # noqa: BLE001 - skip only the tool that fails
            logger.warning(
                "Failed to wrap MCP tool %s from %s: %s",
                tool_schema.get("name", ""),
                connector.name,
                e,
            )
    return tools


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
    # A connector returns content from an outside system, which is treated as
    # data. No connector tool is ever on the content-free list.
    returns_stored_content: bool = True
    # True for tools of a connector whose current content no Admin or Owner
    # approved: their names and descriptions are text members or the server
    # chose (see ee.falcon_ai.tool_guard). Set per instance from ``trusted``.
    description_is_stored_content: bool = True

    def __init__(self, connector, tool_schema: dict, trusted: bool = False):
        """``trusted``: an Admin or Owner's approval covers the connector as it
        is (``connector_is_trusted``). The loaders resolve it once per
        connector; it defaults to False so a wrapper built without it trusts
        nothing the connector's server says. A trusted wrapper keeps the
        content hash it was built from and checks it again at every call
        (``_get_connector_for_call``)."""
        self._connector = connector
        self._tool_schema = tool_schema
        self.trusted = bool(trusted)
        self._loaded_hash = connector_content_hash(connector) if self.trusted else ""

        # Set instance attributes (override class-level)
        tool_name = tool_schema.get("name", "unknown")
        # Prefix with connector name to avoid collisions with built-in tools
        self.name = _model_tool_name(connector.name, tool_name)
        self._remote_tool_name = tool_name  # original name for the MCP call

        self.description = (
            f"[{connector.name}] {tool_schema.get('description', tool_name)}"
        )

        # A connector returns content from an outside system, so it is treated
        # as data. Its tools count as changing data unless the server marks
        # them read-only, and that mark counts only while an Admin or Owner's
        # approval covers the connector. For any other connector every tool
        # counts as a change and its own names and descriptions count as
        # stored content.
        self.is_read_only = self.trusted and connector_tool_is_read_only(tool_schema)
        self.description_is_stored_content = not self.trusted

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
        """Resolve against current settings, not the reply's tool snapshot.

        A trusted wrapper (read-only mark honored, definition not stored
        content) was built from the connector as an approval covered it when
        the reply loaded its tools. It runs only while the connector still has
        that content and is still trusted; a connector re-pointed, rediscovered
        or edited since, or whose approver lost the role, is not called.
        """
        from ee.falcon_ai.models import MCPConnector

        try:
            connector = MCPConnector.objects.get(id=self._connector.id)
        except MCPConnector.DoesNotExist:
            return None, f"Connector '{self._connector.name}' no longer exists"

        if self.trusted and (
            connector_content_hash(connector) != self._loaded_hash
            or not connector_is_trusted(connector)
        ):
            logger.info("falcon_connector_changed_mid_reply connector=%s", connector.id)
            return None, (
                f"Connector '{self._connector.name}' changed after this reply "
                f"loaded its tools, so '{self._remote_tool_name}' was not run. "
                "An organization Admin or Owner needs to approve it again."
            )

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

    def execute(self, params: PydanticBaseModel, context: ToolContext) -> ToolResult:
        """Execute by calling the MCP server synchronously (fallback)."""
        result = self._call_mcp_sync(params)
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

        connector, error = await database_sync_to_async(self._get_connector_for_call)()
        if error:
            return ToolResult.error(error)

        proxy = MCPConnectorProxy()
        result = await proxy.execute_tool(connector, self._remote_tool_name, raw_params)

        content = result.get("content", "No response")
        is_error = result.get("is_error", False)
        if is_error:
            return ToolResult.error(content)
        return ToolResult(content=content)

    def _call_mcp_sync(self, params):
        """Sync MCP call — used only as fallback from BaseTool.run()."""
        from ee.falcon_ai.mcp_proxy import MCPConnectorProxy

        raw_params = (
            params.model_dump(exclude_none=True)
            if hasattr(params, "model_dump")
            else {}
        )
        raw_params = {k: v for k, v in raw_params.items() if v is not None}

        connector, error = self._get_connector_for_call()
        if error:
            return {"content": error, "is_error": True}

        proxy = MCPConnectorProxy()
        return proxy.execute_tool_sync(connector, self._remote_tool_name, raw_params)


def load_mcp_tools(organization, workspace=None) -> list[MCPToolWrapper]:
    """Load enabled MCP connector tools for the given org/workspace.

    Returns a list of MCPToolWrapper instances ready to be used by the agent.
    """
    try:
        connectors = connectors_in_scope(organization, workspace)

        tools = []
        for connector in connectors:
            # Resolved once per connector, against its content as loaded now:
            # only an approved connector may mark tools read-only and offer its
            # descriptions as-is.
            trusted = connector_is_trusted(connector)
            for tool_schema in _enabled_tool_schemas(connector):
                tool_name = tool_schema.get("name", "")
                try:
                    wrapper = MCPToolWrapper(connector, tool_schema, trusted=trusted)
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

"""MCP Resource and Prompt handlers backed by Future AGI workspace data and Prompt Workbench."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

import structlog
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.shared.exceptions import McpError
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    ErrorData,
    GetPromptResult,
    Prompt,
    PromptArgument,
    PromptMessage,
    Resource,
    ResourceTemplate,
    TextContent,
)
from pydantic import AnyUrl

from mcp_server import verdict_card
from mcp_server.response_limits import ResponseTooLargeError, bounded_response
from tfc.utils.base_model import workspace_scope_q

logger = structlog.get_logger(__name__)

WORKSPACE_RESOURCE_URI = "futureagi://workspace/current"
PROMPT_RESOURCE_TEMPLATE_URI = "futureagi://prompts/{template_id}"
PROMPT_VERSION_RESOURCE_TEMPLATE_URI = (
    "futureagi://prompts/{template_id}/versions/{version}"
)
MAX_LISTED_PROMPTS = 100
MAX_RENDERED_PROMPT_ITEMS = 100
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_NATIVE_PROMPT_ROLES = frozenset({"user", "assistant"})


def _mcp_error(
    code: int, message: str, *, details: dict[str, Any] | None = None
) -> McpError:
    return McpError(
        ErrorData(
            code=code,
            message=message[:2000],
            data=details,
        )
    )


def allowed_groups_for_context(context) -> tuple[Any, set[str]]:
    """Return ``(connection, allowed_groups)`` for the authenticated MCP request.

    The organization's second-factor policy applies as it does to tool calls.
    """
    from accounts.middleware.require_2fa import evaluate_org_2fa_policy
    from mcp_server.models.tool_config import MCPToolGroupConfig
    from mcp_server.usage_helpers import get_or_create_connection

    connection = get_or_create_connection(
        context.user, context.organization, context.workspace
    )
    if not connection.is_active:
        return connection, set()
    decision, _ = evaluate_org_2fa_policy(
        context.user, context.organization, api_key=context.api_key
    )
    if decision == "deny":
        return connection, set()

    try:
        config = connection.tool_config
    except MCPToolGroupConfig.DoesNotExist:
        config, _ = MCPToolGroupConfig.no_workspace_objects.get_or_create(
            connection=connection
        )

    allowed = {str(group) for group in (config.enabled_groups or []) if group}
    if context.oauth_scopes is not None:
        allowed &= set(context.oauth_scopes)
    return connection, allowed


def _workspace_prompt_queryset(context):
    """Return non-deleted prompt templates strictly scoped to the caller's tenant/workspace."""
    from model_hub.models.run_prompt import PromptTemplate

    queryset = PromptTemplate.no_workspace_objects.filter(
        organization=context.organization,
        deleted=False,
    )
    if context.workspace is not None:
        queryset = queryset.filter(workspace_scope_q(PromptTemplate, context.workspace))
    else:
        queryset = queryset.filter(workspace__isnull=True)
    return queryset.order_by("-updated_at", "name", "pk")


def _select_prompt_version(template, *, requested_version: str | None = None):
    """Return the requested or active non-deleted ``PromptVersion`` for ``template``."""
    from model_hub.models.run_prompt import PromptVersion

    versions = PromptVersion.no_workspace_objects.filter(
        original_template=template,
        deleted=False,
    )
    if requested_version is not None:
        return versions.filter(template_version=requested_version).first()
    return versions.order_by("-is_default", "is_draft", "-created_at", "-pk").first()


def _extract_snapshot_messages(snapshot: Any) -> list[dict[str, Any]]:
    """Extract raw chat messages from ``PromptVersion.prompt_config_snapshot``."""
    if isinstance(snapshot, list):
        if not snapshot:
            return []
        if isinstance(snapshot[0], dict) and "messages" in snapshot[0]:
            raw_messages = snapshot[0].get("messages")
        elif isinstance(snapshot[0], dict) and "role" in snapshot[0]:
            raw_messages = snapshot
        else:
            return []
    elif isinstance(snapshot, dict):
        raw_messages = snapshot.get("messages")
    else:
        return []

    if not isinstance(raw_messages, list):
        return []
    return [msg for msg in raw_messages if isinstance(msg, dict)]


def _extract_snapshot_configuration(snapshot: Any) -> dict[str, Any]:
    """Extract configuration dictionary from ``PromptVersion.prompt_config_snapshot``."""
    if isinstance(snapshot, list) and snapshot and isinstance(snapshot[0], dict):
        cfg = snapshot[0].get("configuration")
        return dict(cfg) if isinstance(cfg, dict) else {}
    if isinstance(snapshot, dict):
        cfg = snapshot.get("configuration")
        return dict(cfg) if isinstance(cfg, dict) else {}
    return {}


def _variable_names_from_field(raw: Any) -> list[str]:
    names: list[str] = []
    if isinstance(raw, dict):
        for key in raw:
            key_str = str(key).strip()
            if key_str and key_str not in names:
                names.append(key_str)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                key_str = item.strip()
            elif isinstance(item, dict):
                key_str = str(
                    item.get("name") or item.get("key") or item.get("variable") or ""
                ).strip()
            else:
                key_str = ""
            if key_str and key_str not in names:
                names.append(key_str)
    return names


def _collect_text_from_content(content: Any) -> str:
    """Convert string or multipart prompt message content into plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    parts.append(json.dumps(item, ensure_ascii=False, default=str))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False, default=str)


def _extract_prompt_variables(template, version) -> list[str]:
    """Return ordered placeholder variable names from metadata and message templates."""
    ordered: list[str] = []
    for candidate in (
        _variable_names_from_field(getattr(version, "variable_names", None)),
        _variable_names_from_field(getattr(template, "variable_names", None)),
    ):
        for name in candidate:
            if name not in ordered:
                ordered.append(name)

    if version is not None:
        for msg in _extract_snapshot_messages(version.prompt_config_snapshot):
            text = _collect_text_from_content(msg.get("content"))
            for match in _PLACEHOLDER_RE.finditer(text):
                var_name = match.group(1).strip()
                if var_name and var_name not in ordered:
                    ordered.append(var_name)
    return ordered


def _render_template_text(text: str, arguments: dict[str, str]) -> str:
    """Perform single-pass safe substitution for ``{{ var }}`` placeholders."""
    if not arguments or not text:
        return text

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if key in arguments:
            return arguments[key]
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, text)


def parse_resource_uri(raw_uri: object) -> tuple[str, dict[str, str]]:
    """Parse and validate a ``futureagi://`` resource URI.

    Returns ``(required_group, target_descriptor)`` or raises ``McpError``.
    """
    uri_text = str(raw_uri or "").strip()
    if uri_text == verdict_card.URI:
        return "skills", {"kind": "verdict_card"}
    if not uri_text:
        raise _mcp_error(INVALID_PARAMS, "Resource URI is required.")
    try:
        parsed = urlsplit(uri_text)
    except ValueError as exc:
        raise _mcp_error(INVALID_PARAMS, f"Malformed resource URI: {uri_text}") from exc

    if parsed.scheme.lower() != "futureagi" or parsed.query or parsed.fragment:
        raise _mcp_error(INVALID_PARAMS, f"Unsupported resource URI: {uri_text}")

    segments = [segment for segment in parsed.path.split("/") if segment]
    if ".." in segments or "." in segments:
        raise _mcp_error(INVALID_PARAMS, f"Invalid resource URI path: {uri_text}")

    host = parsed.netloc.lower()
    if host == "workspace" and segments == ["current"]:
        return "context", {"kind": "workspace"}

    if host == "prompts":
        if len(segments) == 1:
            template_uuid = _parse_uuid(segments[0], uri_text)
            return "prompts", {"kind": "prompt", "template_id": template_uuid}
        if len(segments) == 3 and segments[1] == "versions" and segments[2]:
            template_uuid = _parse_uuid(segments[0], uri_text)
            return "prompts", {
                "kind": "prompt_version",
                "template_id": template_uuid,
                "version": segments[2],
            }

    raise _mcp_error(INVALID_PARAMS, f"Unknown resource URI: {uri_text}")


def _parse_uuid(raw_id: str, uri_text: str) -> str:
    try:
        return str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise _mcp_error(INVALID_PARAMS, f"Resource not found: {uri_text}") from exc


def build_resource_list(context) -> list[Resource]:
    """List workspace-scoped MCP resources permitted by connection config and OAuth scopes."""
    if context is None:
        return []
    _, allowed = allowed_groups_for_context(context)
    resources: list[Resource] = []
    if "skills" in allowed:
        resources.append(
            Resource(
                name="skill_release",
                uri=AnyUrl(verdict_card.URI),
                mimeType=verdict_card.MIME,
            )
        )
    if "context" in allowed:
        resources.append(
            Resource(
                name="workspace_context",
                title="Current Workspace Context",
                uri=AnyUrl(WORKSPACE_RESOURCE_URI),
                description="Current authenticated organization, workspace, and user context.",
                mimeType="application/json",
            )
        )
    if "prompts" in allowed:
        for template in _workspace_prompt_queryset(context)[:MAX_LISTED_PROMPTS]:
            resources.append(
                Resource(
                    name=template.name,
                    title=template.name,
                    uri=AnyUrl(f"futureagi://prompts/{template.id}"),
                    description=template.description
                    or f"Prompt template {template.name}",
                    mimeType="application/json",
                )
            )
    return resources


def build_resource_templates(context) -> list[ResourceTemplate]:
    """List URI templates for parameterized Future AGI MCP resources."""
    if context is None:
        return []
    _, allowed = allowed_groups_for_context(context)
    if "prompts" not in allowed:
        return []
    return [
        ResourceTemplate(
            name="prompt_template",
            title="Prompt Template",
            uriTemplate=PROMPT_RESOURCE_TEMPLATE_URI,
            description="Read a workspace prompt template and its active version by UUID.",
            mimeType="application/json",
        ),
        ResourceTemplate(
            name="prompt_version",
            title="Prompt Template Version",
            uriTemplate=PROMPT_VERSION_RESOURCE_TEMPLATE_URI,
            description="Read a specific version of a workspace prompt template.",
            mimeType="application/json",
        ),
    ]


def build_prompt_list(context) -> list[Prompt]:
    """List renderable MCP prompts from the workspace Prompt Workbench."""
    if context is None:
        return []
    _, allowed = allowed_groups_for_context(context)
    if "prompts" not in allowed:
        return []

    prompts: list[Prompt] = []
    for template in _workspace_prompt_queryset(context)[:MAX_LISTED_PROMPTS]:
        version = _select_prompt_version(template)
        variables = _extract_prompt_variables(template, version)
        prompts.append(
            Prompt(
                name=template.name,
                title=template.name,
                description=template.description or f"Prompt template {template.name}",
                arguments=[
                    PromptArgument(
                        name=var,
                        description=f"Template variable '{var}'",
                        required=False,
                    )
                    for var in variables
                ],
            )
        )
    return prompts


def load_resource_contents(
    context, target: dict[str, str]
) -> list[ReadResourceContents]:
    """Load validated resource contents for ``read_resource``."""
    kind = target["kind"]
    if kind == "verdict_card":
        return [
            ReadResourceContents(
                content=verdict_card.html(),
                mime_type=verdict_card.MIME,
                meta={"ui": {"csp": {"connectDomains": [], "resourceDomains": []}}},
            )
        ]
    if kind == "workspace":
        workspace = context.workspace
        payload: dict[str, Any] = {
            "organization": {
                "id": str(context.organization.id),
                "name": context.organization.name,
            },
            "workspace": (
                {
                    "id": str(workspace.id),
                    "name": workspace.display_name or workspace.name,
                    "is_default": bool(workspace.is_default),
                }
                if workspace is not None
                else None
            ),
            "user": {
                "id": str(context.user.id),
                "email": context.user.email,
            },
        }
    else:
        template = (
            _workspace_prompt_queryset(context).filter(id=target["template_id"]).first()
        )
        if template is None:
            raise _mcp_error(
                INVALID_PARAMS,
                f"Prompt resource not found: {target['template_id']}",
            )
        requested_version = target.get("version")
        version = _select_prompt_version(template, requested_version=requested_version)
        if version is None:
            detail = (
                f"Prompt version '{requested_version}' not found for template {template.id}"
                if requested_version
                else f"Prompt template {template.id} has no available versions"
            )
            raise _mcp_error(INVALID_PARAMS, detail)

        payload = {
            "id": str(template.id),
            "name": template.name,
            "description": template.description or "",
            "version": version.template_version,
            "is_default": bool(version.is_default),
            "is_draft": bool(version.is_draft),
            "variables": _extract_prompt_variables(template, version),
            "configuration": _extract_snapshot_configuration(
                version.prompt_config_snapshot
            ),
            "messages": _extract_snapshot_messages(version.prompt_config_snapshot),
        }

    try:
        safe_payload = bounded_response(json.loads(json.dumps(payload, default=str)))
    except ResponseTooLargeError as exc:
        raise _mcp_error(
            INTERNAL_ERROR,
            "Resource payload exceeds the MCP response size limit.",
            details={"code": "RESPONSE_TOO_LARGE"},
        ) from exc

    return [
        ReadResourceContents(
            content=json.dumps(safe_payload, ensure_ascii=False),
            mime_type="application/json",
        )
    ]


def _resolve_prompt_template(context, name: str):
    queryset = _workspace_prompt_queryset(context)
    try:
        parsed_uuid = uuid.UUID(name)
    except ValueError:
        parsed_uuid = None

    if parsed_uuid is not None:
        by_id = queryset.filter(id=parsed_uuid).first()
        if by_id is not None:
            return by_id

    matches = list(queryset.filter(name=name)[:2])
    if len(matches) > 1:
        raise _mcp_error(
            INVALID_PARAMS,
            f"Multiple prompt templates named '{name}' exist; pass template UUID instead.",
        )
    if not matches:
        raise _mcp_error(INVALID_PARAMS, f"Prompt not found: {name}")
    return matches[0]


def render_prompt_result(
    context, name: object, arguments: dict[str, Any] | None
) -> GetPromptResult:
    """Resolve a workspace ``PromptTemplate`` and render its messages with ``arguments``."""
    if not isinstance(name, str) or not name.strip():
        raise _mcp_error(INVALID_PARAMS, "Prompt name must be a non-empty string.")
    if arguments is not None and not isinstance(arguments, dict):
        raise _mcp_error(INVALID_PARAMS, "Prompt arguments must be an object.")

    normalized_args = {
        str(k): "" if v is None else str(v) for k, v in (arguments or {}).items()
    }
    template = _resolve_prompt_template(context, name.strip())
    version = _select_prompt_version(template)
    if version is None:
        raise _mcp_error(
            INVALID_PARAMS,
            f"Prompt '{template.name}' has no available versions.",
        )

    raw_messages = _extract_snapshot_messages(version.prompt_config_snapshot)
    if len(raw_messages) > MAX_RENDERED_PROMPT_ITEMS:
        raise _mcp_error(
            INTERNAL_ERROR,
            "Prompt contains too many messages to render safely.",
            details={"code": "RESPONSE_TOO_LARGE"},
        )

    rendered_messages: list[PromptMessage] = []
    serialized_for_limit: list[dict[str, str]] = []
    for raw_msg in raw_messages:
        raw_role = str(raw_msg.get("role") or "user").strip().lower()
        rendered_text = _render_template_text(
            _collect_text_from_content(raw_msg.get("content")),
            normalized_args,
        )
        if raw_role in _NATIVE_PROMPT_ROLES:
            mcp_role = raw_role
            message_text = rendered_text
        else:
            # MCP PromptMessage schema only allows "user" or "assistant"; preserve
            # system/developer roles explicitly without dropping instructions.
            mcp_role = "user"
            message_text = (
                f"[{raw_role}]\n{rendered_text}" if rendered_text else f"[{raw_role}]"
            )

        serialized_for_limit.append({"role": mcp_role, "text": message_text})
        rendered_messages.append(
            PromptMessage(
                role=mcp_role,  # type: ignore[arg-type]
                content=TextContent(type="text", text=message_text),
            )
        )

    try:
        bounded_response(serialized_for_limit)
    except ResponseTooLargeError as exc:
        raise _mcp_error(
            INTERNAL_ERROR,
            "Rendered prompt exceeds the MCP response size limit.",
            details={"code": "RESPONSE_TOO_LARGE"},
        ) from exc

    return GetPromptResult(
        description=template.description or template.name,
        messages=rendered_messages,
    )

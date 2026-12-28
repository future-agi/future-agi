"""Read-only Environment Hub MCP tool definitions, strict validation, and execution."""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from typing import Any, Final

from jsonschema import Draft202012Validator, ValidationError
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

from omega_hub.models import Publisher
from simulate.models.env_hub_upstream import EnvHubUpstreamPin
from simulate.selectors.env_hub import public_version_for_ref
from simulate.services.env_hub.preview import (
    PreviewSplit,
    PreviewValidationError,
    validate_task_card,
)
from simulate.services.env_hub_mcp import files as hub_files
from simulate.services.env_hub_mcp.contracts import (
    MCP_READONLY_ANNOTATIONS,
    McpTool,
    ToolError,
    ToolErrorCode,
)
from simulate.services.env_hub_mcp.dispatch import (
    PUBLIC_REF_PATTERN,
    SEMVER_PATTERN,
    dispatch_public_read,
    parse_public_ref,
    validate_semver,
)
from simulate.services.env_hub_mcp.quickstart import (
    SUPPORTED_TRAINERS,
    build_quickstart,
)
from simulate.views.env_hub import (
    MAX_PAGE_SIZE,
    MAX_SEARCH_QUERY_CHARS,
    PublicEnvironmentSort,
)

__all__ = [
    "InvalidParamsError",
    "MAX_TASK_LIST_LIMIT",
    "TOOLS",
    "TOOLS_BY_NAME",
    "execute_tool_call",
    "format_tool_error",
    "format_tool_success",
    "list_mcp_tools",
    "to_mcp_tool",
]

MAX_TASK_LIST_LIMIT: Final[int] = 25


class InvalidParamsError(Exception):
    """Raised when `tools/call` params or tool arguments fail strict schema validation.

    Mapped by `HubMcpView` to JSON-RPC `-32602` (Invalid params).
    """


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _ref_property() -> dict[str, Any]:
    return {
        "type": "string",
        "pattern": PUBLIC_REF_PATTERN,
        "description": "Public Environment Hub reference in '@handle/name' form.",
    }


def _version_property() -> dict[str, Any]:
    return {
        "type": "string",
        "pattern": SEMVER_PATTERN,
        "description": "Optional strict MAJOR.MINOR.PATCH semver version.",
    }


def _handle_search_environments(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    query_params: dict[str, Any] = {}
    for key in (
        "q",
        "domain",
        "modality",
        "source",
        "license",
        "certified",
        "sort",
        "page",
        "page_size",
    ):
        if key in arguments and arguments[key] is not None:
            query_params[key] = arguments[key]
    return dispatch_public_read("search_environments", query_params=query_params)


def _handle_get_environment(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    return dispatch_public_read(
        "get_environment",
        ref=str(arguments["ref"]),
        version=arguments.get("version"),
    )


def _check_tasks_hosting_tier(
    ref: str,
    version: str | None,
    tasks_payload: Mapping[str, Any],
) -> None:
    """Enforce BYO_ONLY (Tier 3) and NOT_MATERIALIZED (Tier 2 pointer) on task reads."""
    handle, name = parse_public_ref(ref)
    validated_version = validate_semver(version)
    resolved = public_version_for_ref(
        handle,
        name,
        version=validated_version,
        include_preview=False,
    )
    if resolved is None:
        return
    if resolved.byo_only:
        raise ToolError(
            ToolErrorCode.BYO_ONLY,
            "Tasks are not hosted for bring-your-own environments.",
        )
    if hub_files.is_tier2_pointer_version(resolved):
        raise ToolError(
            ToolErrorCode.NOT_MATERIALIZED,
            "This environment is a Tier 2 pointer and has not been materialized yet.",
        )
    raw_tasks = tasks_payload.get("tasks")
    has_tasks = isinstance(raw_tasks, list) and len(raw_tasks) > 0
    if (
        not has_tasks
        and resolved.environment_release_id is None
        and resolved.suite_release_id is None
        and not resolved.environment_digest
        and not resolved.suite_digest
        and not resolved.package_digest
    ):
        raise ToolError(
            ToolErrorCode.NOT_MATERIALIZED,
            "This environment has not been materialized yet.",
        )


def _extract_validated_train_tasks(
    tasks_payload: Mapping[str, Any],
) -> list[dict[str, Any]]:
    raw_tasks = tasks_payload.get("tasks")
    if not isinstance(raw_tasks, list):
        return []
    validated: list[dict[str, Any]] = []
    for raw_card in raw_tasks:
        if not isinstance(raw_card, Mapping):
            continue
        try:
            card = validate_task_card(raw_card)
        except PreviewValidationError:
            continue
        if card["split"] == PreviewSplit.TRAIN.value:
            validated.append(dict(card))
    return validated


def _handle_list_environment_tasks(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    ref = str(arguments["ref"])
    version = arguments.get("version")
    offset = int(arguments.get("offset", 0))
    limit = int(arguments.get("limit", MAX_TASK_LIST_LIMIT))

    payload = dispatch_public_read(
        "list_environment_tasks",
        ref=ref,
        version=version,
    )
    _check_tasks_hosting_tier(ref, version, payload)

    all_tasks = _extract_validated_train_tasks(payload)
    sliced = all_tasks[offset : offset + limit]
    next_offset: int | None = (
        offset + len(sliced) if offset + len(sliced) < len(all_tasks) else None
    )
    return {
        "ref": payload["ref"],
        "version": payload["version"],
        "tasks": sliced,
        "total": len(all_tasks),
        "offset": offset,
        "limit": limit,
        "next_offset": next_offset,
        "withheld": payload["withheld"],
    }


def _handle_get_environment_task(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    ref = str(arguments["ref"])
    version = arguments.get("version")
    task_id = str(arguments["task_id"])

    payload = dispatch_public_read(
        "get_environment_task",
        ref=ref,
        version=version,
    )
    _check_tasks_hosting_tier(ref, version, payload)

    all_tasks = _extract_validated_train_tasks(payload)
    for card in all_tasks:
        if card["id"] == task_id:
            return {
                "ref": payload["ref"],
                "version": payload["version"],
                "task": card,
                "withheld": payload["withheld"],
            }

    raise ToolError(
        ToolErrorCode.NOT_FOUND,
        "Task not found.",
    )


def _handle_list_environment_files(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    return hub_files.list_environment_files(
        ref=str(arguments["ref"]),
        version=arguments.get("version"),
        prefix=str(arguments.get("prefix", "")),
        offset=int(arguments.get("offset", 0)),
        limit=int(arguments.get("limit", 100)),
    )


def _handle_read_environment_file(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    return hub_files.read_environment_file(
        ref=str(arguments["ref"]),
        version=arguments.get("version"),
        path=str(arguments["path"]),
    )


def _public_upstream_pin_metadata(
    ref: str,
    version: str | None,
) -> dict[str, Any] | None:
    handle, name = parse_public_ref(ref)
    validated_version = validate_semver(version)
    resolved = public_version_for_ref(
        handle,
        name,
        version=validated_version,
        include_preview=False,
    )
    if resolved is None:
        return None
    pin = (
        EnvHubUpstreamPin.no_workspace_objects.filter(
            deleted=False,
            pointer_version_id=resolved.id,
        )
        .only(
            "tier",
            "state",
            "repo",
            "revision",
            "subpath",
            "source_kind",
            "upstream_license_spdx",
        )
        .first()
    )
    if pin is None:
        pin = (
            EnvHubUpstreamPin.no_workspace_objects.filter(
                deleted=False,
                sealed_version_id=resolved.id,
            )
            .only(
                "tier",
                "state",
                "repo",
                "revision",
                "subpath",
                "source_kind",
                "upstream_license_spdx",
            )
            .first()
        )
    if pin is None:
        return None
    return {
        "tier": int(pin.tier),
        "state": str(pin.state),
        "repo": str(pin.repo),
        "revision": str(pin.revision),
        "subpath": str(pin.subpath),
        "source_kind": str(pin.source_kind),
        "upstream_license_spdx": str(pin.upstream_license_spdx),
    }


def _handle_get_environment_quickstart(
    arguments: Mapping[str, Any],
) -> Mapping[str, Any]:
    ref = str(arguments["ref"])
    version = arguments.get("version")
    trainer = str(arguments.get("trainer", "alk"))

    detail = dispatch_public_read(
        "get_environment_quickstart",
        ref=ref,
        version=version,
    )
    upstream_pin = _public_upstream_pin_metadata(ref, version)
    return build_quickstart(detail, trainer=trainer, upstream_pin=upstream_pin)


TOOLS: Final[tuple[McpTool, ...]] = (
    McpTool(
        name="search_environments",
        description=(
            "Search and filter publicly listed RL environments in the Future AGI "
            "Environment Hub catalog."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "q": {
                    "type": "string",
                    "maxLength": MAX_SEARCH_QUERY_CHARS,
                    "description": "Free-text search query across name, title, summary, handle, domain, and runtime.",
                },
                "domain": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Filter by environment domain (case-insensitive).",
                },
                "modality": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Filter by modality (e.g. text, tools, audio).",
                },
                "source": {
                    "type": "string",
                    "enum": list(Publisher.Tier.values),
                    "description": "Filter by publisher tier.",
                },
                "license": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Filter by SPDX identifier or bucket (commercial_safe, share_alike, byo_only).",
                },
                "certified": {
                    "type": "boolean",
                    "description": "Filter by certification status.",
                },
                "sort": {
                    "type": "string",
                    "enum": [mode.value for mode in PublicEnvironmentSort],
                    "description": "Catalog sort order.",
                },
                "page": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "1-based page number.",
                },
                "page_size": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_PAGE_SIZE,
                    "description": f"Results per page (1..{MAX_PAGE_SIZE}).",
                },
            },
        },
        handler=_handle_search_environments,
        annotations=MCP_READONLY_ANNOTATIONS,
    ),
    McpTool(
        name="get_environment",
        description=(
            "Fetch full public metadata, versions, licenses, digests, fork graph, "
            "and published evaluation cards for an Environment Hub entry."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["ref"],
            "properties": {
                "ref": _ref_property(),
                "version": _version_property(),
            },
        },
        handler=_handle_get_environment,
        annotations=MCP_READONLY_ANNOTATIONS,
    ),
    McpTool(
        name="list_environment_tasks",
        description=(
            "List train-split public TaskCards and the withheld-split summary for "
            "a hosted Environment Hub entry."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["ref"],
            "properties": {
                "ref": _ref_property(),
                "version": _version_property(),
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Zero-based pagination offset.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TASK_LIST_LIMIT,
                    "default": MAX_TASK_LIST_LIMIT,
                    "description": f"Maximum tasks to return (1..{MAX_TASK_LIST_LIMIT}).",
                },
            },
        },
        handler=_handle_list_environment_tasks,
        annotations=MCP_READONLY_ANNOTATIONS,
    ),
    McpTool(
        name="get_environment_task",
        description=(
            "Fetch a single train-split public TaskCard by task_id for a hosted "
            "Environment Hub entry."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["ref", "task_id"],
            "properties": {
                "ref": _ref_property(),
                "version": _version_property(),
                "task_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                    "description": "Train-split task identifier.",
                },
            },
        },
        handler=_handle_get_environment_task,
        annotations=MCP_READONLY_ANNOTATIONS,
    ),
    McpTool(
        name="list_environment_files",
        description=(
            "List public regular files inside a certified, materialized sealed "
            "environment archive."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["ref"],
            "properties": {
                "ref": _ref_property(),
                "version": _version_property(),
                "prefix": {
                    "type": "string",
                    "maxLength": 512,
                    "default": "",
                    "description": "Optional relative path prefix filter.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Zero-based pagination offset.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": hub_files.MAX_FILE_LIST_LIMIT,
                    "default": 100,
                    "description": f"Maximum files to return (1..{hub_files.MAX_FILE_LIST_LIMIT}).",
                },
            },
        },
        handler=_handle_list_environment_files,
        annotations=MCP_READONLY_ANNOTATIONS,
    ),
    McpTool(
        name="read_environment_file",
        description=(
            "Read a single public file (UTF-8 up to 256 KiB, or binary marker) "
            "from a certified, materialized sealed environment archive."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["ref", "path"],
            "properties": {
                "ref": _ref_property(),
                "version": _version_property(),
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 1024,
                    "description": "Relative POSIX path within the sealed environment archive.",
                },
            },
        },
        handler=_handle_read_environment_file,
        annotations=MCP_READONLY_ANNOTATIONS,
    ),
    McpTool(
        name="get_environment_quickstart",
        description=(
            "Generate tier-aware install, pull/fetch/import, and trainer launch "
            "instructions for an Environment Hub entry."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["ref"],
            "properties": {
                "ref": _ref_property(),
                "version": _version_property(),
                "trainer": {
                    "type": "string",
                    "enum": list(SUPPORTED_TRAINERS),
                    "default": "alk",
                    "description": "Target RL trainer or CLI (alk, verl, skyrl, trl).",
                },
            },
        },
        handler=_handle_get_environment_quickstart,
        annotations=MCP_READONLY_ANNOTATIONS,
    ),
)

TOOLS_BY_NAME: Final[Mapping[str, McpTool]] = {tool.name: tool for tool in TOOLS}


@functools.lru_cache(maxsize=16)
def _validator_for_tool(tool_name: str) -> Draft202012Validator:
    tool = TOOLS_BY_NAME[tool_name]
    return Draft202012Validator(dict(tool.input_schema))


def _format_schema_error(exc: ValidationError) -> str:
    path = ".".join(str(part) for part in exc.path)
    if path:
        return f"Invalid argument '{path}': {exc.message}"
    return f"Invalid arguments: {exc.message}"


def to_mcp_tool(tool: McpTool) -> Tool:
    """Convert an internal `McpTool` contract into an `mcp.types.Tool`."""
    return Tool(
        name=tool.name,
        description=tool.description,
        inputSchema=dict(tool.input_schema),
        annotations=ToolAnnotations.model_validate(dict(tool.annotations)),
    )


def list_mcp_tools() -> list[dict[str, Any]]:
    """Serialize all read-only Hub MCP tools for `tools/list`."""
    return [
        to_mcp_tool(tool).model_dump(by_alias=True, exclude_none=True)
        for tool in TOOLS
    ]


def format_tool_success(data: Mapping[str, Any]) -> CallToolResult:
    """Wrap a successful tool payload in `CallToolResult` with structuredContent + JSON mirror."""
    payload = _json_safe(dict(data))
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(payload, ensure_ascii=False),
            )
        ],
        structuredContent=payload,
        isError=False,
    )


def format_tool_error(exc: ToolError) -> CallToolResult:
    """Wrap a domain-level `ToolError` in `CallToolResult(isError=True)`."""
    payload: dict[str, Any] = {
        "error": {
            "code": exc.code.value,
            "message": exc.message[:2000],
            "details": _json_safe(dict(exc.details)),
        }
    }
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(payload, ensure_ascii=False),
            )
        ],
        structuredContent=payload,
        isError=True,
    )


def execute_tool_call(name: str, arguments: Any) -> CallToolResult:
    """Validate and execute a single read-only Hub MCP tool call.

    Raises `InvalidParamsError` (mapped to JSON-RPC `-32602`) for unknown tools,
    non-object arguments, unknown keys, or invalid argument types/bounds.
    Domain errors (`ToolError`) are returned as `CallToolResult(isError=True)`.
    """
    if not isinstance(name, str) or name not in TOOLS_BY_NAME:
        raise InvalidParamsError(f"Unknown tool: {name!r}")

    if arguments is None:
        normalized_args: dict[str, Any] = {}
    elif isinstance(arguments, Mapping):
        normalized_args = dict(arguments)
    else:
        raise InvalidParamsError("Tool arguments must be a JSON object.")

    validator = _validator_for_tool(name)
    errors = sorted(
        validator.iter_errors(normalized_args),
        key=lambda err: list(err.path),
    )
    if errors:
        raise InvalidParamsError(_format_schema_error(errors[0]))

    tool = TOOLS_BY_NAME[name]
    try:
        result_data = tool.handler(normalized_args)
    except ToolError as exc:
        return format_tool_error(exc)
    return format_tool_success(result_data)

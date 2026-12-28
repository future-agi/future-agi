"""Wave 0 shared contracts for the Read-Only Env Hub MCP Server."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Final

__all__ = [
    "MCP_MAX_BODY_BYTES",
    "MCP_MAX_FILE_BYTES",
    "MCP_PROTOCOL_SERVER_NAME",
    "MCP_READONLY_ANNOTATIONS",
    "McpTool",
    "TOOLS",
    "ToolError",
    "ToolErrorCode",
]

MCP_PROTOCOL_SERVER_NAME: Final[str] = "futureagi-env-hub"
MCP_MAX_BODY_BYTES: Final[int] = 64 * 1024
MCP_MAX_FILE_BYTES: Final[int] = 256 * 1024

MCP_READONLY_ANNOTATIONS: Final[Mapping[str, Any]] = MappingProxyType(
    {
        "readOnlyHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    }
)


class ToolErrorCode(str, Enum):
    NOT_FOUND = "NOT_FOUND"
    ENV_UNAVAILABLE = "ENV_UNAVAILABLE"
    NOT_CERTIFIED = "NOT_CERTIFIED"
    BYO_ONLY = "BYO_ONLY"
    NOT_MATERIALIZED = "NOT_MATERIALIZED"
    FILE_NOT_PUBLIC = "FILE_NOT_PUBLIC"
    TOO_LARGE = "TOO_LARGE"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ToolError(Exception):
    """Domain-level MCP tool error surfaced as CallToolResult(isError=True)."""

    def __init__(
        self,
        code: ToolErrorCode,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details) if details else {}


@dataclass(frozen=True)
class McpTool:
    name: str
    description: str
    input_schema: Mapping[str, Any]
    handler: Callable[[Mapping[str, Any]], Mapping[str, Any]]
    annotations: Mapping[str, Any] = field(
        default_factory=lambda: MCP_READONLY_ANNOTATIONS
    )


TOOLS: tuple[McpTool, ...] = ()

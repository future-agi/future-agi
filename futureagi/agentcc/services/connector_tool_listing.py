"""Live tool listing for catalog connectors through the gateway probe admin route."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from agentcc.services.gateway_admin import mcp_probe
from agentcc.services.gateway_client import GatewayClientError

MAX_TOOLS = 250
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
_MUTATING_NAME_HINTS = (
    "create",
    "delete",
    "remove",
    "update",
    "write",
    "send",
    "post",
    "put",
    "patch",
    "drop",
    "destroy",
    "revoke",
    "archive",
    "publish",
    "execute",
    "run",
)


@dataclass(frozen=True)
class ToolListing:
    """Normalized tool listing returned by an upstream MCP server probe."""

    names: tuple[str, ...]
    read_only_names: tuple[str, ...]
    truncated: bool = False


class ToolListingError(Exception):
    """Raised when the gateway probe cannot list tools for a connector."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def list_tools(
    org_id: str,
    *,
    url: str,
    transport: str | None = None,
    auth: dict[str, str] | None = None,
    catalog_ref: str | None = None,
    part_values: dict[str, str] | None = None,
) -> ToolListing:
    """Probe ``url`` via the gateway admin probe endpoint and classify returned tools."""
    try:
        raw = mcp_probe.probe(
            org_id,
            url,
            transport=transport,
            auth=auth,
            catalog_ref=catalog_ref,
            part_values=part_values,
        )
    except GatewayClientError as exc:
        raise ToolListingError(
            "connector_tool_listing_failed",
            "Could not list tools from the upstream MCP server.",
        ) from exc
    return parse_probe_tools(raw)


def parse_probe_tools(raw: Mapping[str, object]) -> ToolListing:
    """Extract validated tool names and conservative read-only subset from probe output."""
    items = raw.get("tools")
    if not isinstance(items, list):
        return ToolListing(names=(), read_only_names=(), truncated=False)
    names: list[str] = []
    read_only: list[str] = []
    seen: set[str] = set()
    truncated = len(items) > MAX_TOOLS
    for entry in items[:MAX_TOOLS]:
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name):
            continue
        if name in seen:
            continue
        seen.add(name)
        names.append(name)
        if _is_read_only(name, entry):
            read_only.append(name)
    return ToolListing(
        names=tuple(names),
        read_only_names=tuple(read_only),
        truncated=truncated,
    )


def _is_read_only(name: str, entry: Mapping[str, object]) -> bool:
    annotations = entry.get("annotations")
    if isinstance(annotations, Mapping):
        if annotations.get("destructiveHint") is True:
            return False
        if annotations.get("readOnlyHint") is True:
            return True
    lowered = name.lower()
    return not any(token in lowered for token in _MUTATING_NAME_HINTS)

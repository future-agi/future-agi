"""Extension-point registry for gateway ``kind=mcp_call`` usage ingestion.

``AppConfig.ready()`` imports this during ``django.setup()``, so it imports
nothing from the application. In OSS builds without ``ee/``, the default
null port returns ``0`` without raising or dropping records as unknown logs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True)
class MCPCallUsageRecord:
    """Validated, tenant-resolved gateway ``kind=mcp_call`` usage event."""

    organization_id: UUID
    idempotency_key: str
    connector_class: str
    calls: int
    upstream_usd: Decimal
    occurred_at: datetime
    tool_call_id: str = ""
    request_id: str = ""
    server_id: str = ""
    tool: str = ""
    outcome: str = ""
    upstream_cost_micros: int = 0
    billed_cost_micros: int = 0
    markup_bps: int = 0


class MCPUsageIngestPort(Protocol):
    """Port implemented by EE Billing V2 to ingest validated MCP call usage."""

    def ingest_mcp_call_usage(self, records: Sequence[MCPCallUsageRecord]) -> int:
        """Persist validated MCP usage records idempotently; return accepted count."""
        ...


class NullMCPUsageIngestPort:
    """OSS no-op port used when enterprise billing is absent."""

    def ingest_mcp_call_usage(self, records: Sequence[MCPCallUsageRecord]) -> int:
        """Accept zero records when enterprise billing is not installed."""
        del records
        return 0


_PORT_STATE: dict[str, MCPUsageIngestPort] = {"port": NullMCPUsageIngestPort()}


def register_mcp_usage_ingest_port(port: MCPUsageIngestPort) -> None:
    """Register the deployment-specific MCP usage ingestion port."""
    _PORT_STATE["port"] = port


def get_mcp_usage_ingest_port() -> MCPUsageIngestPort:
    """Return the active MCP usage ingestion port."""
    return _PORT_STATE["port"]

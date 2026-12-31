"""Runtime surface capability readback from the gateway GET /-/config payload."""

from __future__ import annotations

import os
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_VALID_PROFILES = frozenset({"hosted", "self-hosted"})

# The gateway's own MCP switches, by the name the MCP status gives each.
_MCP_FEATURES = (
    "catalog",
    "virtual_servers",
    "upstream_oauth",
    "client_oauth",
    "k2_apps",
)


def hosted_profile_from_env() -> bool:
    """Return True when the backend process explicitly runs the hosted profile."""
    return os.getenv("AGENTCC_DEPLOYMENT_PROFILE", "").strip().lower() == "hosted"


def extract_gateway_surface_capabilities(gw_cfg: Any) -> dict[str, Any]:
    """Extract deployment profile and effective MCP/tools/triggers flags from GET /-/config."""
    if not isinstance(gw_cfg, dict):
        return {}
    caps: dict[str, Any] = {}
    profile = gw_cfg.get("deployment_profile")
    if isinstance(profile, str) and profile in _VALID_PROFILES:
        caps["deployment_profile"] = profile
    server = gw_cfg.get("server")
    if isinstance(server, dict):
        for field in ("max_request_timeout_ms", "default_request_timeout_ms"):
            value = server.get(field)
            if type(value) is int and value > 0:
                caps[field] = value
    for block_key, field_key in (
        ("mcp", "mcp_enabled"),
        ("tools", "tools_enabled"),
        ("triggers", "triggers_enabled"),
    ):
        block = gw_cfg.get(block_key)
        if isinstance(block, dict) and isinstance(block.get("enabled"), bool):
            caps[field_key] = block["enabled"]
    mcp = gw_cfg.get("mcp")
    if isinstance(mcp, dict) and isinstance(mcp.get("client_oauth_enabled"), bool):
        caps["client_oauth"] = mcp["client_oauth_enabled"]
    return caps


def _mcp_features_off(gw_cfg: Any) -> list[str]:
    """The MCP switches the gateway reports off; one it does not report (an
    older gateway) is not listed."""
    mcp = gw_cfg.get("mcp") if isinstance(gw_cfg, dict) else None
    return [
        name
        for name in _MCP_FEATURES
        if isinstance(mcp, dict) and mcp.get(f"{name}_enabled") is False
    ]


def probe_gateway_runtime_capabilities(client=None) -> dict[str, Any]:
    """Read runtime capabilities from GET /-/config without leaking operator servers.

    When hosted is set in the environment and the gateway config probe cannot be
    completed, fail closed by reporting ``deployment_profile="hosted"`` so hosted
    surfaces remain gated off. When the probe itself raises, record
    ``reason="gateway_unreachable"`` so hosted-unknown consoles still stay closed.
    Never raises.
    """
    gw_cfg = None
    probe_failed = False
    try:
        if client is None:
            from agentcc.services.gateway_client import get_gateway_client

            client = get_gateway_client()
        gw_cfg = client.get_config()
    except Exception as exc:  # noqa: BLE001 - external gateway status boundary fails safe
        probe_failed = True
        logger.debug("gateway_runtime_probe_failed", error_type=type(exc).__name__)
    caps = extract_gateway_surface_capabilities(gw_cfg)
    if features_off := _mcp_features_off(gw_cfg):
        caps["mcp_features_off"] = features_off
    if hosted_profile_from_env():
        caps.setdefault("deployment_profile", "hosted")
    if probe_failed:
        caps["reason"] = "gateway_unreachable"
    return caps

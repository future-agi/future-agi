"""Anonymous rate throttle for the Read-Only Environment Hub MCP endpoint."""

from __future__ import annotations

from omega_hub.throttles import HubAnonReadThrottle

__all__ = ["HubMcpAnonThrottle"]


class HubMcpAnonThrottle(HubAnonReadThrottle):
    """Per-IP salted-hash anonymous throttle for the public Env Hub MCP endpoint.

    Inherits trusted client IP extraction and salted-hash key generation from
    `HubAnonReadThrottle`. Rate is defined on the class so OSS `settings.py`
    needs no edits and zero `ee` imports are required.
    """

    scope = "omega_hub_mcp_anon"
    rate = "120/min"

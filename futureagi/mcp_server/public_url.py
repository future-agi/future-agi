"""Public address shared by MCP discovery, transport and client setup."""

import os

from django.conf import settings


def mcp_base_url() -> str:
    override = os.environ.get("MCP_SERVER_BASE_URL", "").strip()
    return (override or settings.BASE_URL).rstrip("/")

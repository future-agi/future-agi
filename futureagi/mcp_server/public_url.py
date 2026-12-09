"""Public address shared by MCP discovery, transport and client setup."""

import os

from django.conf import settings

from tracer.utils.sdk_urls import sdk_api_url


def mcp_public_url() -> str:
    """The MCP server's public base URL, without the ``/mcp`` suffix.

    The one source for the URL the Settings page shows, OAuth discovery
    metadata and the transport's host allowlist. In order: the
    ``MCP_SERVER_BASE_URL`` environment variable; else the ``MCP_SERVER_HOST``
    setting, used as written; else the API's public URL (``FI_API_PUBLIC_URL``
    off Future AGI Cloud, ``BASE_URL`` on it).
    """
    override = os.environ.get("MCP_SERVER_BASE_URL", "").strip()
    if override:
        return override.rstrip("/")
    url: str = getattr(settings, "MCP_SERVER_HOST", None) or sdk_api_url()
    return url

"""Public address shared by MCP discovery, transport and client setup."""

import os
from urllib.parse import urlsplit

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
    configured_host = getattr(settings, "MCP_SERVER_HOST", None)
    if isinstance(configured_host, str):
        configured_host = configured_host.strip()
        if configured_host:
            return configured_host.rstrip("/")
    url: str = sdk_api_url()
    return url


def absolute_mcp_public_url() -> str | None:
    """The MCP public URL when it is an absolute ``http(s)://host`` address.

    OAuth discovery and its challenge need one. A relative or empty address,
    such as ``/api`` when the UI and the API share one origin, leaves MCP OAuth
    unconfigured; it is never filled in from a request.
    """
    url = mcp_public_url()
    parts = urlsplit(url)
    if parts.scheme in {"http", "https"} and parts.hostname:
        return url
    return None

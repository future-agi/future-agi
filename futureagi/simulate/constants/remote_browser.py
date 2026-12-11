"""Remote cloud browser provider constants and egress domain helpers."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from django.db import models

from tfc.utils.ssrf_guard import METADATA_HOSTNAMES, IPClass, classify_ip

HARD_SESSION_CEILING_S = 1800

_FORBIDDEN_ENDPOINT_HOSTS = frozenset(
    {"localhost", "127.0.0.1", "::1", "metadata.azure.internal"}
)
_INTERNAL_ENDPOINT_SUFFIXES = (
    ".internal",
    ".local",
    ".localhost",
    ".home.arpa",
    ".intranet",
    ".corp",
    ".lan",
)
_PUBLIC_HOST_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$",
    re.ASCII,
)
_NUMBER_LABEL_RE = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)$", re.IGNORECASE | re.ASCII)


class RemoteBrowserProvider(models.TextChoices):
    BROWSERBASE = "browserbase", "Browserbase"
    STEEL = "steel", "Steel"
    ANCHOR = "anchor", "Anchor"
    REMOTE_CDP = "remote_cdp", "Remote CDP"


class BrowserEgressPolicy(models.TextChoices):
    STRICT = "strict", "Strict"
    TOP_LEVEL_AND_SUBRESOURCES = (
        "top_level_and_subresources",
        "Top-level and subresources",
    )
    OPEN_READ_ONLY = "open_read_only", "Open read-only"


PROVIDER_EGRESS_DOMAINS: dict[str, frozenset[str]] = {
    RemoteBrowserProvider.BROWSERBASE: frozenset(
        {"api.browserbase.com", "connect.browserbase.com"}
    ),
    RemoteBrowserProvider.STEEL: frozenset({"api.steel.dev", "connect.steel.dev"}),
    RemoteBrowserProvider.ANCHOR: frozenset(
        {"api.anchorbrowser.io", "connect.anchorbrowser.io"}
    ),
    RemoteBrowserProvider.REMOTE_CDP: frozenset(),
}


def validate_remote_browser_endpoint(endpoint: Any) -> tuple[str | None, str | None]:
    """Validate a remote browser ``endpoint`` URL and return ``(host, error)``.

    Enforces ``https://`` or ``wss://``, no userinfo, valid port, and public host/IP
    only (blocks loopback, RFC1918, link-local/metadata, and obfuscated numeric IPs).
    """
    if not isinstance(endpoint, str) or not endpoint.strip():
        return None, "endpoint must be a non-empty https:// or wss:// URL"
    cleaned = endpoint.strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        return None, "endpoint must not contain whitespace or control characters"

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "wss"):
        return None, "endpoint must use https:// or wss://"
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        return None, "endpoint must not include username or password credentials"
    try:
        port = parsed.port
    except ValueError:
        return None, "endpoint has an invalid port"
    if port is not None and not (1 <= port <= 65535):
        return None, "endpoint port must be between 1 and 65535"

    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None, "endpoint must include a host"

    stripped_ip = host.strip("[]")
    try:
        ip_obj = ipaddress.ip_address(stripped_ip)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if classify_ip(ip_obj) is not IPClass.PUBLIC:
            return (
                None,
                "endpoint must not target a private, loopback, or link-local address",
            )
        return stripped_ip, None

    if (
        host in _FORBIDDEN_ENDPOINT_HOSTS
        or host in METADATA_HOSTNAMES
        or "." not in host
        or any(host.endswith(suffix) for suffix in _INTERNAL_ENDPOINT_SUFFIXES)
    ):
        return None, "endpoint must not target a private, loopback, or internal host"

    last_label = host.rsplit(".", 1)[-1]
    if _NUMBER_LABEL_RE.fullmatch(last_label) is not None:
        return None, "endpoint must not target a numeric or obfuscated IP literal"

    if len(host) > 253 or _PUBLIC_HOST_RE.fullmatch(host) is None:
        return None, "endpoint must specify a valid public hostname"

    return host, None


def remote_browser_egress_domains(
    metadata: Mapping[str, Any] | None,
) -> frozenset[str]:
    """Return provider API/WSS hostnames required in sandbox egress."""
    if not isinstance(metadata, Mapping):
        return frozenset()
    raw = metadata.get("remote_browser")
    if not isinstance(raw, Mapping):
        return frozenset()
    raw_provider = raw.get("provider")
    if not isinstance(raw_provider, str):
        return frozenset()
    provider = raw_provider.strip().lower()
    if provider not in RemoteBrowserProvider.values:
        return frozenset()

    raw_endpoint = raw.get("endpoint")
    has_endpoint = raw_endpoint is not None and raw_endpoint != ""
    endpoint_host: str | None = None
    if has_endpoint:
        endpoint_host, err = validate_remote_browser_endpoint(raw_endpoint)
        if err is not None:
            endpoint_host = None

    if provider == RemoteBrowserProvider.STEEL and has_endpoint:
        return frozenset({endpoint_host}) if endpoint_host else frozenset()
    if provider == RemoteBrowserProvider.REMOTE_CDP:
        return frozenset({endpoint_host}) if endpoint_host else frozenset()

    domains = set(PROVIDER_EGRESS_DOMAINS.get(provider, frozenset()))
    if endpoint_host:
        domains.add(endpoint_host)
    return frozenset(domains)

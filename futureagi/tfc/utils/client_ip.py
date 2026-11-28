"""Resolve the client address of a request through configured proxies.

``AUTH_TRUSTED_PROXY_CIDRS`` lists the addresses (CIDRs, comma-separated) of
the reverse proxies in front of the API, plus every proxy that appends to
X-Forwarded-For on the way.

- Set: the client address comes from X-Forwarded-For only on connections from
  those proxies. The header is walked from the right through listed addresses,
  and the first unlisted entry is the client. Any other connection is keyed on
  its own address.
- Unset or empty: resolution is unchanged. The first valid X-Forwarded-For
  entry is used, otherwise REMOTE_ADDR.
"""

import ipaddress
import os
from functools import lru_cache

from django.conf import settings

SETTING_NAME = "AUTH_TRUSTED_PROXY_CIDRS"

# Private IPv4 ranges treated as non-routable by get_client_ip.
_PRIVATE_IPV4_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

# Entries of X-Forwarded-For walked from the right: more than any real chain
# of proxies in front of the API.
_MAX_FORWARDED_HOPS = 20

_IPV4_MAPPED_NETWORK = ipaddress.IPv6Network("::ffff:0:0/96")


def _parse_client_ip(value):
    """
    Return ``(host, address)`` for an address-like header value, or None.

    Accepts a bare IPv4/IPv6 address, ``[ipv6]`` or ``[ipv6]:port``, and
    ``ipv4:port``. ``host`` is the address text as sent (without brackets
    or port), so valid values keep the exact string used before.
    """
    if not isinstance(value, str):
        return None
    host = value.strip()
    candidates = [host]
    if host.startswith("["):
        closing = host.find("]")
        if closing != -1:
            candidates.append(host[1:closing])
    elif host.count(":") == 1:
        candidates.append(host.split(":", 1)[0])
    for candidate in candidates:
        try:
            return candidate, ipaddress.ip_address(candidate)
        except ValueError:
            continue
    return None


def _is_routable(address):
    # Only the private IPv4 ranges count as non-routable.
    return not (
        address.version == 4
        and any(address in network for network in _PRIVATE_IPV4_NETWORKS)
    )


def _forwarded_first_client_ip(request):
    """The resolution used while no proxy is configured."""
    parsed = None

    # Try to get IP from X-Forwarded-For header first
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        # X-Forwarded-For header can contain multiple IPs
        # First IP is the client's, followed by proxy IPs
        for entry in x_forwarded_for.split(","):
            parsed = _parse_client_ip(entry)
            if parsed is not None:
                break

    if parsed is None:
        # If no usable X-Forwarded-For entry, use REMOTE_ADDR
        remote_addr = request.META.get("REMOTE_ADDR")
        parsed = _parse_client_ip(remote_addr)
        if parsed is None:
            return remote_addr or "unknown", False

    ip, address = parsed
    return ip, _is_routable(address)


def _address(value):
    result = ipaddress.ip_address(str(value).strip())
    if getattr(result, "scope_id", None):
        raise ValueError("Scoped addresses are not HTTP client identifiers")
    # Dual-stack servers can report IPv4 peers as IPv4-mapped IPv6. Use one
    # canonical identity so both proxy trust and rate-limit buckets agree.
    return getattr(result, "ipv4_mapped", None) or result


@lru_cache(maxsize=32)
def _trusted_networks(values):
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for value in values:
        if not value.strip():
            continue
        network = ipaddress.ip_network(value.strip(), strict=False)
        if network.version == 6 and network.overlaps(_IPV4_MAPPED_NETWORK):
            if network.prefixlen >= 96:
                # Normalize exactly the configured mapped range, just as
                # _address normalizes peers (e.g. /128 -> /32, /120 -> /24).
                network = ipaddress.IPv4Network(
                    (network.network_address.ipv4_mapped, network.prefixlen - 96)
                )
            else:
                # A containing IPv6 range includes every mapped IPv4 address.
                # Keep its native IPv6 boundary and normalize only that mapped
                # intersection; unrelated native IPv6 addresses stay untrusted.
                networks.append(ipaddress.IPv4Network("0.0.0.0/0"))
        networks.append(network)
    return tuple(networks)


def _configured_value():
    configured = getattr(settings, SETTING_NAME, None)
    if configured is None:
        configured = os.getenv(SETTING_NAME, "")
    return configured


def trusted_proxies_configured():
    """Whether AUTH_TRUSTED_PROXY_CIDRS names at least one entry.

    A value that does not parse still counts as configured: its connections
    are then keyed on their own address, never on the header.
    """
    configured = _configured_value()
    if isinstance(configured, str):
        return bool(configured.replace(",", "").strip())
    if isinstance(configured, (list, tuple)):
        return any(not isinstance(v, str) or v.strip() for v in configured)
    return bool(configured)


def trusted_proxy_networks():
    """The parsed AUTH_TRUSTED_PROXY_CIDRS, or () when unset or unparseable."""
    configured = _configured_value()
    values = configured.split(",") if isinstance(configured, str) else configured
    try:
        return _trusted_networks(tuple(values))
    except (TypeError, ValueError, AttributeError):
        return ()


def _trusted_client_address(request):
    try:
        peer = _address(request.META.get("REMOTE_ADDR", ""))
    except ValueError:
        return None
    trusted = trusted_proxy_networks()

    def is_trusted(address):
        return any(address.version == net.version and address in net for net in trusted)

    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded and is_trusted(peer):
        try:
            # The proxies' entries are at the right of the header, so walk only
            # the rightmost entries. Entries added on the left (more entries,
            # a longer header) stay left of the client's own entry, where the
            # walk stops, and never make it fall back to the proxy itself.
            parts = forwarded.rsplit(",", _MAX_FORWARDED_HOPS)[-_MAX_FORWARDED_HOPS:]
            for value in reversed(parts):
                if not is_trusted(peer):
                    break
                # Entries left of the first unlisted hop were not written by a
                # configured proxy (even when malformed).
                peer = _address(value)
        except ValueError:
            # A malformed chain cannot replace the connection's known peer.
            peer = _address(request.META["REMOTE_ADDR"])
    return peer


def get_client_ip(request):
    """
    Get client IP address from request object.
    Returns tuple of (ip_address, is_routable).

    With AUTH_TRUSTED_PROXY_CIDRS set, X-Forwarded-For is read only through
    the listed proxies (see the module docstring). Without it, the first
    valid X-Forwarded-For entry is used, as before. Malformed values never
    raise.
    """
    if not trusted_proxies_configured():
        return _forwarded_first_client_ip(request)
    address = _trusted_client_address(request)
    if address is None:
        return "unknown", False
    return str(address), _is_routable(address)


def check_trusted_proxy_setting(cloud_deployment, logger):
    """Log, once at startup, a hosted deployment without proxy configuration.

    Returns True when the configuration is usable. It never raises: the
    process starts either way.
    """
    from tfc.ee_loader import is_cloud_env

    if trusted_proxies_configured():
        if not trusted_proxy_networks():
            logger.error(
                "trusted_proxy_setting_unparseable",
                setting=SETTING_NAME,
                detail="no proxy is trusted; every connection is keyed on its own address",
            )
            return False
        return True
    if is_cloud_env(cloud_deployment):
        logger.error(
            "trusted_proxy_setting_missing",
            setting=SETTING_NAME,
            detail="set it to the load balancer ranges for this region",
        )
        return False
    return True

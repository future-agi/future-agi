"""Resolve the client address and proxy trust of a request through configured proxies.

``AUTH_TRUSTED_PROXY_CIDRS`` lists the addresses (CIDRs, comma-separated) of
the reverse proxies in front of the API, plus every proxy that appends to
X-Forwarded-For on the way.

- Set: the client address comes from X-Forwarded-For only on connections from
  those proxies. The header is walked from the right through listed addresses,
  and the first unlisted entry is the client. Any other connection is keyed on
  its own address. ``AUTH_TRUSTED_PROXY_CIDRS`` also governs
  ``X-Forwarded-Proto`` trust: listed proxies must overwrite
  ``X-Forwarded-Proto``, and on connections from a listed peer the rightmost
  non-empty ``X-Forwarded-Proto`` value ``https`` upgrades the HTTP ASGI scope
  scheme to ``https``.
- Unset or empty: no proxy is listed, so X-Forwarded-For and
  X-Forwarded-Proto are ignored and every request is keyed on the address of
  its connection (REMOTE_ADDR).
"""

import contextvars
import ipaddress
import os
import re
import threading
import time
from functools import lru_cache

import structlog
from django.conf import settings

SETTING_NAME = "AUTH_TRUSTED_PROXY_CIDRS"
_logger = structlog.get_logger(__name__)
_UNPARSEABLE_LOGGED = threading.Event()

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

logger = structlog.get_logger("tfc.client_ip")

# Per-process summary of resolved addresses, logged once a window. Counts are
# resolver calls, not requests: one request calls the resolver several times.
# Addresses are counted in memory only and never logged.
_SUMMARY_WINDOW = 300.0
_SUMMARY_MAX_DISTINCT = 4096
# Resolver calls a window needs before its summary can be a warning. One
# request calls the resolver about four to five times, so 1000 calls is roughly
# 200 requests: low-traffic installs reached from a few addresses stay at info.
_CONCENTRATED_MIN_CALLS = 1000
# A window at the floor warns when any of these holds: at most this many
# distinct results, one result with at least _CONCENTRATED_SHARE of the calls,
# or proxy results (see _record_resolution) with at least that share.
_CONCENTRATED_MAX_DISTINCT = 3
_CONCENTRATED_SHARE = 0.8
_summary_lock = threading.Lock()
_monotonic = time.monotonic


def _new_window(start=None):
    return {"start": start, "counts": {}, "calls": 0, "proxy": 0, "at_cap": False}


_window = _new_window()


def _is_routable(address):
    # Only the private IPv4 ranges count as non-routable.
    return not (
        address.version == 4
        and any(address in network for network in _PRIVATE_IPV4_NETWORKS)
    )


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


def _has_raw_trusted_proxy_value():
    configured = _configured_value()
    if isinstance(configured, str):
        return bool(configured.strip())
    if isinstance(configured, (list, tuple)):
        return any(not isinstance(v, str) or v.strip() for v in configured)
    return bool(configured)


def trusted_proxies_configured():
    """Whether AUTH_TRUSTED_PROXY_CIDRS parses to at least one usable proxy network.

    An unparseable non-empty value logs once and is treated as unset so
    callers do not mistake a broken setting for a configured proxy tier.
    """
    if not _has_raw_trusted_proxy_value():
        return False
    networks = trusted_proxy_networks()
    usable = [
        network
        for network in networks
        if not (
            network.prefixlen == network.max_prefixlen
            and network.network_address.is_unspecified
        )
    ]
    if not usable:
        if not _UNPARSEABLE_LOGGED.is_set():
            _UNPARSEABLE_LOGGED.set()
            _logger.warning(
                "trusted_proxy_setting_unparseable_ignored",
                setting=SETTING_NAME,
            )
        return False
    return True


def trusted_proxy_networks():
    """The parsed AUTH_TRUSTED_PROXY_CIDRS, or () when unset or unparseable."""
    configured = _configured_value()
    values = configured.split(",") if isinstance(configured, str) else configured
    try:
        return _trusted_networks(tuple(values))
    except (TypeError, ValueError, AttributeError):
        return ()


_PORT_SUFFIX = re.compile(r"^(?P<host>[0-9.]+):(?P<port>[0-9]{1,5})$")
_BRACKETED = re.compile(r"^\[(?P<host>[0-9A-Fa-f:.]+)\](?::(?P<port>[0-9]{1,5}))?$")


def _forwarded_address(value):
    """One X-Forwarded-For entry as an address.

    Accepts a bare address, ``IPv4:port``, ``[IPv6]`` and ``[IPv6]:port``
    (load balancers that preserve the client port write these). The port must
    be 1-65535; anything else raises ValueError.
    """
    text = str(value).strip()
    match = _BRACKETED.match(text) or (
        _PORT_SUFFIX.match(text) if text.count(":") == 1 else None
    )
    if match is None:
        if text.startswith("[") or text.count(":") == 1:
            raise ValueError("Malformed address with port")
        return _address(text)
    port = match.group("port")
    if port is not None and not 0 < int(port) <= 65535:
        raise ValueError("Port out of range")
    host = match.group("host")
    if text.startswith("[") and ":" not in host:
        raise ValueError("Brackets are only for IPv6 addresses")
    return _address(host)


def is_trusted_proxy_peer(peer_addr) -> bool:
    """Whether ``peer_addr`` belongs to a configured AUTH_TRUSTED_PROXY_CIDRS network.

    Used by proxy-aware middleware (including ASGI ``X-Forwarded-Proto`` scheme
    handling, where listed proxies must overwrite ``X-Forwarded-Proto`` and the
    rightmost value ``https`` from a listed peer upgrades the request scheme).
    """
    if not peer_addr:
        return False
    try:
        peer = _address(peer_addr)
    except ValueError:
        return False
    trusted = trusted_proxy_networks()
    return any(peer.version == net.version and peer in net for net in trusted)


def _record_resolution(address, is_proxy):
    """Count one resolution; log the summary of a window that has ended.

    ``is_proxy`` marks a result that is likely a proxy missing from the list:
    the connection's own address when that peer is unlisted yet sent
    X-Forwarded-For, or a loopback or listed address. Private client addresses
    read through a listed proxy do not count. The summary is a warning only
    from _CONCENTRATED_MIN_CALLS calls and when the results collapse onto a few
    addresses, onto one address, or onto proxy addresses (a pool of any size).
    """
    global _window
    now = _monotonic()
    ended = None
    with _summary_lock:
        if _window["start"] is None:
            _window["start"] = now
        elif now - _window["start"] >= _SUMMARY_WINDOW:
            ended, _window = _window, _new_window(now)
        counts = _window["counts"]
        _window["calls"] += 1
        _window["proxy"] += is_proxy
        if address in counts or len(counts) < _SUMMARY_MAX_DISTINCT:
            counts[address] = counts.get(address, 0) + 1
        else:
            _window["at_cap"] = True
    if ended is None:
        return
    calls, counts = ended["calls"], ended["counts"]
    fields = {
        "calls": calls,
        "distinct": len(counts),
        "distinct_at_cap": ended["at_cap"],
        "top_share": round(max(counts.values(), default=0) / calls, 2),
        "proxy_share": round(ended["proxy"] / calls, 2),
    }
    concentrated = (
        fields["distinct"] <= _CONCENTRATED_MAX_DISTINCT
        or fields["top_share"] >= _CONCENTRATED_SHARE
        or fields["proxy_share"] >= _CONCENTRATED_SHARE
    )
    log, event = logger.info, "client_ip_resolution_summary"
    if calls >= _CONCENTRATED_MIN_CALLS and concentrated:
        log, event = logger.warning, "client_ip_resolution_concentrated"
    # Run in an empty context so request-bound fields (ip, user_email, ...)
    # are not merged into a per-process summary.
    contextvars.Context().run(log, event, **fields)


def _trusted_client_address(request):
    try:
        remote = peer = _address(request.META.get("REMOTE_ADDR", ""))
    except ValueError:
        return None
    trusted = trusted_proxy_networks()
    if not trusted:
        return peer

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
                peer = _forwarded_address(value)
        except ValueError:
            # A malformed chain cannot replace the connection's known peer.
            peer = remote
    if forwarded.strip():
        # An unlisted peer that sends X-Forwarded-For is keyed on its own
        # address: it is likely a proxy missing from the list.
        unlisted_peer = not is_trusted(remote)
        is_proxy = unlisted_peer or peer.is_loopback or is_trusted(peer)
        _record_resolution(peer, is_proxy)
    return peer


def get_auth_peer(request):
    """Admission trusts forwarded hops only behind configured proxies.

    IPv6 addresses are aggregated to their /64 network prefix so rotating
    interface identifiers within one allocation share the same peer key.
    """
    address = _trusted_client_address(request)
    if address is None:
        return "unknown"
    if address.version == 6:
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


def get_client_ip(request):
    """
    Get client IP address from request object.
    Returns tuple of (ip_address, is_routable).

    X-Forwarded-For is read only on connections from the proxies listed in
    AUTH_TRUSTED_PROXY_CIDRS (see the module docstring). With none listed,
    the connection's own address is used. Malformed values never raise.
    """
    address = _trusted_client_address(request)
    if address is None:
        return "unknown", False
    return str(address), _is_routable(address)


def check_trusted_proxy_setting(cloud_deployment, logger):
    """Log, once at startup, a hosted deployment without proxy configuration.

    Returns True when the configuration is usable. It never raises: the
    process starts either way.
    """
    if _has_raw_trusted_proxy_value():
        usable = [
            network
            for network in trusted_proxy_networks()
            if not (
                network.prefixlen == network.max_prefixlen
                and network.network_address.is_unspecified
            )
        ]
        if not usable:
            logger.error(
                "trusted_proxy_setting_unparseable",
                setting=SETTING_NAME,
                detail=(
                    "no usable proxy entry: every connection is keyed on its own "
                    "address; see AUTH_TRUSTED_PROXY_CIDRS in deploy/env-reference.toml"
                ),
            )
            return False
        return True
    if str(cloud_deployment or "").strip():
        logger.error(
            "trusted_proxy_setting_missing",
            setting=SETTING_NAME,
            detail=(
                "see AUTH_TRUSTED_PROXY_CIDRS in deploy/env-reference.toml; "
                "set the per-region values from the deployment configuration"
            ),
        )
        return False
    return True

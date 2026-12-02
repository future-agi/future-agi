"""Checks for guardrail and alerting settings that name a gateway outbound address.

The gateway calls the address in a guardrail check's URL keys and in an
alerting channel's url. For guardrail checks built from organization settings
(agentcc-gateway/cmd/agentcc/main.go:321-363), the gateway in this repository
also replaces a config string written whole as "${NAME}" with its own
environment value (guardrails/external/external.go:246,
guardrails/futureagi/futureagi.go:490). An organization may point a guardrail
check at an https endpoint on a public host, and may not write a string in that
form. The Future AGI check may call only this platform's own hosts.

Every function reads only Django settings, the environment and DNS, and returns
a reason naming the field path, or None. A reason never contains the submitted
value.
"""

import ipaddress
import re
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as LookupTimeout
from socket import SOCK_STREAM, getaddrinfo
from urllib.parse import urlsplit

from django.conf import settings

from agentcc.services.url_safety import (
    METADATA_HOSTNAMES,
    private_provider_urls_allowed,
)
from tfc.utils.ssrf_guard import IPClass, classify_ip

# The Future AGI check's base_url may name only this platform's own hosts:
# its default (futureagi/futureagi.go:71) and BASE_URL's host. On the gateway
# deployed today, an organization's Future AGI check that has no keys of its
# own falls back to the gateway's own keys (FI_API_KEY and FI_SECRET_KEY,
# futureagi/futureagi.go:137-143) and sends them to the base_url host. A
# separate gateway change removes that fallback.
FUTUREAGI_HOSTS = frozenset({"api.futureagi.com"})
# The gateway builds the Future AGI check when provider is "futureagi"
# (futureagi/futureagi.go:481). Django sets that provider on a check stored
# as "futureagi-eval" without one (services/config_push.py
# _RULE_PROVIDER_DEFAULTS).
_FUTUREAGI_PROVIDER = "futureagi"
_FUTUREAGI_CHECK_NAME = "futureagi-eval"

URL_KEYS = frozenset({"url", "base_url", "endpoint", "webhook_url", "api_base"})
SLACK_HOSTS = frozenset({"hooks.slack.com"})
# Last labels a host or cluster resolver answers itself.
_INTERNAL_LABELS = frozenset(
    {"localhost", "internal", "local", "svc", "cluster", "default", "localdomain"}
)
# Bedrock builds its host from region (external/bedrock.go:46); pangea from
# domain (external/pangea.go:48); zscaler from cloud (external/zscaler.go:46).
_HOST_PREFIX_KEYS = {"domain": "ai-guard.", "cloud": "api."}
_REGION = re.compile(r"[a-z0-9-]{1,32}")
_HOST_NAME = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*", re.IGNORECASE)
_TOP_LABEL = re.compile(r"[a-z][a-z0-9-]*")


def platform_hosts():
    """This platform's own https API host (BASE_URL), if it has one."""
    try:
        parts = urlsplit(str(getattr(settings, "BASE_URL", "") or ""))
        port = parts.port
    except ValueError:
        return frozenset()
    if parts.scheme == "https" and parts.hostname and port in (None, 443):
        return frozenset({parts.hostname.rstrip(".")})
    return frozenset()


def _is_address_literal(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        # A numeric last label (192.0.2.1 written as one number) is an
        # address form too.
        return not _TOP_LABEL.fullmatch(host.rsplit(".", 1)[-1])


def _public_name_error(host):
    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host == "localhost.localdomain"
        or host in METADATA_HOSTNAMES
    ):
        return "must use a public host name"
    # A self-hosted install that allows private provider URLs lets the gateway
    # reach its own network names too.
    if private_provider_urls_allowed():
        return None
    if "." not in host or host.rsplit(".", 1)[-1] in _INTERNAL_LABELS:
        return "must use a public host name"
    return None


# Lookups run while a settings update holds its row lock, so each has a bound.
RESOLVE_TIMEOUT_SECONDS = 3
_RESOLVER = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="outbound-settings-dns"
)


def _resolve(host):
    # getaddrinfo is looked up here, at call time, so tests can replace it.
    return _RESOLVER.submit(getaddrinfo, host, 443, type=SOCK_STREAM).result(
        timeout=RESOLVE_TIMEOUT_SECONDS
    )


def _resolved_address_error(host):
    """Reason the addresses ``host`` resolves to here may not be called, or None.

    Every address must be public. With the private provider URL opt-in,
    private and LAN addresses pass as well; loopback, link-local and metadata
    addresses never do.
    """
    try:
        answers = _resolve(host)
    except (OSError, UnicodeError, LookupTimeout):
        return "could not be resolved"
    classes = set()
    for *_, sockaddr in answers:
        try:
            classes.add(classify_ip(sockaddr[0]))
        except ValueError:
            classes.add(IPClass.NEVER)
    if not classes:
        return "could not be resolved"
    if private_provider_urls_allowed():
        if IPClass.NEVER in classes:
            return "must not resolve to a loopback, link-local or metadata address"
        return None
    if classes != {IPClass.PUBLIC}:
        return "must resolve only to public addresses"
    return None


def url_error(value, hosts=None, *, resolve=True):
    """Reason ``value`` may not be an outbound URL, or None.

    The URL must be https with no user information, and its host a DNS name.
    With ``hosts``, the host must be one of them; without, a public name. The
    port must be 443. With ``resolve``, every address the host resolves to
    must be public as well.
    """
    if not isinstance(value, str):
        return "must be an https URL"
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        return "must be an https URL"
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return "must be an https URL"
    host = (parts.hostname or "").rstrip(".")
    if parts.scheme.lower() != "https" or not host:
        return "must be an https URL"
    if "@" in parts.netloc:
        return "must not contain user information"
    if _is_address_literal(host):
        return "must use a host name, not an address"
    if port not in (None, 443):
        return "must not set a port other than 443"
    if hosts is not None:
        if host not in hosts:
            return "must use an allowed host"
    elif reason := _public_name_error(host):
        return reason
    return _resolved_address_error(host) if resolve else None


def _is_env_reference(value):
    # The gateway expands only a whole "${NAME}" string, so text that merely
    # contains "${" (a blocklist word, a pattern) is left alone.
    return isinstance(value, str) and value.startswith("${") and value.endswith("}")


def env_reference_error(value, path):
    """Reason a string anywhere in ``value`` refers to an environment value."""
    if _is_env_reference(value):
        return f"{path} must not be written as '${{NAME}}'"
    if isinstance(value, list):
        for index, item in enumerate(value):
            if reason := env_reference_error(item, f"{path}[{index}]"):
                return reason
    elif isinstance(value, dict):
        for key, item in value.items():
            if _is_env_reference(key):
                return f"{path} must not have a key written as '${{NAME}}'"
            if reason := env_reference_error(item, f"{path}.{key}"):
                return reason
    return None


def _is_futureagi_config(config, names):
    """Whether the gateway may build the Future AGI check from ``config``.

    ``names`` are the stored names of the check that owns ``config``. A config
    with no provider whose check name is not known here counts as one.
    """
    if "provider" in config:
        provider = config["provider"]
        other = isinstance(provider, str) and provider not in ("", _FUTUREAGI_PROVIDER)
        return not other
    return not names or _FUTUREAGI_CHECK_NAME in names


def _guardrail_key_error(value, path, platform, names=()):
    if isinstance(value, list):
        for index, item in enumerate(value):
            # A list entry is stored under its own name.
            own = item.get("name") if isinstance(item, dict) else None
            item_names = (own,) if isinstance(own, str) else ()
            child = f"{path}[{index}]"
            if reason := _guardrail_key_error(item, child, platform, item_names):
                return reason
        return None
    if not isinstance(value, dict):
        return None
    futureagi = _is_futureagi_config(value, names)
    # A map entry is stored under its key. Its own name, when it has one, only
    # adds a name to check; it is never the only one.
    own = value.get("name")
    config_names = names + (own,) if names and isinstance(own, str) else names
    for key, item in value.items():
        child = f"{path}.{key}"
        name = key.lower() if isinstance(key, str) else key
        absent = item is None or item == ""
        if name == "headers" and item not in (None, {}, []):
            return f"{child} is not supported"
        if name in URL_KEYS and not absent:
            if name == "base_url" and futureagi:
                # The platform's hosts are a fixed list, so they are not
                # looked up.
                hosts = FUTUREAGI_HOSTS | platform
                reason = url_error(item, hosts, resolve=False)
            else:
                reason = url_error(item)
            if reason:
                return f"{child} {reason}"
        if name == "region" and not absent:
            if not isinstance(item, str) or not _REGION.fullmatch(item):
                return f"{child} must be a region name"
        if name in _HOST_PREFIX_KEYS and not absent:
            if not isinstance(item, str) or not _HOST_NAME.fullmatch(item):
                return f"{child} must be a host name"
            built = f"https://{_HOST_PREFIX_KEYS[name]}{item}/"
            if reason := url_error(built):
                return f"{child} {reason}"
        if key == "config":
            inner = config_names
        else:
            inner = (key,) if isinstance(key, str) else ()
        if reason := _guardrail_key_error(item, child, platform, inner):
            return reason
    return None


def guardrail_settings_error(value, path="guardrails", check_name=None):
    """Reason guardrail settings or checks may not be saved, or None.

    Pass ``check_name`` when ``value`` is one check stored under that name.
    """
    names = (check_name,) if isinstance(check_name, str) and check_name else ()
    return env_reference_error(value, path) or _guardrail_key_error(
        value, path, platform_hosts(), names
    )


def alerting_settings_error(value, path="alerting"):
    """Reason alerting settings may not be saved, or None."""
    if reason := env_reference_error(value, path):
        return reason
    channels = value.get("channels") if isinstance(value, dict) else None
    if isinstance(channels, dict):
        entries = [(f"{path}.channels.{key}", item) for key, item in channels.items()]
    elif isinstance(channels, list):
        entries = [(f"{path}.channels[{i}]", item) for i, item in enumerate(channels)]
    else:
        entries = []
    for child, channel in entries:
        if not isinstance(channel, dict):
            continue
        # The gateway sends a channel's headers with its call, and keeps them
        # if the call is redirected.
        if channel.get("headers"):
            return f"{child}.headers must not be set"
        if channel.get("url") in (None, ""):
            continue
        url = channel["url"]
        if str(channel.get("type") or "").lower() == "slack":
            reason = url_error(url, SLACK_HOSTS)
        else:
            reason = url_error(url)
        if reason:
            return f"{child}.url {reason}"
    return None

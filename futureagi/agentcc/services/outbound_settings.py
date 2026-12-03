"""Checks for guardrail and alerting settings that name a gateway outbound address.

The gateway calls the address in a guardrail check's URL keys and in an
alerting channel's url. For guardrail checks built from organization settings
(agentcc-gateway/cmd/agentcc/main.go:321-363), the gateway in this repository
also replaces a config string written whole as "${NAME}" with its own
environment value (guardrails/external/external.go:246,
guardrails/futureagi/futureagi.go:490). An organization may point a guardrail
check or an alerting channel at an https endpoint on port 443 or 8443 of a
public host, and may not write a string in that form. Custom headers are
allowed, but no header name or value may be written that way either. The
Future AGI check may call only this platform's own hosts.

Every function reads only Django settings, the environment and DNS, and returns
a reason naming the field path, or None. A reason never contains the submitted
value, nor the name of a header the gateway sends.
"""

import ipaddress
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from socket import SOCK_STREAM, getaddrinfo
from urllib.parse import urlsplit

from django.conf import settings

from agentcc.services.url_safety import (
    METADATA_HOSTNAMES,
    private_provider_urls_allowed,
)
from tfc.utils.ssrf_guard import IPClass, classify_ip, run_before_deadline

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
# The ports an outbound URL may name; None is https's default, 443.
_ALLOWED_PORTS = frozenset({None, 443, 8443})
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
# What these providers' checks use for a key left empty
# (external/presidio.go:36, external/dynamoai.go:60, external/zscaler.go:39;
# getStringConfig in external/external.go treats "" as left out). A saved
# value equal to it changes nothing the gateway does, so it is treated as
# left empty. The Settings UI has saved these values.
_GATEWAY_DEFAULTS = {
    "presidio": {"endpoint": "http://localhost:5001"},
    "dynamoai": {"endpoint": "https://api.dynamofl.com/moderation/analyze"},
    "zscaler": {"cloud": "zscaler.net"},
}
# The provider Django sets on a check stored under one of these names
# without one (services/config_push.py _RULE_PROVIDER_DEFAULTS).
_NAMED_PROVIDERS = {
    "presidio-pii": "presidio",
    "dynamoai-guard": "dynamoai",
    "zscaler-guard": "zscaler",
}
# The gateway's outbound address check refuses the local-use NAT64 prefix
# (RFC 8215) even where private addresses are allowed; classify_ip counts it
# as private.
_NEVER_NETWORKS = (ipaddress.ip_network("64:ff9b:1::/48"),)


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


# Lookups run while a settings update holds its row lock. All the lookups of
# one check of a settings value share this many seconds.
RESOLVE_TIMEOUT_SECONDS = 3
# A lookup keeps its slot until getaddrinfo really returns, so lookups that
# outlive their save cannot queue up; a later save waits for a slot only
# until its own deadline. These are separate from the URL fetch resolvers in
# tfc.utils.ssrf_guard, so slow names here never hold those.
_RESOLVERS = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="outbound-settings-dns"
)
_RESOLVER_SLOTS = threading.BoundedSemaphore(4)


class Lookups:
    """The deadline and the answers that one check of settings shares.

    Pass the same object to every check one save makes, so the save's
    lookups share one deadline and each host is looked up once.
    """

    def __init__(self):
        self.deadline = time.monotonic() + RESOLVE_TIMEOUT_SECONDS
        self.reasons = {}


def _resolve(host, deadline):
    # getaddrinfo and the pool are looked up here, at call time, so tests can
    # replace them.
    return run_before_deadline(
        getaddrinfo,
        (host, 443, 0, SOCK_STREAM),
        deadline,
        _RESOLVERS,
        _RESOLVER_SLOTS,
    )


def _resolved_address_error(host, lookups=None):
    """Reason the addresses ``host`` resolves to here may not be called, or None.

    Every address must be public. With the private provider URL opt-in,
    private and LAN addresses pass as well; loopback, link-local and metadata
    addresses never do.
    """
    lookups = Lookups() if lookups is None else lookups
    if host not in lookups.reasons:
        lookups.reasons[host] = _address_error(host, lookups.deadline)
    return lookups.reasons[host]


def _address_class(address):
    try:
        address = ipaddress.ip_address(address)
    except ValueError:
        return IPClass.NEVER
    if any(address in network for network in _NEVER_NETWORKS):
        return IPClass.NEVER
    return classify_ip(address)


def _address_error(host, deadline):
    try:
        answers = _resolve(host, deadline)
    except (OSError, UnicodeError):
        # TimeoutError, at the deadline, is an OSError.
        return "could not be resolved"
    classes = {_address_class(sockaddr[0]) for *_, sockaddr in answers}
    if not classes:
        return "could not be resolved"
    if private_provider_urls_allowed():
        if IPClass.NEVER in classes:
            return "must not resolve to a loopback, link-local or metadata address"
        return None
    if classes != {IPClass.PUBLIC}:
        return "must resolve only to public addresses"
    return None


def url_error(value, hosts=None, *, resolve=True, lookups=None):
    """Reason ``value`` may not be an outbound URL, or None.

    The URL must be https with no user information, and its host a DNS name.
    With ``hosts``, the host must be one of them; without, a public name. The
    port must be 443 or 8443. With ``resolve``, every address the host
    resolves to must be public as well, looked up within ``lookups``'
    deadline.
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
    if port not in _ALLOWED_PORTS:
        return "must not set a port other than 443 or 8443"
    if hosts is not None:
        if host not in hosts:
            return "must use an allowed host"
    elif reason := _public_name_error(host):
        return reason
    return _resolved_address_error(host, lookups) if resolve else None


def _is_env_reference(value):
    # The gateway expands only a whole "${NAME}" string, so text that merely
    # contains "${" (a blocklist word, a pattern) is left alone.
    return isinstance(value, str) and value.startswith("${") and value.endswith("}")


def _is_headers_key(key):
    return isinstance(key, str) and key.lower() == "headers"


def _is_check_entry(value):
    """Whether ``value`` is a check as stored, with a config of its own.

    The gateway reads a check's addresses only from its config
    (tenant.GuardrailCheck), so a ``headers`` value that is not a check is
    custom headers, whatever its values are.
    """
    return isinstance(value, dict) and isinstance(value.get("config"), dict)


def env_reference_error(value, path):
    """Reason a string anywhere in ``value`` refers to an environment value.

    Under a ``headers`` key the reason names only that field, never a header.
    """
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
            child = f"{path}.{key}"
            if _is_headers_key(key):
                if env_reference_error(item, child):
                    return f"{child} must not contain a '${{NAME}}' name or value"
            elif reason := env_reference_error(item, child):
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


def _gateway_defaults(config, names):
    """Values the gateway uses for keys of ``config`` left empty.

    ``names`` are the stored names of the check that owns ``config``. As with
    the gateway, a provider in ``config`` decides; without one, the name does.
    """
    if "provider" in config:
        provider = config["provider"]
    else:
        provider = _NAMED_PROVIDERS.get(names[0]) if names else None
    return _GATEWAY_DEFAULTS.get(provider, {}) if isinstance(provider, str) else {}


def _guardrail_key_error(value, path, platform, names=(), lookups=None):
    if isinstance(value, list):
        for index, item in enumerate(value):
            # A list entry is stored under its own name.
            own = item.get("name") if isinstance(item, dict) else None
            item_names = (own,) if isinstance(own, str) else ()
            child = f"{path}[{index}]"
            reason = _guardrail_key_error(item, child, platform, item_names, lookups)
            if reason:
                return reason
        return None
    if not isinstance(value, dict):
        return None
    futureagi = _is_futureagi_config(value, names)
    defaults = _gateway_defaults(value, names)
    # A map entry is stored under its key. Its own name, when it has one, only
    # adds a name to check; it is never the only one.
    own = value.get("name")
    config_names = names + (own,) if names and isinstance(own, str) else names
    for key, item in value.items():
        child = f"{path}.{key}"
        name = key.lower() if isinstance(key, str) else key
        absent = item is None or item == "" or defaults.get(key) == item
        if name == "headers" and not _is_check_entry(item):
            # Custom headers name no address: the gateway sends only their
            # string values and never reads a URL from them
            # (guardrails/webhook/webhook.go), so a header called, say, "url"
            # is not read as one, whatever the values are. env_reference_error
            # has checked them. A check stored under the name "headers" is
            # checked as usual.
            continue
        if name in URL_KEYS and not absent:
            if name == "base_url" and futureagi:
                # The platform's hosts are a fixed list, so they are not
                # looked up.
                hosts = FUTUREAGI_HOSTS | platform
                reason = url_error(item, hosts, resolve=False)
            else:
                reason = url_error(item, lookups=lookups)
            if reason:
                return f"{child} {reason}"
        if name == "region" and not absent:
            if not isinstance(item, str) or not _REGION.fullmatch(item):
                return f"{child} must be a region name"
        if name in _HOST_PREFIX_KEYS and not absent:
            if not isinstance(item, str) or not _HOST_NAME.fullmatch(item):
                return f"{child} must be a host name"
            built = f"https://{_HOST_PREFIX_KEYS[name]}{item}/"
            if reason := url_error(built, lookups=lookups):
                return f"{child} {reason}"
        if key == "config":
            inner = config_names
        else:
            inner = (key,) if isinstance(key, str) else ()
        if reason := _guardrail_key_error(item, child, platform, inner, lookups):
            return reason
    return None


def _is_turned_off(entry):
    return isinstance(entry, dict) and entry.get("enabled") is False


def _entries_turned_on(entries):
    """``entries`` with each entry stored turned off replaced by None.

    The gateway runs no check, rule or alert channel stored with enabled
    false (guardrails/plugin.go skips it; config_push leaves such alerting
    entries out), and every route that turns one on checks it again. None
    keeps the other entries' field paths.
    """
    if isinstance(entries, dict):
        return {
            key: None if _is_turned_off(entry) else entry
            for key, entry in entries.items()
        }
    if isinstance(entries, list):
        return [None if _is_turned_off(entry) else entry for entry in entries]
    return entries


def _with_entries_turned_on(value, keys):
    if not isinstance(value, dict):
        return value
    return {
        key: _entries_turned_on(item) if key in keys else item
        for key, item in value.items()
    }


def guardrail_settings_error(
    value, path="guardrails", check_name=None, lookups=None, *, stored: bool = False
):
    """Reason guardrail settings or checks may not be saved, or None.

    Pass ``check_name`` when ``value`` is one check stored under that name.
    ``value`` may also be a list of checks or a guardrails section. A check or
    rule stored with enabled false is not checked for addresses. Pass one
    ``Lookups`` to every check a save makes.

    By default ``value`` is what a request submits, and every entry, turned
    off or not, is checked for "${NAME}" strings, as secret keys are stored
    encrypted and a later turn-on sees only a placeholder. Pass ``stored``
    when ``value`` is a stored or merged value instead: an entry turned off
    is then not checked at all, so turning a check off or changing other
    settings is never refused for it. Every turn-on checks it again.
    """
    if not stored and (reason := env_reference_error(value, path)):
        return reason
    names = (check_name,) if isinstance(check_name, str) and check_name else ()
    if names:
        if _is_turned_off(value):
            return None
    elif isinstance(value, list):
        value = _entries_turned_on(value)
    else:
        # The section's own "enabled" is not a gateway setting
        # (services/config_push.py), so it never skips the checks.
        value = _with_entries_turned_on(value, ("checks", "rules"))
    if stored and (reason := env_reference_error(value, path)):
        return reason
    lookups = Lookups() if lookups is None else lookups
    return _guardrail_key_error(value, path, platform_hosts(), names, lookups)


def alerting_settings_error(value, path="alerting", lookups=None):
    """Reason alerting settings may not be saved, or None.

    A rule or channel stored with enabled false is not checked. Pass one
    ``Lookups`` to every check a save makes.
    """
    value = _with_entries_turned_on(value, ("rules", "channels"))
    lookups = Lookups() if lookups is None else lookups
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
        # A channel's headers are allowed; env_reference_error has checked
        # them. The gateway never follows a redirect from a channel's url, so
        # they reach only that url's host.
        if not isinstance(channel, dict):
            continue
        if channel.get("url") in (None, ""):
            continue
        url = channel["url"]
        if str(channel.get("type") or "").lower() == "slack":
            reason = url_error(url, SLACK_HOSTS, lookups=lookups)
        else:
            reason = url_error(url, lookups=lookups)
        if reason:
            return f"{child}.url {reason}"
    return None

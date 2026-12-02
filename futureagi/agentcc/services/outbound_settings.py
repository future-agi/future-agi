"""Checks for guardrail and alerting settings that name a gateway outbound address.

The gateway calls the address in a guardrail check's endpoint keys and in an
alerting channel's url. For guardrail checks built from organization settings
(agentcc-gateway/cmd/agentcc/main.go:321-363), the gateway in this repository
also replaces a config string written whole as "${NAME}" with its own
environment value (guardrails/external/external.go:246,
guardrails/futureagi/futureagi.go:490). An organization may point a guardrail
check only at a fixed list of hosts, and may not write a string in that form.

Every function reads only Django settings and the environment, and returns a
reason naming the field path, or None. A reason never contains the submitted
value.
"""

import ipaddress
import re
from urllib.parse import urlsplit

from django.conf import settings

from agentcc.services.url_safety import (
    METADATA_HOSTNAMES,
    private_provider_urls_allowed,
)

# Hosts the gateway's guardrail adapters call by default. Sources are under
# agentcc-gateway/internal/guardrails/ in this repository. Adapters with no
# default host (external/azure.go:40, external/llamaguard.go:39) and the
# plain-http external/presidio.go:36 default get no entry, so only their
# defaults remain.
VENDOR_HOSTS = frozenset(
    {
        "api.futureagi.com",  # futureagi/futureagi.go:71
        "gr-prd.aporia.com",  # external/aporia.go:44
        "bedrock-runtime.us-east-1.amazonaws.com",  # external/bedrock.go:43,46
        "api.crowdstrike.com",  # external/crowdstrike.go:61
        "api.dynamofl.com",  # external/dynamoai.go:60
        "api.enkryptai.com",  # external/enkrypt.go:36
        "api.grayswan.ai",  # external/grayswan.go:64
        "api.hiddenlayer.ai",  # external/hiddenlayer.go:38
        "us-south.ml.cloud.ibm.com",  # external/ibm.go:57
        "api.lakera.ai",  # external/lakera.go:32
        "server.lasso.security",  # external/lasso.go:46
        "ai-guard.aws.us.pangea.cloud",  # external/pangea.go:42,48
        "api.zscaler.net",  # external/zscaler.go:39,46
    }
)

URL_KEYS = frozenset({"base_url", "endpoint", "webhook_url", "api_base"})
SLACK_HOSTS = frozenset({"hooks.slack.com"})
# Last labels a host or cluster resolver answers itself.
_INTERNAL_LABELS = frozenset(
    {"localhost", "internal", "local", "svc", "cluster", "default", "localdomain"}
)
# Bedrock builds its host from region (external/bedrock.go:46); pangea from
# domain (external/pangea.go:48); zscaler from cloud (external/zscaler.go:46).
_HOST_PREFIX_KEYS = {"domain": "ai-guard.", "cloud": "api."}
_REGION = re.compile(r"[a-z0-9-]{1,32}")
_VENDOR_HOST_PATTERNS = (
    re.compile(rf"bedrock-runtime\.{_REGION.pattern}\.amazonaws\.com"),
)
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


def url_error(value, hosts=None, host_patterns=()):
    """Reason ``value`` may not be an outbound URL, or None.

    With ``hosts``, the host must be one of them (or match one of
    ``host_patterns``) and the port 443. Without, any public DNS name is
    accepted.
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
    if hosts is None:
        return _public_name_error(host)
    if port not in (None, 443):
        return "must not set a port other than 443"
    if host not in hosts and not any(p.fullmatch(host) for p in host_patterns):
        return "must use an allowed host"
    return None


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


def _guardrail_key_error(value, path, platform):
    if isinstance(value, list):
        for index, item in enumerate(value):
            if reason := _guardrail_key_error(item, f"{path}[{index}]", platform):
                return reason
        return None
    if not isinstance(value, dict):
        return None
    for key, item in value.items():
        child = f"{path}.{key}"
        name = key.lower() if isinstance(key, str) else key
        absent = item is None or item == ""
        if name == "headers" and item not in (None, {}, []):
            return f"{child} is not supported"
        # The webhook check (webhook/webhook.go:81) is the only reader of url,
        # and it calls any host with any method, so organizations may not set it.
        if name == "url" and not absent:
            return f"{child} is not supported"
        if name in URL_KEYS and not absent:
            # Only base_url (the futureagi check) may name this platform's host.
            hosts = VENDOR_HOSTS | platform if name == "base_url" else VENDOR_HOSTS
            if reason := url_error(item, hosts, _VENDOR_HOST_PATTERNS):
                return f"{child} {reason}"
        if name == "region" and not absent:
            if not isinstance(item, str) or not _REGION.fullmatch(item):
                return f"{child} must be a region name"
        if name in _HOST_PREFIX_KEYS and not absent:
            prefix = _HOST_PREFIX_KEYS[name]
            if not isinstance(item, str) or prefix + item not in VENDOR_HOSTS:
                return f"{child} must name an allowed host"
        if reason := _guardrail_key_error(item, child, platform):
            return reason
    return None


def guardrail_settings_error(value, path="guardrails"):
    """Reason guardrail settings or checks may not be saved, or None."""
    return env_reference_error(value, path) or _guardrail_key_error(
        value, path, platform_hosts()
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
        if not isinstance(channel, dict) or channel.get("url") in (None, ""):
            continue
        slack = str(channel.get("type") or "").lower() == "slack"
        if reason := url_error(channel["url"], SLACK_HOSTS if slack else None):
            return f"{child}.url {reason}"
    return None

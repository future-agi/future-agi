"""Checks for guardrail and alerting settings that name a gateway outbound address.

The gateway calls the address in a guardrail check's URL keys and in an
alerting channel's url. An organization may point a guardrail check or an
alerting channel at an https endpoint on port 443 or 8443 of a public host.
The Future AGI check may call only this platform's own API, as BASE_URL names
it, or Future AGI's. Custom headers are allowed.

No string may be written whole as "${NAME}", a header name or value included.
In the gateway in this repository, only the operator's own checks replace such
a string with an environment value (New in guardrails/external/external.go
and guardrails/futureagi/futureagi.go), besides the operator's config file,
which is expanded when loaded. An organization's checks are built with the
NewForOrg constructors (cmd/agentcc/main.go), which use every value as
written, and neither the webhook check nor alerting reads the environment, so
an organization's "${NAME}" string reaches the provider as text. The refusal
is kept as defence in depth, so that no organization's settings depend on
that split staying as it is.

A check, rule or alerting channel stored turned off does not run, and is
checked for neither rule. Turning one on checks what is stored then. A secret
key (SENSITIVE_KEYS) that a request submits is the exception: the policy API
stores it encrypted, so a later check could not see it, and its "${NAME}"
string is refused turned off too. A stored or merged value is not checked for
that, so turning a check off or another change is never refused for it.

Every function reads only Django settings, the environment and DNS, and returns
a reason naming the field path, or None. A reason never contains the submitted
value, nor the name of a header the gateway sends.
"""

import ipaddress
import re
import threading
import time
from concurrent.futures import Future
from socket import SOCK_STREAM, getaddrinfo
from urllib.parse import urlsplit

from django.conf import settings

from agentcc.services.go_duration import go_duration_seconds
from agentcc.services.url_safety import (
    METADATA_HOSTNAMES,
    private_provider_urls_allowed,
)
from tfc.utils.ssrf_guard import IPClass, classify_ip, run_before_deadline

# Besides this platform's own API, the Future AGI check's base_url may name
# only the check's default host (futureagi/futureagi.go defaultBaseURL). The
# gateway sends an organization's Future AGI check only the keys written in it
# (futureagi.NewForOrg), and this keeps those keys on Future AGI's own API.
FUTUREAGI_HOSTS = frozenset({"api.futureagi.com"})
# The gateway builds the Future AGI check when provider is "futureagi"
# (futureagi.IsFutureAGIConfig). Django sets that provider on a check stored
# as "futureagi-eval" without one (services/config_push.py
# _RULE_PROVIDER_DEFAULTS).
_FUTUREAGI_PROVIDER = "futureagi"
_FUTUREAGI_CHECK_NAME = "futureagi-eval"

URL_KEYS = frozenset({"url", "base_url", "endpoint", "webhook_url", "api_base"})
SLACK_HOSTS = frozenset({"hooks.slack.com"})
# The gateway's alerting.MinWindow.
MIN_ALERT_WINDOW_SECONDS = 1
# The ports an outbound URL may name; None is https's default, 443.
_ALLOWED_PORTS = frozenset({None, 443, 8443})
_DEFAULT_PORTS = {"http": 80, "https": 443}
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
# (RFC 8215) even where private addresses are allowed. classify_ip refuses it
# too; it stays listed here so this module states the gateway's rule itself.
_NEVER_NETWORKS = (ipaddress.ip_network("64:ff9b:1::/48"),)
# The guardrail policy API stores a check config's values under these keys
# encrypted and keeps this value in their place
# (serializers/guardrail_policy.py _extract_secrets). A push replaces it with
# the secret saved under the check's name (services/config_push.py), so a
# check left on can send a secret saved in another entry of the same name.
SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "secret_key",
        "access_key",
        "password",
        "token",
        "client_id",
        "client_secret",
    }
)
ENCRYPTED_SENTINEL = "__encrypted__"


def _is_plaintext_text(value):
    return isinstance(value, str) and value.strip() not in ("", ENCRYPTED_SENTINEL)


def is_plaintext_guardrail_secret(key, value):
    """Whether a guardrail field holds a credential stored in plain text.

    The one rule for which guardrail fields are encrypted on save, masked on
    read and moved out of stored rows: a credential-named field (a
    SENSITIVE_KEYS name, or any secret-shaped name such as provider_api_key or
    Authorization) holding a non-empty string, or a list of strings, other
    than the placeholder. Numbers, booleans and mappings are never credentials
    themselves (a mapping is walked instead), so check names and settings
    such as ``max_secrets`` are never masked, whatever they are called.
    """
    # Imported here: org_config_secrets imports this module.
    from agentcc.services.org_config_secrets import _is_guardrail_secret_key

    if not _is_guardrail_secret_key(key):
        return False
    if isinstance(value, list):
        return (
            bool(value)
            and all(isinstance(item, str) for item in value)
            and any(_is_plaintext_text(item) for item in value)
        )
    return _is_plaintext_text(value)


def _has_unsafe_characters(value):
    return any(char.isspace() or ord(char) < 32 or char == "\\" for char in value)


def _plain_url(value):
    """``value``'s scheme, host, port and path, for a plain http or https URL.

    The port is filled in for the scheme, and the path has no trailing "/".
    None for anything else, such as a URL with user information, a query or
    a fragment.
    """
    if not isinstance(value, str) or _has_unsafe_characters(value):
        return None
    if "?" in value or "#" in value:
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".")
    if scheme not in _DEFAULT_PORTS or not host or "@" in parts.netloc:
        return None
    if port is None:
        port = _DEFAULT_PORTS[scheme]
    return scheme, host, port, parts.path.rstrip("/")


def platform_url():
    """This platform's own API (BASE_URL), as _plain_url gives it, or None."""
    return _plain_url(str(getattr(settings, "BASE_URL", "") or "").strip())


def _ascii_host(host):
    """``host`` IDNA-encoded when it is not ASCII, or None if it cannot be."""
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return None


def _is_standard_form(host, name):
    """Whether ``name``, the encoded ``host``, decodes back to ``host``.

    The encoding maps some characters to others (a fullwidth dot, the sharp
    s), and another encoder, the gateway's included, may map them differently.
    Such a host is refused rather than checked under a name the gateway may
    not use.
    """
    if name == host:
        return True
    try:
        return name.encode("ascii").decode("idna") == host
    except UnicodeError:
        return False


def _is_address_literal(name):
    """Whether ``name``, an ASCII host, is an IPv4 or IPv6 address form."""
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        # A numeric last label (192.0.2.1 written as one number, 127.1,
        # 0x7f.1) is an IPv4 address form too. An IDNA-encoded top label
        # starts with "xn--", so it is never taken for one.
        return not _TOP_LABEL.fullmatch(name.rsplit(".", 1)[-1])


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
# getaddrinfo has no timeout, so a lookup keeps running after the save that
# started it has given up. Each lookup runs on a thread of its own and holds
# three counts until getaddrinfo really returns: one of its organization's,
# one of its account's (the user who saves) and one of the process's. A
# lookup waits, only until its own deadline, while its own organization or
# its own account is at its limit. At the limit for the process it is refused
# at once as "could not be resolved", and no thread is started for it.
SLOTS_PER_ORGANIZATION = 4
# One account can own any number of organizations, so lookups are counted
# per account as well as per organization.
SLOTS_PER_ACCOUNT = 8
# No more than this many lookups run in the process, and one account runs at
# most SLOTS_PER_ACCOUNT of them. Names whose DNS never answers can still
# fill this limit, from at least MAX_RUNNING_LOOKUPS / SLOTS_PER_ACCOUNT (8)
# different accounts. Until some of those lookups return, every
# organization's new lookups are then refused as "could not be resolved".
MAX_RUNNING_LOOKUPS = 64


def _add(counts, key, change):
    held = counts.get(key, 0) + change
    if held:
        counts[key] = held
    else:
        del counts[key]


class ResolverSlots:
    """Lookup slots, counted per organization, per account and in all.

    A slot is taken for an organization and an account; None is one shared
    key of either kind. Up to ``per_organization`` slots per organization and
    ``per_account`` per account. Once ``total`` slots are taken in all, no
    slot is given until one is released.
    """

    def __init__(self, per_organization, per_account, total):
        self.per_organization = per_organization
        self.per_account = per_account
        self.total = total
        self._freed = threading.Condition()
        self._organizations = {}
        self._accounts = {}
        self._running = 0

    def acquire(self, organization, account, timeout):
        """Take a slot for ``organization`` and ``account``.

        Wait up to ``timeout`` seconds while either is at its limit. At the
        limit for the process, return at once. Return whether a slot was
        taken.
        """
        deadline = time.monotonic() + timeout
        with self._freed:
            while True:
                if self._running >= self.total:
                    return False
                if not self._must_wait(organization, account):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._freed.wait(remaining)
            self._count(organization, account, 1)
            return True

    def _must_wait(self, organization, account):
        return (
            self._organizations.get(organization, 0) >= self.per_organization
            or self._accounts.get(account, 0) >= self.per_account
        )

    def _count(self, organization, account, change):
        _add(self._organizations, organization, change)
        _add(self._accounts, account, change)
        self._running += change

    def release(self, organization, account):
        with self._freed:
            self._count(organization, account, -1)
            self._freed.notify_all()

    def held(self, organization):
        """The number of ``organization``'s slots taken now."""
        with self._freed:
            return self._organizations.get(organization, 0)

    def held_by_account(self, account):
        """The number of ``account``'s slots taken now."""
        with self._freed:
            return self._accounts.get(account, 0)

    def running(self):
        """The number of slots taken now in all."""
        with self._freed:
            return self._running

    def for_lookup(self, organization, account):
        """Slots for ``organization`` and ``account`` in run_before_deadline's form."""
        return _LookupSlots(self, organization, account)


class _LookupSlots:
    def __init__(self, slots, organization, account):
        self._slots = slots
        self._organization = organization
        self._account = account

    def acquire(self, timeout):
        return self._slots.acquire(self._organization, self._account, timeout)

    def release(self):
        self._slots.release(self._organization, self._account)


class _LookupThreads:
    """Runs each call on a new thread, as ThreadPoolExecutor.submit would.

    These threads are separate from the URL fetch resolvers in
    tfc.utils.ssrf_guard, so slow names here never hold those. No call queues
    behind another, so a lookup that has a slot never waits behind another
    organization's. A call is made only with a slot taken, and its slot is
    freed when the call returns, so no more than MAX_RUNNING_LOOKUPS calls run
    at once; a thread may take a moment more to end after its slot is freed.
    A thread that cannot be started fails its call with OSError, which the
    checks report as "could not be resolved".
    """

    def submit(self, function, *args):
        future: Future[object] = Future()

        def run():
            if not future.set_running_or_notify_cancel():
                return
            try:
                result = function(*args)
            except Exception as error:  # noqa: BLE001 - handed to the waiting caller
                future.set_exception(error)
            else:
                future.set_result(result)

        thread = threading.Thread(target=run, name="outbound-settings-dns")
        thread.daemon = True
        try:
            thread.start()
        except RuntimeError:
            # No thread could be started: the lookup is refused as unanswered.
            future.set_exception(OSError("no lookup thread could be started"))
        return future


_RESOLVERS = _LookupThreads()
_RESOLVER_SLOTS = ResolverSlots(
    SLOTS_PER_ORGANIZATION, SLOTS_PER_ACCOUNT, MAX_RUNNING_LOOKUPS
)


def _slot_key(value):
    """The id of ``value`` (a model instance or an id) as a string, or None."""
    key = getattr(value, "pk", value)
    return None if key is None else str(key)


class Lookups:
    """The deadline, answers and slots that one check of settings shares.

    Pass the same object to every check one save makes, so the save's
    lookups share one deadline and each host is looked up once.
    ``organization`` (an organization or its id) is the one the save is for
    and ``account`` (a user or its id) the user who saves; the lookups take
    their slots. Every save route passes both. Checks made without an
    organization share one organization's slots, and checks made without an
    account share one account's.
    """

    def __init__(self, organization=None, account=None):
        self.deadline = time.monotonic() + RESOLVE_TIMEOUT_SECONDS
        self.reasons = {}
        self.organization = _slot_key(organization)
        self.account = _slot_key(account)


def _resolve(host, lookups):
    # getaddrinfo, the threads and the slots are looked up here, at call time, so
    # tests can replace them.
    return run_before_deadline(
        getaddrinfo,
        (host, 443, 0, SOCK_STREAM),
        lookups.deadline,
        _RESOLVERS,
        _RESOLVER_SLOTS.for_lookup(lookups.organization, lookups.account),
    )


def _resolved_address_error(host, lookups=None):
    """Reason the addresses ``host`` resolves to here may not be called, or None.

    Every address must be public. With the private provider URL opt-in,
    private and LAN addresses pass as well; loopback, link-local and metadata
    addresses never do.
    """
    lookups = Lookups() if lookups is None else lookups
    if host not in lookups.reasons:
        lookups.reasons[host] = _address_error(host, lookups)
    return lookups.reasons[host]


def _address_class(address):
    try:
        address = ipaddress.ip_address(address)
    except ValueError:
        return IPClass.NEVER
    if any(address in network for network in _NEVER_NETWORKS):
        return IPClass.NEVER
    return classify_ip(address)


def _address_error(host, lookups):
    try:
        answers = _resolve(host, lookups)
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
    A host written with non-ASCII characters is checked and looked up in its
    IDNA-encoded form. With ``hosts``, the host must be one of them; without,
    a public name. The port must be 443 or 8443. With ``resolve``, every
    address the host resolves to must be public as well, looked up within
    ``lookups``' deadline.
    """
    if not isinstance(value, str) or _has_unsafe_characters(value):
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
    name = _ascii_host(host)
    if name is None:
        return "must use a valid host name"
    if _is_address_literal(name):
        return "must use a host name, not an address"
    if not _is_standard_form(host, name):
        return "must use a host name in its standard form"
    if port not in _ALLOWED_PORTS:
        return "must not set a port other than 443 or 8443"
    if hosts is not None:
        if name not in hosts:
            return "must use an allowed host"
    elif reason := _public_name_error(name):
        return reason
    return _resolved_address_error(name, lookups) if resolve else None


def _futureagi_base_url_error(value, platform):
    """Reason ``value`` may not be the Future AGI check's base_url, or None.

    ``platform`` is platform_url(). The URL may name this platform's own API
    as BASE_URL does: the same scheme (so http only where BASE_URL is http,
    as on a self-hosted install), host, port and path, with no query or
    fragment. Otherwise it must be an https URL on FUTUREAGI_HOSTS or, when
    BASE_URL is https on port 443, on BASE_URL's host. None of these is
    looked up: all are fixed by this platform.
    """
    if platform is not None and _plain_url(value) == platform:
        return None
    hosts = FUTUREAGI_HOSTS
    if platform is not None:
        scheme, host, port, _ = platform
        name = _ascii_host(host)
        if scheme == "https" and port == 443 and name is not None:
            hosts = hosts | {name}
    return url_error(value, hosts, resolve=False)


def _is_env_reference(value):
    # Only a whole "${NAME}" string is the form the gateway reads from its
    # environment in the operator's checks, so text that merely contains "${"
    # (a blocklist word, a pattern) is left alone.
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
    """Reason a string anywhere in ``value`` is written whole as "${NAME}".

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


def _secret_reference_error(value, path):
    """Reason a secret key in ``value`` holds a "${NAME}" string, or None.

    Keys are matched as the policy API matches them when it encrypts
    (SENSITIVE_KEYS, exactly); a key it leaves plain is checked when its
    entry is turned on. ENCRYPTED_SENTINEL is not such a string. Custom
    headers are not searched, so a reason never names a header.
    """
    if isinstance(value, list):
        for index, item in enumerate(value):
            if reason := _secret_reference_error(item, f"{path}[{index}]"):
                return reason
    elif isinstance(value, dict):
        for key, item in value.items():
            if _is_headers_key(key) and not _is_check_entry(item):
                continue
            child = f"{path}.{key}"
            if key in SENSITIVE_KEYS:
                # The whole value is encrypted, whatever its type.
                if reason := env_reference_error(item, child):
                    return reason
            elif reason := _secret_reference_error(item, child):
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
                reason = _futureagi_base_url_error(item, platform)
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


def _check_names(check_name):
    return (check_name,) if isinstance(check_name, str) and check_name else ()


def _guardrail_entries_turned_on(value, names):
    """``value`` with each check or rule stored turned off replaced by None.

    With ``names``, ``value`` is one check, and is None when turned off.
    """
    if names:
        return None if _is_turned_off(value) else value
    if isinstance(value, list):
        return _entries_turned_on(value)
    # The section's own "enabled" is not a gateway setting
    # (services/config_push.py), so it never skips the checks.
    return _with_entries_turned_on(value, ("checks", "rules"))


def guardrail_secret_reference_error(value, path="guardrails"):
    """Reason a secret key in submitted guardrail settings is "${NAME}", or None.

    Every entry is checked, turned off or not. Use this on what a request
    submits, such as an update-config patch before it is merged.
    """
    return _secret_reference_error(value, path)


def guardrail_env_reference_error(
    value, path="guardrails", check_name=None, *, submitted: bool = True
):
    """Reason a guardrail check or rule holds a "${NAME}" string, or None.

    ``value``, ``path``, ``check_name`` and ``submitted`` are as for
    guardrail_settings_error, which checks this as well and skips the same
    entries turned off. Use this where a value's addresses are not checked.
    """
    turned_on = _guardrail_entries_turned_on(value, _check_names(check_name))
    if reason := env_reference_error(turned_on, path):
        return reason
    return _secret_reference_error(value, path) if submitted else None


def guardrail_settings_error(
    value, path="guardrails", check_name=None, lookups=None, *, submitted: bool = True
):
    """Reason guardrail settings or checks may not be saved, or None.

    Pass ``check_name`` when ``value`` is one check stored under that name.
    ``value`` may also be a list of checks or a guardrails section, as a
    request submits it or as it is stored. Pass one ``Lookups`` to every check
    a save makes.

    A check or rule turned off (enabled false) is checked neither for
    addresses nor for "${NAME}" strings, so turning a check off, or changing
    other settings while one is turned off, is not refused for it. Turning it
    on checks it again.

    The exception is a secret key in what a request submits (``submitted``,
    the default). The policy API stores it encrypted, by check name, so
    turning a check on could not see a "${NAME}" secret saved while it, or
    another entry of its name, was turned off. Such a secret is refused
    whether its entry is on or off. Pass ``submitted=False`` for a stored or
    merged value: a secret stored in plain form is still there for every
    turn-on to check, so an entry turned off is not refused for it.
    """
    names = _check_names(check_name)
    if reason := guardrail_env_reference_error(
        value, path, check_name, submitted=submitted
    ):
        return reason
    value = _guardrail_entries_turned_on(value, names)
    if value is None:
        return None
    lookups = Lookups() if lookups is None else lookups
    return _guardrail_key_error(value, path, platform_url(), names, lookups)


def alerting_settings_error(value, path="alerting", lookups=None):
    """Reason alerting settings may not be saved, or None.

    A rule or channel stored with enabled false is not checked. Pass one
    ``Lookups`` to every check a save makes.
    """
    # Imported here: that module imports this one.
    from agentcc.services.org_config_secrets import alerting_as_pushed

    # A stored section can hold a channel's URL and headers encrypted: what
    # the gateway would get is checked, never the ciphertext.
    value = _with_entries_turned_on(alerting_as_pushed(value), ("rules", "channels"))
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
    return _alert_rule_filters_error(value, path)


def _alert_rule_entries(value, path):
    """(field path, rule) of each rule in an alerting section."""
    rules = value.get("rules") if isinstance(value, dict) else None
    if isinstance(rules, dict):
        return [(f"{path}.rules.{key}", item) for key, item in rules.items()]
    if isinstance(rules, list):
        return [(f"{path}.rules[{i}]", item) for i, item in enumerate(rules)]
    return []


def _alert_rule_filters_error(value, path):
    """Reason a rule's filters may not be saved, or None."""
    from agentcc.services.notification_filters import FilterError, normalize_filters

    for child, rule in _alert_rule_entries(value, path):
        if not isinstance(rule, dict) or "filters" not in rule:
            continue
        try:
            normalize_filters(rule["filters"], f"{child}.filters")
        except FilterError as exc:
            return str(exc)
    return None


def alert_rule_windows_error(value, path="alerting"):
    """Reason a rule's window may not be saved, or None.

    For a save that writes the rules. The gateway does not run a rule whose
    window it cannot use, so an older version that holds one may go live again,
    and a channel may be edited beside one. A rule, or a section, turned off is
    not checked: turning it on checks it.
    """
    if _is_turned_off(value):
        return None
    for child, rule in _alert_rule_entries(value, path):
        if not isinstance(rule, dict) or _is_turned_off(rule):
            continue
        window = rule.get("window")
        # The gateway counts a rule that sets no window over one minute.
        if window in (None, ""):
            continue
        seconds = go_duration_seconds(window)
        if seconds is None or seconds < MIN_ALERT_WINDOW_SECONDS:
            return f"{child}.window must be a duration of at least 1s, such as 5m"
    return None

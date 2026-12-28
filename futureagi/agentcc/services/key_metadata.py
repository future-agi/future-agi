"""Gateway API key metadata names that only the platform may set.

The gateway's auth plugin copies every stored metadata entry ``name`` into
the request as ``key_<name>``. These names land on slots the gateway reads
as the key's identity and permissions after authentication:

* ``org_id`` -> ``key_org_id``: which organization's config and provider
  credentials serve the request (tenant/resolve.go, cache/scope.go).
* ``user_id`` -> ``key_user_id``: the person the key acts for (the key
  store's Identity). The platform sets it from the user it provisions the
  key for, and from the stored key's user on sync.
* ``type`` -> ``key_type``: internal, managed or byok, which picks the
  providers allowed and whether credits apply (provider_failover.go,
  handlers.go, plugins/credits/credits.go).
* ``access_groups`` -> ``key_access_groups``: model alias access.
* ``team`` and ``role`` -> ``key_team`` and ``key_role``: RBAC, budgets and
  audit (plugins/rbac/rbac.go, plugins/audit/audit.go).
* ``allow_policy_override`` -> ``key_allow_policy_override``: per-request
  guardrail policy overrides (guardrails/plugin.go).
* ``workspace_id``, ``end_users``, ``billing``, ``scopes``,
  ``budget_limit_usd`` and ``budget_period``: the workspace a key is issued
  for, whether it may act for the organization's end users, who pays for it,
  and a platform-minted key's scope and spend budget. The gateway takes
  these, with ``org_id``, ``user_id`` and ``allow_policy_override``, from the
  platform alone (platformSetMetadataKeys in internal/auth/keystore.go).

The reserved names are the gateway's whole list, ``RESERVED_KEY_METADATA`` in
``agentcc/validators.py``, which also covers the key's own fields (``id``,
``name``, ``owner``, ``key_type``) and the platform's account markers.
Names starting with ``auth_`` or ``key_`` are reserved as well, so a later
slot cannot be reached the same way. One of them is the platform's speech
marker, ``auth_platform_speech`` -> ``key_auth_platform_speech``: whether a
key limited to its organization's providers may use the platform's speech
credentials (server/handlers_speech.go). The platform stores it on its own
keys (the hosted harness's simulated caller) as a value bound to the key and
to this deployment's secret, and sends the gateway ``"true"`` only when the
stored value matches, so neither a value a caller stored before the prefix
was reserved nor a guessed one is ever sent.
"""

import hashlib
import hmac
import ipaddress
import re

from django.conf import settings

from agentcc.validators import RESERVED_KEY_METADATA

# One list for the API, the key sync and the gateway: every name the gateway
# reserves, the ones it takes from the platform included.
RESERVED_KEY_METADATA_NAMES = RESERVED_KEY_METADATA
RESERVED_KEY_METADATA_PREFIXES = ("auth_", "key_")
RESERVED_KEY_METADATA_MESSAGE = (
    "Metadata names "
    + ", ".join(sorted(RESERVED_KEY_METADATA_NAMES))
    + ", and names starting with "
    + " or ".join(RESERVED_KEY_METADATA_PREFIXES)
    + ", are reserved for the platform."
)

PLATFORM_SPEECH_RELAY = "auth_platform_speech"
PLATFORM_BYOK_RELAY = "auth_platform_byok"
PLATFORM_ALLOWED_IPS = "auth_allowed_ips"
# The limits in a key's metadata, and beside them the names of those that the gateway
# holds the key to, with commas between. Keys made before it did have the numbers
# alone, and they stay notes. Only the platform writes the names: what a caller sends
# under that entry is dropped.
KEY_LIMITS = ("rate_limit_rpm", "rate_limit_tpm")
KEY_LIMITS_ENFORCED = "rate_limits_enforced"
MAX_KEY_LIMIT = 1_000_000_000
KEY_BILLING_METADATA = "billing"
PLATFORM_FUNDED_BILLING = "platform_funded"
# The ``purpose`` of an RL session's own key in the platform's organization: its log rows are
# the platform's simulator calls, charged on the episode, never billed as gateway requests.
RL_SESSION_METERING_PURPOSE = "rl_session_metering"


def validate_allowed_ips(values):
    """Validate a list of IPv4, IPv6, or CIDR strings for per-key allowed_ips."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("allowed_ips must be a list of IP addresses or CIDR ranges.")
    cleaned = []
    for raw in values:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(
                "Each allowed_ips entry must be a non-empty IP address or CIDR."
            )
        entry = raw.strip()
        address, slash, prefix = entry.partition("/")
        try:
            # The gateway takes a prefix length, no netmask, and a zone (after
            # "%") names an interface of one machine: no caller ever matches it.
            if "%" in address or (slash and not prefix.isdigit()):
                raise ValueError
            if slash:
                ipaddress.ip_network(entry, strict=False)
            else:
                ipaddress.ip_address(entry)
        except ValueError:
            raise ValueError(f"Invalid IP address or CIDR range: {entry!r}") from None
        cleaned.append(entry)
    return cleaned


def key_allowed_ips(metadata):
    """Return the stored allowed_ips list from a key's metadata dict."""
    if not isinstance(metadata, dict):
        return []
    raw = metadata.get(PLATFORM_ALLOWED_IPS)
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if isinstance(item, str) and item.strip()]


def held_limits(metadata):
    """The limits in a key's metadata that the gateway holds the key to."""
    if not isinstance(metadata, dict):
        return {}
    held = str(metadata.get(KEY_LIMITS_ENFORCED) or "").split(",")
    return {
        name: str(metadata[name])
        for name in KEY_LIMITS
        if name in held and metadata.get(name) not in (None, "")
    }


def edited_limits(metadata, stored):
    """The limits that an edit to ``metadata`` changes on a key that has ``stored``.

    "0" takes a limit off, and the key can get another one later. A key that is held to
    one limit can get the other one. One that is held to none stays so: its numbers are
    notes, and an edit of a note must not start to limit a key in use.
    """
    held = held_limits(stored)
    edited = {}
    for name in KEY_LIMITS if held else ():
        if name not in metadata or str(metadata[name]) == str(stored.get(name)):
            continue
        text = str(metadata[name]).strip()
        if not re.fullmatch("[0-9]{1,10}", text) or int(text) > MAX_KEY_LIMIT:
            raise ValueError(
                f"{name} must be a whole number up to {MAX_KEY_LIMIT}, 0 for no limit."
            )
        text = str(int(text))
        if text != held.get(name):
            edited[name] = text
    return edited


def with_held_limits(metadata, stored, edited):
    """``metadata`` for a key that has ``stored``, with the limits it is held to:
    those of ``stored``, and ``edited`` in place of them."""
    limits = held_limits(stored) | edited
    kept = {
        name: value
        for name, value in metadata.items()
        if name != KEY_LIMITS_ENFORCED and name not in limits
    }
    return with_new_limits(kept, limits)


def with_new_limits(metadata, limits):
    """``metadata`` for a key that the gateway holds to ``limits``."""
    if not limits:
        return metadata
    names = ",".join(name for name in KEY_LIMITS if name in limits)
    return {**metadata, **limits, KEY_LIMITS_ENFORCED: names}


def platform_speech_marker(gateway_key_id):
    """The value the platform stores to mark a key for its speech relay.

    Bound to the key and to this deployment's secret, so it cannot be copied
    to another key or guessed.
    """
    message = f"platform-speech:{gateway_key_id}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def platform_speech_relay(metadata, gateway_key_id):
    """Whether a key's stored metadata carries the platform's speech marker
    for that key."""
    if not gateway_key_id or not isinstance(metadata, dict):
        return False
    value = metadata.get(PLATFORM_SPEECH_RELAY)
    # Compared as bytes: a stored value is caller data, and compare_digest on
    # str raises on any non-ASCII character, which would fail every key's sync.
    return isinstance(value, str) and hmac.compare_digest(
        value.encode("utf-8", "surrogatepass"),
        platform_speech_marker(gateway_key_id).encode(),
    )


def platform_byok_marker(gateway_key_id):
    """The value the platform stores to mark an org-bound platform key for
    per-request BYOK header routing.

    Bound to the key and to this deployment's secret, so it cannot be copied
    to another key or guessed.
    """
    message = f"platform-byok:{gateway_key_id}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def platform_byok_relay(metadata, gateway_key_id):
    """Whether a key's stored metadata carries the platform's BYOK marker
    for that key."""
    if not gateway_key_id or not isinstance(metadata, dict):
        return False
    value = metadata.get(PLATFORM_BYOK_RELAY)
    return isinstance(value, str) and hmac.compare_digest(
        value.encode("utf-8", "surrogatepass"),
        platform_byok_marker(gateway_key_id).encode(),
    )


def reserved_key_metadata_names(metadata):
    """The reserved names present in ``metadata``, sorted."""
    if not isinstance(metadata, dict):
        return []
    return sorted(
        name
        for name in metadata
        if str(name) in RESERVED_KEY_METADATA_NAMES
        or str(name).startswith(RESERVED_KEY_METADATA_PREFIXES)
    )


def platform_key_metadata(
    metadata,
    organization_id,
    *,
    user_id=None,
    workspace_id=None,
    speech_relay=False,
    byok_relay=False,
):
    """Key metadata as the platform sends it to the gateway.

    Reserved names are dropped and ``org_id`` is always the key's own
    organization, so a stored value can never point a key at another
    organization or change what kind of key it is. ``user_id`` and
    ``workspace_id`` are sent only from their explicit server arguments, never
    from the metadata passed in. The platform's speech marker is sent only when
    ``speech_relay`` says the platform marked the key, never from the
    metadata passed in.
    """
    metadata = metadata if isinstance(metadata, dict) else {}
    reserved = set(reserved_key_metadata_names(metadata))
    cleaned = {name: value for name, value in metadata.items() if name not in reserved}
    if organization_id:
        cleaned["org_id"] = str(organization_id)
    if user_id:
        cleaned["user_id"] = str(user_id)
    if workspace_id:
        cleaned["workspace_id"] = str(workspace_id)
    if speech_relay:
        cleaned[PLATFORM_SPEECH_RELAY] = "true"
    if byok_relay:
        cleaned[PLATFORM_BYOK_RELAY] = "true"
        if not user_id and organization_id:
            cleaned["user_id"] = f"platform:{organization_id}"
    return cleaned

"""Credentials in the gateway org config, as reads show them and saves keep them.

Several sections of an org config hold credentials the gateway needs: A2A
agent auth, cache backend passwords and keys, alert channel and audit sink
headers, and credentials written into a URL. ``_COLLECTIONS`` lists, for
each section, where its entries are, which fields decide where an entry's
credentials are sent (its targets), and how a saved entry is matched to the
stored one.

A read shows each credential as ``ENCRYPTED_SENTINEL``, never any part of it.
A save that sends the sentinel back keeps the value stored at the same place
in the matching stored entry, unless the save also changes one of the
entry's targets. The config push reads the model and decrypts any value
stored as ciphertext, so the gateway still receives the clear values.

MCP servers are shared with ``agentcc.mcp_settings``, which shows and keeps
each server's ``auth.token`` and ``auth.key``. This module handles only the
rest: credentials in a server's URL and its header values, with the same
placeholder and the same rule (one sent back is kept only for the same
server and URL, its credentials aside). The MCP entry points below run
``agentcc.mcp_settings``'s text check first, and restore the URL before it
compares URLs.
"""

import base64
import copy
import hashlib
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from urllib.parse import unquote_plus, urlsplit, urlunsplit

import structlog

from agentcc.mcp_settings import MCP_CREDENTIAL_CHANGED, MCPTextRefused
from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.credential_manager import is_secret_name
from agentcc.services.outbound_settings import (
    ENCRYPTED_SENTINEL,
    SENSITIVE_KEYS,
    is_plaintext_guardrail_secret,
)

# The org config sections whose credentials only this module masks, in the
# order a read masks them. The MCP section, shared with agentcc.mcp_settings,
# has its own entry points below.
from integrations.services.credentials import CredentialManager

MASKED_SECTIONS = (
    "a2a",
    "cache",
    "alerting",
    "audit",
    "identity",
    "managed_models",
    "tools",
)

# Secret names is_secret_name does not cover, compared with separators and
# case dropped.
_EXTRA_SECRET_NAMES = frozenset(
    {"sastoken", "connectionstring", "clientid", "clientsecret", "routingkey"}
)

# Field names that hold an address: a URL, or a host and port. Compared with
# separators and case dropped; any name ending in "url" is one too.
_ADDRESS_NAMES = frozenset(
    {"address", "addresses", "endpoint", "apibase", "uri", "uris", "target"}
)

# A query or fragment parameter whose name, lowercased, contains one of these
# holds a credential.
_URL_PARAM_PARTS = (
    "key",
    "token",
    "secret",
    "password",
    "passwd",
    "pass",
    "pwd",
    "jwt",
    "sig",
    "auth",
    "credential",
    "code",
)

# What separates the parameters of a query or fragment.
_PARAM_SEPARATORS = re.compile(r"([&;])")

# A path segment that is a bot token: "bot", digits, ":" and the key.
_BOT_TOKEN = re.compile(r"bot\d+:.+")

# How long a path segment is when it is read as a key: any segment this long,
# and a shorter one this long that mixes letters, digits and other characters.
_PATH_KEY_LENGTH = 24
_MIXED_PATH_KEY_LENGTH = 16


@dataclass(frozen=True)
class _Collection:
    """Where one kind of credential-holding entry lives in a section.

    ``path`` leads from the section to the entries: a map of entries by id or
    a list of entries, or, with ``entries`` false, one entry. ``match`` says
    how a list entry is matched to a stored one: by its unique non-empty
    "name" or "id", or, for "sink", by its type and name, or by its type,
    address and path when it has no name. A list entry is never matched by
    its position.

    ``targets`` are the fields that decide where the entry's credentials are
    sent, and ``defaults`` what the gateway reads an empty target as.

    ``urls_and_headers_only`` limits the entry to the credentials in its URLs
    and its header values: nothing else is masked, put back or compared
    here, and the target URL is compared exactly, its credentials masked.
    """

    section: str
    path: tuple
    entries: bool = True
    match: str = "name"
    targets: tuple = ()
    defaults: dict = field(default_factory=dict)
    urls_and_headers_only: bool = False


_AUTH_TARGETS = (("auth", "type"), ("auth", "header"))

_UPSTREAM_KEY_TARGETS = (("key_hash",), ("keyHash",))

_COLLECTIONS = (
    # auth.token and auth.key are agentcc.mcp_settings's, so they are left
    # as they are here.
    _Collection("mcp", ("servers",), targets=(("url",),), urls_and_headers_only=True),
    _Collection(
        "a2a",
        ("agents",),
        targets=(("url",), *_AUTH_TARGETS),
        defaults={("auth", "type"): "none"},
    ),
    _Collection(
        "cache",
        ("redis",),
        entries=False,
        targets=(("address",), ("addresses",), ("mode",), ("tls",)),
        defaults={("mode",): "single", ("tls",): False},
    ),
    _Collection(
        "cache",
        ("s3",),
        entries=False,
        targets=(("bucket",), ("region",), ("endpoint",)),
    ),
    # The connection string holds the account endpoint the SAS token is sent to.
    _Collection(
        "cache",
        ("azure_blob",),
        entries=False,
        targets=(("container",), ("connection_string",), ("connectionString",)),
    ),
    _Collection(
        "cache",
        ("azureBlob",),
        entries=False,
        targets=(("container",), ("connection_string",), ("connectionString",)),
    ),
    _Collection("cache", ("gcs",), entries=False, targets=(("bucket",), ("project",))),
    # Keep masking stale rows during the migration window. The gateway no
    # longer reads these backends, but old database values must never surface.
    _Collection("cache", ("semantic", "qdrant"), entries=False, targets=(("url",),)),
    _Collection("cache", ("semantic", "weaviate"), entries=False, targets=(("url",),)),
    _Collection("cache", ("semantic", "pinecone"), entries=False, targets=(("url",),)),
    _Collection(
        "alerting",
        ("channels",),
        targets=(("type",), ("url",)),
        defaults={("type",): "webhook"},
    ),
    _Collection(
        "audit",
        ("sinks",),
        match="sink",
        targets=(("type",), ("url",), ("path",)),
        defaults={("type",): "stdout"},
    ),
    # The client secret is sent to the token endpoint, for the client id.
    _Collection(
        "identity",
        ("idp",),
        entries=False,
        targets=(
            ("issuer",),
            ("token_endpoint",),
            ("tokenEndpoint",),
            ("client_id",),
            ("clientId",),
            ("clientID",),
        ),
    ),
    # An upstream key goes to the managed provider its id names; its hash
    # says which key it is.
    _Collection("managed_models", ("upstream_keys",), targets=_UPSTREAM_KEY_TARGETS),
    _Collection("managed_models", ("upstreamKeys",), targets=_UPSTREAM_KEY_TARGETS),
    # A capability's option credentials go to its providers, or to the one
    # it pins.
    _Collection(
        "tools",
        ("capabilities",),
        targets=(("providers",), ("pinned", "provider")),
    ),
)


class OrgConfigSecretMissing(ValueError):
    """A save sent the sentinel where no stored credential can be kept.

    The message names the section and the entry id, never a value.
    """

    message = (
        "{section} entry '{entry_id}' has no saved credential to keep. "
        "Enter the credential again."
    )

    def __init__(self, section, entry_id):
        self.section = section
        self.entry_id = entry_id
        super().__init__(self.message.format(section=section, entry_id=entry_id))


class OrgConfigSecretTargetChanged(OrgConfigSecretMissing):
    """A save sent the sentinel and changed where the credential is sent."""

    message = (
        "{section} entry '{entry_id}' changes its address or auth settings, so "
        "its saved credential is not kept. Enter the credential again."
    )


class OrgConfigTextRefused(ValueError):
    """A section a save sends holds a control character.

    The message names the section only.
    """

    def __init__(self, section):
        self.section = section
        super().__init__(
            f"{section} holds a control character. Remove it and save again."
        )


# Control characters other than tab, line feed and carriage return. The
# database refuses a NUL in a JSON value, and its error can quote the text
# around it, so none is saved.
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _holds_control_character(value):
    if isinstance(value, dict):
        return any(
            _holds_control_character(key) or _holds_control_character(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_holds_control_character(item) for item in value)
    return isinstance(value, str) and _CONTROL_CHARACTERS.search(value) is not None


def refuse_control_characters(section, value):
    """Raise OrgConfigTextRefused if a key or text in ``value`` has a control char.

    Call it on what a request sends, before stored credentials are put back
    into it.
    """
    if _holds_control_character(value):
        raise OrgConfigTextRefused(section)


class OrgConfigCiphertextRefused(OrgConfigTextRefused):
    """A section a save sends holds a value in the stored, encrypted form.

    The message names the section only.
    """

    def __init__(self, section):
        ValueError.__init__(
            self,
            f"{section} holds a value in the form stored credentials are kept "
            "in. Enter the credential itself and save again.",
        )
        self.section = section


def _holds_ciphertext(value):
    if isinstance(value, dict):
        return any(_holds_ciphertext(item) for item in value.values())
    if isinstance(value, list):
        return any(_holds_ciphertext(item) for item in value)
    return is_ciphertext(value)


def refuse_ciphertext(section, value):
    """Raise OrgConfigCiphertextRefused if ``value`` holds stored ciphertext.

    No read shows ciphertext, so no client has any to send back, and the push
    would decrypt it for whatever address the request names. Call it on what
    a request sends, before stored credentials are put back into it.
    """
    if _holds_ciphertext(value):
        raise OrgConfigCiphertextRefused(section)


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def _compact(key):
    return re.sub(r"[^a-z0-9]", "", key.lower())


def is_credential_name(key) -> bool:
    """Whether an org config key names a credential."""
    if not isinstance(key, str):
        return False
    return is_secret_name(key) or _compact(key) in _EXTRA_SECRET_NAMES


def _is_headers_name(key):
    return isinstance(key, str) and _compact(key) == "headers"


def _is_address_name(key):
    if not isinstance(key, str):
        return False
    name = _compact(key)
    return name.endswith(("url", "urls", "uri", "uris")) or name in _ADDRESS_NAMES


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------


def _is_secret_param(name):
    lowered = unquote_plus(name).lower()
    return any(part in lowered for part in _URL_PARAM_PARTS)


def _masked_params(text):
    if not text or "=" not in text:
        return text
    # The separators stay at the odd places, so the text is rebuilt as it was.
    parts = _PARAM_SEPARATORS.split(text)
    for index in range(0, len(parts), 2):
        name, sep, value = parts[index].partition("=")
        if sep and value and _is_secret_param(name):
            parts[index] = f"{name}{sep}{ENCRYPTED_SENTINEL}"
    return "".join(parts)


def _webhook_kept_segments(host, segments):
    """How many leading path segments of a known webhook URL hold no key.

    None for a URL that is not a known webhook form. ``segments`` start with
    the empty segment before the path's first "/".
    """
    if host == "hooks.slack.com" or host.endswith(".webhook.office.com"):
        return 2
    if host == "outlook.office.com":
        if len(segments) > 1 and segments[1].lower() == "webhook":
            return 2
        return None
    discord = host in ("discord.com", "discordapp.com")
    if discord or host.endswith((".discord.com", ".discordapp.com")):
        lowered = [segment.lower() for segment in segments]
        if "webhooks" in lowered:
            # The webhook id stays; the token after it is the key.
            return lowered.index("webhooks") + 2
    return None


def _character_class(character):
    if character.isalpha():
        return "letter"
    if character.isdigit():
        return "digit"
    return "other"


def _is_path_key(segment):
    """Whether one path segment (text between two "/") reads as a key."""
    if _BOT_TOKEN.fullmatch(segment):
        return True
    if len(segment) >= _PATH_KEY_LENGTH:
        return True
    if len(segment) < _MIXED_PATH_KEY_LENGTH:
        return False
    return len({_character_class(character) for character in segment}) >= 2


def _masked_path(host, path, keys):
    """``path`` with its key segments masked; ``keys`` allows the general rule.

    A value with no "//" (a host and port, as a cache address has) is all
    path to urlsplit, so the general rule is not applied to it.
    """
    segments = path.split("/")
    keep = _webhook_kept_segments(host, segments)
    if keep is not None:
        if not any(segments[keep:]):
            return path
        return "/".join([*segments[:keep], ENCRYPTED_SENTINEL])
    if not keys:
        return path
    masked = [ENCRYPTED_SENTINEL if _is_path_key(part) else part for part in segments]
    return "/".join(masked)


def mask_url(value):
    """``value`` with every credential it carries shown as the sentinel.

    Replaced are:

    - the whole user information;
    - the value of each query or fragment parameter whose name names a
      credential ("&" and ";" both separate parameters);
    - the key part of the path of a known webhook URL (Slack, Discord,
      Microsoft Teams);
    - in any other URL with a host ("//"), each path segment that reads as
      a key: a bot token ("bot", digits, ":" and the key), any segment of 24
      characters or more, and a segment of 16 characters or more that mixes
      at least two of letters, digits and other characters. Segments are
      split on "/" only, so "=" padding and "%2B"-style escapes count as
      characters of the segment.

    Segments shorter than 16 characters, and segments of one class shorter
    than 24, are not recognised as keys. A value that is not a string, or
    that cannot be parsed, is replaced whole. A URL with nothing to replace
    is returned as it is, and masking a masked URL changes nothing.
    """
    if value is None or value == "":
        return value
    if not isinstance(value, str):
        return ENCRYPTED_SENTINEL
    try:
        parts = urlsplit(value)
        # Reading the port raises for a port that is not a number.
        _ = parts.port
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return ENCRYPTED_SENTINEL
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{ENCRYPTED_SENTINEL}@{netloc.rpartition('@')[2]}"
    masked = parts._replace(
        netloc=netloc,
        path=_masked_path(host, parts.path, keys=bool(parts.netloc)),
        query=_masked_params(parts.query),
        fragment=_masked_params(parts.fragment),
    )
    if masked == parts:
        return value
    return urlunsplit(masked)


def _masked_address(value):
    if isinstance(value, list):
        return [mask_url(item) for item in value]
    if isinstance(value, dict):
        return _masked(value, secret_named=True)
    return mask_url(value)


# ---------------------------------------------------------------------------
# Entries
# ---------------------------------------------------------------------------


class _Unmatched(str):
    """The label of a list entry that no stored entry can be matched to.

    It has no name or id, or shares one with another entry.
    """


def _collections(section, path=None):
    return [
        collection
        for collection in _COLLECTIONS
        if collection.section == section and path in (None, collection.path)
    ]


def _value_at(value, path):
    """The value at ``path`` in ``value``; a missing key reads as None."""
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _replace_at(value, path, change):
    if not isinstance(value, dict) or path[0] not in value:
        return value
    copied = dict(value)
    inner = value[path[0]]
    if len(path) == 1:
        copied[path[0]] = change(inner)
    else:
        copied[path[0]] = _replace_at(inner, path[1:], change)
    return copied


def _sink_identity(entry):
    kind = entry.get("type") or "stdout"
    name = entry.get("name")
    if isinstance(name, str) and name:
        return f"{kind}:{name}"
    url = entry.get("url")
    shown = mask_url(url.strip()) if isinstance(url, str) else ""
    return f"{kind} {shown} {entry.get('path') or ''}"


def _list_identity(collection, entry):
    if not isinstance(entry, dict):
        return None
    if collection.match == "sink":
        return _sink_identity(entry)
    value = entry.get(collection.match)
    return value if isinstance(value, str) and value else None


def _list_ids(collection, container):
    """Each list entry's id: its identity, or an _Unmatched label.

    Audit sinks have no name, so two sinks whose urls differ only in a masked
    part read the same. Such sinks are told apart by their order within the
    group, and the id carries the group's size: a save that sends the group
    with as many sinks as are stored matches them in order, and one that adds
    or drops a sink of the group matches none of them. Every sink in a group
    goes to the same masked address. A group that mixes sinks sent back as a
    read shows them with sinks sent in full is a membership change, so none of
    its sinks is matched and a sentinel in it is refused.
    """
    identities = [_list_identity(collection, entry) for entry in container]
    counts = Counter(identities)
    mixed = set()
    if collection.match == "sink":
        holding: dict[str, set[bool]] = {}
        for identity, entry in zip(identities, container, strict=True):
            if identity is not None and counts[identity] > 1:
                holding.setdefault(identity, set()).add(_holds_sentinel(entry))
        mixed = {identity for identity, kinds in holding.items() if len(kinds) > 1}
    seen: Counter[str] = Counter()
    ids = []
    for index, identity in enumerate(identities):
        if identity is not None and counts[identity] == 1:
            ids.append(identity)
        elif (
            identity is not None
            and collection.match == "sink"
            and identity not in mixed
        ):
            ids.append(f"{identity} #{seen[identity]}/{counts[identity]}")
            seen[identity] += 1
        else:
            ids.append(_Unmatched(f"[{index}]"))
    return ids


def _map_entries(collection, value, change):
    """``value`` with each entry of ``collection`` replaced by ``change(id, entry)``."""

    def apply(container):
        if not collection.entries:
            return change(".".join(collection.path), container)
        if isinstance(container, dict):
            return {key: change(str(key), entry) for key, entry in container.items()}
        if isinstance(container, list):
            ids = _list_ids(collection, container)
            return [change(ids[index], entry) for index, entry in enumerate(container)]
        return container

    return _replace_at(value, collection.path, apply)


def _entries_by_id(collection, value):
    """The entries of ``collection`` in the section ``value`` that have an id."""
    found = {}
    container = _value_at(value, collection.path)
    if not collection.entries:
        if container is not None:
            found[".".join(collection.path)] = container
    elif isinstance(container, dict):
        for key, entry in container.items():
            found[str(key)] = entry
    elif isinstance(container, list):
        for entry_id, entry in zip(
            _list_ids(collection, container), container, strict=True
        ):
            if not isinstance(entry_id, _Unmatched):
                found[entry_id] = entry
    return found


# ---------------------------------------------------------------------------
# Masking
# ---------------------------------------------------------------------------


def _masked(value, secret_named=False):
    if isinstance(value, dict):
        return {key: _masked_item(key, item) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked(item, secret_named) for item in value]
    if secret_named and isinstance(value, str) and value:
        return ENCRYPTED_SENTINEL
    return value


def _masked_item(key, item):
    if is_credential_name(key):
        # A dict is never replaced, even under a secret name such as "auth":
        # each of its keys says whether its own value is a credential.
        return _masked(item, secret_named=True)
    if _is_headers_name(key) and isinstance(item, dict):
        # Every header value is shown as the sentinel, whatever its name.
        return {name: _masked(value, secret_named=True) for name, value in item.items()}
    if _is_address_name(key):
        return _masked_address(item)
    return _masked(item)


def _is_url_field(key):
    return _is_address_name(key) and not is_credential_name(key)


def _masked_urls_and_headers(value):
    """``value`` with URL credentials and header values masked, nothing else."""
    if isinstance(value, dict):
        masked = {}
        for key, item in value.items():
            if _is_headers_name(key) and isinstance(item, dict):
                masked[key] = {
                    name: _masked(header, secret_named=True)
                    for name, header in item.items()
                }
            elif _is_url_field(key):
                masked[key] = _masked_address(item)
            else:
                masked[key] = _masked_urls_and_headers(item)
        return masked
    if isinstance(value, list):
        return [_masked_urls_and_headers(item) for item in value]
    return value


def _masked_entry(collection, entry_id, entry):
    if collection.urls_and_headers_only:
        return _masked_urls_and_headers(entry)
    return _masked(entry)


def mask_org_config_secrets(section, value):
    """A copy of an org config section showing every credential as the sentinel.

    Only the entries ``_COLLECTIONS`` lists for ``section`` change; everything
    else is copied as it is. A section that is not a dict is returned as it
    is.
    """
    if section == "alerting":
        # An alert channel's URL can be stored encrypted. It reads as the URL
        # it holds would, credentials masked, and never as ciphertext.
        masked = _readable_alerting(value, unreadable=ENCRYPTED_SENTINEL)
    else:
        masked = copy.deepcopy(value)
    for collection in _collections(section):
        masked = _map_entries(collection, masked, partial(_masked_entry, collection))
    return masked


# ---------------------------------------------------------------------------
# Restoring
# ---------------------------------------------------------------------------


def _holds_sentinel(value):
    if isinstance(value, dict):
        return any(_holds_sentinel(item) for item in value.values())
    if isinstance(value, list):
        return any(_holds_sentinel(item) for item in value)
    return isinstance(value, str) and ENCRYPTED_SENTINEL in value


def _urls_and_headers(value):
    """The values of URL fields and header maps in ``value``, at any depth."""
    if isinstance(value, dict):
        found = []
        for key, item in value.items():
            is_headers = _is_headers_name(key) and isinstance(item, dict)
            if is_headers or _is_url_field(key):
                found.append(item)
            else:
                found.extend(_urls_and_headers(item))
        return found
    if isinstance(value, list):
        return [found for item in value for found in _urls_and_headers(item)]
    return []


def _holds_kept_sentinel(collection, entry):
    """Whether ``entry`` holds a sentinel this module puts back."""
    if collection.urls_and_headers_only:
        return _holds_sentinel(_urls_and_headers(entry))
    return _holds_sentinel(entry)


def _comparable(value, address, default):
    if address and isinstance(value, str):
        value = value.strip()
    elif address and isinstance(value, list):
        value = [item.strip() if isinstance(item, str) else item for item in value]
    if value is None or value == "" or value == []:
        return default
    return value


def _target_changed(sent, stored, address=False, default=None):
    """Whether a target field changed between ``stored`` and ``sent``.

    Missing, None, "" and [] are the same and read as ``default``. An
    address is compared without surrounding whitespace. It is compared as
    sent, so any change counts, unless it holds the sentinel itself: then
    both are compared with their credentials masked.
    """
    sent = _comparable(sent, address, default)
    stored = _comparable(stored, address, default)
    if address and _holds_sentinel(sent):
        return _masked_address(sent) != _masked_address(stored)
    return sent != stored


def _shown_target(collection, stored):
    """A stored target as a read shows it: one stored encrypted (an alert
    channel's URL, an Azure connection string) is the value it holds, or the
    sentinel when it cannot be read."""
    if collection.section not in ("alerting", "cache"):
        return stored
    kind, clear = _read_stored(stored)
    return ENCRYPTED_SENTINEL if kind == UNREADABLE else clear


def _targets_changed(collection, incoming, stored):
    for path in collection.targets:
        sent = _value_at(incoming, path)
        if collection.urls_and_headers_only:
            # Compared exactly, with the credentials in it masked.
            if _masked_address(sent) != _masked_address(_value_at(stored, path)):
                return True
            continue
        if sent == ENCRYPTED_SENTINEL:
            # A target that is itself a credential, sent back as the
            # sentinel, takes its stored value: it is unchanged.
            continue
        if _target_changed(
            sent,
            _shown_target(collection, _value_at(stored, path)),
            _is_address_name(path[-1]),
            collection.defaults.get(path),
        ):
            return True
    return False


def _restored_address(incoming, stored, collection, entry_id):
    shown = _shown_target(collection, stored)
    if not isinstance(incoming, str) or ENCRYPTED_SENTINEL not in incoming:
        if shown != stored and incoming == shown:
            # Sent back as read, nothing in it masked: it stays encrypted.
            return stored
        return incoming
    if stored is None or stored == "":
        raise OrgConfigSecretMissing(collection.section, entry_id)
    if incoming.strip() == str(mask_url(shown)).strip():
        return stored
    # Credentials are kept only with the address they were saved for.
    raise OrgConfigSecretTargetChanged(collection.section, entry_id)


def _restored(incoming, stored, collection, entry_id, address=False, plain=False):
    """``incoming`` with each sentinel replaced by the value at its place.

    ``address`` marks a value held under an address name. ``plain`` marks
    the values of a header map, which are never addresses, whatever the
    header is named.
    """
    if isinstance(incoming, dict):
        stored = stored if isinstance(stored, dict) else {}
        restored = {}
        for key, item in incoming.items():
            is_headers = _is_headers_name(key) and isinstance(item, dict)
            is_address = (
                not plain
                and not is_headers
                and _is_address_name(key)
                and not is_credential_name(key)
            )
            restored[key] = _restored(
                item,
                stored.get(key),
                collection,
                entry_id,
                is_address,
                plain or is_headers,
            )
        return restored
    if isinstance(incoming, list):
        stored = stored if isinstance(stored, list) else []
        return [
            _restored(
                item,
                stored[index] if index < len(stored) else None,
                collection,
                entry_id,
                address,
                plain,
            )
            for index, item in enumerate(incoming)
        ]
    if address:
        return _restored_address(incoming, stored, collection, entry_id)
    if incoming == ENCRYPTED_SENTINEL:
        if collection.urls_and_headers_only and not plain:
            # Not a URL or header value: agentcc.mcp_settings keeps it.
            return incoming
        if isinstance(stored, str) and stored and stored != ENCRYPTED_SENTINEL:
            return stored
        raise OrgConfigSecretMissing(collection.section, entry_id)
    return incoming


def _restore_entry(collection, entry_id, incoming, stored):
    if (
        isinstance(stored, dict)
        and _holds_kept_sentinel(collection, incoming)
        and _targets_changed(collection, incoming, stored)
    ):
        raise OrgConfigSecretTargetChanged(collection.section, entry_id)
    return _restored(incoming, stored, collection, entry_id)


def _restore_matched(collection, stored_entries, entry_id, entry):
    stored = None
    if not isinstance(entry_id, _Unmatched):
        stored = stored_entries.get(entry_id)
    return _restore_entry(collection, entry_id, entry, stored)


def restore_entry_secrets(section, entry_id, incoming, stored, path=None):
    """``incoming`` entry with each sentinel replaced by the value ``stored`` holds.

    ``stored`` is the saved entry with the same id, or None; ``path`` picks
    the collection of ``section`` when it has several. An entry that holds a
    sentinel and changes any of its targets (the address, the auth type or
    header, a bucket) raises OrgConfigSecretTargetChanged: a
    credential sent with such a change must be a new one. A sentinel whose
    place in ``stored`` holds no non-empty string raises
    OrgConfigSecretMissing.
    """
    collection = _collections(section, path)[0]
    return _restore_entry(collection, entry_id, incoming, stored)


def restore_org_config_secrets(section, incoming, stored):
    """The ``incoming`` section with each sentinel replaced by the stored value.

    Each entry of ``incoming`` is matched to the stored entry with the same
    id, in ``stored``, the section saved now, and each sentinel in it takes
    the value at the same place there. A sentinel with no non-empty stored
    string at its place, in an entry that matches no stored entry, or in an
    entry that changes one of its targets, raises OrgConfigSecretMissing (or
    its subclass), and nothing is to be saved.
    """
    restored = incoming
    for collection in _collections(section):
        stored_entries = _entries_by_id(collection, stored)
        change = partial(_restore_matched, collection, stored_entries)
        restored = _map_entries(collection, restored, change)
    return restored


# ---------------------------------------------------------------------------
# MCP servers
# ---------------------------------------------------------------------------


def _refuse_mcp_text(sent, what):
    """Refuse NUL or non-UTF-8 text in MCP settings as agentcc.mcp_settings does.

    It runs before anything is put back, so a save gets the refusal that
    module words, naming paths only, and not one from this module.
    """
    # Imported here: the serializers package imports this module.
    from agentcc.serializers.provider_credential import (
        nul_character_error,
        unencodable_text_error,
    )

    reason = nul_character_error(sent, what) or unencodable_text_error(sent, what)
    if reason:
        raise MCPTextRefused(reason)


def restore_mcp_secrets(incoming, stored):
    """``incoming`` MCP section with URL credentials and header values put back.

    ``stored`` is the MCP section of the active version, or None. Each
    server is matched by its ID, and a placeholder in its URL or a header
    value is kept only while its URL, credentials masked, is the one saved.
    auth.token and auth.key are left for
    agentcc.mcp_settings.mcp_with_saved_credentials, to be run on the result:
    it compares the URL as saved, so the URL is put back first. NUL or
    non-UTF-8 text raises MCPTextRefused before anything else, as that
    function would.
    """
    _refuse_mcp_text(incoming, "mcp")
    return restore_org_config_secrets("mcp", incoming, stored)


def restore_mcp_server_secrets(server_id, incoming, stored):
    """One MCP server's ``incoming`` settings, URL credentials and headers put back.

    ``stored`` is the server of the same ID in the active version, or None.
    See ``restore_mcp_secrets``; run
    agentcc.mcp_settings.mcp_server_with_saved_credentials on the result.
    """
    _refuse_mcp_text(incoming, f"mcp.servers.{server_id}")
    return restore_entry_secrets("mcp", server_id, incoming, stored)


# ---------------------------------------------------------------------------
# Comparing versions
# ---------------------------------------------------------------------------


def _collect_hidden(raw, masked, path, found):
    if isinstance(raw, dict) and isinstance(masked, dict):
        for key, item in raw.items():
            _collect_hidden(item, masked.get(key), (*path, key), found)
    elif isinstance(raw, list) and isinstance(masked, list):
        for index, item in enumerate(raw):
            shown = masked[index] if index < len(masked) else None
            _collect_hidden(item, shown, (*path, index), found)
    elif raw != masked:
        found[path] = (masked, raw)


def _hidden_values(collection, entry):
    """What a read of ``entry`` shows and holds where the two differ, by place."""
    found: dict[tuple[object, ...], tuple[object, object]] = {}
    _collect_hidden(entry, _masked_entry(collection, "", entry), (), found)
    return found


def _changed_places(collection, old_entry, new_entry):
    """Places where reads of both entries show the same and the values differ."""
    old_hidden = _hidden_values(collection, old_entry)
    return [
        place
        for place, (shown, raw) in _hidden_values(collection, new_entry).items()
        if place in old_hidden
        and old_hidden[place][0] == shown
        and old_hidden[place][1] != raw
    ]


def _changed_where_reads_match(collection, old_entry, new_entry):
    return bool(_changed_places(collection, old_entry, new_entry))


def _unmatched_entries(collection, value):
    """The list entries of ``collection`` no id matches, in their order."""
    container = _value_at(value, collection.path)
    if not collection.entries or not isinstance(container, list):
        return []
    ids = _list_ids(collection, container)
    return [
        entry
        for entry_id, entry in zip(ids, container, strict=True)
        if isinstance(entry_id, _Unmatched)
    ]


def credentials_changed(section, old, new):
    """Whether a credential differs between ``old`` and ``new`` where reads match.

    A read shows both as the sentinel at the same place of the same entry, so
    a diff of the masked sections cannot show the change. List entries no id
    matches (no name, or one shared with another entry) are compared in their
    order. A credential stored encrypted is compared by the value it holds:
    encrypting one, in place or by a save, does not change it.
    """
    old, new = _with_clear_secrets(section, old), _with_clear_secrets(section, new)
    for collection in _collections(section):
        before = _entries_by_id(collection, old)
        for entry_id, entry in _entries_by_id(collection, new).items():
            old_entry = before.get(entry_id)
            if old_entry is None:
                continue
            if _changed_where_reads_match(collection, old_entry, entry):
                return True
        pairs = zip(
            _unmatched_entries(collection, old),
            _unmatched_entries(collection, new),
            strict=False,
        )
        for old_entry, new_entry in pairs:
            if _changed_where_reads_match(collection, old_entry, new_entry):
                return True
    return False


def _set_at(value, place, item):
    for key in place[:-1]:
        value = value[key]
    value[place[-1]] = item


def mask_mcp_diff_pair(old, new, shown_old, shown_new):
    """A diff's two MCP sections with URL credentials and header values masked.

    ``shown_old`` and ``shown_new`` are the two as
    agentcc.mcp_settings.masked_mcp_pair shows them, auth.token and auth.key
    masked; ``old`` and ``new`` are the sections as stored. A URL or header
    value that differs where both reads match shows in the new one as
    MCP_CREDENTIAL_CHANGED, as a changed token does, never as either value.
    """
    collection = _collections("mcp")[0]
    shown_old = mask_org_config_secrets("mcp", shown_old)
    shown_new = mask_org_config_secrets("mcp", shown_new)
    shown_entries = _entries_by_id(collection, shown_new)
    before = _entries_by_id(collection, old)
    for entry_id, entry in _entries_by_id(collection, new).items():
        old_entry = before.get(entry_id)
        shown = shown_entries.get(entry_id)
        if old_entry is None or not isinstance(shown, dict):
            continue
        for place in _changed_places(collection, old_entry, entry):
            _set_at(shown, place, MCP_CREDENTIAL_CHANGED)
    return shown_old, shown_new


def _guardrail_check_entries(guardrails: object) -> list[tuple[object, dict]]:
    """(name, check) for each entry of a guardrails section's checks and rules.

    A checks map gives each check its key as the name; a list gives the
    check's own ``name``. These are the entries the upgrade moves plain-text
    credentials out of (``encrypt_stored_guardrail_secrets``).
    """
    if not isinstance(guardrails, dict):
        return []
    entries: list[tuple[object, dict]] = []
    checks = guardrails.get("checks")
    if isinstance(checks, dict):
        entries.extend(
            (name, check) for name, check in checks.items() if isinstance(check, dict)
        )
    elif isinstance(checks, list):
        entries.extend(
            (check.get("name"), check) for check in checks if isinstance(check, dict)
        )
    rules = guardrails.get("rules")
    if isinstance(rules, list):
        entries.extend(
            (rule.get("name"), rule) for rule in rules if isinstance(rule, dict)
        )
    return entries


def _check_secret_places(check: dict) -> list[dict]:
    """The dicts of one check that can hold a credential: itself and its config."""
    places = [check]
    if isinstance(check.get("config"), dict):
        places.append(check["config"])
    return places


def _decrypted_blob(blob: bytes | memoryview | None) -> dict | None:
    """A policy's decrypted credentials, or None when the blob cannot be read."""
    from integrations.services.credentials import CredentialManager

    if not blob:
        return {}
    try:
        value = CredentialManager.decrypt(bytes(blob))
    except (TypeError, ValueError):
        # Missing or changed key, or a blob that is not ours.
        return None
    return value if isinstance(value, dict) else None


def _paged(queryset, batch_size: int):
    """Rows of ``queryset`` in primary-key pages, with no long transaction."""
    last_pk = None
    while True:
        page_qs = queryset.order_by("pk")
        if last_pk is not None:
            page_qs = page_qs.filter(pk__gt=last_pk)
        page = list(page_qs[:batch_size])
        if not page:
            return
        yield from page
        last_pk = page[-1].pk


def _single_valued_plaintext_keys(check: dict, held: dict) -> set[str]:
    """The plain-text credential keys of one check that hold a single value.

    The encrypted blob keeps one value per check name and key, but a check can
    hold the same key at its top level and in its config. A key whose places
    disagree (two different plain texts, or a plain text and a placeholder
    standing for a different encrypted value) keeps its plain text, so moving
    it never overwrites one of the values.
    """
    values: dict[str, list] = {}
    plain: set[str] = set()
    for place in _check_secret_places(check):
        for key, value in place.items():
            if is_plaintext_guardrail_secret(key, value):
                plain.add(key)
                values.setdefault(key, []).append(value)
            elif value == ENCRYPTED_SENTINEL and key in held:
                values.setdefault(key, []).append(held[key])
    return {key for key in plain if all(v == values[key][0] for v in values[key])}


def _encrypt_policy_plaintext(policy) -> int:
    """Move a policy's plain-text check credentials into its encrypted blob.

    Returns how many values moved. The plain text wins over an encrypted value
    already held for the same check and key that no placeholder of the check
    stands for: it is what the gateway was being sent. A name saved more than
    once is left alone (a push never fills it), and so is a row whose blob
    cannot be decrypted and a key whose places in one check disagree
    (``_single_valued_plaintext_keys``), so nothing is lost.
    """
    from agentcc.guardrail_settings import ambiguous_check_names
    from integrations.services.credentials import CredentialManager

    checks = policy.checks
    if not isinstance(checks, list) or not contains_plaintext_guardrail_secret(
        {"checks": checks}
    ):
        return 0
    stored = _decrypted_blob(policy.encrypted_check_configs)
    if stored is None:
        return 0
    repeated = ambiguous_check_names(checks)
    new_checks = copy.deepcopy(checks)
    found: dict[str, dict[str, str]] = {}
    for check in new_checks:
        if not isinstance(check, dict):
            continue
        name = check.get("name")
        if not isinstance(name, str) or not name or name in repeated:
            continue
        held = stored.get(name)
        movable = _single_valued_plaintext_keys(
            check, held if isinstance(held, dict) else {}
        )
        for place in _check_secret_places(check):
            for key, value in list(place.items()):
                if key in movable and is_plaintext_guardrail_secret(key, value):
                    found.setdefault(name, {})[key] = value
                    place[key] = ENCRYPTED_SENTINEL
    if not found:
        return 0
    for name, values in found.items():
        held = stored.get(name)
        stored[name] = {**(held if isinstance(held, dict) else {}), **values}
    try:
        blob = CredentialManager.encrypt(stored)
    except (TypeError, ValueError):
        # No usable encryption key: keep the plain text (a push still sends
        # it) rather than fail the upgrade.
        return 0
    type(policy)._base_manager.filter(pk=policy.pk).update(
        checks=new_checks,
        encrypted_check_configs=blob,
    )
    policy.checks = new_checks
    return sum(len(values) for values in found.values())


def _encrypt_config_plaintext(config, policy_model, policies: dict) -> int:
    """Replace an org config's plain-text check credentials with the placeholder.

    Only a value a push puts back unchanged is replaced: the check links a
    policy of the same org (``_policy``) that holds the same value for that
    check name and destination. Anything else keeps its plain text, which a
    push sends as before. Returns how many values were replaced.
    """
    from agentcc.services.config_push import _inject_guardrail_credentials

    guardrails = config.guardrails
    if not contains_plaintext_guardrail_secret(guardrails):
        return 0
    new_guardrails = copy.deepcopy(guardrails)
    replaced = 0
    for name, check in _guardrail_check_entries(new_guardrails):
        pid = check.get("_policy")
        if not name or not pid:
            continue
        places = [
            (place, key)
            for place in _check_secret_places(check)
            for key, value in place.items()
            if is_plaintext_guardrail_secret(key, value)
        ]
        if not places:
            continue
        pid = str(pid)
        if pid not in policies:
            policies[pid] = (
                policy_model._base_manager.filter(
                    pk=pid, organization_id=config.organization_id
                ).first()
                if _is_uuid(pid)
                else None
            )
        policy = policies[pid]
        if policy is None:
            continue
        candidate = copy.deepcopy(check)
        for place in _check_secret_places(candidate):
            for key, value in list(place.items()):
                if is_plaintext_guardrail_secret(key, value):
                    place[key] = ENCRYPTED_SENTINEL
        # The placeholder is kept only when a push sends exactly what it sent
        # before: both versions are filled the way a push fills them.
        pushed_before = {name: copy.deepcopy(check)}
        pushed_after = {name: copy.deepcopy(candidate)}
        for pushed in (pushed_before, pushed_after):
            _inject_guardrail_credentials(
                pushed, config.organization_id, policies=[policy]
            )
        if pushed_after != pushed_before:
            continue
        check.clear()
        check.update(candidate)
        replaced += len(places)
    if replaced:
        type(config)._base_manager.filter(pk=config.pk).update(
            guardrails=new_guardrails
        )
    return replaced


def _is_uuid(value: str) -> bool:
    import uuid

    try:
        uuid.UUID(value)
    except (TypeError, ValueError):
        return False
    return True


def encrypt_stored_guardrail_secrets(
    policy_model, config_model, *, batch_size: int = 500
) -> dict[str, int]:
    """Encrypt guardrail credentials that existing rows hold in plain text.

    Run by a data migration when a key joins ``SENSITIVE_KEYS``: reads mask
    every such value, and a save keeps a masked value only when an encrypted
    copy exists. Policies go first, so each org config placeholder points at an
    encrypted value its linked policy already holds. Rows are read in
    primary-key pages, each written on its own; a second run changes nothing.
    """
    page_size = max(1, int(batch_size))
    stats = {"policy_values": 0, "config_values": 0}
    for policy in _paged(policy_model._base_manager.all(), page_size):
        stats["policy_values"] += _encrypt_policy_plaintext(policy)
    for config in _paged(config_model._base_manager.all(), page_size):
        # Policies are looked up per org config row, so the cache stays small.
        stats["config_values"] += _encrypt_config_plaintext(config, policy_model, {})
    return stats


def _is_guardrail_secret_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    if key in SENSITIVE_KEYS or is_secret_name(key):
        return True
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return normalized in _EXTRA_SECRET_NAMES


def contains_plaintext_guardrail_secret(node: object) -> bool:
    """Whether ``node`` holds a guardrail credential in plain text, at any depth.

    Uses the one rule a save encrypts by (``is_plaintext_guardrail_secret``),
    so anything this finds a read masks and a save can restore.
    """
    if isinstance(node, dict):
        return any(
            is_plaintext_guardrail_secret(key, item)
            or contains_plaintext_guardrail_secret(item)
            for key, item in node.items()
        )
    if isinstance(node, list):
        return any(contains_plaintext_guardrail_secret(item) for item in node)
    return False


def _mask_guardrail_node(node: object) -> object:
    if isinstance(node, dict):
        return {
            key: (
                ENCRYPTED_SENTINEL
                if is_plaintext_guardrail_secret(key, item)
                else _mask_guardrail_node(item)
            )
            for key, item in node.items()
        }
    if isinstance(node, list):
        return [_mask_guardrail_node(item) for item in node]
    return node


def mask_guardrail_secrets(guardrails: object) -> object:
    """A copy of a guardrails section with each stored credential masked.

    Masks exactly what a save encrypts (``is_plaintext_guardrail_secret``), at
    every depth: nested check and rule configs (``checks.<name>.config.auth.
    api_key``, ``config.headers.Authorization``), credentials one level up
    (``checks.<name>.api_key``) and on the section itself. A mapping is walked,
    never masked whole, so check names and settings such as ``max_secrets``
    stay as they are. A save that sends the placeholder back keeps the
    encrypted value.
    """
    if not isinstance(guardrails, dict):
        return guardrails
    return _mask_guardrail_node(copy.deepcopy(guardrails))


def scrub_existing_guardrail_secrets(organization=None) -> dict[str, int]:
    """Scrub plaintext guardrail credentials from existing AgentccOrgConfig rows.

    Encrypts any extracted secrets into the organization's ``__ui_guardrails__``
    ``AgentccGuardrailPolicy`` and replaces plaintext values in
    ``AgentccOrgConfig.guardrails`` with ``ENCRYPTED_SENTINEL``.
    """
    from django.db import transaction

    from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
    from agentcc.models.org_config import AgentccOrgConfig
    from agentcc.serializers.guardrail_policy import (
        _decrypt_secrets,
        _encrypt_secrets,
        _extract_secrets,
    )

    qs = AgentccOrgConfig.no_workspace_objects.filter(deleted=False)
    if organization is not None:
        qs = qs.filter(organization=organization)

    rows_scanned = 0
    rows_scrubbed = 0
    secrets_migrated = 0

    for cfg in qs.select_related("organization"):
        rows_scanned += 1
        guardrails = cfg.guardrails
        if not isinstance(guardrails, dict) or not contains_plaintext_guardrail_secret(
            guardrails
        ):
            continue

        extracted: dict[str, dict[str, object]] = {}
        raw_checks = guardrails.get("checks")
        raw_rules = guardrails.get("rules")
        if isinstance(raw_checks, dict):
            as_list = [
                {**copy.deepcopy(cd), "name": name}
                for name, cd in raw_checks.items()
                if isinstance(cd, dict)
            ]
            _, s_map = _extract_secrets(as_list)
            extracted.update(s_map)
        elif isinstance(raw_checks, list):
            _, s_map = _extract_secrets(raw_checks)
            extracted.update(s_map)
        if isinstance(raw_rules, list):
            _, s_map = _extract_secrets(raw_rules)
            for k, v in s_map.items():
                extracted.setdefault(k, {}).update(v)

        scrubbed_guardrails = mask_guardrail_secrets(guardrails)
        with transaction.atomic():
            if extracted:
                policy, _ = (
                    AgentccGuardrailPolicy.no_workspace_objects.select_for_update().get_or_create(
                        organization=cfg.organization,
                        name="__ui_guardrails__",
                        deleted=False,
                        defaults={
                            "checks": [],
                            "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                            "is_active": True,
                        },
                    )
                )
                merged = _decrypt_secrets(policy.encrypted_check_configs)
                for check_name, check_secrets in extracted.items():
                    merged.setdefault(check_name, {}).update(check_secrets)
                    secrets_migrated += len(check_secrets)
                policy.encrypted_check_configs = _encrypt_secrets(merged)
                policy.save(update_fields=["encrypted_check_configs", "updated_at"])

            cfg.guardrails = scrubbed_guardrails
            cfg.save(update_fields=["guardrails", "updated_at"])
            rows_scrubbed += 1

    return {
        "rows_scanned": rows_scanned,
        "rows_scrubbed": rows_scrubbed,
        "secrets_migrated": secrets_migrated,
    }


MASK_STEM = "__encrypted__"
_MASK_FINGERPRINT_LEN = 16
_MASK_TOKEN_RE = re.compile(
    re.escape(MASK_STEM) + rf"(?:[0-9a-f]{{{_MASK_FINGERPRINT_LEN}}})?"
)
_MCP_MANAGED_TOOLS_SECTIONS = ("managed_tools", "managedTools")


def is_mask(value: object) -> bool:
    """Return True when ``value`` is a read-back secret mask sentinel."""
    return isinstance(value, str) and _MASK_TOKEN_RE.fullmatch(value) is not None


def _clear_mcp_secret_leaf(container: dict[str, object], key: str) -> None:
    """Decrypt an inline ``enc::`` ciphertext leaf in place, or drop an unreadable one."""
    from agentcc.models.mcp_credential import _is_fernet_token
    from agentcc.services.credential_manager import ENCRYPTED_PREFIX, decrypt_token

    value = container.get(key)
    if not isinstance(value, str) or not value.startswith(ENCRYPTED_PREFIX):
        return
    try:
        container[key] = decrypt_token(value)
    except Exception:  # noqa: BLE001 - unreadable ciphertext is dropped rather than sent literally
        if _is_fernet_token(value[len(ENCRYPTED_PREFIX) :]):
            del container[key]


def clear_mcp_secrets(mcp):
    """Return a deep copy of an ``mcp`` section with inline ``enc::`` secrets decrypted.

    Well-formed Fernet tokens that cannot be decrypted with the current key are
    removed (matching push behavior), while clear values are preserved as-is.
    The input ``mcp`` mapping is never mutated.
    """
    if not isinstance(mcp, Mapping):
        return mcp
    clear = copy.deepcopy(dict(mcp))
    servers = clear.get("servers")
    if isinstance(servers, dict):
        for server in servers.values():
            if not isinstance(server, dict):
                continue
            auth = server.get("auth")
            if isinstance(auth, dict):
                for key in ("token", "key"):
                    if key in auth:
                        _clear_mcp_secret_leaf(auth, key)
            credential = server.get("credential")
            secret = credential.get("secret") if isinstance(credential, dict) else None
            if isinstance(secret, dict) and "value" in secret:
                _clear_mcp_secret_leaf(secret, "value")
    for section in _MCP_MANAGED_TOOLS_SECTIONS:
        managed = clear.get(section)
        credentials = managed.get("credentials") if isinstance(managed, dict) else None
        if isinstance(credentials, dict):
            for entry in credentials.values():
                if not isinstance(entry, dict):
                    continue
                secret = entry.get("secret")
                if isinstance(secret, dict) and "value" in secret:
                    _clear_mcp_secret_leaf(secret, "value")
    return clear


# --- Gateway V2 additive helpers ---


logger = structlog.get_logger(__name__)

SECRET_SECTIONS = ("cache", "a2a", "audit", "alerting", "mcp")

INLINE_SECTIONS = ("cache", "a2a", "audit", "alerting")

ENCRYPTED_PREFIX = "enc::"

MASK_STEM = "__encrypted__"

_FINGERPRINT_LEN = 16

SECRET_NOT_KEPT = "secret_not_kept"

SECRET_ORIGIN_CHANGED = "secret_origin_changed"

_DEFAULT_PORTS = {"http": 80, "https": 443, "ftp": 21}


class SecretNotKept(OrgConfigRejected):
    """A read-back mask names no stored secret, so there is nothing to keep."""

    code = SECRET_NOT_KEPT

    def __init__(self, pointer, reason=None):
        self.reason = reason
        self.pointer = pointer
        super().__init__(
            f"{pointer} was sent as a placeholder, but no secret is stored "
            "there to keep. Enter the value, or remove the field."
        )


class SecretOriginChanged(OrgConfigRejected):
    """A kept secret's URL moved to another origin, so it is not kept."""

    code = SECRET_ORIGIN_CHANGED

    def __init__(self, pointer, url_pointer):
        self.pointer = pointer
        self.url_pointer = url_pointer
        super().__init__(
            f"{url_pointer} sends the stored secret at {pointer} to a host it "
            "was not stored with (another origin, or a host added to a secret "
            "that had none). Enter the secret again, or clear it, before "
            "changing the host."
        )


def _encrypt(clear):
    """``enc::`` plus Fernet ciphertext of ``clear``. Never short-circuits on
    an ``enc::``-looking input: a value a caller sends that happens to look
    like stored ciphertext is opaque plaintext, encrypted again, so decrypting
    it yields that literal string, never another field's secret."""
    blob = CredentialManager.encrypt({"v": clear})
    text = blob.decode("utf-8") if isinstance(blob, bytes) else blob
    return ENCRYPTED_PREFIX + text


def _decrypt(blob):
    """The clear value behind an ``enc::`` ciphertext; ``ValueError`` when it
    cannot be decrypted."""
    raw = blob[len(ENCRYPTED_PREFIX) :]
    data = CredentialManager.decrypt(raw.encode("utf-8"))
    if not isinstance(data, dict) or "v" not in data:
        raise ValueError("unexpected secret blob shape")
    return data["v"]


CLEAR = "clear"  # a clear value, whatever it starts with

CIPHERTEXT = "ciphertext"  # enc:: plus a blob this deployment decrypts

UNREADABLE = "unreadable"  # enc:: plus a well-formed Fernet token it cannot

_FERNET_VERSION = b"\x80"

_FERNET_OVERHEAD = 1 + 8 + 16 + 32  # version, timestamp, IV, HMAC

_AES_BLOCK = 16


def _fernet_shaped(text):
    """Whether ``text`` is structurally a Fernet token (no key needed): the
    urlsafe-base64 of a version byte, timestamp, IV, whole AES blocks and an
    HMAC. A clear secret is never one by accident."""
    try:
        raw = base64.b64decode(text.encode("ascii"), altchars=b"-_", validate=True)
    except (UnicodeEncodeError, ValueError):  # binascii.Error is a ValueError
        return False
    body = len(raw) - _FERNET_OVERHEAD
    return raw[:1] == _FERNET_VERSION and body >= _AES_BLOCK and body % _AES_BLOCK == 0


def _read_stored(value):
    """``(kind, clear)`` for a stored secret leaf: ``(CIPHERTEXT, the clear
    value)`` when it decrypts to a stored blob, ``(UNREADABLE, None)`` for a
    well-formed token that does not, and ``(CLEAR, value)`` for anything else.
    """
    if not isinstance(value, str) or not value.startswith(ENCRYPTED_PREFIX):
        return CLEAR, value
    try:
        return CIPHERTEXT, _decrypt(value)
    except Exception:  # noqa: BLE001 - boundary exception handling
        if _fernet_shaped(value[len(ENCRYPTED_PREFIX) :]):
            return UNREADABLE, None
        return CLEAR, value


def stored_kind(value):
    """``CIPHERTEXT``, ``UNREADABLE`` or ``CLEAR`` (see ``_read_stored``)."""
    return _read_stored(value)[0]


def is_ciphertext(value):
    """Stored ciphertext, readable or not; ``False`` for a clear value, even
    one that starts with ``enc::``."""
    return stored_kind(value) != CLEAR


def _fingerprint(ciphertext):
    return hashlib.sha256(ciphertext.encode("utf-8")).hexdigest()[:_FINGERPRINT_LEN]


class _Slot:
    """One secret leaf: its JSON pointer, the container that holds it, its key
    there, and the pointer of the URL it is bound to (``None`` when a secret
    is not sent to a URL, e.g. an S3 or Azure key, a managed-tool credential).
    ``url`` is the bound URL's current value.

    A self-bound slot is a URL that is itself the secret (an alert channel's
    credential URL): it is sent to the host it names, so the origin rule has
    nothing to compare, and it keeps only a value stored at another
    self-bound slot. ``owner`` names the entry it belongs to, so a blank
    keeps that entry's own URL, never the one that was at its index (a list
    index moves when an earlier entry is removed): ``(name, rank)``, the
    alert channel's name and how many earlier entries of the list carry the
    same name (the console lets two channels share one), or ``(key, 0)`` for
    a name-keyed entry; ``None`` when the name is not a string."""

    __slots__ = (
        "pointer",
        "_container",
        "_key",
        "url_pointer",
        "url",
        "self_bound",
        "owner",
    )

    def __init__(
        self,
        pointer,
        container,
        key,
        url_pointer=None,
        url=None,
        *,
        self_bound=False,
        owner=None,
    ):
        self.pointer = pointer
        self._container = container
        self._key = key
        self.url_pointer = url_pointer
        self.url = url
        self.self_bound = self_bound
        self.owner = owner

    @property
    def value(self):
        return self._container[self._key]

    def set(self, value):
        self._container[self._key] = value

    def delete(self):
        del self._container[self._key]


def _str_items(container, key):
    """``(key, value)`` for every string under ``container[key]`` when it is a
    dict (e.g. a headers map); nothing otherwise."""
    node = container.get(key) if isinstance(container, Mapping) else None
    if not isinstance(node, Mapping):
        return
    for name, value in list(node.items()):
        if isinstance(value, str):
            yield node, name


def _enumerate(value):
    """``(index-or-key, entry)`` for a list or a name-keyed dict of entries."""
    if isinstance(value, list):
        yield from enumerate(value)
    elif isinstance(value, Mapping):
        yield from value.items()


def _bound_url(container, *keys):
    for key in keys:
        value = container.get(key) if isinstance(container, Mapping) else None
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list) and value and isinstance(value[0], str):
            return value[0]
    return None


_PLAIN_PATH_SEGMENT = re.compile(r"[a-z]+(?:[-_.][a-z]+)*")

_PLAIN_PATH_SEGMENT_MAX = 24


def alert_url_carries_credential(channel_type, url):
    """Whether an alert channel's URL carries a credential, so it is a secret
    leaf (REL-FUP item 3).

    Whether a URL holds a token cannot be read from its shape for certain, so
    the rule errs towards secret (a false positive only masks a URL that is
    still delivered):

    - a ``slack``, ``teams`` or ``google_chat`` channel's URL is its
      incoming-webhook credential;
    - so is any URL that does not parse, or that has a user or password, a
      query or a fragment;
    - and any URL with a path segment that is not a plain word (lowercase
      letters joined by ``-``, ``_`` or ``.``, at most 24 characters): a
      Discord, Mattermost, Teams or Zapier hook, an n8n UUID, a long token.

    So ``https://alerts.example.com/hooks/on-call`` stays readable. A token in
    the host name (a per-user subdomain) is not detected.
    """
    if not isinstance(url, str) or not url:
        return False
    if isinstance(channel_type, str) and channel_type.strip().lower() in (
        "slack",
        "teams",
        "google_chat",
    ):
        return True
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 (raises ValueError for a bad port)
    except ValueError:
        return True
    if parts.username is not None or parts.password is not None:
        return True
    if parts.query or parts.fragment:
        return True
    return any(
        segment
        and (
            len(segment) > _PLAIN_PATH_SEGMENT_MAX
            or not _PLAIN_PATH_SEGMENT.fullmatch(segment)
        )
        for segment in parts.path.split("/")
    )


def _alert_url_is_slot(channel):
    """Whether an alert channel's ``url`` is a secret leaf: a credential URL
    in clear, stored ciphertext, a read-back mask, or a blank (which keeps a
    stored one)."""
    value = channel.get("url")
    if not isinstance(value, str):
        return False
    if value == "" or is_mask(value) or is_ciphertext(value):
        return True
    return alert_url_carries_credential(channel.get("type"), value)


_S3_SECRET_KEYS = ("secret_access_key", "secretAccessKey")

_AZURE_SECTIONS = ("azure_blob", "azureBlob")

_AZURE_SECRET_KEYS = ("connection_string", "connectionString", "sas_token", "sasToken")

_API_KEY_KEYS = ("api_key", "apiKey")

_MANAGED_TOOLS_SECTIONS = ("managed_tools", "managedTools")


def iter_secret_slots(sections):
    """Yield a ``_Slot`` for every secret leaf present in ``sections`` (a dict
    keyed by section name). Containers are live, so ``set``/``delete`` write
    through to ``sections``."""
    cache = sections.get("cache")
    if isinstance(cache, Mapping):
        redis = cache.get("redis")
        if isinstance(redis, Mapping) and "password" in redis:
            yield _Slot(
                "/cache/redis/password",
                redis,
                "password",
                "/cache/redis/address",
                _bound_url(redis, "address", "addresses"),
            )
        s3 = cache.get("s3")
        if isinstance(s3, Mapping):
            for key in _S3_SECRET_KEYS:
                if key in s3:
                    yield _Slot(f"/cache/s3/{key}", s3, key)
        for section in _AZURE_SECTIONS:
            azure = cache.get(section)
            if isinstance(azure, Mapping):
                for key in _AZURE_SECRET_KEYS:
                    if key in azure:
                        yield _Slot(f"/cache/{section}/{key}", azure, key)
        semantic = cache.get("semantic")
        if isinstance(semantic, Mapping):
            for backend in ("qdrant", "weaviate", "pinecone"):
                node = semantic.get(backend)
                if not isinstance(node, Mapping):
                    continue
                for key in _API_KEY_KEYS:
                    if key in node:
                        yield _Slot(
                            f"/cache/semantic/{backend}/{key}",
                            node,
                            key,
                            f"/cache/semantic/{backend}/url",
                            _bound_url(node, "url"),
                        )

    a2a = sections.get("a2a")
    if isinstance(a2a, Mapping):
        agents = a2a.get("agents")
        for name, agent in _enumerate(agents):
            if not isinstance(agent, Mapping):
                continue
            auth = agent.get("auth")
            url_pointer = f"/a2a/agents/{name}/url"
            url = _bound_url(agent, "url")
            for key in ("token", "key"):
                if isinstance(auth, Mapping) and key in auth:
                    yield _Slot(
                        f"/a2a/agents/{name}/auth/{key}",
                        auth,
                        key,
                        url_pointer,
                        url,
                    )

    audit = sections.get("audit")
    if isinstance(audit, Mapping):
        for idx, sink in _enumerate(audit.get("sinks")):
            if not isinstance(sink, Mapping):
                continue
            url = _bound_url(sink, "url")
            for node, name in _str_items(sink, "headers"):
                yield _Slot(
                    f"/audit/sinks/{idx}/headers/{name}",
                    node,
                    name,
                    f"/audit/sinks/{idx}/url",
                    url,
                )

    alerting = sections.get("alerting")
    if isinstance(alerting, Mapping):
        channels = alerting.get("channels")
        # How many entries of each name the walk has passed: a list entry is
        # owned by its name and that count, since two channels may share a
        # name (every entry counts, whether or not its URL is a secret, so a
        # rank names the same channel in the stored list and the new one).
        # A name-keyed entry's pointer is its name already.
        ranks = {}  # type: ignore[var-annotated]
        for idx, channel in _enumerate(channels):
            if not isinstance(channel, Mapping):
                continue
            name = channel.get("name") if isinstance(channels, list) else idx
            owner = None
            if isinstance(name, str):
                owner = (name, ranks.get(name, 0))
                ranks[name] = owner[1] + 1
            if _alert_url_is_slot(channel):
                # Yielded before the headers, so a write path has resolved
                # (kept or encrypted) the URL by the time the headers below
                # read it for the origin rule.
                yield _Slot(
                    f"/alerting/channels/{idx}/url",
                    channel,
                    "url",
                    f"/alerting/channels/{idx}/url",
                    None,
                    self_bound=True,
                    owner=owner,
                )
            url = _bound_url(channel, "url")
            for node, name in _str_items(channel, "headers"):
                yield _Slot(
                    f"/alerting/channels/{idx}/headers/{name}",
                    node,
                    name,
                    f"/alerting/channels/{idx}/url",
                    url,
                )
            for key in ("signing_secret", "signingSecret", "routing_key", "routingKey"):
                if isinstance(channel.get(key), str):
                    yield _Slot(
                        f"/alerting/channels/{idx}/{key}",
                        channel,
                        key,
                        f"/alerting/channels/{idx}/url",
                        url,
                    )

    yield from _iter_mcp_slots(sections.get("mcp"))


def _iter_mcp_slots(mcp):
    if not isinstance(mcp, Mapping):
        return
    servers = mcp.get("servers")
    for server_id, server in _enumerate(servers):
        if not isinstance(server, Mapping):
            continue
        url_pointer = f"/mcp/servers/{server_id}/url"
        url = _bound_url(server, "url")
        auth = server.get("auth")
        for key in ("token", "key"):
            if isinstance(auth, Mapping) and key in auth:
                yield _Slot(
                    f"/mcp/servers/{server_id}/auth/{key}",
                    auth,
                    key,
                    url_pointer,
                    url,
                )
        credential = server.get("credential")
        secret = credential.get("secret") if isinstance(credential, Mapping) else None
        if isinstance(secret, Mapping) and "value" in secret:
            yield _Slot(
                f"/mcp/servers/{server_id}/credential/secret/value",
                secret,
                "value",
                url_pointer,
                url,
            )
    for section in _MANAGED_TOOLS_SECTIONS:
        managed = mcp.get(section)
        credentials = (
            managed.get("credentials") if isinstance(managed, Mapping) else None
        )
        for cred_id, entry in _enumerate(credentials):
            secret = entry.get("secret") if isinstance(entry, Mapping) else None
            if isinstance(secret, Mapping) and "value" in secret:
                yield _Slot(
                    f"/mcp/{section}/credentials/{cred_id}/secret/value",
                    secret,
                    "value",
                )


def _inline_sections_of(config):
    return {name: getattr(config, name) for name in INLINE_SECTIONS}


def _origin(url):
    """``(scheme, host, port)`` of a URL or a bare ``host:port`` authority
    (a Redis address has no scheme), default ports filled in, scheme and host
    case-folded; ``None`` when it does not parse or names no host."""
    if not isinstance(url, str) or not url:
        return None
    text = url.strip()
    try:
        parts = urlsplit(text)
        if not parts.scheme or not parts.hostname:
            # A bare "host:port" (Redis): parse it as an authority.
            parts = urlsplit("//" + text)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    scheme = (parts.scheme or "").lower()
    return scheme, host, port or _DEFAULT_PORTS.get(scheme)


def encrypt_config_secrets(config, active):
    """Store every secret leaf of ``config``'s inline sections encrypted,
    applying keep-on-blank, the fingerprint-resolved mask, the
    unchanged-ciphertext keep and the origin rule against ``active`` (the
    version being replaced). Mutates ``config`` in place. Raises
    ``SecretNotKept`` or ``SecretOriginChanged``. Run inside the config write,
    under the org lock.

    The mcp section is left as it is, on both sides: its secrets are the
    vault's (``INLINE_SECTIONS``). A legacy MCP leaf is carried as it was
    sent, never encrypted, kept from the stored version or resolved from a
    mask, and a stored one is never a candidate for another section's mask."""
    stored = _inline_sections_of(active) if active is not None else {}
    by_pointer = {}  # pointer -> (stored value, bound_url)
    # Fingerprint of the mask -> every leaf holding that stored value, as
    # (stored value, bound_url, pointer, self_bound) in walk order: one value
    # can sit at several leaves (a Content-Type header on two alert channels,
    # one token for A2A agents on two hosts), and migration 0047 stores it
    # there as one ciphertext per org, so each of those leaves reads back the
    # same mask.
    by_fingerprint = {}  # type: ignore[var-annotated]
    # Each self-bound slot's stored (value, url) by its owner, an alert
    # channel's (name, rank), for a blank whose list index moved. One entry
    # per channel: two channels that share a name differ in rank.
    self_bound_by_owner = {}
    for slot in iter_secret_slots(stored):
        # Record both an encrypted leaf and a legacy clear one (a row the 0047
        # migration has not reached), by pointer and, beside every other leaf
        # holding the same value, by the fingerprint a reader was shown, so
        # keep-on-blank and a read-back mask work either way and a legacy
        # clear value is encrypted the next time it is kept.
        if isinstance(slot.value, str) and slot.value:
            by_pointer[slot.pointer] = (slot.value, slot.url)
            by_fingerprint.setdefault(_fingerprint(slot.value), []).append(
                (slot.value, slot.url, slot.pointer, slot.self_bound)
            )
            if slot.self_bound and slot.owner is not None:
                self_bound_by_owner[slot.owner] = (slot.value, slot.url)

    for slot in iter_secret_slots(_inline_sections_of(config)):
        value = slot.value
        if not isinstance(value, str):
            # A non-string in a secret field is left to contract validation.
            continue
        if value == "":
            if slot.self_bound and slot.owner is not None:
                # An alert channel keeps its own URL after the list moved, and
                # of two channels that share a name the k-th keeps the URL
                # stored for the k-th. An owner stored with no secret (a plain
                # or blank URL) or not stored at all (a new channel) keeps
                # nothing, never another channel's URL.
                kept = self_bound_by_owner.get(slot.owner)
            else:
                kept = by_pointer.get(slot.pointer)
            if kept is None:
                if not slot.self_bound:
                    slot.delete()  # nothing stored: the option is cleared
                # A blank alert URL with nothing stored stays the blank it was
                # (a new channel's, a log channel's): no URL either way.
                continue
            _keep(slot, kept)
        elif is_mask(value):
            _keep(
                slot,
                _stored_for_mask(slot, by_fingerprint, value[len(MASK_STEM) :]),
            )
        elif (at := by_pointer.get(slot.pointer)) and at[0] == value:
            # Unchanged: a merge left the stored value (ciphertext, or a legacy
            # clear one) in place. The pointer alone decides, for a self-bound
            # slot too: no read path returns ciphertext, so a value that is
            # byte for byte the one stored at this pointer came from the
            # stored row, whichever entry now sits there. Kept verbatim, it is
            # never wrapped in a second layer (which the push would decrypt
            # to "enc::..." and send as the URL).
            _keep(slot, at)
        else:
            slot.set(_encrypt(value))


def _origin_allows(slot, stored_url):
    """Whether the origin rule lets ``slot`` keep a secret stored with
    ``stored_url``. A slot bound to no URL, or whose URL is unset, sends it to
    no host, so it keeps. Otherwise the stored URL must vouch for the slot's:
    the same string, or both name an origin (scheme, host and port) and it is
    the same one."""
    if slot.self_bound:
        # The secret is the URL: it goes to the host it names, which is the
        # value kept, not another one.
        return True
    if slot.url_pointer is None or slot.url is None:
        return True
    # A secret stored with no bound URL (the S3 key, the Azure strings, a
    # managed-tool secret) is kept only where it is sent to no host: it is
    # never attached to a URL on a keep.
    if stored_url is None:
        return False
    if stored_url == slot.url:
        return True
    # A URL _origin cannot read (a port out of range, an unbalanced IPv6
    # bracket, a bracketed host name that is not an IP address; the contract's
    # URLs are plain strings, so one can be stored) names no origin: a secret
    # is not moved to it, and a leaf stored at it vouches for no other host.
    # A bound URL that is itself a secret (an alert channel's credential URL)
    # is stored encrypted: the origin rule reads the clear value on both sides.
    stored_origin = _origin(clear_url(stored_url))
    return stored_origin is not None and stored_origin == _origin(clear_url(slot.url))


def clear_url(value):
    """A bound URL as the gateway gets it: stored ciphertext decrypted, an
    unreadable token as nothing (it names no origin), anything else as it
    is."""
    kind, clear = _read_stored(value)
    if kind == CIPHERTEXT:
        return clear
    if kind == UNREADABLE:
        return None
    return value


def _stored_for_mask(slot, by_fingerprint, fingerprint):
    """The stored ``(value, url)`` a read-back mask keeps at ``slot``.

    Every leaf holding the masked value is a candidate, the one at the slot's
    own pointer first, then the rest in walk order; the first whose stored URL
    the origin rule lets the slot keep is it. The same fingerprint is the same
    stored value, so a candidate at another leaf is the same secret, already
    sent to that origin: a reordered list item keeps its own, and one value
    stored for two hosts keeps at each. Raises ``SecretNotKept`` when nothing
    is stored behind the mask, and ``SecretOriginChanged`` when the value is
    stored only for other origins (or with no URL, for a URL-bound slot)."""
    # A URL that is the secret keeps only a value stored as such a URL, and
    # no other slot keeps one: an alert URL's mask pasted into a token field,
    # or a token's mask pasted as an alert URL, has nothing to keep.
    candidates = [
        c for c in by_fingerprint.get(fingerprint) or () if c[3] == slot.self_bound
    ]
    if not candidates:
        raise SecretNotKept(slot.pointer)
    own = [c for c in candidates if c[2] == slot.pointer]
    others = [c for c in candidates if c[2] != slot.pointer]
    for value, url, _pointer, _self_bound in own + others:
        if _origin_allows(slot, url):
            return value, url
    raise SecretOriginChanged(slot.pointer, slot.url_pointer)


def _keep(slot, kept):
    stored_value, stored_url = kept
    if not _origin_allows(slot, stored_url):
        raise SecretOriginChanged(slot.pointer, slot.url_pointer)
    # A legacy clear value (any string, one starting with "enc::" included) is
    # encrypted as it is kept; stored ciphertext is kept verbatim (re-encrypting
    # it would change the ciphertext and so the mask, making every save a
    # spurious diff), and an unreadable token is never wrapped again into a
    # value the push would then send.
    slot.set(stored_value if is_ciphertext(stored_value) else _encrypt(stored_value))


def _with_clear_secrets(section, value):
    """A copy of ``value``, a stored section, with every secret leaf that can
    be decrypted in clear. ``value`` is not changed."""
    clear = {section: copy.deepcopy(value)}
    for slot in iter_secret_slots(clear):
        kind, text = _read_stored(slot.value)
        if kind == CIPHERTEXT:
            slot.set(text)
    return clear[section]


def _readable_alerting(value, *, unreadable):
    """``_with_clear_secrets`` of an alerting section, with ``unreadable`` in
    place of a secret that cannot be decrypted (``None`` drops it)."""
    clear = {"alerting": _with_clear_secrets("alerting", value)}
    for slot in iter_secret_slots(clear):
        if stored_kind(slot.value) == UNREADABLE:
            if unreadable is None:
                slot.delete()
            else:
                slot.set(unreadable)
    return clear["alerting"]


def alerting_as_pushed(value):
    """A stored alerting section with its secrets as the gateway gets them:
    decrypted, and one that cannot be read left out. ``value`` is not
    changed."""
    return _readable_alerting(value, unreadable=None)


def decrypt_payload_secrets(payload, *, org_id=None, sections=SECRET_SECTIONS):
    """Decrypt every stored-ciphertext secret leaf of a built gateway payload
    in place, so the push carries clear values. A clear value (a row 0047 has
    not reached, even one that starts with ``enc::``) is sent as it is. A
    well-formed token that cannot be decrypted is dropped and logged by path
    and org (never its value), as the guardrail push does, so one unreadable
    secret never fails the org's whole config. ``sections`` names the ones to
    read.

    In the mcp section this reads only a legacy leaf the vault move has not
    reached (one a pod on the release code wrote during the rollout), so its
    server keeps working until ``agentcc_mcp_migrate_secrets --apply`` moves
    it; sending its ciphertext upstream instead would fail the server's auth.
    A secret the vault adds (``credential.secret``) is clear and left as it
    is: the vault never stores a value that starts with ``enc::``."""
    for slot in iter_secret_slots({name: payload.get(name) for name in sections}):
        kind, clear = _read_stored(slot.value)
        if kind == CIPHERTEXT:
            slot.set(clear)
        elif kind == UNREADABLE:
            slot.delete()
            logger.warning(
                "org_config_secret_undecryptable",
                org_id=str(org_id) if org_id is not None else None,
                path=slot.pointer,
            )
    return payload


# Rows read, and locked while they are rewritten, per transaction.
BACKFILL_BATCH_SIZE = 500


def _clear_inline_slots(sections):
    """The secret slots of ``sections`` that hold a value in clear: a
    non-empty string that is neither stored ciphertext (readable or not) nor
    a read-back mask. A value that only starts with ``enc::`` is clear."""
    for slot in iter_secret_slots(sections):
        value = slot.value
        if not isinstance(value, str) or not value or is_mask(value):
            continue
        if stored_kind(value) == CLEAR:
            yield slot


def encrypt_stored_org_config_secrets(
    config_model=None,
    *,
    using="default",
    batch_size=BACKFILL_BATCH_SIZE,
    dry_run=False,
):
    """Encrypt the org-config secrets that saved versions still hold in clear.

    The writer stores every secret of the cache, a2a, audit and alerting
    sections encrypted (``encrypt_config_secrets``), but only for the version
    it writes. A version saved before the writer encrypted, and every older
    version behind it, keeps its secrets in clear until it is saved again, and
    an inactive or soft-deleted version never is. This walks every version of
    every org and stores each clear secret leaf ``iter_secret_slots`` finds in
    those sections as ``enc::`` ciphertext, as the writer would.

    - Idempotent: stored ciphertext, readable or not, is left as it is, so a
      second run writes nothing, and an unreadable token is never wrapped
      again.
    - The mcp section is left as it is, as the writer leaves it: its secrets
      are the vault's, moved by ``agentcc_mcp_migrate_secrets``.
    - Within one org a clear value is encrypted once and the same ciphertext
      stored at every leaf and version that holds it, so two versions that
      held the same secret still hold the same stored value.
    - Rows are read in primary-key pages of ``batch_size``; each page is
      locked (``SELECT ... FOR UPDATE``) and rewritten in a transaction of its
      own, so a failure keeps the pages before it and a re-run finishes the
      rest. Only the changed section columns are written: no new version is
      created and nothing is pushed. The payload builder of the push and the
      bulk sync (``config_push._build_payload``) decrypts these leaves, so
      the gateway gets the same values.
    - What it writes opens only with the integration encryption keys, and the
      clear value is gone. ``integrations_reencrypt`` moves these leaves to
      the newest key, so an old key may go only after it reports 0 left.
    - A release without that decryption sends the ciphertext to the gateway
      as it is. No upgrade step calls this: an operator runs it once no pod
      runs such a release and none will be rolled back to.

    ``dry_run`` counts what would change and writes nothing. Returns counts
    only, never a value.
    """
    from django.db import transaction

    if config_model is None:
        from agentcc.models.org_config import AgentccOrgConfig as config_model

    page_size = max(1, int(batch_size))
    # The base manager has no soft-delete or workspace filter: a deleted or
    # inactive version still holds its secrets.
    manager = config_model._base_manager.db_manager(using)
    stats = {"rows_scanned": 0, "rows_encrypted": 0, "values_encrypted": 0}
    ciphertexts = {}  # (organization id, clear value) -> stored ciphertext
    last_pk = None
    while True:
        with transaction.atomic(using=using):
            page_qs = manager.order_by("pk")
            if not dry_run:
                page_qs = page_qs.select_for_update()
            if last_pk is not None:
                page_qs = page_qs.filter(pk__gt=last_pk)
            page = list(
                page_qs.only("pk", "organization_id", *INLINE_SECTIONS)[:page_size]
            )
            for config in page:
                stats["rows_scanned"] += 1
                sections = _inline_sections_of(config)
                changed = set()
                for slot in _clear_inline_slots(sections):
                    stats["values_encrypted"] += 1
                    changed.add(slot.pointer.split("/")[1])
                    if dry_run:
                        continue
                    key = (config.organization_id, slot.value)
                    if key not in ciphertexts:
                        ciphertexts[key] = _encrypt(slot.value)
                    slot.set(ciphertexts[key])
                if not changed:
                    continue
                stats["rows_encrypted"] += 1
                if not dry_run:
                    manager.filter(pk=config.pk).update(
                        **{name: sections[name] for name in sorted(changed)}
                    )
        if len(page) < page_size:
            return stats
        last_pk = page[-1].pk

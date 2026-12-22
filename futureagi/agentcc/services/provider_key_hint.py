"""The hint that lets an Owner or Admin tell which provider key is saved.

Computed once, at save time, from the submitted value; the saved key is never
decrypted to render it. It is the vendor's public prefix (a known-prefix list
only) plus the last four characters, and only for a key of 20 or more
characters. It is never a hash or fingerprint of the key.

It is stored under one reserved key inside the credential row's existing
``extra_config`` JSON column (no new column). Every reader of that column
either projects an allowlist of settings (the public projection, the config
push) or strips the reserved key here, and every writer drops or refuses a
client-supplied value, so the hint cannot be set or spoofed through
``extra_config``.

The reserved key is itself a secret name (``is_secret_name``), so a reader that
knows nothing of the hint and only masks secret names, such as an earlier
release running beside this one, masks it too.
"""

from datetime import UTC, datetime

from tfc.constants.levels import Level

KEY_HINT_FIELD = "_api_key_hint"
# Also stripped: the first name of the reserved key, which is no secret name. A
# hint a row still holds under it is never read; the next key save replaces it.
KEY_HINT_FIELDS = frozenset({KEY_HINT_FIELD, "_key_hint"})
MIN_HINT_KEY_LENGTH = 20
HINT_TAIL = 4

# Public, documented vendor key prefixes. A prefix not on this list is never
# shown. Longest first, so the most specific one wins.
KNOWN_KEY_PREFIXES = (
    "sk-svcacct-",
    "sk-proj-",
    "sk-ant-",
    "sk-or-v1-",
    "gsk_",
    "xai-",
    "pplx-",
)


def key_fragment(api_key):
    """ "<prefix>…a1b2" for a known prefix, "…a1b2" otherwise, None under 20
    characters or for anything that is not text."""
    if not isinstance(api_key, str):
        return None
    api_key = api_key.strip()
    if len(api_key) < MIN_HINT_KEY_LENGTH:
        return None
    prefix = next((p for p in KNOWN_KEY_PREFIXES if api_key.startswith(p)), "")
    return f"{prefix}…{api_key[-HINT_TAIL:]}"


def added_by_role(user, organization):
    """ "Owner" or "Admin" (a role, never a name); None for any other level."""
    if user is None or organization is None:
        return None
    try:
        level = user.get_membership_level(organization)
    except (AttributeError, TypeError, ValueError):
        return None
    if level is None:
        return None
    if level >= Level.OWNER:
        return "Owner"
    if level >= Level.ADMIN:
        return "Admin"
    return None


def make_key_hint(api_key, user, organization):
    return {
        "fragment": key_fragment(api_key),
        "added_by_role": added_by_role(user, organization),
        "added_at": datetime.now(UTC).isoformat(),
    }


def strip_key_hint(extra_config):
    """A copy of ``extra_config`` without the reserved key (a non-mapping is
    returned unchanged)."""
    if not isinstance(extra_config, dict):
        return extra_config
    return {k: v for k, v in extra_config.items() if k not in KEY_HINT_FIELDS}


def with_key_hint(extra_config, hint):
    """``extra_config`` stripped of any supplied hint, then carrying ``hint``
    (a stored hint dict or None)."""
    result = strip_key_hint(extra_config if isinstance(extra_config, dict) else {})
    if isinstance(hint, dict):
        result[KEY_HINT_FIELD] = hint
    return result


def stored_key_hint(extra_config):
    """The hint saved in ``extra_config`` as stored (or None)."""
    if not isinstance(extra_config, dict):
        return None
    hint = extra_config.get(KEY_HINT_FIELD)
    return hint if isinstance(hint, dict) else None


def carry_key_hint(new_extra_config, saved_extra_config):
    """``new_extra_config`` with the saved row's hint kept and any supplied one
    dropped, for a write that replaces ``extra_config`` wholesale."""
    return with_key_hint(new_extra_config, stored_key_hint(saved_extra_config))


def _text(value):
    return value if isinstance(value, str) and value else None


def public_key_hint(instance):
    """The hint as an Owner or Admin sees it: fragment, role and time. A key
    saved before hints existed has the time of its last save and nothing else.
    Built from the stored hint only; the key is never read."""
    hint = stored_key_hint(instance.extra_config)
    if hint is None:
        stamp = instance.last_rotated_at or instance.created_at
        return {
            "fragment": None,
            "added_by_role": None,
            "added_at": stamp.isoformat() if stamp else None,
        }
    role = hint.get("added_by_role")
    return {
        "fragment": _text(hint.get("fragment")),
        "added_by_role": role if role in ("Owner", "Admin") else None,
        "added_at": _text(hint.get("added_at")),
    }

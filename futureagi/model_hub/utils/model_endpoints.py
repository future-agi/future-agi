"""Google service-account endpoint validation helpers for customer-supplied credentials."""

from __future__ import annotations

# Where a Google key may say the platform signs in: for each field it may
# give, one of Google's own values. A field it does not give is Google's own
# by default.
_GOOGLES_OWN_ADDRESSES = {
    "token_uri": frozenset(
        {
            "https://oauth2.googleapis.com/token",
            # older genuine keys
            "https://accounts.google.com/o/oauth2/token",
        }
    ),
    "auth_uri": frozenset(
        {
            "https://accounts.google.com/o/oauth2/auth",
            "https://accounts.google.com/o/oauth2/v2/auth",
        }
    ),
    "universe_domain": frozenset({"googleapis.com"}),
}


def signs_in_only_at_googles_own_addresses(key) -> bool:
    """Whether a Google service-account key (a dict) says the platform signs
    in only at Google's own addresses: each field of
    ``_GOOGLES_OWN_ADDRESSES`` it gives is text equal to one of that field's
    values once surrounding whitespace is trimmed, and nothing else (another
    case, a port, userinfo, a path, a query or a trailing slash is another
    address; a value that is not text is refused). A field it does not give
    is Google's own by default. Anything other than a dict is refused
    (False).
    """
    if not isinstance(key, dict):
        return False
    for field, googles_own in _GOOGLES_OWN_ADDRESSES.items():
        if field not in key:
            continue
        value = key[field]
        if not isinstance(value, str) or value.strip() not in googles_own:
            return False
    return True

"""What counts as adding to an IP list that is already saved.

The IP allowlist is part of the Security Pack, but an organization without the
pack can still have a list from before. It must always be able to take entries
off that list, or give a leaked key a successor with the same list, so only an
entry that the saved list does not have needs the pack.
"""

import ipaddress
from collections.abc import Iterable


def adds_ip_entries(entries: object, stored: object) -> bool:
    """Whether ``entries`` has an address or range that ``stored`` does not.

    Compared entry by entry, in any order. Two spellings of one range are the
    same entry. A range inside a saved, wider one is a new entry.
    """
    return not _entries(entries) <= _entries(stored)


def _entries(values: object) -> set[str]:
    if not isinstance(values, Iterable) or isinstance(values, (str, bytes)):
        return set()
    return {_canonical(value) for value in values}


def _canonical(value: object) -> str:
    text = str(value).strip()
    try:
        return str(ipaddress.ip_network(text, strict=False))
    except ValueError:
        # The save refuses it later. Until then it only equals itself.
        return text

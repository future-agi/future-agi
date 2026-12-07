"""Per-file skill read evidence: bounded ordinals and content hashes only.

A verified skill.load span may report which managed files of the published
version an agent read, as two parallel arrays in first-read order:
``fi.skill.files_read.ordinal`` (0-based index into the version's file paths
in Unicode code-point order) and ``fi.skill.files_read.sha256`` (lowercase hex
SHA-256 of the bytes read), plus two counts. Paths and names are never taken
from the emitter: the product maps an entry to a published file name from the
stored version, and only when both the ordinal and the hash match.

Ingest keeps only well-formed values. Any other ``fi.skill.files_read.*`` key
or value (paths, names, flattened array keys, malformed entries) is dropped
before the span is stored.
"""

from __future__ import annotations

import re
from typing import Any

PREFIX = "fi.skill.files_read."
ORDINAL_KEY = PREFIX + "ordinal"
SHA256_KEY = PREFIX + "sha256"
UNMANAGED_COUNT_KEY = PREFIX + "unmanaged_count"
DROPPED_COUNT_KEY = PREFIX + "dropped_count"
ALLOWED_KEYS = frozenset(
    {ORDINAL_KEY, SHA256_KEY, UNMANAGED_COUNT_KEY, DROPPED_COUNT_KEY}
)

MAX_ENTRIES = 64
MAX_ORDINAL = 999_999
MAX_COUNT = 2**31 - 1

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_WHOLE_RE = re.compile(r"0|[1-9][0-9]*")


def _whole(value: Any, maximum: int) -> int | None:
    """A non-negative whole number; bools, floats and padded text are refused."""
    if type(value) is int:
        number = value
    elif (
        isinstance(value, str)
        and len(value) <= len(str(maximum))
        and _WHOLE_RE.fullmatch(value)
    ):
        number = int(value)
    else:
        return None
    return number if 0 <= number <= maximum else None


def _entries(ordinals: Any, hashes: Any) -> tuple[list[int], list[str]] | None:
    if not (isinstance(ordinals, (list, tuple)) and isinstance(hashes, (list, tuple))):
        return None
    if not 0 < len(ordinals) == len(hashes) <= MAX_ENTRIES:
        return None
    clean: list[int] = []
    for value in ordinals:
        number = _whole(value, MAX_ORDINAL)
        if number is None:
            return None
        clean.append(number)
    if not all(
        isinstance(value, str) and _SHA256_RE.fullmatch(value) for value in hashes
    ):
        return None
    return clean, list(hashes)


def sanitize_skill_files_read(attributes: dict[str, Any]) -> dict[str, Any]:
    """Return attributes with only well-formed files_read evidence.

    A dict with no ``fi.skill.files_read.`` key is returned unchanged. If the
    ordinal/sha256 pair is invalid in any way, both arrays are dropped.
    """
    if not any(isinstance(key, str) and key.startswith(PREFIX) for key in attributes):
        return attributes
    result = {
        key: value
        for key, value in attributes.items()
        if not (isinstance(key, str) and key.startswith(PREFIX))
    }
    entries = _entries(attributes.get(ORDINAL_KEY), attributes.get(SHA256_KEY))
    if entries is not None:
        result[ORDINAL_KEY], result[SHA256_KEY] = entries
    for key in (UNMANAGED_COUNT_KEY, DROPPED_COUNT_KEY):
        count = _whole(attributes.get(key), MAX_COUNT)
        if count is not None:
            result[key] = count
    return result

"""Reserved handles and trust words (SPEC §2.3), loaded from `rules/reserved.json`.

Words are matched on a normalised form: lower case with spaces, `_` and `-` removed, so
"Staff Pick", "staff_pick" and "staff-pick" are the same word. In a handle and a display name every
run of neighbouring parts is compared as one word, and signs that look alike count as the same.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

RESERVED_FILE = Path(__file__).resolve().parent / "rules" / "reserved.json"
HANDLE = re.compile(r"^[a-z][a-z0-9-]{1,38}$")
NAME = re.compile(r"^[a-z][a-z0-9-]{2,39}$")
OFFICIAL_HANDLE = "future-agi"
# Digits and letters that are drawn like a Latin letter. "l", "i" and "1" are one sign here, because
# a capital "I" looks like a small "l".
LOOKS_LIKE = str.maketrans(
    "01l3457|\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0455\u0501\u03bf\u03b1\u03b9\u03c5\u03c1\u03bd",
    "oiieastiaeopcyxisdoaiupv",
)


def normalise(value: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(value).lower())


def _as_seen(value: str) -> str:
    """The normalised form with one letter for all signs that look like it."""
    plain = unicodedata.normalize("NFKC", str(value)).casefold()
    return normalise(plain).translate(LOOKS_LIKE)


def _runs(parts: list[str]) -> Iterator[str]:
    """Each part, and each run of neighbouring parts written together."""
    for first in range(len(parts)):
        for last in range(first, len(parts)):
            yield "".join(parts[first : last + 1])


def _has_status_word(parts: list[str]) -> bool:
    seen = _lists()["seen"]
    return any(run in seen for run in _runs([_as_seen(part) for part in parts]))


@lru_cache(maxsize=1)
def _lists() -> dict[str, frozenset[str]]:
    data = json.loads(RESERVED_FILE.read_text(encoding="utf-8"))
    return {
        "handles": frozenset(data["handles"]),
        "status": frozenset(normalise(word) for word in data["statusWords"]),
        "seen": frozenset(_as_seen(word) for word in data["statusWords"]),
        "tag": frozenset(normalise(word) for word in data["tagOnlyWords"]),
    }


def is_reserved_handle(handle: str) -> bool:
    """A reserved route/brand handle, or a status word as one or several hyphen parts."""
    if handle in _lists()["handles"]:
        return True
    return _has_status_word([part for part in handle.split("-") if part])


def tag_is_reserved(tag: str) -> bool:
    lists = _lists()
    word = normalise(tag)
    return word in lists["status"] or word in lists["tag"]


def display_name_is_reserved(display_name: str, handle: str | None = None) -> bool:
    """A status word as a word (or the whole name, normalised) in a display name. future-agi is exempt."""
    if handle == OFFICIAL_HANDLE:
        return False
    return _has_status_word(
        [word for word in re.split(r"[\s,.;:!?/()_-]+", display_name) if word]
    )

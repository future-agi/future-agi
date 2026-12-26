"""Reserved handles and trust words (SPEC §2.3), loaded from `rules/reserved.json`.

Words are matched on a normalised form: lower case with spaces, `_` and `-` removed, so
"Staff Pick", "staff_pick" and "staff-pick" are the same word. In a handle and a display name every
run of neighbouring words is compared as one word, whatever stands between them, and signs that look
alike count as the same letter.
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

RESERVED_FILE = Path(__file__).resolve().parent / "rules" / "reserved.json"
HANDLE = re.compile(r"^[a-z][a-z0-9-]{1,38}$")
NAME = re.compile(r"^[a-z][a-z0-9-]{2,39}$")
OFFICIAL_HANDLE = "future-agi"
# Signs that are drawn like a Latin letter. "l", "i" and "1" are one sign here, because a capital
# "I" looks like a small "l".
LOOKS_LIKE = str.maketrans(
    {
        **dict(zip("013456789l", "oieasgtbgi", strict=True)),
        # Cyrillic
        **dict(zip("авекмнорстухєіјѕѵһӏԁԛԝ", "abekmhopctyxeijsvhidqw", strict=True)),
        # Greek
        **dict(zip("αβγεηικνορστυχωϲ", "abyenikvopotuxwc", strict=True)),
        # Armenian
        **dict(zip("հոսօ", "hnuo", strict=True)),
        # Latin letters whose name in Unicode does not say what they look like
        **dict(zip("ɑɩǀ", "aii", strict=True)),
    }
)
# These stand for a letter inside a word, and for themselves beside one.
SIGNS = {"@": "a", "$": "s", "|": "i", "!": "i"}
LATIN = re.compile(
    r"\b(?:LATIN|INDICATOR SYMBOL) (?:.* )?LETTER (?:(?:SMALL CAPITAL|DOTLESS|SCRIPT|OPEN|LONG) )?([A-Z])(?: WITH .*)?$"
)
# Whoever is called this, alone or with one of the second words, seems to speak for the Hub.
SPEAKERS = ("future agi", "omega", "omega hub", "hub", "admin", "support", "security")
AS_WHAT = ("", "team", "staff", "support", "security", "help", "admin", "hq")


def normalise(value: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(value).lower())


def _letters(char: str) -> str:
    """The Latin letters that this character looks like; nothing for one that is no letter or digit."""
    known = char.translate(LOOKS_LIKE)
    if known != char:
        return known
    parts = [c for c in unicodedata.normalize("NFKD", char).casefold() if c.isalnum()]
    if len(parts) > 1 and not char.isalnum():
        return ""  # such as the trade mark sign
    name = LATIN.search(unicodedata.name(char, ""))
    if name and not (parts and parts[0].isascii()):
        parts = [name[1].lower()]
    return "".join(parts).translate(LOOKS_LIKE)


def _words(value: str, signs: dict[str, str]) -> list[tuple[str, str]]:
    """Each word as it is written, and as it is seen."""
    words, written, seen = [], "", ""
    for char in f"{value} ":
        letters = signs.get(char) or _letters(char)
        if letters:
            written, seen = written + char, seen + letters
        elif seen and unicodedata.combining(char):
            written += char
        elif seen:
            words.append((written, seen))
            written = seen = ""
    return words


def _one_form(seen: str) -> str:
    """Two letters that are drawn like one."""
    return seen.replace("rn", "m").replace("vv", "w")


def _as_seen(value: str) -> str:
    return _one_form("".join(seen for _, seen in _words(value, {})))


def _status_word(value: str) -> str | None:
    """The status word in this text, as it is written there: one word, or neighbouring ones that
    make it when they are written together."""
    listed = _lists()["seen"]
    for signs in ({}, SIGNS):
        words = _words(value, signs)
        for first in range(len(words)):
            for end in range(first + 1, len(words) + 1):
                if _one_form("".join(seen for _, seen in words[first:end])) in listed:
                    return " ".join(written for written, _ in words[first:end])
    return None


def _speaks_for_the_hub(value: str) -> bool:
    name = re.sub(r"^the[\s-]+", "", value.strip(), flags=re.I)
    brand = re.sub(r"(?:\d+|['\u2019]?s)$", "", name, flags=re.I)
    return _as_seen(name) in _lists()["speakers"] or _as_seen(brand) == _as_seen(
        "future agi"
    )


@lru_cache(maxsize=1)
def _lists() -> dict[str, frozenset[str]]:
    data = json.loads(RESERVED_FILE.read_text(encoding="utf-8"))
    return {
        "handles": frozenset(data["handles"]),
        "status": frozenset(normalise(word) for word in data["statusWords"]),
        "seen": frozenset(_as_seen(word) for word in data["statusWords"]),
        "speakers": frozenset(
            _as_seen(who + what) for who in SPEAKERS for what in AS_WHAT
        ),
        "tag": frozenset(normalise(word) for word in data["tagOnlyWords"]),
    }


def is_reserved_handle(handle: str) -> bool:
    """A reserved route/brand handle, a status word as one or several hyphen parts, or a name that
    seems to speak for the Hub."""
    if handle in _lists()["handles"] or _speaks_for_the_hub(handle):
        return True
    return _status_word(handle) is not None


def tag_is_reserved(tag: str) -> bool:
    lists = _lists()
    word = normalise(tag)
    return word in lists["status"] or word in lists["tag"]


def reserved_word_in(display_name: str, handle: str | None = None) -> str | None:
    """The status word in a display name, as it is written there, or the whole name when it seems to
    speak for the Hub. future-agi is exempt."""
    if handle == OFFICIAL_HANDLE:
        return None
    if _speaks_for_the_hub(display_name):
        return display_name.strip()
    return _status_word(display_name)

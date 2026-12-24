"""A maintainer's search for one publisher among many."""

from __future__ import annotations

import unicodedata
from itertools import islice


def plain(text: str) -> str:
    """Small letters without accents: what somebody types who reads the name on a page."""
    if text.isascii():
        return text.lower()
    letters = unicodedata.normalize("NFKD", text).casefold()
    return "".join(c for c in letters if not unicodedata.combining(c))


def find(publishers, q: str, limit: int | None = None):
    """The publishers whose handle or name holds every word of `q`, in any order.

    Compared here and not in SQL: how a database folds accented letters depends on its
    language setting, and the oldest one we support cannot take the accents off.
    """
    words = {word.removeprefix("@") for word in plain(q.replace("\x00", "")).split()}
    words.discard("")
    if not words:
        return publishers
    found = (
        pk
        for pk, handle, name in publishers.values_list("pk", "handle", "display_name")
        if all(word in handle or word in plain(name) for word in words)
    )
    return publishers.filter(pk__in=list(islice(found, limit)))

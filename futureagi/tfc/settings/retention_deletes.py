"""The words of ``RETENTION_DELETES_DATA``."""

from __future__ import annotations

from django.core.exceptions import ImproperlyConfigured

_WORDS: dict[str, bool | None] = {"": None, "true": True, "false": False}


def read_retention_deletes(value: str | None) -> bool | None:
    """Whether expired data is deleted for good: None for a switch that is not set.

    Only the one word deletes, in upper or lower case. Anything else stops the start,
    also what other switches take for a yes: deleted data does not come back.
    """
    word = (value or "").strip().lower()
    if word not in _WORDS:
        raise ImproperlyConfigured("RETENTION_DELETES_DATA must be true or false")
    return _WORDS[word]

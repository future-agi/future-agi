"""The ``saved_tags`` table always exists, so a failed read is a failure.

``read_saved_tags_tolerant`` once read a missing table as "no saved tags". It
is only the call now, for readers not moved yet.
"""

from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")


def read_saved_tags_tolerant(query_fn: Callable[[], T], **_unused: Any) -> T:
    return query_fn()


__all__ = ["read_saved_tags_tolerant"]

"""Cache keys shared by the listing, export and checker code, and one place to drop them."""

import uuid
from collections.abc import Callable
from typing import TypeVar

import structlog
from django.core.cache import cache
from django.db import transaction

logger = structlog.get_logger(__name__)

EXPORT = "omega_hub:export_packed"
BLOCKLIST = "omega_hub:blocklist"
TRENDING = "omega_hub:trending"
CODE_HASHES = "omega_hub:code_hashes_by_ref"
KEPT_SECONDS = 300
T = TypeVar("T")


def _mark(name: str) -> str:
    return f"{name}:mark"


def _copy(name: str) -> str:
    return f"{name}:copy"


def kept(name: str, build: Callable[[], T]) -> T:
    """What `build` returns, kept for five minutes or until `name` is invalidated. The mark is read
    before building and kept with the copy, so a copy made from rows older than an invalidation has an
    old mark and nobody uses it."""
    mark = cache.get_or_set(_mark(name), lambda: uuid.uuid4().hex, None)
    held: tuple[str, T] | None = cache.get(_copy(name))
    if held is not None and held[0] == mark:
        return held[1]
    copy = build()
    try:
        cache.set(_copy(name), (mark, copy), KEPT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - too large to keep is still a good answer
        logger.warning(
            "omega_hub_copy_not_kept", copy=name, error=exc.__class__.__name__
        )
    return copy


def _invalidate(*names: str) -> None:
    """At once, and again when the open transaction is saved: until then another request still reads
    the old rows, and would keep them. It only deletes, which a cache that is full still does; the
    next reader makes a new mark. A cache that fails after the save is logged and stops nothing."""
    keys = [key for name in names for key in (_mark(name), _copy(name))]

    def drop() -> None:
        cache.delete_many(keys)

    drop()
    transaction.on_commit(drop, robust=True)


def invalidate_listing() -> None:
    cache.delete(TRENDING)
    _invalidate(EXPORT, CODE_HASHES)


def invalidate_blocklist() -> None:
    _invalidate(BLOCKLIST, EXPORT)

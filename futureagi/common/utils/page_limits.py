"""Shared page-size caps, refusals, and clamping helpers for list endpoints.

A list endpoint answers at most ``API_MAX_PAGE_SIZE`` rows per page (1,000 by
default; the ``API_MAX_PAGE_SIZE`` environment variable can change it) when
clamping, while explicit refusal helpers (``enforce_page_size``,
``PageSizeIntegerField``, ``page_bounds``) enforce ``tfc.utils.pagination.MAX_PAGE_SIZE``.
"""

import os

from rest_framework import serializers
from rest_framework.exceptions import NotFound

# Clamping shortens the answer without an error, so the default stays above the
# page sizes scripts commonly ask for (500 and 1,000).
DEFAULT_API_MAX_PAGE_SIZE = 1_000


def _configured_cap() -> int:
    raw = os.getenv("API_MAX_PAGE_SIZE", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_API_MAX_PAGE_SIZE
    return value if value > 0 else DEFAULT_API_MAX_PAGE_SIZE


API_MAX_PAGE_SIZE = _configured_cap()


def clamp_page_size(value, *, default: int, max_page_size: int | None = None) -> int:
    """Return the page size to serve for a requested ``value``.

    Missing, non-numeric and non-positive values use ``default``. Larger
    values are clamped to ``max_page_size`` (the global cap when not given).
    ``default`` is clamped too, so a caller's default never exceeds the cap.
    """
    cap = API_MAX_PAGE_SIZE if max_page_size is None else max_page_size
    try:
        requested = int(value)
    except (TypeError, ValueError):
        requested = default
    if requested < 1:
        requested = default
    return max(1, min(requested, cap))


def _pagination_limits():
    from tfc.utils.pagination import MAX_PAGE_SIZE, PageSizeTooLarge

    return MAX_PAGE_SIZE, PageSizeTooLarge


def enforce_page_size(value):
    """Reject an oversized integer before queries, counts, or serialization."""
    max_page_size, page_size_too_large = _pagination_limits()
    try:
        requested = int(value)
    except (TypeError, ValueError):
        return
    if requested > max_page_size:
        raise page_size_too_large()


class PageSizeIntegerField(serializers.IntegerField):
    """A schema-visible cap with the same typed refusal as the paginator."""

    def __init__(self, **kwargs):
        max_page_size, _ = _pagination_limits()
        kwargs.setdefault("max_value", max_page_size)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        enforce_page_size(value)
        return value


def page_bounds(page, page_size, total_count, *, first_page=0):
    """Return slice bounds; invalid manual pages use DRF's fixed 404.

    Empty collections still have a valid first page, just like the numbered
    paginator. This helper never changes a valid page's indexing convention.
    """
    enforce_page_size(page_size)
    start = (page - first_page) * page_size
    if (
        page_size <= 0
        or page < first_page
        or (start >= total_count and page != first_page)
    ):
        raise NotFound("Invalid page.")
    return start, start + page_size


__all__ = [
    "API_MAX_PAGE_SIZE",
    "DEFAULT_API_MAX_PAGE_SIZE",
    "PageSizeIntegerField",
    "clamp_page_size",
    "enforce_page_size",
    "page_bounds",
]

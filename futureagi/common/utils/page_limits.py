"""The global page-size cap for list endpoints.

A list endpoint answers at most ``API_MAX_PAGE_SIZE`` rows per page (200 by
default; the ``API_MAX_PAGE_SIZE`` environment variable can change it). A
larger request is clamped to the cap, not refused, and the response's page
count and links describe the pages actually served. An endpoint that needs
bigger pages raises its own cap explicitly (``max_page_size`` on its
paginator, or ``max_page_size=`` here).
"""

import os

DEFAULT_API_MAX_PAGE_SIZE = 200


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

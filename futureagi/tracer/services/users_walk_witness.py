"""Which filter orders a filtered Users page.

A page filtered on an attribute or a span dimension is ordered by each user's
newest span that matches one of those filters. A cursor names that filter by its
content, not by its place in the request: a cursor admits the same filters in
another order.
"""

from __future__ import annotations

import hashlib
from typing import Any

from tracer.services.read_deadlines.list_cursor import canonical_filter_leaf
from tracer.services.trajectdb.query_builders.session_user_view_helpers import UserPage


def filter_fingerprint(item: Any) -> str:
    return hashlib.sha256(canonical_filter_leaf(item).encode()).hexdigest()[:16]


def ordering_filter(page: UserPage, bound: str | None = None) -> tuple[int, str] | None:
    """``(number of the filter, its fingerprint)``: the one ``bound`` names, or
    for a first page the first that qualifies. None when there is none."""
    leaves = page.activity_leaves()
    named = {index: filter_fingerprint(page.filters[index]) for index in leaves}
    if bound is None:
        return next(iter(named.items()), None)
    return next(((index, name) for index, name in named.items() if name == bound), None)


def canonical_picked_text_values(item: dict[str, Any]) -> tuple[str, ...]:
    """Picked ASCII strings that look like JSON or a boolean, else ``()``."""
    config = item.get("filter_config") or item.get("filterConfig") or {}
    raw = config.get("filter_value", config.get("filterValue"))
    values = raw if isinstance(raw, list) else [raw]
    types = config.get("attribute_value_types", config.get("attributeValueTypes"))
    if (
        (config.get("filter_type") or config.get("filterType"))
        not in {"text", "string"}
        or (config.get("filter_op") or config.get("filterOp")) not in {"equals", "in"}
        or not values
        or not isinstance(types, list)
        or len(types) != len(values)
        or any(kind != "string" for kind in types)
        or any(
            not isinstance(value, str) or not value or not value.isascii()
            for value in values
        )
    ):
        return ()
    if not any(
        value.strip().startswith(("{", "["))
        or value.strip().lower() in {"true", "false"}
        for value in values
    ):
        return ()
    return tuple(values)


__all__ = ["canonical_picked_text_values", "filter_fingerprint", "ordering_filter"]

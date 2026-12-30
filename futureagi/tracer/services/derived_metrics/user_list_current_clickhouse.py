"""The Users list's entry to the retired published lane (base_list_current).

``tracer.selectors.user_activity_slice`` imports ``activity_rows`` and falls back
to the spans when the lane does not permit a read, which is always. The module
keeps its old name until that selector drops the import.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tracer.services.derived_metrics.base_list_current import CurrentFactsRead


def activity_rows(
    read: CurrentFactsRead, *, key_relation=None, param_prefix: str = "user_activity"
) -> tuple[str, dict[str, Any]]:
    """Refuse: no per-user copy of the spans is published."""
    raise ValueError("user activity is read from the current spans")

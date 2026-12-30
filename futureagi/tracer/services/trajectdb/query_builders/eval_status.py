"""Shared resolution of a non-terminal / skipped eval cell state.

The span, trace and voice-call eval pivots share one precedence for a ``(row,
eval config)`` pair that has *no completed result and no error*: ``skipped >
running > pending``. The completed (score) and errored states are resolved by
each caller; this helper only decides the lifecycle marker when neither applies,
from the per-status counts the eval query selects.
"""

from __future__ import annotations

from typing import Any

# Higher wins: shared by the count-based marker below and callers that pick one row.
NON_TERMINAL_STATUS_RANK: dict[str, int] = {"pending": 1, "running": 2, "skipped": 3}


def non_terminal_eval_marker(row: dict[str, Any]) -> dict[str, Any] | None:
    """``{"status": "skipped" | "running" | "pending"}``, with ``skipped_reason``
    when there is one, or ``None`` when no eval has run for the pair."""
    for status in sorted(NON_TERMINAL_STATUS_RANK, key=NON_TERMINAL_STATUS_RANK.__getitem__, reverse=True):
        if (row.get(f"{status}_count", 0) or 0) > 0:
            marker: dict[str, Any] = {"status": status}
            reason = row.get("skipped_reason")
            if status == "skipped" and reason:
                marker["skipped_reason"] = reason
            return marker
    return None


def eval_status_expression(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return f"ifNull({prefix}eval_status, '')"


__all__ = ["NON_TERMINAL_STATUS_RANK", "eval_status_expression", "non_terminal_eval_marker"]

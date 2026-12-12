"""Match hosted tool rows to the call that produced them."""

from collections.abc import Sequence
from typing import Any


def filter_tool_calls_for_call(
    rows: Sequence[object], call_execution_id: str, *, require_identified: bool = False
) -> list[dict[str, Any]]:
    kept = []
    for row in rows:
        if isinstance(row, dict):
            owner = row.get("call_execution_id")
            if owner == call_execution_id or (owner is None and not require_identified):
                kept.append(row)
    return kept

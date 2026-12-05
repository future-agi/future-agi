"""Token counts the evaluation agent's model calls used, for billing.

Each entry is one model's prompt and completion tokens:
``{"model": str, "prompt_tokens": int, "completion_tokens": int}``.
The caller prices each entry at its model's price.
"""

from __future__ import annotations

from typing import Any


def _count(usage: Any, key: str) -> int:
    """A whole, non-negative token count from ``usage``, else 0."""
    if not isinstance(usage, dict):
        return 0
    value = usage.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    try:
        count = int(value)
    except (OverflowError, ValueError):
        return 0
    return max(count, 0)


def usage_entry(model_name: Any, usage: Any) -> dict | None:
    """``usage``'s tokens on ``model_name``, or None when it holds none."""
    if not isinstance(model_name, str) or not model_name:
        return None
    prompt = _count(usage, "prompt_tokens")
    completion = _count(usage, "completion_tokens")
    if not (prompt or completion):
        return None
    return {
        "model": model_name,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
    }

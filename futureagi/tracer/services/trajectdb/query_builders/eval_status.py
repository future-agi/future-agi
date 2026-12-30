"""Evaluation status helpers."""

from __future__ import annotations

from typing import Any


def non_terminal_eval_marker(row: dict[str, Any]) -> dict[str, Any] | None:
    status = str(row.get("status") or row.get("eval_status") or "").lower()
    return None if status in {"", "completed", "success", "passed", "failed"} else {"status": status}


def eval_status_expression(alias: str = "s") -> str:
    return f"ifNull({alias}.eval_status, '')"


__all__ = ["eval_status_expression", "non_terminal_eval_marker"]

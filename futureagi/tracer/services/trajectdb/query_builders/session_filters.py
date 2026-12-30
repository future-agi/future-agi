"""Session-specific filter helpers."""

from __future__ import annotations

from typing import Any

SESSION_ID_FILTER_COLS = frozenset({"session", "session_id", "trace_session_id"})
TOPIC_FILTER_COL = "insights_topic"


def is_native_session_id_filter(item: object) -> bool:
    return isinstance(item, dict) and str(item.get("column_id") or item.get("columnId")) in SESSION_ID_FILTER_COLS


def parse_session_id_uuid(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("session id is empty")
    return text


def build_session_id_filter_clause(values: list[str] | tuple[str, ...], *, alias: str = "s") -> tuple[str, dict[str, Any]]:
    ids = tuple(parse_session_id_uuid(value) for value in values)
    return f"{alias}.session_id IN {{session_ids:Array(String)}}", {"session_ids": ids}


__all__ = ["SESSION_ID_FILTER_COLS", "TOPIC_FILTER_COL", "build_session_id_filter_clause", "is_native_session_id_filter", "parse_session_id_uuid"]

"""Display bounds for text-call delivery offsets (not the billed duration)."""

import math
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

ALK_REPORTED_DURATION_MS = "alk_reported_duration_ms"


def text_timeline_source(call) -> str | None:
    metadata = getattr(call, "call_metadata", None)
    if getattr(call, "simulation_call_type", None) != "text":
        return None
    if not isinstance(metadata, dict):
        return None
    # Written by result ingestion even for an omitted duration. Older results
    # have only the preallocation marker, which hosted receipts can share.
    if ALK_REPORTED_DURATION_MS in metadata:
        return "alk_result"
    if isinstance(metadata.get("hosted_harness_receipt"), dict):
        return "hosted_receipt"
    if getattr(call, "ended_at", None) is None:
        # No result yet: a call re-run in place keeps the marker and its earlier
        # chat rows, but neither the receipt nor the call's times.
        return None
    return "alk_result" if metadata.get("external_runner") == "alk" else None


def wall_window_ms(start: object, end: object) -> int | None:
    if isinstance(start, datetime) and isinstance(end, datetime) and end >= start:
        return (end - start) // timedelta(milliseconds=1)
    return None


def in_call_ms(offset: int, window: int | None) -> int:
    return max(0, offset if window is None else min(offset, window))


def chat_start_ms(content: list, *, observed: bool = False) -> int | None:
    """The earliest delivery in a (possibly folded) chat row."""
    offsets = []
    for item in content:
        if isinstance(item, dict):
            ms = item.get("start_time_ms")
            if observed:
                ms = item.get("observed_start_time_ms", ms)
            if isinstance(ms, int):
                offsets.append(ms)
    return min(offsets, default=None)


def provider_offset_ms(value: Any, seconds: bool) -> int | None:
    """Optional timing in retained provider JSON; ignore unavailable values."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value * 1000 if seconds else value
    if not isinstance(value, (str, float)):
        return None
    try:
        number = float(value) * (1000 if seconds else 1)
    except ValueError:
        return None
    return round(number) if math.isfinite(number) else None


def project_tool_times(
    row: dict,
    window: int | None,
    *,
    epoch_ms: int | None = None,
    read_ms: Callable[[Any, bool], int | None] = provider_offset_ms,
    keep_observed: bool = False,
) -> dict:
    """Replace competing display aliases with one bounded start/end on a detail row."""
    for edge, aliases in (
        ("start", ("start_time_seconds", "started_at_seconds")),
        ("end", ("end_time_seconds", "completed_at_seconds")),
    ):
        ms_key = f"{edge}_time_ms"
        unknown_end = edge == "end" and row.get("end_time_seconds", 0) is None
        offset = epoch_ms if edge == "start" else None
        for key in (*aliases, ms_key):
            raw = row.pop(key, None)
            if offset is None and not unknown_end:
                offset = read_ms(raw, key != ms_key)
                stored_zero = offset is not None and offset <= 0
                if edge == "end" and key == ms_key and stored_zero:
                    offset = None  # Stored zero milliseconds means no observed end.
        if offset is not None:
            placed = in_call_ms(offset, window)
            row[ms_key] = placed
            if edge == "end":
                row["end_time_seconds"] = placed / 1000
            elif keep_observed and placed != offset:
                row["observed_start_time_ms"] = offset
    return row

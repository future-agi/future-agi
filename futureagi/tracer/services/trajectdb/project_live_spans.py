"""Whether a project still has a live span."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

# Runs one statement under the caller's own limits and returns its rows.
ReadRows = Callable[[str, dict[str, Any]], Sequence[Any]]


def project_has_live_span(read: ReadRows, project_id: str) -> bool:
    """TrajectDB keeps only the newest version of a span and hides a deleted
    one, so the first row found is the answer."""
    return bool(
        read(
            "SELECT span_id FROM spans "
            "WHERE project_id = {project_id:String} AND is_deleted = 0 LIMIT 1",
            {"project_id": str(project_id)},
        )
    )


__all__ = ["ReadRows", "project_has_live_span"]

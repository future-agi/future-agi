"""An unassessed evaluation is not a choice, even if a label is named N/A."""

import json


class SkippedValue(str):
    """Display text that keeps the skip marker until serialization."""


def is_skipped(metadata):
    """After a JSON boundary, only the stored state identifies a skip."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return False
    return isinstance(metadata, dict) and (
        metadata.get("skipped") is True
        or str(metadata.get("status", "")).strip().lower()
        in {"skipped", "na", "n/a", "not_applicable"}
    )

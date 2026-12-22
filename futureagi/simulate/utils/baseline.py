"""Baseline-id resolution for the drawer's compare-with-baseline view."""

import uuid


def _as_uuid(value):
    """Return ``value`` only when it is a valid UUID string, else None.

    Every baseline is addressed by a session or trace UUID. Generated scenarios
    that were not seeded from transcripts carry synthetic ``UC-XX`` intent ids,
    which must not surface as a baseline id.
    """
    if not isinstance(value, str):
        return None
    try:
        uuid.UUID(value)
    except ValueError:
        return None
    return value


def resolve_baseline_id(row_metadata, *, is_replay):
    """Pick the baseline session/trace id from a Row's metadata.

    Chat replays store the baseline under ``session_id``, voice replays
    under ``trace_id``. Generated replay-session scenarios fall back to
    ``intent_id``. Every candidate is UUID-checked so synthetic intent ids
    never surface as a baseline.
    """
    if not isinstance(row_metadata, dict):
        return None

    return (
        _as_uuid(row_metadata.get("session_id"))
        or _as_uuid(row_metadata.get("trace_id"))
        or (_as_uuid(row_metadata.get("intent_id")) if is_replay else None)
    )

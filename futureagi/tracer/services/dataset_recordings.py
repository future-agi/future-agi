"""What an import may copy into a dataset of a simulation call without recordings.

A dataset cell is a copy: it is mirrored, exported and shared, and nothing gates it
again. So a value is gated before it is written, by the verdict that decides the trace
page it comes from (``tracer.services.simulation_recordings``): a value of a withheld
trace is written in strict mode, with no URL in it at all.

Only a trace with a value that strict mode would change is asked about. No verdict
means no copy: the import fails and can be retried.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from typing import Any

from django.db.utils import ProgrammingError

from tracer.models.trace import Trace
from tracer.services import simulation_recordings as recordings
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.errors import TrajectDbUnavailableError

# The evidence read withholds the largest traces of a page that is too big for one
# read. In a list they show again on the next page; in a dataset the values would be
# lost, so a batch is small, and a trace set aside in it is read alone.
TRACES_PER_READ = 25
READ_WALL_MS = 30_000

TraceKey = recordings.TraceKey


def _trace_metadata(keys: Sequence[TraceKey]) -> list[Any]:
    """The metadata of each trace's Postgres row, which may name the call too."""

    def as_uuid(value: str) -> uuid.UUID | None:
        try:
            return uuid.UUID(value)
        except ValueError:
            return None

    ids = {(as_uuid(project), as_uuid(trace)) for project, trace in keys}
    named = {pair for pair in ids if None not in pair}
    found: dict[TraceKey, Any] = {}
    if named:
        rows = Trace.no_workspace_objects.filter(
            project_id__in={project for project, _ in named},
            id__in={trace for _, trace in named},
        ).values_list("project_id", "id", "metadata")
        with recordings.recording_lookups():
            try:
                found = {(str(p), str(t)): metadata for p, t, metadata in rows}
            except ProgrammingError:  # Traces are kept in TrajectDB only.
                found = {}
    return [found.get(key) for key in keys]


def _withheld(
    organization: Any,
    keys: Sequence[TraceKey],
    memo: dict,
    deadline: ReadDeadline | None,
) -> set[TraceKey]:
    try:
        evidence = recordings.read_trace_evidence(
            keys,
            execute=recordings.evidence_execute,
            deadline=deadline or ReadDeadline.start(READ_WALL_MS),
            missing="strict",
        )
    except recordings.TraceEvidenceUnavailable as exc:
        raise TrajectDbUnavailableError("recording evidence unavailable") from exc
    aside = {
        key
        for key, reason in evidence.strict.items()
        if reason == recordings.STRICT_PAGE_BUDGET and len(keys) > 1
    }
    gate = recordings.TracePageRecordingGate(
        organization,
        [{} for _ in keys],
        keys,
        span_metadata=_trace_metadata(keys),
        evidence=evidence,
        memo=memo,
    )
    withheld = {key for key in keys if key not in aside and gate.withholds_trace(key)}
    for key in aside:
        withheld |= _withheld(organization, [key], memo, deadline)
    return withheld


def without_withheld_recordings(
    organization: Any,
    values: Iterable[tuple[Any, Any, Any]],
    *,
    deadline: ReadDeadline | None = None,
) -> list[Any]:
    """The values of ``(project id, trace id, value)``, each as it may be copied.

    ``organization`` is the one the import acts in, or its id. A value without a
    trace cannot be decided and is copied in strict mode. ``deadline`` bounds the
    whole call, for a caller that a person or a lock waits for; without one each
    read has a wall of its own.
    """
    items = [
        (
            recordings.trace_evidence_key(project_id, trace_id)
            if project_id and trace_id
            else None,
            value,
            not recordings.served_alike_in_strict_mode(value),
        )
        for project_id, trace_id, value in values
    ]
    asked = list(dict.fromkeys(key for key, _, held in items if held and key))
    memo: dict = {}
    withheld: set[TraceKey] = set()
    for start in range(0, len(asked), TRACES_PER_READ):
        batch = asked[start : start + TRACES_PER_READ]
        withheld |= _withheld(organization, batch, memo, deadline)
    return [
        recordings.strict_mode_value(value)
        if held and (key is None or key in withheld)
        else value
        for key, value, held in items
    ]


__all__ = ["READ_WALL_MS", "without_withheld_recordings"]

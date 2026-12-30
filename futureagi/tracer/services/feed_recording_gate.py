"""Recording-visibility gate for Error Feed text surfaces.

Error Feed text surfaces (root-cause, deep-analysis, sidebar eval ``output_str``,
and Linear issue write paths) are backed by traces stored in TrajectDB and
Postgres. Each surface applies the same recording rules as the trace detail
to every live span of each backing trace and to what its spans named before
they were replaced:

- Where any backing trace has its recording links withheld, is missing from the
  trace store, or ``organization`` is ``None`` (or no backing trace can be
  verified), the text is served in strict mode (no URLs).
- Where an evidence read or recording lookup fails, ``TraceEvidenceUnavailable``
  or ``RecordingLookupUnavailable`` propagates so the caller fails closed (503
  on API reads/writes, never serving unredacted text).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from tracer.services import simulation_recordings
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    TraceEvidenceUnavailable,
    TraceKey,
)
from tracer.services.trajectdb.trace_detail_reads import TRACE_DETAIL_DEADLINE_MS

__all__ = [
    "RecordingLookupUnavailable",
    "TraceEvidenceUnavailable",
    "strict_text",
    "traces_require_strict",
    "withheld_trace_keys",
]


def strict_text(text: str | None) -> str | None:
    """Return ``text`` with every URL stripped under the trace-wide strict rule."""
    if not text:
        return text
    return str(simulation_recordings.strict_mode_value(text))


def _normal_keys(trace_keys: Iterable[tuple[Any, Any]]) -> list[TraceKey]:
    return list(
        dict.fromkeys(
            simulation_recordings.trace_evidence_key(project_id, trace_id)
            for project_id, trace_id in trace_keys
            if project_id and trace_id
        )
    )


def _trace_row_metadata_memo(
    project_id: str, trace_id: str, memo: dict[Any, Any] | None
) -> Any:
    if memo is None:
        return simulation_recordings.trace_row_metadata(trace_id, project_id)
    cache_key = ("feed_trace_row_metadata", project_id, trace_id)
    if cache_key not in memo:
        memo[cache_key] = simulation_recordings.trace_row_metadata(trace_id, project_id)
    return memo[cache_key]


def withheld_trace_keys(
    organization: Any,
    trace_keys: Iterable[tuple[Any, Any]],
    *,
    memo: dict[Any, Any] | None = None,
    deadline: ReadDeadline | None = None,
) -> frozenset[TraceKey]:
    """Return the subset of ``(project_id, trace_id)`` keys served strict.

    When ``organization`` is ``None``, every key is returned strict without
    querying ClickHouse or Postgres. Otherwise reads every stored version's
    recording evidence (with missing traces marked strict) and Postgres trace
    metadata, and evaluates them with ``TracePageRecordingGate``.
    """
    keys = _normal_keys(trace_keys)
    if not keys:
        return frozenset()
    if organization is None:
        return frozenset(keys)

    read_deadline = (
        deadline
        if deadline is not None
        else ReadDeadline.start(TRACE_DETAIL_DEADLINE_MS)
    )
    metadata = [
        _trace_row_metadata_memo(project_id, trace_id, memo)
        for project_id, trace_id in keys
    ]
    evidence = simulation_recordings.read_trace_evidence(
        keys,
        execute=simulation_recordings.evidence_execute,
        deadline=read_deadline,
        missing="strict",
        memo=memo,
    )
    attributes: list[dict[str, Any]] = [{} for _ in keys]
    gate = simulation_recordings.TracePageRecordingGate(
        organization,
        attributes,
        keys,
        span_metadata=metadata,
        evidence=evidence,
        memo=memo,
    )
    return frozenset(key for key in keys if gate.withholds_trace(key))


def traces_require_strict(
    organization: Any,
    trace_keys: Iterable[tuple[Any, Any]],
    *,
    memo: dict[Any, Any] | None = None,
    deadline: ReadDeadline | None = None,
) -> bool:
    """Whether text backed by ``trace_keys`` must be served in strict mode.

    Returns ``True`` when ``organization`` is ``None``, when no trace key is
    present to verify, or when any trace in ``trace_keys`` is withheld (including
    traces missing from the trace store).
    """
    keys = _normal_keys(trace_keys)
    if organization is None or not keys:
        return True
    return bool(withheld_trace_keys(organization, keys, memo=memo, deadline=deadline))

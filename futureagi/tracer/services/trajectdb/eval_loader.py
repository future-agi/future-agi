"""Spans, traces and sessions from TrajectDB as Django instances, for evals.

The eval runner reads model fields and follows foreign keys, so a row becomes an
unsaved instance whose relations load from Postgres on access. ``save()`` on one
does nothing: the telemetry is not in Postgres, and saving would create a row.

There is one source. ``DoesNotExist`` means the project has no such row, and
``EvalTelemetryReadError`` that the read failed and may be tried again.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

import structlog

from tracer.services.read_deadlines.read_deadline import ReadDeadlineExceeded
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.span_reader import (
    TrajectDbSpan,
    TrajectDbSpanReader,
    UnscopedSpanReadError,
    get_reader,
    span_attributes,
)
from tracer.utils.skill_files_read import nonspan_attributes, stored_events

if TYPE_CHECKING:
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession

logger = structlog.get_logger(__name__)

T = TypeVar("T")


class EvalTelemetryReadError(RuntimeError):
    """The telemetry of an eval could not be read. Trying again may work."""


def _read(what: str, read: Callable[[], T], **context: Any) -> T:
    try:
        return read()
    except (TrajectDbError, ReadDeadlineExceeded) as error:
        logger.warning(
            "eval_telemetry_read_failed",
            what=what,
            error_type=type(error).__name__,
            **context,
        )
        raise EvalTelemetryReadError(
            f"Evaluation {what} telemetry could not be loaded."
        ) from error


def _json(value: Any) -> Any:
    """Parsed JSON, the text itself when it is none, None when empty."""
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _metadata(value: Any) -> dict | None:
    """The metadata object, also when it was stored as quoted JSON text."""
    for _ in range(2):
        value = _json(value) if isinstance(value, str) else value
    if not isinstance(value, dict):
        return None
    metadata: dict = nonspan_attributes(value)
    return metadata


def _detached(instance: Any) -> Any:
    instance._state.adding = False
    instance._state.db = "default"
    instance.save = lambda *args, **kwargs: None
    return instance


def observation_span_from(span: TrajectDbSpan) -> ObservationSpan:
    """The span as an unsaved ``ObservationSpan``."""
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace import Trace

    instance = _detached(
        ObservationSpan(
            id=span.id,
            project_id=span.project_id,
            project_version_id=span.project_version_id,
            trace_id=span.trace_id,
            parent_span_id=span.parent_span_id or None,
            name=span.name,
            observation_type=span.observation_type,
            operation_name=span.operation_name or None,
            start_time=span.start_time,
            end_time=span.end_time,
            input=_json(span.input),
            output=_json(span.output),
            model=span.model or None,
            provider=span.provider or None,
            prompt_tokens=span.prompt_tokens,
            completion_tokens=span.completion_tokens,
            total_tokens=span.total_tokens,
            # Milliseconds in both, and none for 0, as ``tracer/utils/otel.py``
            # stores them.
            latency_ms=span.latency_ms,
            response_time=float(span.latency_ms) if span.latency_ms else None,
            cost=span.cost,
            status=span.status or None,
            status_message=span.status_message or None,
            eval_status=span.eval_status or "INACTIVE",
            org_id=span.org_id,
            end_user_id=span.end_user_id,
            prompt_version_id=span.prompt_version_id,
            prompt_label_id=span.prompt_label_id,
            custom_eval_config_id=span.custom_eval_config_id,
            semconv_source=span.semconv_source,
        )
    )
    instance.span_attributes = span_attributes(span)
    instance.metadata = _metadata(span.metadata)
    instance.span_events = stored_events(span.span_events)
    instance.resource_attributes = nonspan_attributes(span.resource_attrs)
    # Without this, span.trace would be a Postgres read of a row that is not there.
    instance.trace = _detached(Trace(id=span.trace_id, project_id=span.project_id))
    return instance


def get_observation_span(
    span_id: str, *, select_related: tuple[str, ...] = (), project_id: str | None = None
) -> ObservationSpan:
    """The span of this project, or ``ObservationSpan.DoesNotExist``.

    ``project_id`` is the project the data is in. It is required: the id comes
    from a client, and another organization can hold the same one. Relations
    load on access whatever ``select_related`` names.
    """
    from tracer.models.observation_span import ObservationSpan

    if not project_id:
        raise UnscopedSpanReadError("an eval span read needs the span's project_id")

    def read() -> TrajectDbSpan | None:
        with get_reader() as reader:
            return reader.get(span_id, project_id=project_id)

    span = _read("span", read, span_id=span_id, project_id=str(project_id))
    if span is None:
        raise ObservationSpan.DoesNotExist(
            f"Span {span_id} not found in project {project_id}"
        )
    return observation_span_from(span)


def filter_observation_spans_by_trace(
    trace_id: str,
    *,
    project_id: str | None = None,
    heavy_span_ids: set[str] | None = None,
    include_heavy: bool = False,
) -> list[ObservationSpan]:
    """The live spans of a trace in a project, by start and id.

    Events, resource and overflow attributes are read for the spans in
    ``heavy_span_ids``, or for all with ``include_heavy``; the others have them
    empty.
    """
    if not project_id:
        raise UnscopedSpanReadError(
            "an eval trace-span read needs the trace's project_id"
        )

    def read() -> list[TrajectDbSpan]:
        with get_reader() as reader:
            spans = reader.list_by_trace(
                trace_id, include_heavy=include_heavy, project_id=project_id
            )
            wanted = {span.id for span in spans} & set(heavy_span_ids or ())
            if wanted and not include_heavy:
                heavy = {
                    span.id: span
                    for span in reader.list_by_ids(
                        sorted(wanted), project_id=project_id, trace_ids=[trace_id]
                    )
                }
                spans = [heavy.get(span.id, span) for span in spans]
            return spans

    spans = _read("trace spans", read, trace_id=trace_id, project_id=str(project_id))
    return [observation_span_from(span) for span in spans]


def get_trace(
    trace_id: str,
    *,
    select_related: tuple[str, ...] = (),
    reader: TrajectDbSpanReader | None = None,
    project_id: str,
) -> Trace:
    """The trace of this project, or ``Trace.DoesNotExist``. Pass ``reader`` to
    reuse an open one."""
    from tracer.models.trace import Trace

    if not project_id:
        raise Trace.DoesNotExist(f"Trace {trace_id}: no project given")

    def read() -> dict | None:
        if reader is not None:
            return reader.get_trace_row(str(trace_id), project_id=project_id)
        with get_reader() as opened:
            return opened.get_trace_row(str(trace_id), project_id=project_id)

    row = _read("trace", read, trace_id=str(trace_id), project_id=str(project_id))
    if row is None:
        raise Trace.DoesNotExist(f"Trace {trace_id} not found in project {project_id}")
    return trace_from_row(row)


def trace_from_row(row: dict) -> Trace:
    """An unsaved ``Trace`` from ``TrajectDbSpanReader.get_trace_row``."""
    from tracer.models.trace import Trace

    trace: Trace = _detached(
        Trace(
            id=row["id"],
            project_id=row["project_id"],
            project_version_id=row.get("project_version_id") or None,
            name=row.get("name") or "",
            input=_json(row.get("input")),
            output=_json(row.get("output")),
            metadata=_json(row.get("metadata")),
            error=_json(row.get("error")),
            tags=_json(row.get("tags")) or [],
            external_id=row.get("external_id") or None,
            session_id=row.get("session_id") or None,
            error_analysis_status=row.get("error_analysis_status") or "PENDING",
            created_at=row.get("created_at"),
        )
    )
    return trace


def get_trace_session(session_id: str, *, project: Project) -> TraceSession:
    """The session of this project, or ``TraceSession.DoesNotExist``."""
    from tracer.models.trace_session import TraceSession
    from tracer.services.trajectdb.trace_session_dict_reader import (
        resolve_session_fields,
    )

    fields = _read(
        "session",
        lambda: resolve_session_fields([session_id], project_id=str(project.id)),
        session_id=str(session_id),
        project_id=str(project.id),
    ).get(str(session_id))
    if not fields:
        raise TraceSession.DoesNotExist(
            f"TraceSession {session_id} not found in project {project.id}"
        )
    session: TraceSession = _detached(
        TraceSession(
            id=session_id,
            name=fields.get("display_name") or fields.get("external_session_id") or "",
            bookmarked=bool(fields.get("bookmarked")),
            created_at=fields.get("first_seen"),
            project=project,
        )
    )
    return session


__all__ = [
    "EvalTelemetryReadError",
    "filter_observation_spans_by_trace",
    "get_observation_span",
    "get_trace",
    "get_trace_session",
    "observation_span_from",
    "trace_from_row",
]

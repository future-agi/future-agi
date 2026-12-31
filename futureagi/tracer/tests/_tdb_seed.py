"""Put Postgres test rows into TrajectDB, where the product reads them.

Production fills TrajectDB from ingestion (spans, traces, sessions) and from
``trajectdb pg-mirror`` (evals, scores and the usage ledger). Neither runs in a test, so an endpoint
that reads TrajectDB finds nothing for a row created with the Django ORM. These
helpers write the same row a second time, through the writers production uses::

    span = ObservationSpan.objects.create(...)
    seed_span(span)
    response = auth_client.get("/some/endpoint/")

The server is the one of ``settings.TRAJECTDB``. Nothing here resets it: every
test has its own project, and the store is only ever read by project.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from tracer.services.simulation_recordings import PROVENANCE_TABLE, provenance_row
from tracer.services.trajectdb.client import TrajectDbClient, get_trajectdb_client
from tracer.services.trajectdb.params import datetime_text
from tracer.services.trajectdb.writers.adapter import (
    SPAN_FIELDS,
    epoch_ns,
    span_row,
    trace_row,
)
from tracer.services.trajectdb.writers.deletes import delete_spans as erase_spans
from tracer.services.trajectdb.writers.dimensions import CuratedSession, session_row
from tracer.services.trajectdb.writers.spans import write_spans
from tracer.services.trajectdb.writers.traces import insert_trace_rows


def _span_fields(span: Any) -> dict[str, Any]:
    if isinstance(span, dict):
        return {**dict.fromkeys(SPAN_FIELDS), **span}
    fields = {name: getattr(span, name, None) for name in SPAN_FIELDS}
    fields["id"] = str(span.id)
    fields["deleted"] = bool(getattr(span, "deleted", False))
    fields["org_id"] = fields["org_id"] or getattr(
        getattr(span, "project", None), "organization_id", None
    )
    trace = getattr(span, "trace", None)
    fields["trace_session_id"] = getattr(span, "trace_session_id", None) or getattr(
        trace, "session_id", None
    )
    fields["trace_name"] = getattr(trace, "name", None)
    return fields


def seed_span(span: Any, *, client: TrajectDbClient | None = None) -> None:
    """Store one ``ObservationSpan`` (or a dict with its fields)."""
    seed_spans([span], client=client)


def seed_spans(
    spans: Iterable[Any],
    *,
    client: TrajectDbClient | None = None,
    arrived_when_created: bool = False,
) -> int:
    """Store spans and return how many.

    They are written as production writes them: one marked ``deleted`` is
    erased, and what each names of a simulated call is recorded. They arrive
    now. With ``arrived_when_created`` they arrived at their ``created_at``, for
    tests of arrival windows.
    """
    fields = [_span_fields(span) for span in spans]
    if not arrived_when_created:
        return write_spans(fields, client=client)
    client = client or get_trajectdb_client()
    rows = [
        span_row(span, ingested_at_ns=epoch_ns(span["created_at"])) for span in fields
    ]
    named = [
        found
        for row, span in zip(rows, fields, strict=True)
        if (found := provenance_row(row, span)) is not None
    ]
    if named:
        client.insert_rows(PROVENANCE_TABLE, named)
    return client.insert_rows("spans", rows) if rows else 0


def seed_traces(
    traces: Iterable[Any], *, client: TrajectDbClient | None = None
) -> int:
    """Store the traces' own fields: name, tags, metadata, input, output."""
    version = time.time_ns()
    rows = [trace_row(trace, version_ns=version) for trace in traces]
    return insert_trace_rows(rows, client=client) if rows else 0


def seed_trace(trace: Any, *, client: TrajectDbClient | None = None) -> int:
    return seed_traces([trace], client=client)


def seed_trace_sessions(
    sessions: Iterable[Any], *, client: TrajectDbClient | None = None
) -> int:
    """Store sessions, whose spans carry only the session's id."""
    version = time.time_ns()
    rows = [
        session_row(
            CuratedSession(
                project_id=session.project_id,
                trace_session_id=session.id,
                external_session_id=session.name or "",
            ),
            version_ns=version,
            first_seen=getattr(session, "created_at", None),
        )
        for session in sessions
    ]
    if not rows:
        return 0
    client = client or get_trajectdb_client()
    return client.insert_rows("curated_trace_sessions", rows)


def _text_id(value: Any) -> str | None:
    return str(value) if value else None


def _json_text(value: Any) -> str | None:
    return value if value is None or isinstance(value, str) else json.dumps(value)


def _mirrored(row: Any) -> dict[str, Any]:
    """What ``pg-mirror`` stores with every row."""
    now = datetime.now(UTC)
    return {
        "id": str(row.id),
        "_peerdb_version": time.time_ns(),
        "_peerdb_is_deleted": 0,
        "_peerdb_synced_at": datetime_text(now),
        "created_at": datetime_text(row.created_at or now),
        "updated_at": datetime_text(row.updated_at or now),
        "deleted": bool(row.deleted),
        "deleted_at": datetime_text(row.deleted_at) if row.deleted_at else None,
        "trace_id": _text_id(row.trace_id),
        "observation_span_id": _text_id(row.observation_span_id),
        "trace_session_id": _text_id(row.trace_session_id),
    }


def seed_scores(
    scores: Iterable[Any], *, client: TrajectDbClient | None = None
) -> int:
    """Store ``Score`` rows as the mirror does."""
    rows = [
        {
            **_mirrored(score),
            "source_type": score.source_type or "",
            "label_id": str(score.label_id),
            "value": _json_text(score.value),
            "annotator_id": _text_id(score.annotator_id),
            "score_source": score.score_source,
            "notes": score.notes,
            "organization_id": str(score.organization_id),
            "workspace_id": _text_id(score.workspace_id),
            "tracer_project_id": _text_id(score.tracer_project_id),
        }
        for score in scores
    ]
    if not rows:
        return 0
    client = client or get_trajectdb_client()
    return client.insert_rows("pg_model_hub_score", rows)


def seed_score(score: Any, *, client: TrajectDbClient | None = None) -> None:
    seed_scores([score], client=client)


def seed_eval_loggers(
    eval_loggers: Iterable[Any], *, client: TrajectDbClient | None = None
) -> int:
    """Store ``EvalLogger`` rows as the mirror does."""
    rows = [
        {
            **_mirrored(log),
            "target_type": log.target_type or "span",
            "custom_eval_config_id": _text_id(log.custom_eval_config_id),
            "eval_task_id": _text_id(log.eval_task_id),
            "output_bool": log.output_bool,
            "output_float": log.output_float,
            "output_str": log.output_str,
            "output_str_list": _json_text(log.output_str_list),
            "output_metadata": _json_text(log.output_metadata),
            "eval_explanation": log.eval_explanation,
            "results_explanation": _json_text(log.results_explanation),
            "results_tags": _json_text(log.results_tags),
            "eval_tags": _json_text(log.eval_tags),
            "eval_type_id": log.eval_type_id,
            "eval_id": log.eval_id,
            "error": bool(log.error),
            "error_message": log.error_message,
            "status": log.status,
            "skipped_reason": log.skipped_reason,
        }
        for log in eval_loggers
    ]
    if not rows:
        return 0
    client = client or get_trajectdb_client()
    return client.insert_rows("pg_tracer_eval_logger", rows)


def seed_api_call_logs(
    logs: Iterable[Any], *, client: TrajectDbClient | None = None
) -> int:
    """Store ``APICallLog`` rows (the usage ledger) as the mirror does."""
    now = datetime.now(UTC)
    rows = [
        {
            "id": log.id,
            "_peerdb_version": time.time_ns(),
            "_peerdb_is_deleted": 0,
            "_peerdb_synced_at": datetime_text(now),
            "created_at": datetime_text(log.created_at),
            "updated_at": datetime_text(log.updated_at),
            "deleted": bool(log.deleted),
            "deleted_at": datetime_text(log.deleted_at) if log.deleted_at else None,
            "log_id": str(log.log_id),
            "organization_id": str(log.organization_id),
            "workspace_id": _text_id(log.workspace_id),
            "api_call_type_id": log.api_call_type_id,
            "status": log.status,
            "source": log.source,
            "source_id": log.source_id,
            # The text of the jsonb value: a string in it keeps its quotes.
            "config": json.dumps(log.config),
        }
        for log in logs
    ]
    if not rows:
        return 0
    client = client or get_trajectdb_client()
    return client.insert_rows("pg_usage_apicalllog", rows)


def delete_spans(
    spans: Iterable[Any], *, client: TrajectDbClient | None = None
) -> None:
    """Erase these spans again. The rest of their traces stays."""
    erase_spans(
        ((span.project_id, span.trace_id, span.id) for span in spans), client=client
    )


def delete_spans_for_project(
    project_id: Any, *, client: TrajectDbClient | None = None
) -> None:
    (client or get_trajectdb_client()).command(
        "DELETE FROM spans WHERE project_id = {project_id:String}",
        {"project_id": str(project_id)},
    )

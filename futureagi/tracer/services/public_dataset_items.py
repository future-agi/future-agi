"""Add a project's traces or spans to a dataset through the public API, once each.

The rows are written by ``import_spans_bulk_added_ids``, the bounded import the
Observe "add to dataset" bulk path uses: rows, cells and one receipt per
(dataset, project, span) commit together under the dataset lock, one chunk of
at most 200 spans per transaction, so an id sent again finds its receipt and is
reported ``unchanged`` instead of adding a second row.

"Once" is kept by receipts, not by rows: a row added by the older background
import or by hand has no receipt, so its span can be added again, and a row a
user deleted keeps its receipt, so adding its span again reports
``unchanged``. Ids that are not the project's (absent, or in another project)
are reported ``not_found`` and never read further. Spans are read from
ClickHouse with the project and organization filter the bounded import itself
applies, so a trace this route finds is one that import can write.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import structlog
from django.conf import settings
from django.db import OperationalError, connection, transaction

try:
    from model_hub.services.row_source_gate import row_source_enabled
except ImportError:
    from tfc.utils.default_on import on_unless_turned_off

    def row_source_enabled() -> bool:
        return on_unless_turned_off("DSX_DATASET_ROW_SOURCE_ENABLED")


try:
    from model_hub.services.row_sources import SOURCE_CONTEXT_VERSION
except ImportError:
    SOURCE_CONTEXT_VERSION = 1

import tracer.tasks.dataset as _dataset_tasks
from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from model_hub.models.develop_dataset import Column
from tracer.serializers.public_dataset_items import MAX_ITEMS
from tracer.services.dataset_bulk import (
    BULK_IMPORT_MAX_ITEMS,
    SPANS_UNAVAILABLE,
    import_spans_bulk_added_ids,
)
from tracer.services.dataset_sources import validate_import_mapping


class _FallbackSpansUnavailable(Exception):
    pass


SpansUnavailableForExport: Any = getattr(
    _dataset_tasks, "SpansUnavailableForExport", _FallbackSpansUnavailable
)

logger = structlog.get_logger(__name__)

SOURCE_PUBLIC_API = "public_api"
# One chunk waits at most this long for the dataset lock, then the request
# stops (503 when nothing was added, 207 with the rest failed otherwise).
SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
NO_MAPPED_COLUMN = "No dataset column names a span field; send a mapping"
# Messages the route may show as they are; every other error is sanitized.
PUBLIC_MESSAGES = frozenset({NO_MAPPED_COLUMN})


class TooManySpans(Exception):
    """The requested traces hold more root spans than one request may add."""


class DatasetUnavailable(Exception):
    """Nothing was added: the dataset was busy or ClickHouse lagged; retry."""


def _canonical_trace_id(value: str) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _column_mapping(dataset, mapping) -> list[dict]:
    """The writer mapping (column_id/column_name/span_field) for every column.

    Named columns take their span field; the dataset's other columns are left
    blank, as in the Observe import. Without a mapping, a column named after a
    span field takes that field.
    """
    from tracer.services.clickhouse.v2.span_reader import _EXPORT_FIELD_COLUMNS

    columns = {
        column.name: column
        for column in Column.no_workspace_objects.filter(dataset=dataset, deleted=False)
    }
    if mapping:
        validate_import_mapping(mapping, new_columns=False)
        if any(item["col_name"] not in columns for item in mapping):
            raise ValueError("Column unavailable in this dataset")
        fields = {
            item["col_name"]: item.get("span_field") or item["col_name"]
            for item in mapping
        }
    else:
        fields = {name: name for name in columns if name in _EXPORT_FIELD_COLUMNS}
        if not fields:
            raise ValueError(NO_MAPPED_COLUMN)
    return [
        {
            "column_id": str(column.id),
            "column_name": name,
            "span_field": fields.get(name),
        }
        for name, column in columns.items()
    ]


def _source_context(kind: str, project):
    """Each row records the trace and span it came from, while row sources are on."""
    if not row_source_enabled():
        return None
    return {"v": SOURCE_CONTEXT_VERSION, "kind": kind, "project_id": str(project.id)}


def _read_cap_ms() -> int:
    """The server cap of each span read: the interactive analytics wall."""
    return int(cast(Any, settings).INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS)


def _spans_by_requested_id(project, kind: str, requested: list[str]):
    """``{requested id: [span ids]}`` for the ids that are the project's."""
    from tracer.services.clickhouse.v2 import reader_with_server_cap

    scope = {
        "project_id": str(project.id),
        "org_id": str(project.organization_id),
    }
    if kind == "trace":
        canonical = {raw: _canonical_trace_id(raw) for raw in requested}
        valid = list(dict.fromkeys(value for value in canonical.values() if value))
        roots: dict[str, list[str]] = {}
        if valid:
            with reader_with_server_cap(_read_cap_ms()) as reader:
                for span in reader.roots_by_trace_ids(valid, **scope):
                    roots.setdefault(str(span.trace_id), []).append(str(span.id))
        return {
            raw: list(dict.fromkeys(roots[value]))
            for raw, value in canonical.items()
            if value in roots
        }
    with reader_with_server_cap(_read_cap_ms()) as reader:
        spans = reader.list_by_ids(requested, include_heavy=False, **scope)
    found = {str(span.id) for span in spans}
    return {raw: [raw] for raw in requested if raw in found}


def _chunks(spans_by_id) -> list[list[str]]:
    """The spans in request order, at most BULK_IMPORT_MAX_ITEMS a chunk.

    One requested id's spans share a chunk unless they alone exceed it, so a
    partial result rarely splits a trace.
    """
    chunks: list[list[str]] = []
    chunk: list[str] = []
    seen: set[str] = set()
    for spans in spans_by_id.values():
        group = [span for span in spans if span not in seen]
        seen.update(group)
        if chunk and len(chunk) + len(group) > BULK_IMPORT_MAX_ITEMS:
            chunks.append(chunk)
            chunk = []
        while len(group) > BULK_IMPORT_MAX_ITEMS:
            chunks.append(group[:BULK_IMPORT_MAX_ITEMS])
            group = group[BULK_IMPORT_MAX_ITEMS:]
        chunk.extend(group)
    if chunk:
        chunks.append(chunk)
    return chunks


def _present_spans(project, span_ids: list[str]) -> set[str]:
    from tracer.services.clickhouse.v2 import reader_with_server_cap

    with reader_with_server_cap(_read_cap_ms()) as reader:
        spans = reader.list_by_ids(
            span_ids,
            include_heavy=False,
            project_id=str(project.id),
            org_id=str(project.organization_id),
        )
    return {str(span.id) for span in spans}


def _import_chunk(
    project,
    chunk,
    vanished: set[str],
    rejected: set[str] | None = None,
    **import_kwargs,
) -> list[str]:
    """Import one chunk in its own transaction; returns the span ids it added.

    The transaction takes the dataset lock and waits for it at most as long as
    ``SET_LOCK_TIMEOUT`` allows. A span that left ClickHouse after it was found
    goes into ``vanished`` and the rest of the chunk is imported once more.
    When ``rejected`` is given, spans whose content cannot be read are added
    to ``rejected`` while the rest of the chunk still commits.
    """
    for attempt in range(2):
        attempt_rejected: set[str] = set()
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(SET_LOCK_TIMEOUT)
                added = list(
                    import_spans_bulk_added_ids(
                        span_ids=chunk,
                        rejected=attempt_rejected if rejected is not None else None,
                        **import_kwargs,
                    )
                )
            if rejected is not None:
                rejected.update(attempt_rejected)
            return added
        except ValueError as exc:
            if attempt or exc.args != (SPANS_UNAVAILABLE,):
                raise
            present = _present_spans(project, chunk)
            gone = [span for span in chunk if span not in present]
            if not gone:
                raise
            vanished.update(gone)
            chunk = [span for span in chunk if span in present]
            if not chunk:
                return []
    return []


def _validation_error(exc: Exception) -> bool:
    """A refusal the route answers with a 400 and its message, as the view does."""
    import tracer.views.dataset as _dataset_views

    if isinstance(exc, _dataset_tasks.RowsRefusedBySchema):
        return True
    bulk_validation_messages = getattr(_dataset_views, "_BULK_VALIDATION_MESSAGES", ())
    if not isinstance(exc, ValueError) or len(exc.args) != 1:
        return False
    message = exc.args[0]
    return isinstance(message, str) and (
        message in bulk_validation_messages or message in PUBLIC_MESSAGES
    )


def _expected(exc: Exception) -> bool:
    """A busy store or a refused request: logged without its traceback."""
    return _retryable(exc) or _validation_error(exc)


def _retryable(exc: Exception) -> bool:
    """A busy or briefly unreachable store: the caller may simply retry."""
    from tracer.services.clickhouse.read_budget import (
        is_clickhouse_api_read_unavailable_error,
    )

    return isinstance(
        exc, (OperationalError, SpansUnavailableForExport)
    ) or is_clickhouse_api_read_unavailable_error(exc)


def add_dataset_items(
    *,
    project,
    dataset,
    workspace,
    kind: str,
    ids: list[str],
    mapping=None,
    actor=None,
    api_key=None,
) -> dict:
    """Add the project's traces (``kind="trace"``) or spans to ``dataset``.

    Returns ``{"added", "unchanged", "not_found"}`` in the caller's ids, each
    once and in request order, plus ``"failed"`` when a chunk could not be
    written after an earlier one committed. Each chunk of at most
    BULK_IMPORT_MAX_ITEMS spans commits in its own transaction, so the dataset
    lock is held for one chunk at a time; receipts make a retry of the failed
    ids safe. A requested id is failed when any of its spans failed, added
    when all of them are in and one was added by this call, and unchanged
    otherwise. One audit entry names every id with a committed row (a failed
    id whose other spans committed included); it is written even when a later
    chunk fails, and a failing audit write is logged, never raised.

    Raises ``DatasetUnavailable`` when nothing was added and the chunk failed
    for a retryable reason (a lock wait, ClickHouse lag); any other error with
    nothing added is logged and raised as it is.
    """
    requested = list(dict.fromkeys(str(value) for value in ids))
    spans_by_id = _spans_by_requested_id(project, kind, requested)
    if not spans_by_id:
        return {"added": [], "unchanged": [], "not_found": requested}
    if len({span for spans in spans_by_id.values() for span in spans}) > MAX_ITEMS:
        raise TooManySpans
    import_kwargs = {
        "dataset_id": dataset.id,
        "project_id": project.id,
        "organization": project.organization,
        "workspace": workspace,
        "column_span_mapping": _column_mapping(dataset, mapping),
        "source_context": _source_context(kind, project),
    }

    added_spans: set[str] = set()
    failed_spans: set[str] = set()
    vanished: set[str] = set()
    error = None
    try:
        for chunk in _chunks(spans_by_id):
            if error is not None:
                failed_spans.update(chunk)
                continue
            try:
                added_spans.update(
                    _import_chunk(
                        project,
                        chunk,
                        vanished,
                        rejected=failed_spans,
                        **import_kwargs,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - reported as failed ids
                error = exc
                failed_spans.update(chunk)
                logger.warning(
                    "public_dataset_items_chunk_failed",
                    dataset_id=str(dataset.id),
                    error_type=type(exc).__name__,
                    # A refusal the caller may read: no trace content in it.
                    reason=exc.args[0] if _validation_error(exc) else None,
                    chunk_size=len(chunk),
                    exc_info=not _expected(exc),
                )
    finally:
        # Every id with a committed row, including ids whose other spans failed.
        written = [
            raw
            for raw in requested
            if any(span in added_spans for span in spans_by_id.get(raw, ()))
        ]
        if written:
            try:
                _audit(project, dataset, written, actor=actor, api_key=api_key)
            except Exception as exc:  # noqa: BLE001 - the rows are committed
                logger.error(
                    "public_dataset_items_audit_failed",
                    dataset_id=str(dataset.id),
                    error_type=type(exc).__name__,
                )
    outcome = _outcome(requested, spans_by_id, added_spans, failed_spans, vanished)
    if error is not None and not added_spans:
        if _retryable(error):
            raise DatasetUnavailable from error
        if not _validation_error(error):
            logger.exception(
                "public_dataset_items_failed",
                dataset_id=str(dataset.id),
                error_type=type(error).__name__,
                exc_info=error,
            )
        raise error
    if not outcome["failed"]:
        del outcome["failed"]
    return outcome


def _outcome(requested, spans_by_id, added_spans, failed_spans, vanished) -> dict:
    outcome: dict[str, list[str]] = {
        "added": [],
        "unchanged": [],
        "not_found": [],
        "failed": [],
    }
    for raw in requested:
        spans = [span for span in spans_by_id.get(raw, ()) if span not in vanished]
        if not spans:
            outcome["not_found"].append(raw)
        elif any(span in failed_spans for span in spans):
            # Not done until every span is in; a retry is safe by receipts.
            outcome["failed"].append(raw)
        elif any(span in added_spans for span in spans):
            outcome["added"].append(raw)
        else:
            outcome["unchanged"].append(raw)
    return outcome


def _audit(project, dataset, added: list[str], *, actor, api_key) -> None:
    """One entry naming who added which ids; never any trace content."""
    workspace_id = dataset.workspace_id or project.workspace_id
    AuditLog.objects.create(
        organization_id=project.organization_id,
        actor=actor,
        action=AuditAction.DATASET_ITEMS_ADDED_FROM_TRACES,
        scope=AuditScope.WORKSPACE,
        target_id=dataset.id,
        metadata={
            "source": SOURCE_PUBLIC_API,
            "project_id": str(project.id),
            "dataset_id": str(dataset.id),
            "workspace_id": str(workspace_id) if workspace_id else None,
            "api_key_id": str(api_key.pk) if api_key is not None else None,
            "count": len(added),
            "added_ids": added,
        },
    )

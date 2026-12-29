"""Bounded, synchronous Observe imports with transactionally durable receipts."""

from typing import Any, cast

from django.conf import settings
from django.db import transaction

from model_hub.models.develop_dataset import Column, Dataset
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.models.project import Project
from tracer.services.clickhouse.v2 import get_reader, reader_with_server_cap
from tracer.services.dataset_export_scope import workspace_scope_q as _workspace_scope_q
from tracer.tasks import dataset as _dataset_tasks

BULK_IMPORT_MAX_ITEMS = 200
SPANS_UNAVAILABLE = "One or more selected spans are unavailable in this project"
TEXT_ENVELOPE_KEYS = frozenset({"input", "question", "prompt", "text", "content"})


def unwrap_single_key_text_envelope(value: object) -> object:
    """Return the inner string when ``value`` is a single-key text envelope.

    Unwraps only when ``value`` is a ``dict`` with exactly one key in
    ``TEXT_ENVELOPE_KEYS`` whose value is a ``str``. Multi-key structured
    objects, non-envelope keys, and non-string values are returned untouched.
    """
    if isinstance(value, dict) and len(value) == 1:
        ((key, inner),) = value.items()
        if (
            isinstance(key, str)
            and key.lower() in TEXT_ENVELOPE_KEYS
            and isinstance(inner, str)
        ):
            return inner
    return value


def _not_already_held(dataset, span_ids, spans, source_context):
    """``span_ids`` without the root spans whose trace or session the dataset
    already holds, whichever import wrote that row.

    A receipt only knows the spans this route imported. Add rows writes rows
    without receipts, so a trace or session import also asks the one rule every
    import follows (model_hub.services.dataset_imports.held_sources). A span
    import keeps to its receipts: two spans of one trace are different rows.
    """
    kind = source_context.get("kind") if isinstance(source_context, dict) else None
    if kind not in ("trace", "session") or not span_ids:
        return span_ids
    from model_hub.services.dataset_imports import held_sources

    sources = {}
    for span in spans:
        session = getattr(span, "trace_session_id", None)
        sources[str(span.id)] = (str(span.trace_id), str(session) if session else None)
    held = held_sources(
        dataset,
        session_ids=[session for _, session in sources.values()],
        trace_ids=[trace for trace, _ in sources.values()],
    )
    return [sid for sid in span_ids if not held.holds_trace(*sources[sid])]


def import_spans_bulk(
    *,
    dataset_id,
    project_id,
    organization,
    workspace,
    span_ids,
    column_span_mapping,
    source_context=None,
):
    """Import once per (dataset, project, span), including across retries.

    The caller passes serialized writer mappings (column_id/span_field). Every
    selected ID is validated, including previously imported IDs. Rows, cells and
    receipts commit together. Dataset locking serializes concurrent bulk calls.
    """
    ids = [str(value) for value in span_ids]
    added = import_spans_bulk_added_ids(
        dataset_id=dataset_id,
        project_id=project_id,
        organization=organization,
        workspace=workspace,
        span_ids=ids,
        column_span_mapping=column_span_mapping,
        source_context=source_context,
    )
    return {
        "added": len(added),
        "skipped": len(ids) - len(added),
        "rows_created": len(added),
    }


def import_spans_bulk_added_ids(
    *,
    dataset_id,
    project_id,
    organization,
    workspace,
    span_ids,
    column_span_mapping,
    source_context=None,
    rejected: set[str] | None = None,
):
    """``import_spans_bulk``, returning the span ids this call added.

    The others already had a receipt for this dataset and project, read under
    the dataset lock, so they were left as they were. When ``rejected`` is
    given, spans whose content cannot be read are added to ``rejected``
    without receipts while the remaining spans are written.
    """
    ids = [str(value) for value in span_ids]
    if not ids or len(ids) > BULK_IMPORT_MAX_ITEMS:
        raise ValueError("Select between 1 and 200 spans for a bulk import")
    if any(not value or len(value) > 255 for value in ids):
        raise ValueError("Invalid span ID")
    unique_ids = list(dict.fromkeys(ids))
    if not Project.no_workspace_objects.filter(
        _workspace_scope_q("workspace", workspace, organization),
        id=project_id,
        organization=organization,
    ).exists():
        raise ValueError("Project unavailable in this workspace")

    with transaction.atomic():
        dataset = (
            Dataset.no_workspace_objects.select_for_update(of=("self",))
            .filter(
                _workspace_scope_q("workspace", workspace, organization),
                id=dataset_id,
                organization=organization,
                deleted=False,
            )
            .first()
        )
        if dataset is None:
            raise ValueError("Dataset unavailable in this workspace")
        column_ids = {str(item["column_id"]) for item in column_span_mapping}
        if not column_ids or column_ids != {
            str(value)
            for value in Column.no_workspace_objects.filter(
                dataset=dataset,
                deleted=False,
                id__in=column_ids,
            ).values_list("id", flat=True)
        }:
            raise ValueError("Column unavailable in this dataset")
        # Read under the dataset lock, so the server stops it at the
        # interactive wall instead of holding the lock for as long as it runs.
        cap_ms = int(getattr(settings, "INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS", 30_000))
        with reader_with_server_cap(cap_ms, get_reader) as reader:
            spans = reader.list_by_ids(
                unique_ids,
                project_id=str(project_id),
                org_id=str(organization.id),
            )
        if {str(span.id) for span in spans} != set(unique_ids) or any(
            str(span.project_id) != str(project_id) for span in spans
        ):
            raise ValueError(SPANS_UNAVAILABLE)

        traces_by_span: dict[str, set[str]] = {}
        for span in spans:
            traces_by_span.setdefault(str(span.id), set()).add(str(span.trace_id))
        if any(len(trace_ids) != 1 for trace_ids in traces_by_span.values()):
            raise ValueError("Selected span IDs are ambiguous across traces")

        imported = set(
            DatasetImportReceipt.objects.filter(
                dataset=dataset,
                project_id=project_id,
                span_id__in=unique_ids,
            ).values_list("span_id", flat=True)
        )
        pending = [sid for sid in unique_ids if sid not in imported]
        pending = _not_already_held(dataset, pending, spans, source_context)
        if not pending:
            return []
        write_fn = cast(Any, _dataset_tasks).write_spans_to_dataset
        write_kwargs: dict[str, Any] = {
            "project_id": str(project_id),
            "org_id": str(organization.id),
            "source_context": source_context,
        }
        chunk_rejected: set[str] = set()
        if rejected is not None:
            write_kwargs["rejected"] = chunk_rejected
        result = write_fn(
            pending,
            str(dataset.id),
            column_span_mapping,
            **write_kwargs,
        )
        if rejected is not None:
            rejected.update(chunk_rejected)
        written = [sid for sid in pending if sid not in chunk_rejected]
        if written:
            DatasetImportReceipt.objects.bulk_create(
                [
                    DatasetImportReceipt(
                        dataset=dataset,
                        project_id=project_id,
                        span_id=sid,
                        row_id=row_id,
                    )
                    for sid, row_id in zip(written, result["row_ids"], strict=True)
                ]
            )
        return written

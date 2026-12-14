"""# noqa: FORMAT
Dataset Creation Tasks

Tasks for creating datasets from observation spans.
"""

import json  # noqa: I001
import uuid
from datetime import timedelta

import structlog
from django.db import close_old_connections, transaction
from django.db.models import F, Q
from django.utils import timezone

from model_hub._compat.media_offload import resolve_media
from tfc.temporal import temporal_activity
from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

logger = structlog.get_logger(__name__)


class SpansUnavailableForExport(RuntimeError):
    """ClickHouse returned fewer of the requested spans than were found earlier.

    Usually replication lag, so a retry can succeed. A ``RuntimeError``, so
    callers that catch that keep working.
    """


CHUNK_SIZE = 500  # Process 500 spans at a time
CH_EXPORT_READ_BATCH_SIZE = 25
CH_CHILD_TREE_TRACE_BATCH_SIZE = 5
DATASET_IMPORT_CHUNK_KEY = "_dataset_import_chunk"
_DATASET_IMPORT_USAGE_NAMESPACE = uuid.UUID("14b691f7-b00d-42df-a7ce-1eeecf863fe8")
_IMPORT_CHUNK_DRAIN_AGE = timedelta(minutes=5)
_IMPORT_CHUNK_DRAIN_LIMIT = 100

# Fields to include when serializing a child span
_CHILD_SPAN_FIELDS = [
    "id",
    "name",
    "observation_type",
    "operation_name",
    "status",
    "status_message",
    "model",
    "provider",
    "input",
    "output",
    "metadata",
    "span_attributes",
    "model_parameters",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "latency_ms",
    "cost",
    "tags",
    "span_events",
]


def _chspan_field_value(span, field_name):
    """Look up a span field by name, returning the same value as
    ``getattr(observation_span, field_name)`` would on the Django model
    where possible. Handles the columns that don't live as flat CH fields:

      • ``model_parameters`` / ``input_images`` / ``eval_input`` /
        ``eval_attributes`` round-trip into ``attributes_extra`` (per
        ``tracer/services/clickhouse/v2/adapter.py:330``) and are pulled
        back out here.
      • ``span_attributes`` is the merged typed-maps + non-roundtripped
        overflow dict — same shape ``ObservationSpanSerializer`` emits.
      • ``metadata`` / ``tags`` / ``span_events`` come back as JSON
        strings on CHSpan; decode them so callers see Python dicts/lists
        (matching the prior Django JSONField behavior).
    """
    if field_name in (
        "model_parameters",
        "input_images",
        "eval_input",
        "eval_attributes",
    ):
        from tracer.services.clickhouse.v2.span_reader import CHSpanReader

        extra = CHSpanReader.attributes_extra_as_dict(span)
        if not isinstance(extra, dict):
            return None
        return extra.get(field_name)
    if field_name == "span_attributes":
        from tracer.services.clickhouse.v2.span_reader import CHSpanReader

        extra = CHSpanReader.attributes_extra_as_dict(span)
        if not isinstance(extra, dict):
            extra = {}
        merged: dict = {}
        merged.update(span.attrs_string or {})
        merged.update(span.attrs_number or {})
        merged.update(span.attrs_bool or {})
        for k, v in extra.items():
            if k not in (
                "model_parameters",
                "input_images",
                "eval_input",
                "eval_attributes",
            ):
                merged[k] = v
        return merged
    if field_name == "metadata":
        try:
            return json.loads(span.metadata) if span.metadata else {}
        except (json.JSONDecodeError, TypeError):
            return {}
    if field_name == "tags":
        try:
            return json.loads(span.tags) if span.tags else []
        except (json.JSONDecodeError, TypeError):
            return []
    if field_name == "span_events":
        try:
            return json.loads(span.span_events) if span.span_events else []
        except (json.JSONDecodeError, TypeError):
            return []
    if field_name == "input":
        try:
            return json.loads(span.input) if span.input else None
        except (json.JSONDecodeError, TypeError):
            return span.input
    if field_name == "output":
        try:
            return json.loads(span.output) if span.output else None
        except (json.JSONDecodeError, TypeError):
            return span.output
    return getattr(span, field_name, None)


def _json_value(raw, default=None):
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default


def _export_span_field_value(span, field_name):
    if not isinstance(span, dict):
        return _chspan_field_value(span, field_name)

    if field_name == "id":
        return span.get("id")

    if field_name in (
        "model_parameters",
        "input_images",
        "eval_input",
        "eval_attributes",
    ):
        extra = _json_value(span.get("attributes_extra"), default={})
        if not isinstance(extra, dict):
            return None
        return extra.get(field_name)

    if field_name == "span_attributes":
        extra = _json_value(span.get("attributes_extra"), default={})
        if not isinstance(extra, dict):
            extra = {}
        merged = {}
        merged.update(span.get("attrs_string") or {})
        merged.update(span.get("attrs_number") or {})
        merged.update(span.get("attrs_bool") or {})
        for key, value in extra.items():
            if key not in (
                "model_parameters",
                "input_images",
                "eval_input",
                "eval_attributes",
            ):
                merged[key] = value
        return merged

    if field_name in ("metadata", "resource_attributes"):
        source_field = (
            "resource_attrs" if field_name == "resource_attributes" else field_name
        )
        return _json_value(span.get(source_field), default={})

    if field_name in ("tags", "span_events"):
        return _json_value(span.get(field_name), default=[])

    if field_name in ("input", "output"):
        parsed = _json_value(span.get(field_name), default=None)
        return span.get(field_name) if parsed is None else parsed

    if field_name == "project":
        return span.get("project_id")

    if field_name == "trace":
        return span.get("trace_id")

    return span.get(field_name)


def _mapped_span_fields(column_span_mapping_data):
    virtual_fields = {"child_spans", "eval_metrics", "annotation_metrics"}
    fields = set()
    for mapping in column_span_mapping_data:
        # Explicit None leaves a cell blank; only an omitted key falls back.
        field_name = mapping.get("span_field", mapping.get("column_name"))
        if field_name and field_name not in virtual_fields:
            fields.add(field_name)
    return fields


def _export_span_rows(
    reader, span_ids, mapped_span_fields, project_id=None, org_id=None
):
    if not span_ids:
        return {}

    try:
        return reader.export_fields_by_ids(
            [str(s) for s in span_ids],
            mapped_span_fields,
            project_id=str(project_id) if project_id else None,
            org_id=str(org_id) if org_id else None,
        )
    except UnscopedSpanReadError:
        raise  # a missing scope fails every half too: never bisect it
    except Exception:
        if len(span_ids) == 1:
            raise
        midpoint = len(span_ids) // 2
        left = _export_span_rows(
            reader,
            span_ids[:midpoint],
            mapped_span_fields,
            project_id=project_id,
            org_id=org_id,
        )
        right = _export_span_rows(
            reader,
            span_ids[midpoint:],
            mapped_span_fields,
            project_id=project_id,
            org_id=org_id,
        )
        left.update(right)
        return left


def _child_tree_spans_by_trace_ids(
    reader, trace_ids, project_id=None, project_ids=None
):
    if not trace_ids:
        return {}

    try:
        return reader.child_tree_spans_by_trace_ids(
            [str(trace_id) for trace_id in trace_ids],
            project_id=str(project_id) if project_id else None,
            project_ids=project_ids,
        )
    except UnscopedSpanReadError:
        raise  # a missing scope fails every half too: never bisect it
    except Exception:
        if len(trace_ids) == 1:
            raise
        midpoint = len(trace_ids) // 2
        left = _child_tree_spans_by_trace_ids(
            reader,
            trace_ids[:midpoint],
            project_id=project_id,
            project_ids=project_ids,
        )
        right = _child_tree_spans_by_trace_ids(
            reader,
            trace_ids[midpoint:],
            project_id=project_id,
            project_ids=project_ids,
        )
        left.update(right)
        return left


def _org_project_ids(org_id) -> list[str]:
    """Every project of ``org_id`` (any workspace, deleted or not, simulated
    runs included: the org-wide export selected its spans by org), as the
    project scope of an org-wide trace read. Spans are not scoped by
    ``org_id`` itself: a collector span row may carry a NULL ``org_id``."""
    from tracer.models.project import Project

    return [
        str(pid)
        for pid in Project.with_simulation.filter(organization_id=org_id).values_list(
            "id", flat=True
        )
    ]


def _serialize_span_trees_batch(
    span_ids, project_id=None, org_id=None
) -> dict[str, list]:
    """Batch-serialize child trees for multiple span IDs in minimal CH queries.

    Replaces per-span _serialize_span_tree which did N × (reader.get + list_by_trace)
    with FINAL — causing OOM on large traces. This version:
      1. Resolves trace_ids for all span_ids in one lightweight query
      2. Deduplicates traces (multiple span_ids may share a trace)
      3. Fetches all spans for those traces in one argMax query (no FINAL)

    Returns {span_id: [child_dicts]} matching the old function's output shape.

    The trace reads are pinned to ``project_id``, or to ``org_id``'s projects
    for an org-wide export: the same trace id can exist in another tenant.
    """
    from tracer.services.clickhouse.v2 import get_reader

    if not span_ids:
        return {}

    str_ids = [str(s) for s in span_ids]
    scope_project_ids = None if project_id or not org_id else _org_project_ids(org_id)

    with get_reader() as reader:
        trace_map = reader.trace_ids_for_span_ids(
            str_ids,
            project_id=str(project_id) if project_id else None,
            project_ids=scope_project_ids,
        )
        unique_trace_ids = list(dict.fromkeys(trace_map.values()))

        all_trace_spans = {}
        for start in range(0, len(unique_trace_ids), CH_CHILD_TREE_TRACE_BATCH_SIZE):
            trace_chunk = unique_trace_ids[
                start : start + CH_CHILD_TREE_TRACE_BATCH_SIZE
            ]
            all_trace_spans.update(
                _child_tree_spans_by_trace_ids(
                    reader,
                    trace_chunk,
                    project_id=project_id,
                    project_ids=scope_project_ids,
                )
            )

    # Build children_map once per trace (not per span_id)
    trace_children_maps: dict[str, dict] = {}
    for trace_id, trace_spans in all_trace_spans.items():
        children_map: dict = {}
        for span in trace_spans:
            pid = span.get("parent_span_id") or None
            children_map.setdefault(pid, []).append(span)
        trace_children_maps[trace_id] = children_map

    result = {}
    for span_id in span_ids:
        str_span_id = str(span_id)
        trace_id = trace_map.get(str_span_id)
        if not trace_id:
            result[str_span_id] = []
            continue

        children_map = trace_children_maps.get(trace_id, {})
        result[str_span_id] = _build_subtree_from_dicts(children_map, str_span_id)

    return result


def _build_subtree_from_dicts(children_map, parent_id, depth=0) -> list[dict]:
    if depth > 20:
        return []
    children = children_map.get(parent_id, [])
    result = []
    for child in children:
        child_data = {}
        for field_name in _CHILD_SPAN_FIELDS:
            value = _export_span_field_value(child, field_name)
            if value is not None:
                if hasattr(value, "isoformat"):
                    value = value.isoformat()
                child_data[field_name] = value
        grandchildren = _build_subtree_from_dicts(
            children_map, str(child.get("id", "")), depth + 1
        )
        if grandchildren:
            child_data["children"] = grandchildren
        result.append(child_data)
    return result


def _serialize_cell_value(value):
    """Serialize a value for storage in a Cell's TextField."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, default=str)
    return str(value)


def _parse_import_chunk(import_chunk):
    """Normalize a serialized chunk pair, treating malformed identities as absent."""
    if not isinstance(import_chunk, (list, tuple)) or len(import_chunk) != 2:
        return None
    operation_id, chunk_index = import_chunk
    if type(chunk_index) is not int or not 0 <= chunk_index <= 2**31 - 1:
        return None
    if isinstance(operation_id, str):
        try:
            operation_id = uuid.UUID(operation_id)
        except ValueError:
            return None
    if not isinstance(operation_id, uuid.UUID):
        return None
    return operation_id, chunk_index


@temporal_activity(
    max_retries=3,
    time_limit=1800,
    queue="tasks_l",
)
def process_spans_chunk_task(
    span_ids,
    dataset_id,
    column_span_mapping_data,
    project_id=None,
    org_id=None,
    source_context=None,
    import_chunk=None,
):
    """Run a chunk with an optional (import operation ID, chunk index) identity."""
    # Keep accepting the trailing argument from already-queued activities.
    if import_chunk is None and column_span_mapping_data:
        import_chunk = column_span_mapping_data[0].get(DATASET_IMPORT_CHUNK_KEY)
    try:
        close_old_connections()
        result = write_spans_to_dataset(
            span_ids,
            dataset_id,
            column_span_mapping_data,
            project_id=project_id,
            org_id=org_id,
            source_context=source_context,
            import_chunk=import_chunk,
        )
        # Preserve the existing activity result contract.
        return {key: result[key] for key in ("rows_created", "cells_created")}
    finally:
        close_old_connections()


def _emit_dataset_storage_usage(
    dataset_id, data_size, rows_created, *, event_id=None, organization_id=None
):
    """Publish after commit and report whether the publisher returned normally."""
    try:
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit

        if organization_id is None:
            from model_hub.models.develop_dataset import Dataset

            organization_id = (
                Dataset.objects.only("organization_id")
                .get(id=dataset_id)
                .organization_id
            )
        emit(
            UsageEvent(
                **({"event_id": event_id} if event_id else {}),
                org_id=str(organization_id),
                event_type="dataset_row_from_spans",
                amount=data_size,
                properties={
                    "source": "dataset_from_spans",
                    "source_id": str(dataset_id),
                    "rows_created": rows_created,
                },
            )  # noqa: BLE001
        )
    except Exception:  # noqa: BLE001
        logger.warning("emit_dataset_storage_event_failed", dataset_id=str(dataset_id))
        return False
    return True


def _import_chunk_receipts():
    try:
        from tracer.models.dataset_import import DatasetImportChunkReceipt
    except ImportError:
        return None

    # This is both the idempotency lookup and the outbox; a replica could miss
    # a committed receipt just when a worker or the drain needs to find it.
    return DatasetImportChunkReceipt.objects.using("default")


def _publish_import_chunk_receipt(receipt_id):
    pending = _import_chunk_receipts().filter(pk=receipt_id, published_at__isnull=True)
    with transaction.atomic(using=pending.db):
        # Claim only the receipt, so a drain and a redelivery cannot both emit
        # it and publishers for other receipts of the same dataset can proceed.
        # Resolve the owner via the join even if the dataset is soft deleted.
        receipt = (
            pending.select_for_update(of=("self",), skip_locked=True)
            .select_related("dataset")
            .only("dataset__organization_id", "data_size", "rows_created", "event_id")
            .first()
        )
        if receipt is None:
            return False
        if not _emit_dataset_storage_usage(
            receipt.dataset_id,
            receipt.data_size,
            receipt.rows_created,
            event_id=str(receipt.event_id),
            organization_id=receipt.dataset.organization_id,
        ):
            return False
        # A crash after emit but before commit can still lead to a retry;
        # the consumer handles it using the same event ID.
        return bool(pending.update(published_at=timezone.now()))


def publish_pending_import_chunk_receipts(limit):
    """In autocommit, retry up to ``limit`` intents older than five minutes.

    Return the number of receipts marked as published by this drain.
    """
    if limit <= 0:
        return 0
    receipt_ids = list(
        _import_chunk_receipts()
        .filter(
            published_at__isnull=True,
            created_at__lt=timezone.now() - _IMPORT_CHUNK_DRAIN_AGE,
        )
        .order_by("created_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    return sum(_publish_import_chunk_receipt(receipt_id) for receipt_id in receipt_ids)


@temporal_activity(time_limit=120, queue="tasks_s", max_retries=0)
def drain_pending_import_chunk_receipts() -> int:
    """Retry a bounded batch of stale receipts without chunk redelivery."""
    return publish_pending_import_chunk_receipts(limit=_IMPORT_CHUNK_DRAIN_LIMIT)


def _schedule_import_chunk_publish(receipt):
    receipt_id = receipt.pk
    transaction.on_commit(lambda: _publish_import_chunk_receipt(receipt_id))


def _replay_import_chunk(receipt, dataset_id):
    if receipt.dataset_id != uuid.UUID(str(dataset_id)):
        raise ValueError("Import chunk identity already belongs to another dataset")
    if receipt.published_at is None:
        _schedule_import_chunk_publish(receipt)
    return {
        "rows_created": receipt.rows_created,
        "cells_created": receipt.cells_created,
        # The activity exposes counts only. Unkeyed direct callers still get
        # the row IDs from the writes they perform.
        "row_ids": [],
    }


def write_spans_to_dataset(
    span_ids,
    dataset_id,
    column_span_mapping_data,
    project_id=None,
    org_id=None,
    source_context=None,
    *,
    import_chunk=None,
):
    """
    Process a chunk of observation spans and create rows + cells.

    This task processes spans in bulk to optimize database operations.
    Each task is independent and creates its batch of rows and cells.

    Args:
        span_ids: List of ObservationSpan IDs to process
        dataset_id: Target dataset ID
        column_span_mapping_data: List of column mapping dicts with keys:
            - column_id: UUID of the column
            - span_field: Field name on ObservationSpan, or None for a blank cell
            - column_name: Column name (fallback if span_field key is omitted)
        source_context: Optional row source context (v1) built by the import
            request. When given, each new row's source is recorded with its
            rows; ``None`` records nothing.
        import_chunk: Optional (operation UUID, chunk index) for a replayable import.

    Returns:
        Counts and the IDs written by this attempt (empty on receipt replay).
    """
    from model_hub.models.develop_dataset import Cell, Row
    from tracer.services.clickhouse.v2 import get_reader

    try:
        chunk_lookup = None
        identity = _parse_import_chunk(import_chunk)
        if identity is not None:
            operation_id, chunk_index = identity
            chunk_lookup = {"operation_id": operation_id, "chunk_index": chunk_index}
            # A redelivery may arrive after the source spans have aged out.
            committed = _import_chunk_receipts().filter(**chunk_lookup).first()
            if committed is not None:
                return _replay_import_chunk(committed, dataset_id)

        # Span data comes from ClickHouse. Fetch only columns that are mapped to
        # dataset cells; hydrating full CHSpan rows reads fat payload columns
        # and can exceed CH memory limits on large exports.
        mapped_span_fields = _mapped_span_fields(column_span_mapping_data)
        if not project_id:
            # Without a task project, each span's own project scopes what is
            # copied with it; it comes back in the same batched span read.
            mapped_span_fields = mapped_span_fields | {"project_id"}
        # shared-edit(F54): an import with a source context also reads provenance.
        if source_context is not None:
            from model_hub.services.row_sources import provenance_span_fields

            mapped_span_fields = mapped_span_fields | provenance_span_fields(
                source_context,
                dataset_id=dataset_id,
                project_id=project_id,
                org_id=org_id,
            )
        with get_reader() as reader:
            by_id = {}
            for start in range(0, len(span_ids), CH_EXPORT_READ_BATCH_SIZE):
                chunk = span_ids[start : start + CH_EXPORT_READ_BATCH_SIZE]
                by_id.update(
                    _export_span_rows(
                        reader,
                        chunk,
                        mapped_span_fields,
                        project_id=project_id,
                        org_id=org_id,
                    )
                )
        observation_spans = [by_id[str(s)] for s in span_ids if str(s) in by_id]

        # Codex consolidated review P0 (2026-05-26): silently dropping
        # missing-CH spans is data loss. Caller derived span_ids from a
        # PG queryset — the legacy ORM path would have built dataset rows
        # for ALL of them. We FAIL FAST so Celery retry can absorb
        # transient CH lag; sustained misses surface as a real divergence
        # the operator must triage (rebackfill or rerun once CH catches up).
        if len(observation_spans) != len(span_ids):
            logger.error(
                "dataset_chunk_ch_spans_missing",
                requested=len(span_ids),
                found=len(observation_spans),
            )
            raise SpansUnavailableForExport(
                "Some requested spans are no longer available for export."
            )

        rows_to_create = []
        cells_to_create = []

        last_order = (
            Row.all_objects.filter(dataset_id=dataset_id)
            .order_by("-order")
            .values_list("order", flat=True)
            .first()
        )
        start_order = 0 if last_order is None else last_order + 1

        # Check if any mapping needs child_spans
        needs_child_spans = any(
            m.get("span_field", m.get("column_name")) == "child_spans"
            for m in column_span_mapping_data
        )

        # Check if any mapping needs virtual eval/annotation fields
        needs_eval_metrics = any(
            m.get("span_field", m.get("column_name")) == "eval_metrics"
            for m in column_span_mapping_data
        )
        needs_annotation_metrics = any(
            m.get("span_field", m.get("column_name")) == "annotation_metrics"
            for m in column_span_mapping_data
        )

        from collections import defaultdict

        # A span id can be held by more than one project, and eval rows,
        # annotations and child trees are read by span or trace id. Each span
        # copies only what belongs to its own project: the task's project, or
        # the project read with the span when the task has none.
        span_ids_by_project = defaultdict(list)
        for observation_span in observation_spans:
            span_project_id = project_id or observation_span.get("project_id")
            if span_project_id:
                span_ids_by_project[str(span_project_id)].append(
                    str(observation_span["id"])
                )

        # Pre-fetch child span trees if needed (batch to avoid N+1 CH queries)
        child_spans_cache = {}
        if needs_child_spans:
            if project_id:
                child_spans_cache = _serialize_span_trees_batch(
                    span_ids, project_id=project_id
                )
            else:
                for span_project_id, project_span_ids in span_ids_by_project.items():
                    child_spans_cache.update(
                        _serialize_span_trees_batch(
                            project_span_ids, project_id=span_project_id
                        )
                    )

        # Pre-fetch eval metrics (EvalLogger) if needed — single bulk query, no N+1
        eval_metrics_cache = defaultdict(dict)  # noqa: I001
        if needs_eval_metrics and span_ids_by_project:
            from model_hub._compat.eval_quality import (
                is_not_assessed,
                not_assessed_count,
                not_assessed_marker,
            )
            from tracer.models.observation_span import EvalLogger

            # An eval run from a config belongs to the config's project (its
            # trace may live only in ClickHouse); a row with no config, such as
            # an imported score, belongs to its trace's project.
            eval_scope = Q()
            for span_project_id, project_span_ids in span_ids_by_project.items():
                eval_scope |= Q(observation_span_id__in=project_span_ids) & (
                    Q(custom_eval_config__project_id=span_project_id)
                    | Q(
                        custom_eval_config__isnull=True,
                        trace__project_id=span_project_id,
                    )
                )
            late_rows = defaultdict(list)
            # Primary: the copy is permanent, and a result the user sees (from
            # ClickHouse) may not have reached a lagging replica yet.
            for log in (
                EvalLogger.objects.using("default")
                .filter(eval_scope)
                .annotate(_span_attributes=F("observation_span__span_attributes"))
                .order_by("created_at")
            ):  # ascending → most recent wins per key
                key = log.eval_type_id or str(log.id)
                row = {
                    "span_attributes": log._span_attributes,
                    "status": log.status,
                    "skipped_reason": log.skipped_reason,
                    "target_type": log.target_type,
                    "span_id": log.observation_span_id,
                    "trace_id": log.trace_id,
                    "session_id": log.trace_session_id,
                    "eval_config_id": log.custom_eval_config_id,
                }
                if is_not_assessed(row):
                    # Left out of the score and counted, never a silent zero.
                    late_rows[(log.observation_span_id, key)].append(row)
                    continue
                if log.output_float is not None:
                    score = log.output_float
                elif log.output_bool is not None:
                    score = log.output_bool
                elif log.output_str:
                    score = log.output_str
                else:
                    score = log.output_str_list
                eval_metrics_cache[log.observation_span_id][key] = {
                    "score": score,
                    "explanation": log.results_explanation,
                    "error": log.error,
                    "error_message": log.error_message if log.error else None,
                }
            for (span_id, key), rows in late_rows.items():
                if key not in eval_metrics_cache[span_id]:
                    eval_metrics_cache[span_id][key] = {
                        "score": None,
                        **not_assessed_marker(not_assessed_count(rows)),
                    }

        # Pre-fetch annotation metrics (Score) if needed — single bulk query, no N+1
        annotation_metrics_cache = defaultdict(dict)
        if needs_annotation_metrics and span_ids_by_project:
            from model_hub.models.score import Score
            from model_hub.utils.annotation_queue_helpers import (
                scores_in_their_own_organization,
            )

            # A score belongs to the tracer project it records. One written
            # before scores recorded it stays within the task's organization,
            # as the score readers keep it. A score filed in one organization
            # over another organization's project is not exported.
            score_scope = Q()
            for span_project_id, project_span_ids in span_ids_by_project.items():
                project_scope = Q(tracer_project_id=span_project_id)
                if org_id:
                    project_scope |= Q(
                        tracer_project_id__isnull=True, organization_id=org_id
                    )
                score_scope |= (
                    Q(observation_span_id__in=project_span_ids) & project_scope
                )
            for score in (
                scores_in_their_own_organization(
                    Score.objects.filter(
                        score_scope,
                        deleted=False,
                    )
                )
                .select_related("label")
                .order_by("created_at")
            ):  # ascending → most recent wins per label
                annotation_metrics_cache[score.observation_span_id][
                    score.label.name
                ] = score.value

        # Create all Row objects for this chunk (in memory - no DB operation)
        for i, _observation_span in enumerate(observation_spans):
            row = Row(id=uuid.uuid4(), dataset_id=dataset_id, order=start_order + i)
            rows_to_create.append(row)

        # Offloaded media lands in cells as data URIs, never as tokens. Each
        # span resolves against its own project, before the transaction:
        # resolving reads object storage.
        for index, observation_span in enumerate(observation_spans):
            span_project_id = project_id or observation_span.get("project_id")
            observation_spans[index] = resolve_media(observation_span, span_project_id)
            observation_span_id = str(observation_span["id"])
            if observation_span_id in child_spans_cache:
                child_spans_cache[observation_span_id] = resolve_media(
                    child_spans_cache[observation_span_id], span_project_id
                )

        # Create all Rows and Cells in a single transaction for atomicity
        # If either fails, both roll back - prevents orphaned rows without cells
        with transaction.atomic():
            receipt = None
            if chunk_lookup is not None:
                # The receipt is the first write. A concurrent insert waits
                # on the unique key; get_or_create then retries the lookup
                # after rolling back its savepoint, without writing rows.
                receipt, created = _import_chunk_receipts().get_or_create(
                    **chunk_lookup,
                    defaults={
                        "dataset_id": dataset_id,
                        "event_id": uuid.uuid5(
                            _DATASET_IMPORT_USAGE_NAMESPACE,
                            f"{operation_id}:{chunk_index}",
                        ),
                        "rows_created": 0,
                        "cells_created": 0,
                        "data_size": 0,
                    },
                )
                if not created:
                    return _replay_import_chunk(receipt, dataset_id)

            # Bulk create rows (DB operation)
            created_rows = Row.objects.bulk_create(rows_to_create)

            # Create all Cell objects (in memory - no DB operation yet)
            for observation_span, row in zip(
                observation_spans, created_rows, strict=False
            ):
                for column_mapping in column_span_mapping_data:
                    column_id = column_mapping["column_id"]
                    field_name = column_mapping.get(
                        "span_field", column_mapping.get("column_name")
                    )

                    observation_span_id = str(observation_span["id"])
                    if field_name is None:
                        value = None
                    elif field_name == "child_spans":
                        # Virtual field: recursively collected child span data
                        value = child_spans_cache.get(observation_span_id, [])
                    elif field_name == "eval_metrics":
                        value = dict(eval_metrics_cache.get(observation_span_id, {}))
                    elif field_name == "annotation_metrics":
                        value = dict(
                            annotation_metrics_cache.get(observation_span_id, {})
                        )
                    else:
                        value = _export_span_field_value(observation_span, field_name)

                    # Use ForeignKey _id fields directly - no need to fetch objects!
                    cell = Cell(
                        id=uuid.uuid4(),
                        dataset_id=dataset_id,
                        column_id=column_id,
                        row=row,  # Uses row with ID from bulk_create
                        value=_serialize_cell_value(value),
                    )
                    cells_to_create.append(cell)

            # Bulk create all cells (DB operation)
            Cell.objects.bulk_create(cells_to_create, batch_size=1000)
            # hook(F54): record each new row's import source with its rows.
            from model_hub.services.row_sources import record_row_sources

            record_row_sources(
                dataset_id=dataset_id,
                rows=[
                    (row.id, span)
                    for row, span in zip(created_rows, observation_spans, strict=True)
                ],
                source_context=source_context,
                project_id=project_id,
            )

            data_size = sum(len(str(c.value or "").encode()) for c in cells_to_create)
            rows_created = len(created_rows)
            cells_created = len(cells_to_create)
            if receipt is not None:
                receipt.data_size = data_size
                receipt.rows_created = rows_created
                receipt.cells_created = cells_created
                receipt.save(
                    using="default",
                    update_fields=["data_size", "rows_created", "cells_created"],
                )
                _schedule_import_chunk_publish(receipt)
        # noqa: G004
        logger.info(
            f"dataset_chunk_processed: chunk_size={len(span_ids)}, "  # noqa: G004
            f"rows_created={len(created_rows)}, cells_created={len(cells_to_create)}, "
            f"dataset_id={dataset_id}"
        )

        if receipt is None:
            # Legacy callers have no identity and still emit a fresh event.
            # A synchronous caller may have an enclosing write transaction.
            transaction.on_commit(
                lambda: _emit_dataset_storage_usage(dataset_id, data_size, rows_created)
            )

        return {
            "rows_created": rows_created,
            "cells_created": cells_created,
            "row_ids": [str(row.id) for row in created_rows],
        }

    except Exception as exc:
        logger.error("dataset_chunk_processing_failed", error_type=type(exc).__name__)
        raise  # Re-raise for Temporal to handle retry

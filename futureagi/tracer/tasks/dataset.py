"""
Dataset Creation Tasks

Tasks for creating datasets from observation spans.
"""

import json
import uuid
from datetime import timedelta
from typing import Any

import structlog
from django.db import DatabaseError, InterfaceError, close_old_connections, transaction
from django.db.models import Max, Q
from django.utils import timezone

from tfc.temporal import temporal_activity
from tracer.services.clickhouse.v2.span_reader import (
    ConflictingSpanOwnerError,
    UnscopedSpanReadError,
)
from tracer.utils.skill_files_read import (
    nonspan_attributes,
    stored_events,
    stored_file_attributes,
)

logger = structlog.get_logger(__name__)

_NIL_UUID = "00000000-0000-0000-0000-000000000000"


class SpansUnavailableForExport(RuntimeError):
    """Raised when one or more requested spans cannot be read for export."""


class RowsRefusedBySchema(ValueError):
    """A dataset set to reject does not accept these spans' rows.

    Its text is safe to show: a column and a reason, never a span's content.
    """


CHUNK_SIZE = 500  # Process 500 spans at a time
CH_EXPORT_READ_BATCH_SIZE = 25
CH_CHILD_TREE_TRACE_BATCH_SIZE = 5
DATASET_IMPORT_CHUNK_KEY = "_dataset_import_chunk"
_DATASET_IMPORT_USAGE_NAMESPACE = uuid.UUID("14b691f7-b00d-42df-a7ce-1eeecf863fe8")
_IMPORT_CHUNK_DRAIN_AGE = timedelta(minutes=5)
_IMPORT_CHUNK_DRAIN_LIMIT = 100

# Raw attribute columns a mapping can name directly: the typed maps and the
# overflow JSON hold the same attributes as ``span_attributes``.
_STORED_ATTRIBUTE_COLUMNS = frozenset(
    {"attributes_extra", "attrs_string", "attrs_number", "attrs_bool"}
)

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
        value = extra.get(field_name)
        if field_name == "eval_attributes" and value is not None:
            return stored_file_attributes(value)
        return value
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
        return stored_file_attributes(merged, ch_numbers=True)
    if field_name == "metadata":
        return nonspan_attributes(span.metadata)
    if field_name == "tags":
        try:
            return json.loads(span.tags) if span.tags else []
        except (json.JSONDecodeError, TypeError):
            return []
    if field_name == "span_events":
        return stored_events(span.span_events)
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
    if field_name in _STORED_ATTRIBUTE_COLUMNS:
        return stored_file_attributes(getattr(span, field_name, None), ch_numbers=True)
    if field_name == "resource_attrs":
        return nonspan_attributes(span.resource_attrs)
    if field_name in ("session_id", "trace_session_id"):
        raw = getattr(span, "trace_session_id", None)
        if raw is None:
            trace = getattr(span, "trace", None)
            raw = getattr(trace, "session_id", None)
        return _normalize_nullable_uuid(raw)
    return getattr(span, field_name, None)


def _normalize_nullable_uuid(value):
    if value in (None, "", "NULL", _NIL_UUID):
        return None
    text = str(value).strip()
    if text in ("", "NULL", _NIL_UUID):
        return None
    return text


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
        value = extra.get(field_name)
        if field_name == "eval_attributes" and value is not None:
            return stored_file_attributes(value)
        return value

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
        return stored_file_attributes(merged, ch_numbers=True)

    if field_name in ("metadata", "resource_attributes", "resource_attrs"):
        source_field = "resource_attrs" if field_name != "metadata" else field_name
        return nonspan_attributes(span.get(source_field))

    if field_name == "span_events":
        return stored_events(span.get("span_events"))

    if field_name == "tags":
        return _json_value(span.get("tags"), default=[])

    if field_name in ("input", "output"):
        parsed = _json_value(span.get(field_name), default=None)
        return span.get(field_name) if parsed is None else parsed

    if field_name == "project":
        return span.get("project_id")

    if field_name == "trace":
        return span.get("trace_id")

    if field_name in _STORED_ATTRIBUTE_COLUMNS:
        return stored_file_attributes(span.get(field_name), ch_numbers=True)

    if field_name in ("session_id", "trace_session_id"):
        return _normalize_nullable_uuid(span.get("trace_session_id"))

    return span.get(field_name)


def _mapping_field_name(mapping):
    if "span_field" in mapping:
        return mapping["span_field"]
    return mapping.get("column_name")


# What the row's whole trace used, not its span alone: a model call reports its
# model and its price on its own span as often as on the root the row is of.
TRACE_COST_FIELD = "trace_cost"
TRACE_MODEL_FIELD = "trace_model"
_TRACE_FIELDS = frozenset({TRACE_COST_FIELD, TRACE_MODEL_FIELD})


def _whole_trace_values(reader, observation_spans, mapped, project_id):
    """``{trace id: {field: value}}`` of the mapped ``_TRACE_FIELDS``. An
    unknown price is left out, never written as zero."""
    trace_ids = [str(span["trace_id"]) for span in observation_spans]
    values: dict[str, dict[str, Any]] = {trace_id: {} for trace_id in trace_ids}
    if not project_id or not trace_ids:
        return values
    if TRACE_COST_FIELD in mapped:
        used = reader.usage_by_trace_ids(trace_ids, project_id=str(project_id))
        for trace_id, usage in used.items():
            values.setdefault(trace_id, {})[TRACE_COST_FIELD] = usage.cost
    if TRACE_MODEL_FIELD in mapped:
        models = reader.models_by_trace_ids(trace_ids, project_id=str(project_id))
        for trace_id, model in models.items():
            values.setdefault(trace_id, {})[TRACE_MODEL_FIELD] = model
    return values


def _topic_values(reader, observation_spans, dataset_id, project_id):
    """``{span id: {topic field: text}}`` for a dataset built from a topic: how
    Topics read the session (or, in a project that counts traces, the trace)
    each row is of. A row of a session it has not read has none."""
    from model_hub.models.develop_dataset import Dataset
    from tracer.services.topics import loop, store

    dataset = Dataset.no_workspace_objects.only("metadata").get(id=dataset_id)
    reference = (dataset.metadata or {}).get(loop.TOPIC_KEY)
    if not isinstance(reference, dict) or not project_id:
        return {}
    config = store.config_for(project_id)
    by_session = (getattr(config, "unit", None) or "sessions") == "sessions"
    unit_of = {
        str(span["id"]): span.get("trace_session_id" if by_session else "trace_id")
        for span in observation_spans
    }
    if by_session:
        # A session is read under the id its older ids lead to.
        _, survivors = reader.resolve_ids(
            "trace_session_id_remap", {str(uid) for uid in unit_of.values() if uid}
        )
        unit_of = {
            span_id: survivors.get(store.canonical_unit_id(uid), uid)
            for span_id, uid in unit_of.items()
            if uid
        }
    readings = loop.readings_for_units(
        project_id, str(reference.get("lens") or ""), unit_of.values()
    )
    return {
        span_id: readings.get(store.canonical_unit_id(uid), {})
        for span_id, uid in unit_of.items()
    }


def _mapped_span_fields(column_span_mapping_data):
    from tracer.services.topics.loop import TOPIC_FIELDS

    virtual_fields = {
        "child_spans",
        "eval_metrics",
        "annotation_metrics",
        *_TRACE_FIELDS,
        *TOPIC_FIELDS,
    }
    fields = set()
    for mapping in column_span_mapping_data:
        field_name = _mapping_field_name(mapping)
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
        # A missing scope fails every half too: never bisect it.
        raise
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
    reader, trace_ids, project_id=None, project_ids=None, owner_org_id=None
):
    if not trace_ids:
        return {}

    try:
        return reader.child_tree_spans_by_trace_ids(
            [str(trace_id) for trace_id in trace_ids],
            project_id=str(project_id) if project_id else None,
            project_ids=project_ids,
            owner_org_id=str(owner_org_id) if owner_org_id else None,
        )
    except (UnscopedSpanReadError, ConflictingSpanOwnerError):
        raise  # a missing scope or another owner's span fails every half too
    except Exception:
        if len(trace_ids) == 1:
            raise
        midpoint = len(trace_ids) // 2
        left = _child_tree_spans_by_trace_ids(
            reader,
            trace_ids[:midpoint],
            project_id=project_id,
            project_ids=project_ids,
            owner_org_id=owner_org_id,
        )
        right = _child_tree_spans_by_trace_ids(
            reader,
            trace_ids[midpoint:],
            project_id=project_id,
            project_ids=project_ids,
            owner_org_id=owner_org_id,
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
    span_ids, project_id=None, org_id=None, rejected: set[str] | None = None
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
    With ``org_id``, a span of those traces tagged with another organization
    fails the read (``ConflictingSpanOwnerError``); a NULL tag is accepted.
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
                    owner_org_id=org_id,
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


def _is_json_container(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return False
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(parsed, (dict, list))


def _json_text(value) -> str:
    """``value`` as JSON a person can read: text in any language stays as it
    was written, not as ``\\uXXXX`` codes. Half of a surrogate pair is no
    character and can't be stored, so text that holds one keeps its codes."""
    text = json.dumps(value, default=str, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value, default=str)
    return text


def _serialize_cell_value(value, *, data_type=None, field_name=None, json_text=False):
    """Serialize a value for storage in a Cell's TextField.

    Text is stored as it is, in a json column too: prompts and evaluators read
    the cell's text. ``json_text`` stores a json column's text as a JSON string
    instead, for a dataset that refuses a json cell which does not parse.
    """
    from tracer.services.dataset_bulk import unwrap_single_key_text_envelope

    if value is None:
        return None
    if data_type != "json":
        value = unwrap_single_key_text_envelope(value)
    elif json_text:
        if value == "":
            return None
        if (
            isinstance(value, str)
            and field_name not in ("input", "output")
            and _is_json_container(value)
        ):
            return value
        return _json_text(value)
    if isinstance(value, (dict, list)):
        return _json_text(value)
    return str(value)


def _canonical_trace_id(value):
    """``value`` as the canonical UUID text Postgres stores for a trace id, or
    None when it is not a UUID (a row with such a trace gets no metrics)."""
    if value in (None, ""):
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _row_metric_pairs(observation_spans):
    """``{span_id: (trace_id, span_id)}``: the owner a metric record must name
    to be copied to that row. A row whose trace id is not a UUID is left out."""
    pairs: dict = {}
    for observation_span in observation_spans:
        span_id = str(observation_span["id"])
        trace_id = _canonical_trace_id(observation_span.get("trace_id"))
        if trace_id:
            pairs[span_id] = (trace_id, span_id)
    return pairs


def _eval_score(log):
    if log.output_float is not None:
        return log.output_float
    if log.output_bool is not None:
        return log.output_bool
    if log.output_str:
        return log.output_str
    return log.output_str_list


def _eval_metrics_by_pair(pairs, project_id, org_id):
    """``{(trace_id, span_id): {eval key: result}}`` for the exported rows.

    A result is copied only when it names the exported row's span and
    canonical trace and its owner is the export's project in the export's
    organization. The owner is the result's eval config or, for a result with
    no eval config, the Trace row it links to. A result with no eval config
    and no linked Trace row (a matching trace id alone is not an owner), or
    one owned by another trace, project or organization that reuses the span
    id, is left out.
    """
    from tracer.models.observation_span import EvalLogger
    from tracer.models.trace import Trace

    by_pair: dict = {}
    if not pairs:
        return by_pair
    by_config = Q(
        custom_eval_config__project_id=project_id,
        custom_eval_config__project__organization_id=org_id,
    )
    trace_ids = {trace_id for trace_id, _span_id in pairs}
    # A result without an eval config is owned through the live Trace row its
    # trace id links to. Checked with a subquery on the result's own trace_id,
    # not a join through the trace relation, so results whose trace has no
    # Trace row still match by_config.
    owned_trace_ids = Trace.no_workspace_objects.using("default").filter(
        id__in=trace_ids,
        project_id=project_id,
        project__organization_id=org_id,
    )
    by_linked_trace = Q(
        custom_eval_config__isnull=True,
        trace_id__in=owned_trace_ids.values("id"),
    )
    # Primary: the copy is permanent, and a result the user sees (from
    # ClickHouse) may not have reached a lagging replica yet.
    logs = (
        EvalLogger.objects.using("default")
        .filter(
            by_config | by_linked_trace,
            observation_span_id__in={span_id for _trace_id, span_id in pairs},
            trace_id__in=trace_ids,
        )
        .order_by("created_at")
    )
    for log in logs:  # ascending, so the most recent wins per key
        pair = (str(log.trace_id), str(log.observation_span_id))
        if pair not in pairs:
            continue
        key = log.eval_type_id or str(log.id)
        by_pair.setdefault(pair, {})[key] = {
            "score": _eval_score(log),
            "explanation": log.results_explanation,
            "error": log.error,
            "error_message": log.error_message if log.error else None,
        }
    return by_pair


def _sole_live_trace_by_span_id(span_ids, project_id):
    """``{span_id: canonical trace id}`` for each span id that exactly one live
    trace of the project holds at export time; an id held by several traces
    is left out. One read of the ``spans`` rows the export copies from, pinned
    to the project and to these ids (at most one chunk's)."""
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        sole = reader.sole_live_trace_ids_for_span_ids(
            sorted(span_ids), project_id=str(project_id)
        )
    return {span_id: _canonical_trace_id(trace) for span_id, trace in sole.items()}


def _annotation_metrics_by_pair(pairs, project_id, org_id):
    """``{(trace_id, span_id): {label name: value}}`` for the exported rows.

    A score is copied only when it records the export's organization and
    project and names the row's span and canonical trace. A score that
    records no trace names the one live trace of the project that holds its
    span id at export time; when several traces hold that span id it is left
    out. A score with no project recorded is left out.
    """
    from model_hub.models.score import Score

    by_pair: dict = {}
    if not pairs:
        return by_pair
    trace_ids = {trace_id for trace_id, _span_id in pairs}
    recorded_or_no_trace = Q(trace_id__in=trace_ids) | Q(trace_id__isnull=True)
    scores = list(
        Score.objects.filter(
            recorded_or_no_trace,
            organization_id=org_id,
            tracer_project_id=project_id,
            observation_span_id__in={span_id for _trace_id, span_id in pairs},
            deleted=False,
        )
        .select_related("label")
        .order_by("created_at")
    )
    traceless = {str(s.observation_span_id) for s in scores if s.trace_id is None}
    sole_trace: dict = {}
    if traceless:
        sole_trace = _sole_live_trace_by_span_id(traceless, project_id)
    for score in scores:  # ascending, so the most recent wins per label
        span_id = str(score.observation_span_id)
        if score.trace_id is None:
            pair = (sole_trace.get(span_id), span_id)
        else:
            pair = (str(score.trace_id), span_id)
        if pair in pairs:
            by_pair.setdefault(pair, {})[score.label.name] = score.value
    return by_pair


def _column_data_types(column_span_mapping_data):
    from model_hub.models.develop_dataset import Column

    column_ids = [
        str(m["column_id"]) for m in column_span_mapping_data if m.get("column_id")
    ]
    types = {}
    if column_ids:
        try:
            for cid, data_type in Column.no_workspace_objects.filter(
                id__in=column_ids
            ).values_list("id", "data_type"):
                types[str(cid)] = data_type
        except (DatabaseError, InterfaceError):
            logger.debug("column_data_types_lookup_skipped")
    for mapping in column_span_mapping_data:
        cid = mapping.get("column_id")
        if cid and mapping.get("data_type") and str(cid) not in types:
            types[str(cid)] = mapping["data_type"]
    return types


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
            )
        )
    except Exception:  # noqa: BLE001
        logger.warning("emit_dataset_storage_event_failed", dataset_id=str(dataset_id))
        return False
    return True


def _import_chunk_receipts():
    from tracer.models.dataset_import import DatasetImportChunkReceipt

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
    return int(publish_pending_import_chunk_receipts(limit=_IMPORT_CHUNK_DRAIN_LIMIT))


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


def _rejecting_dataset(dataset_id):
    """The dataset when it is set to reject rows that don't match its schema."""
    from model_hub.models.develop_dataset import Dataset
    from model_hub.services.dataset_schema import rejecting_schema

    dataset = (
        Dataset.no_workspace_objects.filter(id=dataset_id)
        .only("id", "dataset_config")
        .first()
    )
    if dataset is None or rejecting_schema(dataset) is None:
        return None
    return dataset


def _schema_mismatches(dataset_id, column_mappings, rows):
    """``{row index: reason}`` of the rows a dataset set to reject refuses.

    Raises ``RowsRefusedBySchema`` when the dataset can take no row at all.
    """
    from model_hub.models.develop_dataset import Column
    from model_hub.services.dataset_schema import SchemaMismatch, added_row_mismatches

    dataset = _rejecting_dataset(dataset_id)
    if dataset is None:
        return {}
    ids = [str(mapping["column_id"]) for mapping in column_mappings]
    names = {
        str(column_id): name
        for column_id, name in Column.no_workspace_objects.filter(
            id__in=ids
        ).values_list("id", "name")
    }
    try:
        return added_row_mismatches(
            dataset,
            (
                {
                    names[key]: value
                    for key, value in zip(ids, row, strict=True)
                    if key in names
                }
                for row in rows
            ),
        )
    except SchemaMismatch as error:
        reason = str(error.detail[0])  # type: ignore[index]
        raise RowsRefusedBySchema(reason) from None


def _next_row_order(dataset_id) -> int:
    """The number after the dataset's last row, a deleted one too. Locks the
    dataset row until the caller's transaction ends, and reads the primary."""
    from model_hub.models.develop_dataset import Dataset, Row

    datasets = Dataset.no_workspace_objects.using("default")
    list(datasets.select_for_update(no_key=True).filter(pk=dataset_id).values("pk"))
    rows = Row.all_objects.using("default").filter(dataset_id=dataset_id)
    last = rows.aggregate(last=Max("order"))["last"]
    return 0 if last is None else last + 1


def _write_span_rows_and_cells(
    span_ids,
    dataset_id,
    column_span_mapping_data,
    *,
    project_id=None,
    org_id=None,
    source_context=None,
    before_write=None,
    rejected: set[str] | None = None,
    import_chunk_identity=None,
):
    """Read ``span_ids`` and write one dataset row (and its cells) per span."""
    from model_hub.models.develop_dataset import Cell, Row
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.topics.loop import TOPIC_FIELDS

    needs_eval_metrics = any(
        _mapping_field_name(m) == "eval_metrics" for m in column_span_mapping_data
    )
    needs_annotation_metrics = any(
        _mapping_field_name(m) == "annotation_metrics" for m in column_span_mapping_data
    )
    needs_metrics = needs_eval_metrics or needs_annotation_metrics

    mapped_span_fields = _mapped_span_fields(column_span_mapping_data)
    mapped_span_fields.update({"trace_id", "trace_session_id"})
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
        mapped = {_mapping_field_name(m) for m in column_span_mapping_data}
        whole_traces: dict[str, dict[str, Any]] = {}
        if mapped & _TRACE_FIELDS:
            whole_traces = _whole_trace_values(
                reader, observation_spans, mapped, project_id
            )
        topic_values: dict[str, dict[str, str]] = {}
        if mapped & TOPIC_FIELDS:
            topic_values = _topic_values(
                reader, observation_spans, dataset_id, project_id
            )

    if len(observation_spans) != len(span_ids):
        missing = [str(s) for s in span_ids if str(s) not in by_id]
        logger.error(
            "dataset_chunk_ch_spans_missing",
            requested=len(span_ids),
            found=len(observation_spans),
            missing_count=len(missing),
            missing_sample=missing[:10],
            dataset_id=str(dataset_id),
        )
        raise SpansUnavailableForExport(
            f"CH missing {len(missing)} of {len(span_ids)} requested spans "
            f"for dataset {dataset_id}; refusing to silently drop rows. "
            f"Sample missing ids: {missing[:5]}. "
            f"Action: let Celery retry, OR re-run after rebackfill if "
            f"misses are sustained beyond the dual-write window."
        )

    rows_to_create = []
    cells_to_create = []

    needs_child_spans = any(
        _mapping_field_name(m) == "child_spans" for m in column_span_mapping_data
    )
    child_spans_cache = {}
    if needs_child_spans:
        child_spans_cache = _serialize_span_trees_batch(
            span_ids,
            project_id=project_id,
            org_id=org_id,
        )

    row_pairs: dict = {}
    if needs_metrics:
        row_pairs = _row_metric_pairs(observation_spans)
    pairs = set(row_pairs.values())
    eval_metrics_cache: dict = {}
    if needs_eval_metrics:
        eval_metrics_cache = _eval_metrics_by_pair(pairs, project_id, org_id)
    annotation_metrics_cache: dict = {}
    if needs_annotation_metrics:
        annotation_metrics_cache = _annotation_metrics_by_pair(
            pairs, project_id, org_id
        )

    column_types = _column_data_types(column_span_mapping_data)
    json_text = (
        "json" in column_types.values() and _rejecting_dataset(dataset_id) is not None
    )

    def stored_values(observation_span):
        """One span's cell texts, in the order of the column mapping."""
        values = []
        for column_mapping in column_span_mapping_data:
            field_name = _mapping_field_name(column_mapping)
            observation_span_id = str(observation_span["id"])
            source_trace_id = observation_span.get("trace_id")
            metric_pair = row_pairs.get(observation_span_id)
            value: Any
            if not field_name:
                value = None
            elif field_name == "child_spans":
                value = child_spans_cache.get(observation_span_id, [])
            elif field_name == "eval_metrics":
                value = dict(eval_metrics_cache.get(metric_pair, {}))
            elif field_name == "annotation_metrics":
                value = dict(annotation_metrics_cache.get(metric_pair, {}))
            elif field_name in _TRACE_FIELDS:
                used = whole_traces.get(str(source_trace_id), {})
                value = used.get(field_name)
            elif field_name in TOPIC_FIELDS:
                value = topic_values.get(observation_span_id, {}).get(field_name)
            else:
                value = _export_span_field_value(observation_span, field_name)
            values.append(
                _serialize_cell_value(
                    value,
                    data_type=column_types.get(str(column_mapping["column_id"])),
                    field_name=field_name,
                    json_text=json_text,
                )
            )
        return values

    span_values = [stored_values(span) for span in observation_spans]
    mismatches = _schema_mismatches(dataset_id, column_span_mapping_data, span_values)
    if mismatches:
        if rejected is None:
            # Every span is paired with a row here, so none can be left out. The
            # row number counts only this call's spans, so the ids are named too.
            index, reason = next(iter(mismatches.items()))
            span = observation_spans[index]
            raise RowsRefusedBySchema(
                f"{reason} (trace {span.get('trace_id')}, span {span['id']})"
            )
        logger.warning(
            "dataset_chunk_rows_out_of_schema",
            dataset_id=str(dataset_id),
            count=len(mismatches),
            reasons=list(mismatches.values())[:3],
        )
        rejected.update(str(observation_spans[index]["id"]) for index in mismatches)
        kept = [i for i in range(len(observation_spans)) if i not in mismatches]
        observation_spans = [observation_spans[index] for index in kept]
        span_values = [span_values[index] for index in kept]

    base_metadata: dict[str, Any] = (
        {"source_context": dict(source_context)}
        if isinstance(source_context, dict)
        else {}
    )
    for observation_span in observation_spans:
        metadata = dict(base_metadata)
        source_trace_id = observation_span.get("trace_id")
        if source_trace_id not in (None, ""):
            metadata["source_trace_id"] = str(source_trace_id)
        source_session_id = observation_span.get(
            "trace_session_id"
        ) or observation_span.get("session_id")
        if source_session_id not in (None, ""):
            metadata["source_session_id"] = str(source_session_id)
        row = Row(
            id=uuid.uuid4(),
            dataset_id=dataset_id,
            metadata=metadata,
        )
        rows_to_create.append(row)

    with transaction.atomic():
        if before_write is not None:
            before_write()
        # Chunks of one export are written side by side: each takes its row
        # numbers with the dataset locked, so no two rows get the same one.
        first = _next_row_order(dataset_id)
        for order, row in enumerate(rows_to_create, start=first):
            row.order = order

        receipt = None
        if import_chunk_identity is not None:
            operation_id, chunk_index = import_chunk_identity
            # The receipt is the first write. A concurrent insert waits on the
            # unique key; get_or_create then retries the lookup after rolling
            # back its savepoint, without writing duplicate rows.
            receipt, created = _import_chunk_receipts().get_or_create(
                operation_id=operation_id,
                chunk_index=chunk_index,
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
                return None, _replay_import_chunk(receipt, dataset_id)

        created_rows = Row.objects.bulk_create(rows_to_create)

        for values, row in zip(span_values, created_rows, strict=True):
            for column_mapping, value in zip(
                column_span_mapping_data, values, strict=True
            ):
                cell = Cell(
                    id=uuid.uuid4(),
                    dataset_id=dataset_id,
                    column_id=column_mapping["column_id"],
                    row=row,
                    value=value,
                )
                cells_to_create.append(cell)

        Cell.objects.bulk_create(cells_to_create, batch_size=1000)

        if receipt is not None:
            data_size = sum(len(str(c.value or "").encode()) for c in cells_to_create)
            receipt.data_size = data_size
            receipt.rows_created = len(created_rows)
            receipt.cells_created = len(cells_to_create)
            receipt.save(
                using="default",
                update_fields=["data_size", "rows_created", "cells_created"],
            )
            _schedule_import_chunk_publish(receipt)

    return created_rows, cells_to_create


def write_spans_to_dataset(
    span_ids,
    dataset_id,
    column_span_mapping_data,
    project_id=None,
    org_id=None,
    *,
    source_context=None,
    import_chunk=None,
    rejected: set[str] | None = None,
):
    """Synchronously write ClickHouse spans into dataset rows and cells."""
    identity = _parse_import_chunk(import_chunk)
    if identity is not None:
        operation_id, chunk_index = identity
        # A redelivery may arrive after the source spans have aged out.
        committed = (
            _import_chunk_receipts()
            .filter(operation_id=operation_id, chunk_index=chunk_index)
            .first()
        )
        if committed is not None:
            return _replay_import_chunk(committed, dataset_id)

    created_rows, cells_to_create = _write_span_rows_and_cells(
        span_ids,
        dataset_id,
        column_span_mapping_data,
        project_id=project_id,
        org_id=org_id,
        source_context=source_context,
        rejected=rejected,
        import_chunk_identity=identity,
    )
    if created_rows is None:
        return cells_to_create
    return {
        "row_ids": [row.id for row in created_rows],
        "rows_created": len(created_rows),
        "cells_created": len(cells_to_create),
    }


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
    *,
    scope=None,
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
            - span_field: Field name on ObservationSpan
            - column_name: Column name (fallback if span_field not provided)
        project_id: The source project the request verified
        org_id: The organization the request verified
        scope: Keyword-only. The request's authorized scope (``export_scope``
            in ``tracer.services.dataset_export_scope``). It is checked before
            any read and again, with the dataset and project rows locked,
            before the write. A payload without a valid scope, such as one
            with only the five positional arguments, writes no rows or cells;
            a refused chunk marks Failed the Completed columns it maps that
            hold no rows yet, and fails with the refusal's reason, the
            dataset id and how many columns it marked.

    Returns:
        Dict with rows_created and cells_created counts
    """
    from tracer.services.dataset_export_scope import (
        is_export_refusal,
        mark_refused_export_columns_failed,
        refused_export_failure,
        verify_export_scope,
    )

    try:
        close_old_connections()

        # Nothing is read unless the request's scope still holds.
        verify_export_scope(
            scope, dataset_id=dataset_id, project_id=project_id, org_id=org_id
        )

        if import_chunk is None and column_span_mapping_data:
            import_chunk = column_span_mapping_data[0].get(DATASET_IMPORT_CHUNK_KEY)
        identity = _parse_import_chunk(import_chunk)
        if identity is not None:
            operation_id, chunk_index = identity
            committed = (
                _import_chunk_receipts()
                .filter(operation_id=operation_id, chunk_index=chunk_index)
                .first()
            )
            if committed is not None:
                replay = _replay_import_chunk(committed, dataset_id)
                return {
                    "rows_created": replay["rows_created"],
                    "cells_created": replay["cells_created"],
                }

        rejected_ids: set[str] = set()
        created_rows, cells_to_create = _write_span_rows_and_cells(
            span_ids,
            dataset_id,
            column_span_mapping_data,
            project_id=project_id,
            org_id=org_id,
            rejected=rejected_ids,
            before_write=lambda: verify_export_scope(
                scope,
                dataset_id=dataset_id,
                project_id=project_id,
                org_id=org_id,
                lock=True,
            ),
            import_chunk_identity=identity,
        )
        if created_rows is None:
            return {
                "rows_created": cells_to_create["rows_created"],
                "cells_created": cells_to_create["cells_created"],
            }

        logger.info(
            f"dataset_chunk_processed: chunk_size={len(span_ids)}, "
            f"rows_created={len(created_rows)}, cells_created={len(cells_to_create)}, "
            f"dataset_id={dataset_id}"
        )

        # Emit storage usage for unkeyed callers; keyed chunks publish via their receipt outbox.
        if identity is None:
            _emit_dataset_storage_usage(
                dataset_id,
                sum(len(str(c.value or "").encode()) for c in cells_to_create),
                len(created_rows),
                organization_id=org_id,
            )

        summary = {
            "rows_created": len(created_rows),
            "cells_created": len(cells_to_create),
        }
        if rejected_ids:
            summary["rows_rejected"] = len(rejected_ids)
        return summary

    except Exception as exc:
        logger.exception(
            f"dataset_chunk_processing_failed: span_ids={span_ids[:5]}, "
            f"dataset_id={dataset_id}, error={str(exc)}"
        )
        if is_export_refusal(exc):
            # After the write transaction has rolled back: the refusal shows as
            # the Failed status on the Completed columns this chunk maps that
            # hold no rows yet; a column that already holds rows keeps its
            # status. That status is the only change; no row or cell is
            # written. The job's failure records the refusal either way.
            columns_marked_failed: int | None = None
            try:
                columns_marked_failed = mark_refused_export_columns_failed(
                    column_span_mapping_data, dataset_id=dataset_id, org_id=org_id
                )
            except (DatabaseError, InterfaceError):
                logger.warning(
                    "dataset_export_refusal_columns_not_marked",
                    dataset_id=str(dataset_id),
                )
            raise refused_export_failure(
                exc,
                dataset_id=dataset_id,
                columns_marked_failed=columns_marked_failed,
            ) from exc
        raise  # Re-raise for Temporal to handle retry
    finally:
        close_old_connections()

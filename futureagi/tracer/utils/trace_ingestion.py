import base64
import json
import math
import re
import traceback
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.db import IntegrityError, connection, models, transaction
from django.utils import timezone

from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptVersion
from tfc.temporal import temporal_activity
from tfc.utils.payload_storage import payload_storage
from tracer.models.observation_span import ObservationSpan, Trace
from tracer.models.project import Project
from tracer.services.clickhouse.v2.curated_writer import (
    CuratedEndUser,
    CuratedSession,
)
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_end_user_id,
    deterministic_trace_session_id,
)
from tracer.services.trace_investigation import record_trace_notifications
from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.otel import _is_openrouter, bulk_convert_otel_spans_to_observation_spans
from tracer.utils.parsers import deserialize_trace_payload
from tracer.utils.pii_scrubber import PIIScrubError, scrub_pii_in_span_batch
from tracer.utils.pii_settings import get_pii_settings_for_projects
from tracer.utils.usage_emit import emit_span_ingestion_usage

logger = structlog.get_logger(__name__)

OTLP_STATUS_MAP = {
    "STATUS_CODE_UNSET": "UNSET",
    "STATUS_CODE_OK": "OK",
    "STATUS_CODE_ERROR": "ERROR",
}


# --- Helper Functions for Data Transformation ---


def _convert_attributes(
    attributes: list[dict[str, Any]] | None, *, string_keys=(), integer_keys=(),
) -> dict[str, Any]:
    """Unwrap OTLP values, applying type rules only to the specified keys."""
    # MessageToDict writes int64 as decimal strings and NaN/Infinity doubles as
    # strings. Restore the typed value of cost keys so the collector's range
    # and finiteness rules apply; drop kinds the collector ignores.
    usage_cost_keys = (
        "gen_ai.cost.total", "llm.cost.total", "gen_ai.cost.input", "llm.cost.prompt",
        "gen_ai.cost.output", "llm.cost.completion",
        "gen_ai.usage.total_cost", "gen_ai.usage.input_cost", "gen_ai.usage.output_cost",
    )
    converted = {}
    for item in attributes or ():
        key, value = item.get("key"), item.get("value")
        if key is None or not isinstance(value, dict) or len(value) != 1:
            continue
        kind, raw = next(iter(value.items()))
        if key in string_keys and (
            kind not in ("string_value", "stringValue") or not isinstance(raw, str)
        ):
            continue
        # Protobuf JSON encodes int64 token counts as decimal strings.
        if key in integer_keys and kind in ("int_value", "intValue"):
            raw = int(raw)
        if key in usage_cost_keys:
            try:
                if kind in ("int_value", "intValue"):
                    raw = int(raw)
                elif kind in ("double_value", "doubleValue"):
                    raw = float(raw)
                elif kind not in ("string_value", "stringValue", "bool_value", "boolValue"):
                    continue
            except (TypeError, ValueError):
                continue
        converted[key] = raw
    return converted


_INT_VALUE_FIELDS = ("int_value", "intValue")


def _attribute_value(value: dict[str, Any], int_values: bool) -> Any:
    """The value an OTLP ``AnyValue`` dict carries in its first field."""
    field = list(value.keys())[0]
    raw = value.get(field)
    if (
        int_values
        and field in _INT_VALUE_FIELDS
        and isinstance(raw, str)
        and re.fullmatch(r"-?[0-9]{1,19}", raw)
    ):
        return int(raw)
    return raw


def _convert_span_attributes(attributes: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert span attributes, keeping an int ``session.id`` of 0 as an int.

    OTLP JSON (and ``MessageToDict``) carries int64 values as strings, so an
    int ``session.id`` of 0 would reach the converted dict as ``"0"``, which
    is a real session id. The shared no-session rule
    (``tracer.utils.otel.is_no_session``) treats the number 0 as no session,
    as the collector does for an int attribute, so the int 0 is put back.
    Every other value keeps the form ``_convert_attributes`` gives it.
    """
    converted = _convert_attributes(attributes)
    # The dict comprehension keeps the last usable entry for a repeated key.
    for item in reversed(attributes or []):
        if item.get("key") != SpanAttributes.SESSION_ID or not item.get("value"):
            continue
        value = item["value"]
        type_key = next(iter(value))
        if type_key in _INT_VALUE_FIELDS:
            try:
                is_zero = int(value[type_key]) == 0
            except (TypeError, ValueError):
                is_zero = False
            if is_zero:
                converted[SpanAttributes.SESSION_ID] = 0
        break
    return converted


def _format_id(id_str: str) -> str:
    """Convert a base64 encoded ID to its hex representation."""
    if not id_str:
        return None
    return base64.b64decode(id_str).hex()


def _is_hex(s: str) -> bool:
    """Check if a string is a valid hex string."""
    return re.fullmatch(r"^[0-9a-fA-F]+$", s or "") is not None


def _format_if_needed(raw: str) -> str | None:
    """Format an ID to hex if it's not already in that format."""
    if not raw:
        return None
    return raw if _is_hex(raw) else _format_id(raw)


# --- Helper Functions for Database Interaction ---


def _sanitize_nonfinite_floats(value: Any) -> Any:
    """Recursively replace NaN/+-Infinity floats with ``None``.

    Python's ``json.dumps`` emits the bare tokens ``NaN``/``Infinity``/
    ``-Infinity`` for non-finite floats, which PostgreSQL's json/jsonb type
    rejects during COPY (``invalid input syntax for type json``). User-supplied
    span attributes can carry these values, so scrub them before serialization.
    Mirrors ``tracer.views.trace._sanitize_nonfinite_floats`` on the read path.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_nonfinite_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_nonfinite_floats(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_nonfinite_floats(v) for v in value)
    return value


def _strip_null_chars(value: Any) -> Any:
    """Recursively strip NUL (``\\x00``) bytes from string keys and values.

    PostgreSQL's text and json/jsonb types cannot store the NUL code point: a
    real ``\\x00`` inside a string is emitted by ``json.dumps`` as the escape
    ``\\u0000``, which jsonb rejects during COPY (``unsupported Unicode escape
    sequence ... \\u0000 cannot be converted to text``). User-supplied span
    attributes can carry NUL (e.g. extracted PDF/document text), so scrub them
    before serialization. Distinct from ``_sanitize_nonfinite_floats``: NUL is
    silently escaped by ``json.dumps`` rather than raising, so the strip must
    run unconditionally on the JSON path. Only ``\\x00`` is removed; other
    control characters (e.g. ``\\u0013``) are valid in jsonb and preserved.
    """
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {
            (k.replace("\x00", "") if isinstance(k, str) else k): _strip_null_chars(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_strip_null_chars(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_strip_null_chars(v) for v in value)
    return value


def _contains_null_char(value: Any) -> bool:
    """Return True if any string key/value in ``value`` contains a NUL byte."""
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(
            (isinstance(k, str) and "\x00" in k) or _contains_null_char(v)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_null_char(v) for v in value)
    return False


def _serialize_json_field_value(val: Any) -> str | None:
    """
    Serialize a value for PostgreSQL JSONField in COPY operations.

    Args:
        val: The value to serialize

    Returns:
        JSON string representation or None
    """
    if val is None:
        return None

    if isinstance(val, str):
        try:
            parsed = json.loads(val)
        except (json.JSONDecodeError, TypeError):
            # Not JSON: COPY writes the raw string into the text-backed column,
            # so strip NUL directly off the byte stream.
            return json.dumps(val.replace("\x00", ""), allow_nan=False)
        try:
            # Fast path: already-valid JSON with no non-finite floats or NUL
            # bytes. A NUL survives json.loads as a real \x00 inside ``parsed``
            # (the source text held the backslash-u-0000 escape), so check ``parsed``.
            json.dumps(parsed, allow_nan=False)
            if not _contains_null_char(parsed):
                return val
            return json.dumps(_strip_null_chars(parsed), allow_nan=False)
        except ValueError:
            return json.dumps(
                _strip_null_chars(_sanitize_nonfinite_floats(parsed)), allow_nan=False
            )

    # Fast path: dump directly; only pay the recursive scrub when a non-finite
    # float or NUL byte is actually present (keeps the common clean-data path
    # allocation-free).
    try:
        dumped = json.dumps(val, allow_nan=False)
    except ValueError:
        return json.dumps(
            _strip_null_chars(_sanitize_nonfinite_floats(val)), allow_nan=False
        )
    # json.dumps does not raise on NUL; it silently emits the \u0000 escape,
    # so guard the dumped output explicitly.
    if "\\u0000" not in dumped:
        return dumped
    return json.dumps(_strip_null_chars(val), allow_nan=False)


def _is_pk_unique_violation(exc: BaseException, table_name: str) -> bool:
    """True iff exc represents a unique violation on ``{table_name}_pkey``.

    Handles both Django-wrapped IntegrityError (psycopg cause on __cause__)
    and the raw psycopg UniqueViolation that escapes from ``cursor.copy()``
    contexts (which bypass Django's exception translation).
    """
    from psycopg.errors import UniqueViolation as PgUniqueViolation

    pg_exc: Any = (
        exc if isinstance(exc, PgUniqueViolation) else getattr(exc, "__cause__", None)
    )
    if not isinstance(pg_exc, PgUniqueViolation):
        return False
    diag = getattr(pg_exc, "diag", None)
    constraint = getattr(diag, "constraint_name", None) if diag else None
    return constraint == f"{table_name}_pkey"


def _bulk_create_with_copy(model: models.Model, objects: list[models.Model]):
    """Bulk creates model instances using PostgreSQL's fast COPY command."""
    if not objects:
        return

    with connection.cursor() as cursor:
        fields = list(model._meta.concrete_fields)
        columns = [f.column for f in fields]

        values_list = []
        for obj in objects:
            row = []
            for field in fields:
                val = getattr(obj, field.attname)

                # Handle JSONField values
                if isinstance(field, models.JSONField):
                    val = _serialize_json_field_value(val)
                elif isinstance(val, str):
                    # text/varchar columns cannot store NUL either; COPY writes
                    # the raw byte stream, so strip \x00 off plain strings too.
                    val = val.replace("\x00", "")

                row.append(val)
            values_list.append(tuple(row))

        copy_sql = f"COPY {model._meta.db_table} ({', '.join(columns)}) FROM STDIN"
        with cursor.copy(copy_sql) as copy:
            for row in values_list:
                copy.write_row(row)


def _is_batch_trace(trace: Trace, batch_projects: dict[uuid.UUID, set]) -> bool:
    """True when the trace is live and its project sends spans under it here."""
    return not trace.deleted and trace.project_id in batch_projects[trace.id]


def _fetch_or_create_traces(
    parsed_data_list: list[dict[str, Any]],
) -> dict[uuid.UUID, Trace]:
    """
    Fetches existing traces or creates new ones for the given spans,
    returning a dictionary of all relevant traces.

    An existing trace is returned only when it is live and its own project
    sends spans under it in this batch. A trace id that a trace of another
    project or a deleted trace keeps is left out and not created again, so
    the batch stores nothing under it.
    """
    batch_projects: dict[uuid.UUID, set] = defaultdict(set)
    for d in parsed_data_list:
        if d.get("trace"):
            batch_projects[uuid.UUID(d["trace"])].add(d["project"].id)
    if not batch_projects:
        return {}

    # The trace id alone is the table key, so one read of every stored row,
    # deleted rows included, tells an id this batch may write from a new one.
    # Primary: an earlier export batch of the same trace creates it moments
    # before this one, and a replica that has not applied it would make this
    # batch COPY it again.
    held = list(Trace.all_objects.using("default").filter(id__in=list(batch_projects)))
    held_ids = {t.id for t in held}
    existing_traces = {t.id: t for t in held if _is_batch_trace(t, batch_projects)}

    unique_new_traces = {}
    for d in parsed_data_list:
        trace_id_str = d.get("trace")
        if not trace_id_str:
            continue
        try:
            trace_id = uuid.UUID(trace_id_str)
            if trace_id not in held_ids and trace_id not in unique_new_traces:
                unique_new_traces[trace_id] = {
                    "project": d["project"],
                    "project_version": d.get("project_version"),
                }
        except (ValueError, TypeError):
            continue

    if unique_new_traces:
        now = timezone.now()
        new_traces_to_create = [
            Trace(
                id=trace_id,
                project=trace_info["project"],
                project_version=trace_info.get("project_version"),
                created_at=now,
                updated_at=now,
            )
            for trace_id, trace_info in unique_new_traces.items()
        ]
        from psycopg.errors import UniqueViolation as PgUniqueViolation

        try:
            # Savepoint: a failed COPY would otherwise abort the whole
            # ingestion transaction, and the read-back below could not run.
            with transaction.atomic():
                _bulk_create_with_copy(Trace, new_traces_to_create)
        except (IntegrityError, PgUniqueViolation) as e:
            if not _is_pk_unique_violation(e, "tracer_trace"):
                raise
            # Race: another worker created some of these ids after the lookup
            # above. The COPY was all-or-nothing, so insert the ids nobody
            # holds and read every id back from the primary. A row read back
            # can belong to another project or be soft-deleted; it is returned
            # like any existing row, and the per-span check skips spans that
            # name it.
            logger.warning(
                "trace_copy_pk_violation_refetching",
                batch_size=len(new_traces_to_create),
            )
            Trace.objects.bulk_create(new_traces_to_create, ignore_conflicts=True)
            new_ids = [t.id for t in new_traces_to_create]
            existing_traces.update(_traces_by_id(new_ids))
        else:
            for trace in new_traces_to_create:
                existing_traces[trace.id] = trace
        except Exception as e:
            from django.db import DatabaseError
            from psycopg.errors import UniqueViolation

            if isinstance(getattr(e, "__cause__", None), UniqueViolation) or isinstance(
                e, DatabaseError
            ):
                # Race condition: another worker inserted the same trace(s) — re-fetch
                refetched = {
                    t.id: t
                    for t in Trace.all_objects.using("default").filter(
                        id__in=[t.id for t in new_traces_to_create]
                    )
                    if _is_batch_trace(t, batch_projects)
                }
                existing_traces.update(refetched)
            else:
                raise

    return existing_traces


def _drop_spans_of_refused_traces(
    parsed_data_list: list[dict[str, Any]], all_traces: dict[uuid.UUID, Trace]
) -> list[dict[str, Any]]:
    """Keeps the spans whose trace belongs to the span's own project.

    A span whose trace id a trace of another project or a deleted trace keeps
    is not stored, and no trace takes its input, output or session. The other
    traces of the request are stored as usual. One log line counts the trace
    ids and spans that are not stored.
    """
    kept = []
    refused_trace_ids = set()
    for d in parsed_data_list:
        try:
            trace_id = uuid.UUID(d["trace"])
        except (KeyError, TypeError, ValueError):
            # _prepare_observation_spans_and_trace_updates reports this span.
            kept.append(d)
            continue
        trace = all_traces.get(trace_id)
        if trace is None or trace.project_id != d["project"].id:
            refused_trace_ids.add(trace_id)
            continue
        kept.append(d)

    if refused_trace_ids:
        logger.warning(
            "bulk_ingest_trace_ids_refused",
            refused_traces=len(refused_trace_ids),
            refused_spans=len(parsed_data_list) - len(kept),
        )
    return kept


def _resolve_session_ids(
    parsed_data_list: list[dict[str, Any]],
) -> tuple[dict[tuple, "uuid.UUID"], list[CuratedSession]]:
    """Compute the DETERMINISTIC ``trace_session_id`` for each session in the batch
    (CH-derived-dimensions P3b flip — NO PG ``TraceSession`` create).

    Returns ``({(session_name, project_id): trace_session_id}, [CuratedSession])``:
    the id map drives the ``trace.session_id`` column stamp (``db_constraint=False``
    so no PG row is needed), and the ``CuratedSession`` list is the CH
    ``trace_sessions`` dual-write payload (keyed by the same deterministic id).
    """
    session_id_map: dict[tuple, uuid.UUID] = {}
    curated: list[CuratedSession] = []

    for d in parsed_data_list:
        session_name = d.get("session_name")
        project = d.get("project")
        if not (session_name and project):
            continue
        key = (session_name, project.id)
        if key in session_id_map:
            continue
        ts_id = deterministic_trace_session_id(project.id, session_name)
        session_id_map[key] = ts_id
        curated.append(
            CuratedSession(
                project_id=project.id,
                trace_session_id=ts_id,
                external_session_id=session_name,
            )
        )

    return session_id_map, curated


def _resolve_end_user_ids(
    parsed_data_list: list[dict[str, Any]], organization_id: str
) -> tuple[dict[tuple, "uuid.UUID"], list[CuratedEndUser]]:
    """Compute the DETERMINISTIC ``end_user_id`` for each end user in the batch
    (CH-derived-dimensions P3b flip — NO PG ``EndUser`` create).

    The key matches ``_link_end_user``'s lookup key
    ``(user_id, org_id, project_id, user_id_type)`` (all str-coerced except
    ``user_id_type``, which stays the normalized value / None). Returns
    ``({key: end_user_id}, [CuratedEndUser])``: the id map drives the span's
    ``end_user_id`` column stamp (``db_constraint=False``), the ``CuratedEndUser``
    list is the CH ``end_users`` dual-write payload (keyed by the same id).

    ``user_id_type`` MUST be the SAME normalized value fed to
    ``deterministic_end_user_id`` (§11.1a: None → '' sentinel) so the curated row's
    key matches its id and the read-side remap.
    """
    end_user_id_map: dict[tuple, uuid.UUID] = {}
    curated: list[CuratedEndUser] = []

    for d in parsed_data_list:
        end_user = d.get("end_user")
        if not (end_user and end_user.get("user_id")):
            continue
        project = end_user["project"]
        user_id_type = end_user.get("user_id_type")
        key = (
            str(end_user["user_id"]),
            str(organization_id),
            str(project.id),
            user_id_type,
        )
        if key in end_user_id_map:
            continue
        eu_id = deterministic_end_user_id(
            project.id,
            organization_id,
            end_user["user_id"],
            user_id_type,
        )
        end_user_id_map[key] = eu_id
        curated.append(
            CuratedEndUser(
                project_id=project.id,
                end_user_id=eu_id,
                organization_id=organization_id,
                user_id=str(end_user["user_id"]),
                user_id_type=user_id_type,
                user_id_hash=end_user.get("user_id_hash"),
                metadata=end_user.get("metadata", {}),
            )
        )

    return end_user_id_map, curated


def _fetch_prompt_versions(
    parsed_data_list: list[dict[str, Any]], organization_id: str
) -> dict[tuple, dict]:
    """Fetches all required prompt versions."""
    prompt_version_filters = []
    for d in parsed_data_list:
        prompt_details = d.get("prompt_details")
        span_details = d.get("observation_span", {})
        span_type = span_details.get("observation_type", None)

        if prompt_details is not None and span_type == "llm":
            prompt_template_name = prompt_details.get("prompt_template_name", None)
            prompt_template_version = prompt_details.get(
                "prompt_template_version", None
            )
            prompt_template_label = prompt_details.get("prompt_template_label", None)

            if prompt_template_name and prompt_template_label:
                filters = {
                    "original_template__name": prompt_template_name,
                    "original_template__organization": organization_id,
                    "labels__name": prompt_template_label,
                }

                if prompt_template_version:
                    filters["template_version"] = prompt_template_version

                prompt_version_filters.append(filters)

    if not prompt_version_filters or len(prompt_version_filters) == 0:
        return {}

    # Use a cache to avoid redundant queries for the same filter set
    prompt_versions_cache = {}
    for filters in prompt_version_filters:
        key = tuple(sorted(filters.items()))
        if key not in prompt_versions_cache:
            prompt_version = PromptVersion.objects.filter(**filters).first()
            if prompt_version:
                # Fetch the required prompt_label with the specific name
                label_name = filters.get("labels__name")
                prompt_labels_ids = prompt_version.labels.through.objects.filter(
                    promptversion_id=prompt_version,
                ).values_list("promptlabel_id", flat=True)

                req_label = PromptLabel.no_workspace_objects.filter(
                    id__in=prompt_labels_ids, name=label_name
                ).first()

                prompt_versions_cache[key] = {
                    "prompt_version_id": str(prompt_version.id),
                    "prompt_label_id": str(req_label.id),
                }

    return prompt_versions_cache


# --- Core Logic for Span Ingestion Pipeline ---


def _parse_otel_request(request_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Parses a dict from an OTLP request and extracts a flat list of span data."""
    from tracer.utils.semantic_conventions import AttributeAliases

    # Only span-level model inputs feed adapters and pricing. A same-named
    # event, link or resource attribute is metadata, not a model identifier.
    model_keys = {*AttributeAliases.MODEL_NAME, "langfuse.observation.model.name"}
    token_keys = {
        *AttributeAliases.INPUT_TOKENS,
        *AttributeAliases.OUTPUT_TOKENS,
        *AttributeAliases.TOTAL_TOKENS,
    }
    # Match the collector's modelNameKeys. Other names (e.g. embedding.model_name)
    # are fallbacks, not overrides for the model selected during normalization.
    billing_aliases = (
        "llm.model_name", "gen_ai.request.model", "gen_ai.response.model", "llm.request.model",
    )
    resource_spans = request_data.get("resource_spans", [])
    otel_data_list = []

    for resource_span in resource_spans:
        resource_attributes = _convert_attributes(
            resource_span.get("resource", {}).get("attributes", [])
        )
        scope_spans = resource_span.get("scope_spans", [])
        # Scan across scopes before flattening. A provider on one child is
        # not a sibling hint; only the metadata namespaces are group-wide.
        openrouter_resource = _is_openrouter({}, resource_attributes, metadata_keys=(
            item.get("key")
            for scope in scope_spans
            for span in scope.get("spans", [])
            for item in (span.get("attributes") or ())
        ))
        for scope_span in scope_spans:
            for span in scope_span.get("spans", []):
                start_time_unix_nano = int(span.get("start_time_unix_nano", 0))
                end_time_unix_nano = int(span.get("end_time_unix_nano", 0))
                attributes = _convert_attributes(
                    span.get("attributes"), string_keys=model_keys, integer_keys=token_keys,
                )
                # Adapters can synthesize llm.model_name from the response for
                # display. Preserve the first nonempty original pricing alias.
                pricing_model = next(
                    (attributes[key] for key in billing_aliases if attributes.get(key)), None,
                )
                span_data = {
                    "_pricing_model": pricing_model,
                    "_openrouter_resource": openrouter_resource,
                    "resource": {"attributes": resource_attributes},
                    "scope": scope_span.get("scope", {}),
                    "trace_id": _format_if_needed(span.get("trace_id")),
                    "span_id": _format_if_needed(span.get("span_id")),
                    "name": span.get("name"),
                    "start_time": start_time_unix_nano,
                    "end_time": end_time_unix_nano,
                    "attributes": attributes,
                    "events": [
                        {
                            "name": event.get("name"),
                            "dropped_attributes_count": event.get(
                                "dropped_attributes_count", 0
                            ),
                            # int_value as int: the PII scrub guards ids and epochs.
                            # A bytes_value is kept as its base64 string.
                            "attributes": _convert_attributes(
                                event.get("attributes"), int_values=True
                            ),
                            "timestamp": (
                                datetime.fromtimestamp(
                                    int(event.get("time_unix_nano")) / 1e9
                                ).isoformat()
                                if event.get("time_unix_nano")
                                else None
                            ),
                        }
                        for event in span.get("events", [])
                    ],
                    "links": [
                        {
                            "trace_id": _format_if_needed(link.get("trace_id")),
                            "span_id": _format_if_needed(link.get("span_id")),
                            "attributes": _convert_attributes(link.get("attributes")),
                            "dropped_attributes_count": link.get(
                                "dropped_attributes_count", 0
                            ),
                        }
                        for link in span.get("links", [])
                    ],
                    "dropped_events_count": span.get("dropped_events_count", 0),
                    "dropped_links_count": span.get("dropped_links_count", 0),
                    "status": OTLP_STATUS_MAP.get(
                        span.get("status", {}).get("code"), "UNSET"
                    ),
                    "status_message": span.get("status", {}).get("message"),
                    "parent_id": _format_if_needed(span.get("parent_span_id")),
                    "project_name": resource_attributes.get("project_name"),
                    "project_type": resource_attributes.get("project_type"),
                    "project_version_name": resource_attributes.get(
                        "project_version_name"
                    ),
                    "project_version_id": resource_attributes.get("project_version_id"),
                    "latency": (
                        math.floor(
                            (end_time_unix_nano - start_time_unix_nano) / 1000000
                        )
                        if end_time_unix_nano and start_time_unix_nano
                        else 0
                    ),
                    "eval_tags": resource_attributes.get("eval_tags"),
                    "metadata": resource_attributes.get("metadata"),
                    "session_name": resource_attributes.get("session_name"),
                }
                otel_data_list.append(span_data)
    return otel_data_list


def _link_end_user(
    observation_span_data, parsed_data, all_end_user_ids, organization_id
):
    """Stamp the DETERMINISTIC ``end_user_id`` onto the span's FK COLUMN.

    P3b flip: no PG ``EndUser`` object — ``all_end_user_ids`` maps the lookup key
    to the deterministic id (``_resolve_end_user_ids``). The column is
    ``db_constraint=False``, so the bare id needs no PG row; it carries to the CH
    span via the ``s.end_user_id`` materialization.
    """
    if not (parsed_data.get("end_user") and parsed_data["end_user"].get("user_id")):
        return

    end_user_info = parsed_data["end_user"]
    end_user_key = (
        str(end_user_info["user_id"]),
        str(organization_id),
        str(parsed_data["project"].id),
        end_user_info.get("user_id_type"),
    )
    if end_user_key in all_end_user_ids:
        observation_span_data["end_user_id"] = all_end_user_ids[end_user_key]
    else:
        logger.warning(f"End user not found for key: {end_user_key}. Skipping link.")


def _link_prompt_version(
    observation_span_data, parsed_data, all_prompt_versions, organization_id
):
    """Links the correct PromptVersion object to the observation span data."""
    prompt_details = parsed_data.get("prompt_details")

    span_details = parsed_data.get("observation_span", {})
    span_type = span_details.get("observation_type", None)

    if prompt_details is not None and span_type == "llm":
        prompt_template_name = prompt_details.get("prompt_template_name", None)
        prompt_template_version = prompt_details.get("prompt_template_version", None)
        prompt_template_label = prompt_details.get("prompt_template_label", None)

        if prompt_template_name and prompt_template_label:
            filters = {
                "original_template__name": prompt_template_name,
                "original_template__organization": organization_id,
                "labels__name": prompt_template_label,
            }

            if prompt_template_version:
                filters["template_version"] = prompt_template_version

            key = tuple(sorted(filters.items()))
            if (
                key in all_prompt_versions
                and all_prompt_versions[key] is not None
                and len(all_prompt_versions[key]) > 0
            ):
                observation_span_data["prompt_version_id"] = all_prompt_versions[key][
                    "prompt_version_id"
                ]
                observation_span_data["prompt_label_id"] = all_prompt_versions[key][
                    "prompt_label_id"
                ]

            else:
                logger.warning(
                    f"Prompt version not found for key: {key}. Skipping link."
                )


def _prepare_trace_update_data(
    traces_to_update, parsed_data, observation_span_data, all_session_ids
):
    """Prepares the dictionary used to bulk update Trace objects later.

    P3b flip: the session is stamped as the DETERMINISTIC ``session_id`` (a bare
    UUID under the ATTNAME key) — NOT a PG ``TraceSession`` object. ``setattr(trace,
    "session_id", uuid)`` is valid (assigning a bare UUID to the ``.session``
    descriptor would raise); ``_bulk_update_traces`` maps the attname back to the
    field name ``"session"`` for ``bulk_update``.
    """
    trace_id_str = parsed_data.get("trace")
    parent_span_id = observation_span_data.get("parent_span_id")

    if not parent_span_id:
        if observation_span_data.get("input"):
            traces_to_update[trace_id_str]["input"] = observation_span_data["input"]
        if observation_span_data.get("output"):
            traces_to_update[trace_id_str]["output"] = observation_span_data["output"]

    if parsed_data.get("session_name"):
        session_name = parsed_data["session_name"]
        project_id = parsed_data["project"].id
        session_key = (session_name, project_id)
        if session_key in all_session_ids:
            traces_to_update[trace_id_str]["session_id"] = all_session_ids[session_key]


def _prepare_observation_spans_and_trace_updates(
    parsed_data_list: list[dict[str, Any]],
    all_traces: dict[uuid.UUID, Trace],
    all_session_ids: dict[tuple, "uuid.UUID"],
    all_end_user_ids: dict[tuple, "uuid.UUID"],
    all_prompt_versions: dict[tuple, PromptVersion],
    organization_id: str,
) -> (list[ObservationSpan], dict[str, dict[str, Any]]):
    """Links related models to observation spans and prepares data for trace updates.

    A span whose trace id is owned by another project is refused: no span row
    is built for it and it stages no trace input, output or session. This is
    the rule ``create_single_otel_span`` applies ("Trace does not belong to the
    resolved project"); a batch has no per-span error to return, so the span
    is skipped and counted instead of failing the other spans of the batch.
    A span whose trace is soft-deleted is skipped and counted the same way:
    the deleted row keeps its id, so it can be neither reused nor recreated.
    """
    spans_to_create = []
    traces_to_update = defaultdict(dict)
    refused_spans = 0
    refused_traces: set[uuid.UUID] = set()
    deleted_spans = 0
    deleted_traces: set[uuid.UUID] = set()

    for parsed_data in parsed_data_list:
        trace_id_str = parsed_data.get("trace")
        if not trace_id_str:
            raise Exception("Trace ID missing for a span.")
        try:
            trace_id = uuid.UUID(trace_id_str)
        except (ValueError, TypeError):
            raise Exception(f"Invalid trace ID format: {trace_id_str}.")  # noqa: B904

        if trace_id not in all_traces:
            raise Exception(f"Trace not found for trace ID: {trace_id_str}.")

        trace = all_traces[trace_id]
        if trace.project_id != parsed_data["project"].id:
            refused_spans += 1
            refused_traces.add(trace_id)
            continue
        if trace.deleted:
            deleted_spans += 1
            deleted_traces.add(trace_id)
            continue

        observation_span_data = parsed_data["observation_span"]
        observation_span_data["trace"] = trace

        if "trace_id" in observation_span_data:
            del observation_span_data["trace_id"]

        _link_end_user(
            observation_span_data, parsed_data, all_end_user_ids, organization_id
        )
        _link_prompt_version(
            observation_span_data, parsed_data, all_prompt_versions, organization_id
        )

        spans_to_create.append(ObservationSpan(**observation_span_data))

        # Prepare data for the eventual bulk update of Trace objects
        _prepare_trace_update_data(
            traces_to_update, parsed_data, observation_span_data, all_session_ids
        )

    if refused_spans:
        # Counts only: the ids and contents belong to another project.
        logger.warning(
            "trace_ingestion_foreign_project_spans_refused",
            refused_spans=refused_spans,
            refused_traces=len(refused_traces),
        )
    if deleted_spans:
        # Counts only, like the refusal above.
        logger.warning(
            "trace_ingestion_deleted_trace_spans_skipped",
            skipped_spans=deleted_spans,
            skipped_traces=len(deleted_traces),
        )

    return spans_to_create, traces_to_update


def _bulk_insert_observation_spans(spans_to_create: list[ObservationSpan]):
    """Sets timestamps and bulk inserts observation spans.

    Fast path: PostgreSQL COPY (all-or-nothing). On unique-key collision (e.g.
    a client double-submitting an OTLP batch), the savepoint rolls back and we
    re-insert via bulk_create(ignore_conflicts=True), which emits
    INSERT ... ON CONFLICT DO NOTHING and skips only the duplicate rows.
    """
    if not spans_to_create:
        return

    # Manually set timestamps because we are bypassing the ORM's auto-field handling.
    now = timezone.now()
    for span in spans_to_create:
        if not span.created_at:
            span.created_at = now
        if not span.updated_at:
            span.updated_at = now

    from psycopg.errors import UniqueViolation as PgUniqueViolation

    try:
        with transaction.atomic():
            _bulk_create_with_copy(ObservationSpan, spans_to_create)
    except (IntegrityError, PgUniqueViolation) as e:
        if not _is_pk_unique_violation(e, "tracer_observation_span"):
            raise
        logger.warning(
            "observation_span_copy_pk_violation_falling_back",
            batch_size=len(spans_to_create),
        )
        ObservationSpan.objects.bulk_create(
            spans_to_create,
            ignore_conflicts=True,
            batch_size=500,
        )


def _bulk_update_traces(
    traces_to_update: dict[str, dict[str, Any]], all_traces: dict[uuid.UUID, Trace]
):
    """Bulk updates trace fields like input, output, and session.

    ``session`` is staged under its ATTNAME ``session_id`` (a bare deterministic
    UUID; see ``_prepare_trace_update_data``). ``setattr`` uses that attname, but
    ``bulk_update``'s ``update_fields`` needs the FIELD NAME — so map
    ``session_id`` → ``session`` for the update-field set.

    ``traces_to_update`` holds only live traces staged by spans of the owning
    project: ``_prepare_observation_spans_and_trace_updates`` stages nothing
    for a span it refuses or skips.
    """
    # attname (used for setattr) → model field name (used by bulk_update).
    _UPDATE_FIELD_NAMES = {"session_id": "session"}
    traces_to_bulk_update = []
    update_fields = set()

    for trace_id_str, updates in traces_to_update.items():
        try:
            trace_id = uuid.UUID(trace_id_str)
            trace = all_traces.get(trace_id)
            if trace:
                for field, value in updates.items():
                    setattr(trace, field, value)
                    update_fields.add(_UPDATE_FIELD_NAMES.get(field, field))
                traces_to_bulk_update.append(trace)
        except (ValueError, TypeError):
            continue

    if traces_to_bulk_update:
        Trace.objects.bulk_update(traces_to_bulk_update, list(update_fields))


def _record_inline_omega_roots(spans: list[ObservationSpan], organization_id: str):
    """Admit PG-ingested ended roots into the same investigation ledger as Kafka."""
    from tracer.services.simulation_visibility import is_marked_span_attributes

    roots = []
    skipped_simulated = 0
    for span in spans:
        if span.parent_span_id or span.end_time is None:
            continue
        if is_marked_span_attributes(
            getattr(span, "span_attributes", None),
            getattr(span, "resource_attributes", None),
        ):
            skipped_simulated += 1
            continue
        roots.append(span)
    if skipped_simulated:
        logger.debug(
            "inline_omega_roots_skipped_simulated",
            organization_id=organization_id,
            count=skipped_simulated,
        )
    if not roots:
        return
    projects = {
        str(project.id): project
        for project in Project.no_workspace_objects.filter(
            id__in={span.project_id for span in roots},
            organization_id=organization_id,
            trace_type="observe",
        )
    }
    deliveries = []
    for span in roots:
        project = projects.get(str(span.project_id))
        if project is None:
            continue
        event_id = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"inline-root:{project.id}:{span.trace_id}:{span.id}:{span.end_time.isoformat()}",
        )
        deliveries.append(
            {
                "topic": "error-feed.inline.v1",
                "partition": 0,
                "offset": 0,
                "value": {
                    "version": 1,
                    "event_id": event_id,
                    "organization_id": project.organization_id,
                    "workspace_id": project.workspace_id,
                    "project_id": project.id,
                    "event_kind": "root_span_written",
                    "traces": [
                        {
                            "trace_id": span.trace_id,
                            "root_span_id": str(span.id),
                            "root_end_time": span.end_time,
                        }
                    ],
                    "emitted_at": span.end_time,
                },
            }
        )
    for start in range(0, len(deliveries), 100):
        record_trace_notifications(deliveries=deliveries[start : start + 100])


# The wait before each retry of a batch whose PII scrub failed. After the last
# retry the batch is dropped.
PII_SCRUB_RETRY_DELAYS = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=15),
)


def _retry_unscrubbed_batch(
    payload_key: str, payload_bytes: bytes, task_args: list, *, attempt: int, error: str
) -> None:
    """Enqueue the batch again after a delay, or drop it after the last retry.

    The task runs once and its payload is deleted on read, so the retry stores the
    payload again. This logs at WARNING and never raises: Sentry attaches the local
    variables of every frame, the raw batch among them, to each error event.
    """
    dropped = attempt >= len(PII_SCRUB_RETRY_DELAYS)
    if not dropped:
        try:
            bulk_create_observation_span_task.apply_async(
                args=[payload_storage.store(payload_bytes), *task_args],
                kwargs={"pii_scrub_attempt": attempt + 1},
                task_id=f"{payload_key}-pii-retry",
                start_delay=PII_SCRUB_RETRY_DELAYS[attempt],
            )
        # The store and Temporal raise many types; any of them drops the batch, logged
        # below. Raising would hand the raw batch to Sentry in this frame's variables.
        except Exception as exc:  # noqa: BLE001
            dropped = True
            error = f"{error} Retry not enqueued ({type(exc).__name__})."
    logger.warning(
        "pii_scrub_batch_dropped" if dropped else "pii_scrub_batch_retried",
        attempt=attempt,
        error=error,
    )


@temporal_activity(max_retries=0, time_limit=3600, queue="trace_ingestion")
def bulk_create_observation_span_task(
    payload_key: str,
    organization_id,
    user_id,
    workspace_id=None,
    payload_format="json",
    pii_scrub_attempt: int = 0,
):
    """
    Temporal activity to create ObservationSpans from a batch of OTEL data using bulk operations.

    Args:
        payload_key: Redis key containing the trace data (instead of passing large JSON directly)
        organization_id: Organization ID
        user_id: User ID
        workspace_id: Optional workspace ID
        payload_format: Format of the stored payload — "json" or "protobuf".
            Defaults to "json" for backward compatibility with in-flight tasks.
        pii_scrub_attempt: How many times this batch's PII scrub failed before.
    """
    try:
        payload_bytes = payload_storage.retrieve(payload_key)

        if payload_bytes is None:
            # Expected race: the payload TTL'd out (or its writer hasn't landed)
            # before this task ran. Nothing retries the raised ValueError
            # (max_retries=0), and it reaches Sentry, so this log is WARNING
            # to avoid double-reporting the same condition as a Sentry error.
            logger.warning(
                "trace_payload_not_found_in_redis",
                payload_key=payload_key,
            )
            raise ValueError(f"Trace payload not found in Redis: {payload_key}")

        logger.info(
            "trace_payload_retrieved_from_redis",
            payload_key=payload_key,
            payload_size=len(payload_bytes),
            payload_format=payload_format,
        )

        request_data = deserialize_trace_payload(payload_bytes, payload_format)

        # Pre-check: enforce free tier limits on trace ingestion
        try:
            try:
                from ee.usage.deployment import DeploymentMode
            except ImportError:
                DeploymentMode = None

            if not DeploymentMode.is_oss():
                try:
                    from ee.usage.schemas.event_types import BillingEventType
                except ImportError:
                    BillingEventType = None
                try:
                    from ee.usage.services.metering import check_usage
                except ImportError:
                    check_usage = None

                usage_check = check_usage(
                    str(organization_id), BillingEventType.TRACING_EVENT
                )
                if not usage_check.allowed:
                    logger.warning(
                        "trace_ingestion_blocked_free_tier",
                        org_id=str(organization_id),
                        reason=usage_check.reason,
                    )
                    return
        except Exception:
            pass  # Fail open — don't break ingestion on metering errors

        with transaction.atomic():
            # 1. Parse and transform the raw request data
            otel_data_list = _parse_otel_request(request_data)
            if not otel_data_list:
                return

            # 1.5. Normalize foreign attribute formats (OpenInference, etc.) to fi.*
            normalize_span_attributes(otel_data_list)

            # 1.6. PII scrubbing (per-project, after normalization)

            project_names = {
                (s.get("project_name"), s.get("project_type"))
                for s in otel_data_list if s.get("project_name")
            }
            resolved_projects = {}
            if project_names:
                pii_settings = get_pii_settings_for_projects(
                    project_names, str(organization_id), include_modes=True,
                    workspace_id=workspace_id, user_id=user_id,
                    resolved_projects=resolved_projects,
                )
                scrub_pii_in_span_batch(otel_data_list, pii_settings)

            parsed_data_list = bulk_convert_otel_spans_to_observation_spans(
                otel_data_list, organization_id, user_id, workspace_id,
                projects={
                    (name, organization_id, trace_type): project
                    for (name, trace_type), project in resolved_projects.items()
                    if name and trace_type  # Match the converter's project-key extraction.
                },
            )
            if not parsed_data_list:
                return

            # 2. Fetch or create all related objects in bulk. Traces still get a PG
            # row (trace_writer re-reads it). EndUser / TraceSession do NOT — the
            # P3b flip computes their DETERMINISTIC ids (no PG create) and the
            # curated rows go to CH only.
            all_traces = _fetch_or_create_traces(parsed_data_list)

            # A span is stored only under a trace of its own project; the
            # request's other spans are stored as usual.
            parsed_data_list = _drop_spans_of_refused_traces(
                parsed_data_list, all_traces
            )
            if not parsed_data_list:
                return

            # Resolve deterministic end-user / session ids (id map drives the
            # column stamp; the CuratedEndUser/CuratedSession lists are the CH
            # dual-write payload).
            all_end_user_ids, ch_end_users = _resolve_end_user_ids(
                parsed_data_list, organization_id
            )

            all_session_ids, ch_sessions = _resolve_session_ids(parsed_data_list)

            all_prompt_versions = _fetch_prompt_versions(
                parsed_data_list, organization_id
            )

            # 3. Prepare final objects by linking related models
            (
                observation_spans_to_create,
                traces_to_update,
            ) = _prepare_observation_spans_and_trace_updates(
                parsed_data_list,
                all_traces,
                all_session_ids,
                all_end_user_ids,
                all_prompt_versions,
                organization_id,
            )

            # 4. Perform bulk database writes
            _bulk_insert_observation_spans(observation_spans_to_create)
            _bulk_update_traces(traces_to_update, all_traces)

            # The traces this batch wrote a span to. A trace another project
            # owns, or a deleted one, had its spans skipped above and is left
            # out of the mirror and the usage count.
            written_trace_ids = {
                str(span.trace_id) for span in observation_spans_to_create
            }

            # CH25: mirror this batch's traces into the CH `traces` table — the
            # app-level replacement for the removed PeerDB CDC path that fed
            # trace_dict (the source of every span's trace_name). One upsert
            # batch per ingest batch (not per span); post-commit + best-effort
            # so a CH hiccup never breaks PG ingestion.
            if written_trace_ids:
                from tracer.services.clickhouse.v2.trace_writer import (
                    mirror_traces_to_clickhouse,
                )

                _ch_trace_ids = sorted(written_trace_ids)
                transaction.on_commit(
                    lambda ids=_ch_trace_ids: mirror_traces_to_clickhouse(ids)
                )

            # CH25 (P3b flip): mirror this batch's curated EndUser / TraceSession
            # rows into CH `end_users` / `trace_sessions`, keyed by the DETERMINISTIC
            # ids stamped above. The PG get_or_create is GONE — `ch_end_users` /
            # `ch_sessions` are one-per-identity CuratedEndUser/CuratedSession lists
            # (the curated fields off the span), so this is one batched insert each;
            # post-commit + best-effort so a CH hiccup never breaks or slows ingestion.
            if ch_end_users or ch_sessions:
                from tracer.services.clickhouse.v2.curated_writer import (
                    mirror_curated_dimensions_to_clickhouse,
                )

                transaction.on_commit(
                    lambda eus=ch_end_users, ss=ch_sessions: (
                        mirror_curated_dimensions_to_clickhouse(eus, ss)
                    )
                )

            # 5. Admit PG-ingested roots without starting the retired scanner.
            _record_inline_omega_roots(observation_spans_to_create, organization_id)

        emit_span_ingestion_usage(
            organization_id=organization_id,
            num_traces=len(written_trace_ids),
            num_spans=len(observation_spans_to_create),
            payload_bytes=len(payload_bytes) if payload_bytes else 0,
            source="trace_span",
        )

    except PIIScrubError as exc:
        # Raised before the first write: the transaction rolled back, nothing is stored.
        if not getattr(exc, "retryable", True):
            # An unresolved project is refused, not retried. Drop the raw batch from
            # this frame first: error reports attach the variables of every frame.
            payload_bytes = request_data = otel_data_list = None
            raise
        _retry_unscrubbed_batch(
            payload_key,
            payload_bytes,
            [organization_id, user_id, workspace_id, payload_format],
            attempt=pii_scrub_attempt,
            error=str(exc),
        )
    except Exception as exc:
        logger.exception(
            f"Error processing spans in bulk: {exc}\n{traceback.format_exc()}"
        )
        raise

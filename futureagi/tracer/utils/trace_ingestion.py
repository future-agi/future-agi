import base64
import dataclasses
import json
import math
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.conf import settings
from django.db import (
    DatabaseError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    connection,
    models,
    transaction,
)
from django.utils import timezone

from model_hub.models.run_prompt import PromptVersion
from tfc.temporal import temporal_activity
from tfc.utils.payload_storage import payload_storage
from tracer.models.observation_span import ObservationSpan, Trace
from tracer.models.project import Project
from tracer.services.trace_investigation import record_trace_notifications
from tracer.services.trajectdb.deterministic_id import (
    deterministic_end_user_id,
    deterministic_trace_session_id,
)
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.writers.adapter import trace_key
from tracer.services.trajectdb.writers.deletes import tombstoned_traces
from tracer.services.trajectdb.writers.dimensions import (
    CuratedEndUser,
    CuratedSession,
    end_user_carries_hash,
    end_user_carries_metadata,
    store_dimensions_on_commit,
)
from tracer.services.trajectdb.writers.spans import (
    store_spans_on_commit,
    stored_spans,
)
from tracer.services.trajectdb.writers.traces import store_traces_on_commit
from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.create_otel_span import (
    admitted_otel_spans,
    contains_id_token,
    log_span_id_collision,
    scrub_converted_otel_spans,
    scrub_otel_span_fields,
)
from tracer.utils.nonfinite_floats import (
    sanitize_nonfinite_floats as _sanitize_nonfinite_floats,
)
from tracer.utils.otel import (
    SpanAttributes,
    bulk_convert_otel_spans_to_observation_spans,
)
from tracer.utils.parsers import deserialize_trace_payload
from tracer.utils.pii_scrubber import PIIScrubError, ScrubCache, scrub_pii_in_span_batch
from tracer.utils.pii_settings import get_pii_settings_for_projects
from tracer.utils.prompt_linking import (
    prompt_lookup_key,
    resolve_prompt_version_and_label,
)
from tracer.utils.semantic_conventions import AttributeAliases, get_attribute
from tracer.utils.skill_files_read import (
    DROPPED_COUNT_KEY,
    MAX_ENTRIES,
    ORDINAL_KEY,
    UNMANAGED_COUNT_KEY,
    reserved,
    sanitize_skill_files_read,
)
from tracer.utils.usage_emit import emit_span_ingestion_usage

logger = structlog.get_logger(__name__)

OTLP_STATUS_MAP = {
    "STATUS_CODE_UNSET": "UNSET",
    "STATUS_CODE_OK": "OK",
    "STATUS_CODE_ERROR": "ERROR",
}

OTLP_INT_STATUS_MAP = {
    0: "UNSET",
    1: "OK",
    2: "ERROR",
}


def _parse_otlp_status_code(code: Any) -> str:
    """Map an OTLP span status code (string or integer, never bool) to a label."""
    if isinstance(code, bool):
        return "UNSET"
    if isinstance(code, int):
        return OTLP_INT_STATUS_MAP.get(code, "UNSET")
    if isinstance(code, str):
        return OTLP_STATUS_MAP.get(code, "UNSET")
    return "UNSET"


# --- Helper Functions for Data Transformation ---


def _dict_items(value: Any) -> list[dict[str, Any]]:
    """Return dict elements of *value* when it is a list, otherwise empty."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _convert_attribute_items(
    items: list[dict[str, Any]],
    *,
    int_values: bool = False,
    double_values: bool = False,
    span: bool = False,
) -> dict[str, Any]:
    """Unless *span* is set, keys of the ``fi.skill.files_read`` namespace are
    left out (``_convert_attributes``)."""
    return {
        item["key"]: _attribute_value(item["value"], int_values, double_values)
        for item in items
        if isinstance(item.get("key"), str)
        and "value" in item
        and item["value"]
        and (span or not reserved(item["key"]))
    }


def _convert_attributes(
    attributes: Any,
    *,
    int_values: bool = False,
    double_values: bool = False,
    span: bool = False,
) -> dict[str, Any]:
    """Convert a list of OTLP key-value pairs to a Python dictionary.

    With *int_values*, an ``int_value`` comes back as an int: protobuf
    ``MessageToDict`` and OTLP/JSON give an int64 as a decimal string.
    With *double_values*, a ``double_value`` that is not finite comes back as
    a float: ``MessageToDict`` and OTLP/JSON give it as the text "NaN",
    "Infinity" or "-Infinity".
    Unless *span* is set, keys of the ``fi.skill.files_read`` namespace are
    left out; span attributes keep them for ``sanitize_skill_files_read``.
    """
    items = _dict_items(attributes)
    if not items:
        return {}
    return _convert_attribute_items(
        items, int_values=int_values, double_values=double_values, span=span
    )


_INT_VALUE_FIELDS = ("int_value", "intValue")
_DOUBLE_VALUE_FIELDS = ("double_value", "doubleValue")
# The JSON text of a double that is not finite (the proto3 JSON mapping).
_NONFINITE_DOUBLE_TEXT = ("NaN", "Infinity", "-Infinity")


def _attribute_value(
    value: Any,
    int_values: bool,
    double_values: bool = False,
) -> Any:
    """The value an OTLP ``AnyValue`` dict carries in its first field."""
    if not value:
        return None
    if not isinstance(value, dict):
        return value
    field = next(iter(value))
    raw = value[field]
    if field in ("kvlist_value", "kvlistValue"):
        if not isinstance(raw, dict):
            return raw
        return _convert_attributes(
            raw.get("values", []), int_values=int_values, double_values=double_values
        )
    if field in ("array_value", "arrayValue"):
        if not isinstance(raw, dict):
            return raw
        values = raw.get("values", [])
        if not isinstance(values, list):
            return values
        return [_attribute_value(item, int_values, double_values) for item in values]
    if (
        int_values
        and field in _INT_VALUE_FIELDS
        and isinstance(raw, str)
        and re.fullmatch(r"-?[0-9]{1,19}", raw)
    ):
        return int(raw)
    if (
        double_values
        and field in _DOUBLE_VALUE_FIELDS
        and raw in _NONFINITE_DOUBLE_TEXT
    ):
        return float(raw)
    return raw


def _file_read_int(value):
    if (
        isinstance(value, dict)
        and len(value) == 1
        and next(iter(value)) in _INT_VALUE_FIELDS
    ):
        return _attribute_value(value, int_values=True)
    return None


# The attributes that carry a tool call's arguments, which ``_tool_arguments``
# reads.
_TOOL_ARGUMENT_KEYS = frozenset(
    {"gen_ai.tool.call.arguments", "langfuse.observation.input"}
)


def _tool_arguments(value: Any) -> Any:
    """Unwrap a wire KeyValueList, not a JSON object that happens to hold values."""
    if not value:
        return None
    if not isinstance(value, dict):
        return value
    field = next(iter(value))
    if field not in {"kvlist_value", "kvlistValue"}:
        return _attribute_value(value, False, True)
    raw = value[field]
    entries = raw.get("values", []) if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return None
    arguments: dict[str, Any] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
            return None
        if reserved(entry["key"]):
            # File-read evidence belongs on the span itself. Nested here it is
            # dropped, as ``_convert_attributes`` drops it below the span.
            continue
        child = entry.get("value", {})
        if not isinstance(child, dict):
            return None
        if not child:
            arguments[entry["key"]] = None
        elif next(iter(child)) in {"bytes_value", "bytesValue"}:
            # Preserve the type: base64 in protobuf JSON is not a tool string.
            arguments[entry["key"]] = child
        else:
            arguments[entry["key"]] = _attribute_value(child, True, True)
    return arguments


# The span attributes a session id or an end user's ids are read from: the
# aliases of ``AttributeAliases``, the Langfuse names its adapter copies to
# ``session.id`` and ``user.id``, and the user id hash.
_IDENTIFIER_KEYS = frozenset(
    (
        *AttributeAliases.SESSION_ID,
        *AttributeAliases.USER_ID,
        "langfuse.session.id",
        "langfuse.user.id",
        SpanAttributes.USER_ID_HASH,
    )
)


def _nonfinite_double_text(value: Any) -> str | None:
    """Canonical OTLP text ("NaN", "Infinity" or "-Infinity") for a double that
    is not finite, whether given as proto3 JSON text or decoded as a float."""
    if isinstance(value, str) and value in _NONFINITE_DOUBLE_TEXT:
        return value
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    return None


def _identifier_nonfinite_text(key: Any, value: Any) -> str | None:
    """Canonical non-finite text when *value*, sent under *key*, carries a
    non-finite double or bare non-finite float in an identifier field
    (``_IDENTIFIER_KEYS``)."""
    if key not in _IDENTIFIER_KEYS or not value:
        return None
    if not isinstance(value, dict):
        return _nonfinite_double_text(value)
    field = next(iter(value))
    raw = value[field]
    if field in _DOUBLE_VALUE_FIELDS or _is_nonfinite_float(raw):
        return _nonfinite_double_text(raw)
    return None


def _convert_span_attributes(attributes: Any) -> dict[str, Any]:
    """Convert span attributes, keeping an int ``session.id`` of 0 as an int.

    OTLP JSON (and ``MessageToDict``) carries int64 values as strings, so an
    int ``session.id`` of 0 would reach the converted dict as ``"0"``, which
    is a real session id. The shared no-session rule
    (``tracer.utils.otel.is_no_session``) treats the number 0 as no session,
    as the collector does for an int attribute, so the int 0 is put back.

    A double that is not finite is carried as the text "NaN", "Infinity" or
    "-Infinity", which ``parse_nested_json`` keeps as text, as it does for a
    string attribute with that text. Such a double comes back as a float, so
    every stored copy has null for it (``_sanitize_nonfinite_floats``), while
    a string attribute keeps its text. An identifier field (a session id, a
    user id or its hash, ``_IDENTIFIER_KEYS``) keeps the canonical text
    ("NaN", "Infinity" or "-Infinity"): the session or end user is named and
    keyed by it, and a float NaN is not equal to itself, so redaction would
    read it as changed. Tool argument maps (``_TOOL_ARGUMENT_KEYS``) expose
    their named entries. Every other value keeps the form
    ``_convert_attributes`` gives it.

    File evidence also preserves its OTLP integer type (including array items),
    and the result keeps only the bounded ordinals and counts of the
    ``fi.skill.files_read`` namespace (``sanitize_skill_files_read``). As for
    every other key, the last usable entry of a repeated file evidence key
    wins; an invalid last entry drops the key rather than reviving an earlier
    one.
    """
    items = _dict_items(attributes)
    converted = _convert_attribute_items(items, double_values=True, span=True)
    for item in items:
        key, value = item.get("key"), item.get("value")
        if not value:
            continue
        if key == ORDINAL_KEY:
            array = (
                value.get("arrayValue", value.get("array_value"))
                if isinstance(value, dict)
                else None
            )
            values = array.get("values", []) if isinstance(array, dict) else None
            converted[key] = (
                [_file_read_int(v) for v in values]
                if isinstance(values, list) and len(values) <= MAX_ENTRIES
                else None
            )
        elif key in (UNMANAGED_COUNT_KEY, DROPPED_COUNT_KEY):
            converted[key] = _file_read_int(value)
    # The dict comprehension keeps the last usable entry for a repeated key.
    seen: set[str] = set()
    for item in reversed(items):
        key = item.get("key")
        if (
            not isinstance(key, str)
            or not item.get("value")
            or key not in _IDENTIFIER_KEYS
            or key in seen
        ):
            continue
        seen.add(key)
        value = item["value"]
        nonfinite_text = _identifier_nonfinite_text(key, value)
        if nonfinite_text is not None:
            converted[key] = nonfinite_text
            continue
        if not isinstance(value, dict):
            continue
        type_key = next(iter(value))
        if key == SpanAttributes.SESSION_ID and type_key in _INT_VALUE_FIELDS:
            try:
                is_zero = int(value[type_key]) == 0
            except (TypeError, ValueError):
                is_zero = False
            if is_zero:
                converted[SpanAttributes.SESSION_ID] = 0
    # The last usable entry of a tool argument attribute wins, as above.
    for item in items:
        key = item.get("key")
        if isinstance(key, str) and key in _TOOL_ARGUMENT_KEYS and item.get("value"):
            converted[key] = _tool_arguments(item["value"])
    return sanitize_skill_files_read(converted)


def _format_id(id_str: str) -> str:
    """Convert a base64 encoded ID to its hex representation."""
    if not id_str:
        return None
    return base64.b64decode(id_str).hex()


def _is_hex(s: str) -> bool:
    """Check if a string is a valid hex string."""
    return re.fullmatch(r"^[0-9a-fA-F]+$", s or "") is not None


def _format_if_needed(raw: Any) -> str | None:
    """Format an ID to hex if it's not already in that format."""
    if not raw or not isinstance(raw, str):
        return None
    return raw if _is_hex(raw) else _format_id(raw)


def _format_span_id(raw: Any) -> str | None:
    # A reserved literal is not base64. Preserve it for per-span admission
    # after project resolution instead of decoding it or failing the batch.
    if isinstance(raw, str) and contains_id_token(raw):
        return raw
    return _format_if_needed(raw)


# --- Helper Functions for Database Interaction ---


def _is_nonfinite_float(value: Any) -> bool:
    """Whether *value* is a float that is not finite (NaN or +-Infinity)."""
    return isinstance(value, float) and not math.isfinite(value)


def _json_null() -> models.Value:
    """JSON null, for an ORM write. The ORM stores a JSON field set to None as
    SQL NULL, while COPY (``_serialize_json_field_value``) stores a float that
    is not finite as JSON null."""
    return models.Value(None, output_field=models.JSONField())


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


def _serialize_json_field_value(
    val: Any,
    *,
    parse_json_str: bool = True,
) -> str | None:
    """
    Serialize a value for PostgreSQL JSONField in COPY operations.

    Args:
        val: The value to serialize
        parse_json_str: When True, a string that parses as JSON is emitted as
            that JSON value (with non-finite floats scrubbed to null). When
            False (used for top-level IO ``JSONField`` columns), a Python
            ``str`` is always encoded as a JSON string, matching Django's ORM.

    Returns:
        JSON string representation or None
    """
    if val is None:
        return None

    if isinstance(val, str):
        if not parse_json_str:
            return json.dumps(val.replace("\x00", ""), allow_nan=False)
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


# Top-level IO JSONField columns where a Python ``str`` must be encoded as a
# JSON string (matching Django's ORM and ``Trace.bulk_update``) rather than
# re-parsed as JSON.
_LITERAL_JSON_STRING_FIELDS = frozenset({"input", "output"})


def _bulk_create_with_copy(model: type[models.Model], objects: Sequence[models.Model]):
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
                    parse_str = field.attname not in _LITERAL_JSON_STRING_FIELDS
                    val = _serialize_json_field_value(val, parse_json_str=parse_str)
                elif isinstance(val, str):
                    # text/varchar columns cannot store NUL either; COPY writes
                    # the raw byte stream, so strip \x00 off plain strings too.
                    val = val.replace("\x00", "")
                elif isinstance(val, float):
                    # Any other column gets null for a float that is not
                    # finite, as a JSON field does.
                    val = _sanitize_nonfinite_floats(val)

                row.append(val)
            values_list.append(tuple(row))

        copy_sql = f"COPY {model._meta.db_table} ({', '.join(columns)}) FROM STDIN"
        with cursor.copy(copy_sql) as copy:
            for row in values_list:
                copy.write_row(row)


def _clear_nonfinite_floats(
    objects: Sequence[models.Model],
) -> list[tuple[models.Model, str]]:
    """Set each float that is not finite in the fields of *objects* to None.

    Run before an ORM write, so it stores null there as
    ``_bulk_create_with_copy`` does. The ORM writes a JSON field with
    ``json.dumps``, whose bare ``NaN``/``Infinity`` tokens PostgreSQL's
    json/jsonb type rejects.

    Returns each object and attname of a JSON field whose whole value was such
    a float. COPY stores JSON null there, so the ORM write gives those fields
    ``_json_null()``.
    """
    json_nulls = []
    for obj in objects:
        for field in obj._meta.concrete_fields:
            value = getattr(obj, field.attname)
            if isinstance(field, models.JSONField) and _is_nonfinite_float(value):
                json_nulls.append((obj, field.attname))
            setattr(obj, field.attname, _sanitize_nonfinite_floats(value))
    return json_nulls


def _traces_by_id(trace_ids) -> dict[uuid.UUID, Trace]:
    """The Trace rows with these ids, read from the primary.

    Rows are keyed by id alone, whichever project owns them, and soft-deleted
    rows are included: a deleted row still holds its id, so the batch must not
    create it again. A caller must check ``project_id`` and ``deleted`` before
    it attaches a span to a row or edits one.
    """
    return {
        t.id: t for t in Trace.all_objects.using("default").filter(id__in=trace_ids)
    }


def _fetch_or_create_traces(
    parsed_data_list: list[dict[str, Any]],
) -> dict[uuid.UUID, Trace]:
    """
    Fetches existing traces or creates new ones for the given spans,
    returning a dictionary of all relevant traces.

    A trace id is unique across projects, so a returned row may belong to a
    project other than the one a span resolved to, or be soft-deleted. Such a
    row is returned (so it is not created again) and must not be used for that
    span: ``_eligible_trace_spans`` skips the span.
    """
    trace_ids: set[uuid.UUID] = set()
    for d in parsed_data_list:
        trace_id_str = d.get("trace")
        if not trace_id_str:
            continue
        try:
            trace_ids.add(uuid.UUID(trace_id_str))
        except (ValueError, TypeError):
            continue
    if not trace_ids:
        return {}

    # Primary: an earlier export batch of the same trace creates it moments
    # before this one, and a replica that has not applied it would make this
    # batch COPY it again.
    existing_traces = _traces_by_id(trace_ids)

    unique_new_traces = {}
    for d in parsed_data_list:
        trace_id_str = d.get("trace")
        if not trace_id_str:
            continue
        try:
            trace_id = uuid.UUID(trace_id_str)
            if trace_id not in existing_traces and trace_id not in unique_new_traces:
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

    return existing_traces


def _resolve_session_ids(
    parsed_data_list: list[dict[str, Any]],
) -> tuple[dict[tuple, "uuid.UUID"], list[CuratedSession]]:
    """Compute the DETERMINISTIC ``trace_session_id`` for each session in the batch
    (CH-derived-dimensions P3b flip — NO PG ``TraceSession`` create).

    Returns ``({(session_name, project_id): trace_session_id}, [CuratedSession])``:
    the id map drives the ``trace.session_id`` column stamp (``db_constraint=False``
    so no PG row is needed), and the ``CuratedSession`` list is what goes to
    ``curated_trace_sessions`` (keyed by the same deterministic id).
    """
    session_id_map: dict[tuple, uuid.UUID] = {}
    curated: list[CuratedSession] = []
    curated_index: dict[tuple, int] = {}

    for d in parsed_data_list:
        session_name = d.get("session_name")
        project = d.get("project")
        if not (session_name and project):
            continue
        key = (session_name, project.id)
        span_start = (d.get("observation_span") or {}).get("start_time")
        if key in session_id_map:
            index = curated_index[key]
            prev_seen = curated[index].first_seen
            if span_start is not None and (prev_seen is None or span_start < prev_seen):
                curated[index] = dataclasses.replace(
                    curated[index], first_seen=span_start
                )
            continue
        ts_id = deterministic_trace_session_id(project.id, session_name)
        session_id_map[key] = ts_id
        curated_index[key] = len(curated)
        curated.append(
            CuratedSession(
                project_id=project.id,
                trace_session_id=ts_id,
                external_session_id=session_name,
                first_seen=span_start,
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
    list is what goes to ``curated_end_users`` (keyed by the same id).

    ``user_id_type`` MUST be the SAME normalized value fed to
    ``deterministic_end_user_id`` (§11.1a: None → '' sentinel) so the curated row's
    key matches its id and the read-side remap.

    A float that is not finite in the user id hash or the metadata is None in
    the curated row (``_sanitize_nonfinite_floats``), as in the stored span. A
    hash sent as such a double keeps its text (``_IDENTIFIER_KEYS``).
    """
    end_user_id_map: dict[tuple, uuid.UUID] = {}
    curated: list[CuratedEndUser] = []
    curated_index: dict[tuple, int] = {}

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
        user_id_hash = _sanitize_nonfinite_floats(end_user.get("user_id_hash"))
        metadata = _sanitize_nonfinite_floats(end_user.get("metadata", {}))
        span_start = (d.get("observation_span") or {}).get("start_time")
        if key in end_user_id_map:
            # One row per user: a later span's hash / metadata replace the
            # earlier ones only when it carries them; first_seen keeps earliest.
            index = curated_index[key]
            changes: dict[str, Any] = {}
            if end_user_carries_hash(user_id_hash):
                changes["user_id_hash"] = user_id_hash
            if end_user_carries_metadata(metadata):
                changes["metadata"] = metadata
            prev_seen = curated[index].first_seen
            if span_start is not None and (prev_seen is None or span_start < prev_seen):
                changes["first_seen"] = span_start
            if changes:
                curated[index] = dataclasses.replace(curated[index], **changes)
            continue
        eu_id = deterministic_end_user_id(
            project.id,
            organization_id,
            end_user["user_id"],
            user_id_type,
        )
        end_user_id_map[key] = eu_id
        curated_index[key] = len(curated)
        curated.append(
            CuratedEndUser(
                project_id=project.id,
                end_user_id=eu_id,
                organization_id=organization_id,
                user_id=str(end_user["user_id"]),
                user_id_type=user_id_type,
                user_id_hash=user_id_hash,
                metadata=metadata,
                first_seen=span_start,
            )
        )

    return end_user_id_map, curated


def _fetch_prompt_versions(
    parsed_data_list: list[dict[str, Any]], organization_id: str
) -> dict[tuple, dict]:
    """Fetches all required prompt versions."""
    prompt_versions_cache: dict[
        tuple[str, str, str, str, str], dict[str, str | None]
    ] = {}
    seen_keys: set[tuple[str, str, str, str, str]] = set()
    for d in parsed_data_list:
        prompt_details = d.get("prompt_details")
        span_details = d.get("observation_span", {})
        span_type = span_details.get("observation_type", None)

        if prompt_details is not None and span_type == "llm":
            project = d.get("project")
            workspace = getattr(project, "workspace", None)
            key = prompt_lookup_key(
                organization_id,
                prompt_details,
                getattr(project, "workspace_id", None),
            )
            if key is None or key in seen_keys:
                continue
            seen_keys.add(key)
            prompt_version, req_label = resolve_prompt_version_and_label(
                organization_id,
                prompt_template_name=prompt_details.get("prompt_template_name"),
                prompt_template_version=prompt_details.get("prompt_template_version"),
                prompt_template_label=prompt_details.get("prompt_template_label"),
                workspace=workspace,
            )
            if prompt_version is not None:
                prompt_versions_cache[key] = {
                    "prompt_version_id": str(prompt_version.id),
                    "prompt_label_id": (
                        str(req_label.id) if req_label is not None else None
                    ),
                }

    return prompt_versions_cache


# --- Core Logic for Span Ingestion Pipeline ---


def _finite_or_zero(value: Any) -> Any:
    """Return 0 when *value* is a non-finite float, otherwise *value*."""
    return 0 if _is_nonfinite_float(value) else value


def _safe_unix_nano(value: Any) -> int:
    """Unix nanosecond timestamp as int, or 0 when missing or non-finite."""
    if value is None or isinstance(value, bool) or _is_nonfinite_float(value):
        return 0
    return int(value)


def _parse_span_event(event: dict[str, Any]) -> dict[str, Any]:
    event_name = event.get("name")
    event_time = _safe_unix_nano(event.get("time_unix_nano"))
    dropped = _finite_or_zero(event.get("dropped_attributes_count", 0))
    timestamp = (
        datetime.fromtimestamp(event_time / 1e9, tz=UTC).isoformat()
        if event_time
        else None
    )
    return {
        "name": None if _is_nonfinite_float(event_name) else event_name,
        "dropped_attributes_count": dropped,
        # int_value as int: the PII scrub guards ids and epochs.
        # A bytes_value is kept as its base64 string.
        "attributes": _convert_attributes(event.get("attributes"), int_values=True),
        "timestamp": timestamp,
    }


def _parse_otel_request(request_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Parses a dict from an OTLP request and extracts a flat list of span data."""
    otel_data_list = []

    for resource_span in _dict_items(request_data.get("resource_spans", [])):
        raw_resource = resource_span.get("resource")
        resource_dict = raw_resource if isinstance(raw_resource, dict) else {}
        resource_attributes = _convert_attributes(resource_dict.get("attributes", []))
        for scope_span in _dict_items(resource_span.get("scope_spans", [])):
            raw_scope = scope_span.get("scope")
            scope = raw_scope if isinstance(raw_scope, dict) else {}
            for span in _dict_items(scope_span.get("spans", [])):
                raw_start = span.get("start_time_unix_nano", 0)
                raw_end = span.get("end_time_unix_nano", 0)
                start_time_unix_nano = _safe_unix_nano(raw_start)
                end_time_unix_nano = _safe_unix_nano(raw_end)
                raw_name = span.get("name")
                span_name = "" if _is_nonfinite_float(raw_name) else raw_name
                raw_status = span.get("status")
                status_dict = raw_status if isinstance(raw_status, dict) else {}
                raw_code = status_dict.get("code")
                span_status = _parse_otlp_status_code(raw_code)
                dropped_events = _finite_or_zero(span.get("dropped_events_count", 0))
                dropped_links = _finite_or_zero(span.get("dropped_links_count", 0))
                span_data = {
                    "resource": {"attributes": resource_attributes},
                    "scope": scope,
                    "trace_id": _format_if_needed(span.get("trace_id")),
                    "span_id": _format_span_id(span.get("span_id")),
                    "name": span_name,
                    "start_time": start_time_unix_nano,
                    "end_time": end_time_unix_nano,
                    "attributes": _convert_span_attributes(span.get("attributes")),
                    "events": [
                        _parse_span_event(event)
                        for event in _dict_items(span.get("events", []))
                    ],
                    "links": [
                        {
                            "trace_id": _format_if_needed(link.get("trace_id")),
                            "span_id": _format_span_id(link.get("span_id")),
                            "attributes": _convert_attributes(link.get("attributes")),
                            "dropped_attributes_count": _finite_or_zero(
                                link.get("dropped_attributes_count", 0)
                            ),
                        }
                        for link in _dict_items(span.get("links", []))
                    ],
                    "dropped_events_count": dropped_events,
                    "dropped_links_count": dropped_links,
                    "status": span_status,
                    "status_message": status_dict.get("message"),
                    "parent_id": _format_span_id(span.get("parent_span_id")),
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
    ``db_constraint=False``, so the bare id needs no PG row; the TrajectDB span
    carries it.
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
        key = prompt_lookup_key(
            organization_id,
            prompt_details,
            getattr(parsed_data.get("project"), "workspace_id", None),
        )
        if key is not None:
            matched = all_prompt_versions.get(key)
            if matched:
                observation_span_data["prompt_version_id"] = matched[
                    "prompt_version_id"
                ]
                if matched.get("prompt_label_id") is not None:
                    observation_span_data["prompt_label_id"] = matched[
                        "prompt_label_id"
                    ]
            else:
                logger.warning(
                    f"Prompt version not found for key: {key}. Skipping link."
                )


def _normalize_trace_tags(raw_tags: Any) -> list[str]:
    """Normalize SDK ``tag.tags`` values into an ordered, deduplicated string list."""
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        stripped = raw_tags.strip()
        if not stripped:
            return []
        try:
            decoded = json.loads(stripped)
        except (TypeError, ValueError):
            if stripped.startswith(("{", "[")) or stripped == "null":
                return []
            return [stripped]
        if isinstance(decoded, list):
            raw_tags = decoded
        elif isinstance(decoded, str) and decoded:
            return [decoded]
        else:
            return []
    if not isinstance(raw_tags, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        if item is None:
            continue
        text = item if isinstance(item, str) else json.dumps(item)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _merge_trace_tags(existing: Any, incoming: Any) -> list[Any]:
    """Merge existing and incoming trace tags preserving order without duplicates.

    An existing ``{"name", "color"}`` object, a tag saved with its colour, is
    kept as it is and counts as its name.
    """
    merged: list[Any] = []
    seen: set[str] = set()
    items = existing if isinstance(existing, list) else _normalize_trace_tags(existing)
    for item in items:
        named: list[tuple[str, Any]]
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            named = [(item["name"], item)]
        else:
            named = [(tag, tag) for tag in _normalize_trace_tags([item])]
        for name, tag in named:
            if name not in seen:
                seen.add(name)
                merged.append(tag)
    for tag in _normalize_trace_tags(incoming):
        if tag not in seen:
            seen.add(tag)
            merged.append(tag)
    return merged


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
            traces_to_update[trace_id_str]["input"] = _strip_null_chars(
                observation_span_data["input"]
            )
        if observation_span_data.get("output"):
            traces_to_update[trace_id_str]["output"] = _strip_null_chars(
                observation_span_data["output"]
            )

    if parsed_data.get("session_name"):
        session_name = parsed_data["session_name"]
        project_id = parsed_data["project"].id
        session_key = (session_name, project_id)
        if session_key in all_session_ids:
            traces_to_update[trace_id_str]["session_id"] = all_session_ids[session_key]

    span_tags = _normalize_trace_tags(observation_span_data.get("tags"))
    if span_tags:
        traces_to_update[trace_id_str]["tags"] = _merge_trace_tags(
            traces_to_update[trace_id_str].get("tags"), span_tags
        )


# How long a request or a batch waits to hear which of its traces were deleted.
_DELETED_TRACES_TIMEOUT_MS = 5_000


def deleted_traces_among(
    identities: Iterable[tuple[Any, Any]],
) -> set[tuple[str, str]]:
    """Those of the ``(project id, trace id)`` pairs that were deleted in
    TrajectDB, as ``(project id, dashed trace id)``. A trace the collector
    stored has no Postgres row, so ``Trace.deleted`` says nothing about it.

    For a caller about to write Postgres rows. When TrajectDB cannot answer the
    set is empty: ``writers.spans.store_spans`` asks again after the commit, and
    stores no span until it is told.
    """
    try:
        return tombstoned_traces(identities, timeout_ms=_DELETED_TRACES_TIMEOUT_MS)
    except TrajectDbError as exc:
        logger.warning(
            "trace_ingestion_deleted_traces_unread", error_type=type(exc).__name__
        )
        return set()


def _without_deleted_traces(
    parsed_data_list: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The batch without the late spans of deleted traces. Before any trace row
    is made, or the batch would leave a new, empty trace in Postgres."""

    def identity(parsed_data: dict[str, Any]) -> tuple[str, str]:
        return str(parsed_data["project"].id), trace_key(parsed_data.get("trace"))

    gone = deleted_traces_among(map(identity, parsed_data_list))
    if not gone:
        return parsed_data_list
    kept = [data for data in parsed_data_list if identity(data) not in gone]
    # Counts only, as in ``_eligible_trace_spans``.
    logger.warning(
        "trace_ingestion_deleted_trace_spans_skipped",
        skipped_spans=len(parsed_data_list) - len(kept),
        skipped_traces=len(gone),
    )
    return kept


def _eligible_trace_spans(parsed_data_list, all_traces):
    """Only live, project-owned traces participate in span id admission."""
    eligible = []
    missing_id_spans = 0
    refused_spans = 0
    refused_traces: set[uuid.UUID] = set()
    deleted_spans = 0
    deleted_traces: set[uuid.UUID] = set()

    for parsed_data in parsed_data_list:
        trace_id_str = parsed_data.get("trace")
        span_id = parsed_data.get("observation_span", {}).get("id")
        if not trace_id_str or not span_id:
            missing_id_spans += 1
            continue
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

        eligible.append(parsed_data)

    if missing_id_spans:
        # Counts only: never log raw span payloads or ids.
        logger.warning(
            "trace_ingestion_missing_id_spans_skipped",
            skipped_spans=missing_id_spans,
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

    return eligible


def _prepare_observation_spans_and_trace_updates(
    parsed_data_list: list[dict[str, Any]],
    all_traces: dict[uuid.UUID, Trace],
    all_session_ids: dict[tuple, uuid.UUID],
    all_end_user_ids: dict[tuple, uuid.UUID],
    all_prompt_versions: dict[tuple, PromptVersion],
    organization_id: str,
):
    """Link admitted spans and stage their trace updates."""
    spans_to_create = []
    traces_to_update = defaultdict(dict)
    for parsed in parsed_data_list:
        row = parsed["observation_span"]
        row["trace"] = all_traces[uuid.UUID(parsed["trace"])]
        row.pop("trace_id", None)
        _link_end_user(row, parsed, all_end_user_ids, organization_id)
        _link_prompt_version(row, parsed, all_prompt_versions, organization_id)
        spans_to_create.append(ObservationSpan(**row))
        _prepare_trace_update_data(traces_to_update, parsed, row, all_session_ids)
    return spans_to_create, traces_to_update


def _database_error_codes(exc: BaseException) -> dict[str, str | None]:
    """The error's class, SQLSTATE and the column or constraint it names.

    The server's message and context quote the failing value (span input,
    output or attributes), so neither the message nor the exception is logged.
    """
    source = exc if getattr(exc, "diag", None) is not None else exc.__cause__
    diag = getattr(source, "diag", None)
    return {
        "error": type(exc).__name__,
        "sqlstate": getattr(source, "sqlstate", None),
        "column": getattr(diag, "column_name", None),
        "constraint": getattr(diag, "constraint_name", None),
    }


def _insert_spans_with_row_isolation(
    spans_to_create: list[ObservationSpan],
    original_exc: BaseException,
) -> int:
    """Insert spans after a batch failure, dropping only the unwritable rows.

    COPY is all-or-nothing, so one bad row would otherwise drop the whole
    batch. The batch is bisected: a chunk that inserts cleanly is kept, a chunk
    that fails is split and retried, down to the individual bad rows.

    * Every attempt runs in its own savepoint so a failed statement does not
      abort the caller's transaction.
    * Only database errors are isolated. Connection-level failures and
      non-database exceptions propagate unchanged with their traceback.
    * Each dropped row is logged by its id and its error's codes, never its
      values.
    * If no row could be written, ``original_exc`` is re-raised.

    Returns the number of spans persisted.
    """
    from psycopg import Error as PgError
    from psycopg import InterfaceError as PgInterfaceError
    from psycopg import OperationalError as PgOperationalError
    from psycopg.errors import UniqueViolation as PgUniqueViolation

    systemic = (
        OperationalError,
        InterfaceError,
        PgOperationalError,
        PgInterfaceError,
    )
    dropped: list[tuple[ObservationSpan, BaseException]] = []

    def _insert_chunk(chunk: list[ObservationSpan]) -> int:
        try:
            with transaction.atomic():
                _bulk_create_with_copy(ObservationSpan, chunk)
            return len(chunk)
        except systemic:
            raise
        except (DatabaseError, PgError) as e:
            if len(chunk) > 1:
                mid = len(chunk) // 2
                return _insert_chunk(chunk[:mid]) + _insert_chunk(chunk[mid:])
            if isinstance(
                e, (IntegrityError, PgUniqueViolation)
            ) and _is_pk_unique_violation(e, "tracer_observation_span"):
                # Already stored: nothing to write for this row.
                return 1
            dropped.append((chunk[0], e))
            return 0

    inserted = _insert_chunk(spans_to_create)

    if dropped and inserted == 0:
        raise original_exc

    for span, exc in dropped:
        logger.error(
            "observation_span_dropped_unwritable_row",
            span_id=str(span.id),
            **_database_error_codes(exc),
        )
    if dropped:
        logger.error(
            "observation_span_batch_partially_dropped",
            dropped_count=len(dropped),
            inserted_count=inserted,
            batch_size=len(spans_to_create),
        )
    return inserted


def _try_copy_observation_spans(spans_to_create: list[ObservationSpan]) -> bool:
    """Copy the group in a savepoint. Only a span primary-key clash returns False.

    Any other database failure propagates, so each caller decides how to
    recover from it.
    """
    if not spans_to_create:
        return True

    # COPY does not set the ORM's automatic timestamp fields.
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
        return False
    return True


def _bulk_insert_observation_spans(spans_to_create: list[ObservationSpan]):
    """Ordinary span ids keep their existing repeat-delivery behaviour.

    Fast path: PostgreSQL COPY (all-or-nothing). On a span primary-key clash
    (e.g. a client double-submitting an OTLP batch) the rows are re-inserted
    with bulk_create(ignore_conflicts=True), which skips only the duplicates.

    Any other database failure falls back to a row-isolating insert so one
    unwritable span does not drop the rest of the batch. Non-database
    exceptions propagate unchanged.
    """
    from psycopg import Error as PgError

    try:
        if _try_copy_observation_spans(spans_to_create):
            return
    except (DatabaseError, PgError) as e:
        _insert_spans_with_row_isolation(spans_to_create, e)
        return
    logger.warning(
        "observation_span_copy_pk_violation_falling_back",
        batch_size=len(spans_to_create),
    )
    json_nulls = _clear_nonfinite_floats(spans_to_create)
    # The insert stores JSON null where COPY does; the spans keep None after it.
    for span, attname in json_nulls:
        setattr(span, attname, _json_null())
    try:
        with transaction.atomic():
            ObservationSpan.objects.bulk_create(
                spans_to_create,
                ignore_conflicts=True,
                batch_size=500,
            )
    except (DatabaseError, PgError) as e2:
        # Duplicates plus an unwritable row: ON CONFLICT cannot rescue it.
        # Row isolation writes with COPY, which stores None as SQL NULL but a
        # float that is not finite as JSON null, so give those fields one.
        for span, attname in json_nulls:
            setattr(span, attname, math.nan)
        _insert_spans_with_row_isolation(spans_to_create, e2)
    finally:
        for span, attname in json_nulls:
            setattr(span, attname, None)


def _is_keyed_resend(span: ObservationSpan) -> bool:
    """Whether *span* repeats an already-stored keyed span of the same trace."""
    if not settings.ID_TOKEN_SECRET:
        return False
    return (
        models.QuerySet(model=ObservationSpan, using="default")
        .filter(pk=span.pk, project_id=span.project_id, trace_id=span.trace_id)
        .exists()
    )


def _insert_admitted_spans(spans, parsed) -> set[int]:
    """Return indices omitted from inserts, trace updates and usage counts."""
    omitted = set()
    ordinary = []
    changed = {}
    for i, (span, data) in enumerate(zip(spans, parsed, strict=True)):
        if not data["changed_pk"]:
            ordinary.append(span)
        elif span.pk in changed:
            # Admission already excluded distinct sent ids with the same stored id.
            omitted.add(i)
        else:
            changed[span.pk] = (i, span)

    # Normally one COPY. Split only a group that actually hit the span PK,
    # so unrelated spans still use COPY and only conflicting rows are counted.
    pending = [list(changed.values())] if changed else []
    while pending:
        group = pending.pop()
        if _try_copy_observation_spans([span for _, span in group]):
            continue
        if len(group) == 1:
            i, span = group[0]
            if not _is_keyed_resend(span):
                log_span_id_collision(span.project_id)
            omitted.add(i)
        else:
            mid = len(group) // 2
            pending.extend((group[mid:], group[:mid]))
    _bulk_insert_observation_spans(ordinary)
    return omitted


def _coerce_uuid(value: Any) -> uuid.UUID | None:
    """Return *value* as a UUID, or None when it is not a valid UUID."""
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            return None
    return None


def _bulk_update_traces(
    traces_to_update: dict[str, dict[str, Any]],
    all_traces: dict[uuid.UUID, Trace],
    project_id: uuid.UUID | str,
) -> None:
    """Bulk updates trace fields like input, output, and session for one project.

    ``session`` is staged under its ATTNAME ``session_id`` (a bare deterministic
    UUID; see ``_prepare_trace_update_data``). ``setattr`` uses that attname, but
    ``bulk_update``'s ``update_fields`` needs the FIELD NAME — so map
    ``session_id`` → ``session`` for the update-field set.

    ``traces_to_update`` is expected to hold only live traces of ``project_id``:
    ``_eligible_trace_spans`` removes spans targeting another project or a
    soft-deleted trace earlier in the pipeline. As defence in depth, this helper
    also checks each trace's ``project_id`` before mutating it and restricts the
    database updates to ``project_id``, leaving any trace owned by another
    project unchanged.

    A float that is not finite in a staged value is written as null
    (``_sanitize_nonfinite_floats``), as COPY writes it in the span's row. A
    staged value that is such a float as a whole is JSON null, as COPY stores
    it: ``bulk_update`` is given None there, and those fields are then set to
    ``_json_null()``.
    """
    target_project_id = _coerce_uuid(project_id)
    if target_project_id is None:
        return

    # attname (used for setattr) → model field name (used by bulk_update).
    _UPDATE_FIELD_NAMES = {"session_id": "session"}
    traces_to_bulk_update: list[Trace] = []
    update_fields: set[str] = set()
    # By field: the traces whose staged value is a float that is not finite.
    json_null_ids: dict[str, list[uuid.UUID]] = defaultdict(list)
    skipped_foreign = 0

    for trace_id_str, updates in traces_to_update.items():
        if not updates:
            continue
        try:
            trace_id = uuid.UUID(trace_id_str)
            trace = all_traces.get(trace_id)
            if not trace:
                continue
            if _coerce_uuid(trace.project_id) != target_project_id:
                skipped_foreign += 1
                continue
            if trace.deleted:
                continue
            for field, value in updates.items():
                if _is_nonfinite_float(value) and isinstance(
                    Trace._meta.get_field(_UPDATE_FIELD_NAMES.get(field, field)),
                    models.JSONField,
                ):
                    json_null_ids[field].append(trace_id)
                if field == "tags":
                    value = _merge_trace_tags(getattr(trace, "tags", None), value)
                setattr(trace, field, _sanitize_nonfinite_floats(value))
                update_fields.add(_UPDATE_FIELD_NAMES.get(field, field))
            traces_to_bulk_update.append(trace)
        except (ValueError, TypeError):
            continue

    if skipped_foreign:
        # Counts only: the ids and contents belong to another project.
        logger.warning(
            "trace_bulk_update_foreign_project_skipped",
            skipped_traces=skipped_foreign,
        )

    scoped_traces = Trace.objects.filter(project_id=target_project_id)
    if traces_to_bulk_update and update_fields:
        scoped_traces.bulk_update(traces_to_bulk_update, list(update_fields))
    for field, trace_ids in json_null_ids.items():
        scoped_traces.filter(pk__in=trace_ids).update(**{field: _json_null()})


def _bulk_update_traces_for_parsed_spans(
    parsed_data_list: list[dict[str, Any]],
    traces_to_update: dict[str, dict[str, Any]],
    all_traces: dict[uuid.UUID, Trace],
    all_session_ids: dict[tuple[Any, ...], uuid.UUID],
) -> None:
    """Apply staged trace updates scoped to each span's resolved project."""
    if not traces_to_update:
        return
    project_ids: set[uuid.UUID] = set()
    for data in parsed_data_list:
        project = data.get("project")
        project_id = _coerce_uuid(getattr(project, "id", None))
        if project_id is not None:
            project_ids.add(project_id)
    if len(project_ids) == 1:
        _bulk_update_traces(traces_to_update, all_traces, next(iter(project_ids)))
        return
    updates_by_project: dict[uuid.UUID, dict[str, dict[str, Any]]] = {}
    for data in parsed_data_list:
        project = data.get("project")
        project_id = _coerce_uuid(getattr(project, "id", None))
        if project_id is None:
            continue
        project_updates = updates_by_project.get(project_id)
        if project_updates is None:
            project_updates = defaultdict(dict)
            updates_by_project[project_id] = project_updates
        _prepare_trace_update_data(
            project_updates,
            data,
            data["observation_span"],
            all_session_ids,
        )
    for project_id, project_updates in updates_by_project.items():
        _bulk_update_traces(project_updates, all_traces, project_id)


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


def _pii_scrub_error_summary(exc: BaseException) -> str:
    """Return only exception class names for PII scrub retry logs.

    Exception messages may quote raw span text, so ``str(exc)`` is never passed
    to retry logging.
    """
    cause = exc.__cause__
    if cause is not None:
        return f"{type(exc).__name__} ({type(cause).__name__})"
    return type(exc).__name__


def _retry_unscrubbed_batch(
    payload_key: str, payload_bytes: bytes, task_args: list, *, attempt: int, error: str
) -> None:
    """Enqueue the batch again after a delay, or drop it after the last retry.

    The task runs once and its payload is deleted on read, so the retry stores the
    payload again. This logs at WARNING and never raises: Sentry attaches the local
    variables of every frame, the raw batch among them, to each error event.

    Rolling-deploy note: a retry delayed up to 15 minutes that lands on an older
    worker lacking a newly added keyword parameter drops the batch rather than
    storing it unredacted. ``bulk_create_observation_span_task`` accepts unknown
    keyword arguments so future added retry parameters remain forward-compatible.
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
    **_extra_kwargs,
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
        **_extra_kwargs: Ignored unknown keyword arguments from newer producers
            during rolling deploys or rollbacks.
    """
    if _extra_kwargs:
        logger.debug(
            "trace_ingestion_ignored_unknown_kwargs",
            keys=sorted(_extra_kwargs),
        )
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

            from tracer.utils.gateway_zdr import filter_gateway_otel_spans

            otel_data_list, dropped_zdr = filter_gateway_otel_spans(
                otel_data_list, organization_id
            )
            if dropped_zdr:
                logger.info(
                    "gateway_otel_spans_dropped_zdr",
                    org_id=str(organization_id),
                    dropped_count=dropped_zdr,
                )
            if not otel_data_list:
                return

            # 1.5. Normalize foreign attribute formats (OpenInference, etc.) to fi.*
            normalize_span_attributes(otel_data_list)

            # 1.6. PII scrubbing (per-project, after normalization). The setting
            # is read per name in the batch's workspace, across project types:
            # any project with the name and redaction on redacts it. A name sent
            # as a number or bool is made a string once, so the lookup, scrub and
            # conversion all agree.
            pii_projects: set[tuple[str, str | None]] = set()
            for s in otel_data_list:
                name = s.get("project_name")
                if name:
                    if isinstance(name, int | float):
                        name = s["project_name"] = str(name)
                    pii_projects.add((name, s.get("project_type")))
            pii_settings: dict[str, bool] = {}
            # The batch's scrub results by project name, shared by the scrubs
            # below, so identical text is scanned once.
            pii_caches: dict[str, ScrubCache] = {}
            pricing_models: dict[int, str] = {}
            if pii_projects:
                pii_settings = get_pii_settings_for_projects(
                    pii_projects, str(organization_id), workspace_id
                )
                # Pricing uses the original identity; storage uses the display value.
                for index, span in enumerate(otel_data_list):
                    if pii_settings.get(span.get("project_name") or ""):
                        attributes = span.get("attributes") or {}
                        model = get_attribute(attributes, "model_name")
                        if isinstance(model, str):
                            pricing_models[index] = model
                scrub_pii_in_span_batch(otel_data_list, pii_settings, pii_caches)
                # The name, status message and metadata, as bulk create and the
                # single-span path scrub them.
                scrub_otel_span_fields(otel_data_list, pii_settings, pii_caches)

            parsed_data_list = bulk_convert_otel_spans_to_observation_spans(
                otel_data_list,
                organization_id,
                user_id,
                workspace_id,
                pricing_models=pricing_models,
            )
            if not parsed_data_list:
                return
            # The fields conversion fills from other attributes, the ids, the
            # end user's ids and the span ids of the links it stores, before the
            # end user's id is derived from them. A span that keeps no end user
            # (``drops_end_user``) has none left to derive.
            scrub_converted_otel_spans(
                otel_data_list, parsed_data_list, pii_settings, pii_caches
            )
            if not settings.ID_TOKEN_SECRET:
                parsed_data_list = admitted_otel_spans(parsed_data_list)
                if not parsed_data_list:
                    return

            # 2. Fetch or create all related objects in bulk. Traces still get a PG
            # row (writers.traces reads it back). EndUser / TraceSession do NOT —
            # their DETERMINISTIC ids are computed (no PG create) and the curated
            # rows go to TrajectDB only.
            parsed_data_list = _without_deleted_traces(parsed_data_list)
            all_traces = _fetch_or_create_traces(parsed_data_list)
            parsed_data_list = _eligible_trace_spans(parsed_data_list, all_traces)
            if settings.ID_TOKEN_SECRET:
                parsed_data_list = admitted_otel_spans(parsed_data_list)

            # Resolve deterministic end-user / session ids (id map drives the
            # column stamp; the CuratedEndUser/CuratedSession lists are the rows
            # to store).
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
            omitted = _insert_admitted_spans(
                observation_spans_to_create, parsed_data_list
            )
            accepted = parsed_data_list
            if omitted:
                # Only inserted spans contribute updates and dimensions.
                observation_spans_to_create = [
                    span
                    for i, span in enumerate(observation_spans_to_create)
                    if i not in omitted
                ]
                accepted = [
                    d for i, d in enumerate(parsed_data_list) if i not in omitted
                ]
                _, ch_end_users = _resolve_end_user_ids(accepted, organization_id)
                all_session_ids, ch_sessions = _resolve_session_ids(accepted)
                traces_to_update = defaultdict(dict)
                for data in accepted:
                    _prepare_trace_update_data(
                        traces_to_update,
                        data,
                        data["observation_span"],
                        all_session_ids,
                    )
            _bulk_update_traces_for_parsed_spans(
                accepted, traces_to_update, all_traces, all_session_ids
            )

            # The traces this batch wrote a span to. A trace another project
            # owns, or a deleted one, had its spans skipped above and is left
            # out of the TrajectDB write and the usage count.
            written_trace_ids = {
                str(span.trace_id) for span in observation_spans_to_create
            }

            # What this batch stored goes to TrajectDB once it commits: the spans,
            # then their traces' own fields, then the end users and sessions
            # (one per identity). A write that fails is queued and retried
            # (tracer.services.trajectdb.writers).
            #
            # The spans are read back, so what is sent is what was stored: a row
            # the insert refused is absent, and a resent id the insert skipped
            # keeps its stored created_at, not this batch's stamp, so it is not
            # sent again. An id sent twice in the batch is stored once, under one
            # of its stamps.
            stamps: dict[str, set] = {}
            for created in observation_spans_to_create:
                stamps.setdefault(str(created.pk), set()).add(created.created_at)
            store_spans_on_commit(
                span
                for span in stored_spans(stamps)
                if span["created_at"] in stamps.get(str(span["id"]), ())
            )
            store_traces_on_commit(sorted(written_trace_ids))
            store_dimensions_on_commit(ch_end_users, ch_sessions)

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
        _retry_unscrubbed_batch(
            payload_key,
            payload_bytes,
            [organization_id, user_id, workspace_id, payload_format],
            attempt=pii_scrub_attempt,
            error=_pii_scrub_error_summary(exc),
        )
    except Exception as exc:
        logger.error(
            "trace_ingestion_bulk_processing_failed",
            payload_key=payload_key,
            payload_format=payload_format,
            **_database_error_codes(exc),
        )
        raise

"""Turn stored spans and traces into TrajectDB rows. No I/O and no Django.

``span_row`` gives the row the collector's Go converter
(``fi-collector/exporter/trajectdbexporter``) gives for the same span, spelled
with the column names ``DESCRIBE TABLE spans`` lists, so the client can refuse
a misspelled one. The attribute split and the metadata derivation must match
``fi-collector/pkg/adapter``.

What TrajectDB 1.14.2 does to a span row without an error:

* ``tags`` and ``events`` must be JSON arrays. Text, or a tag that is an
  object, is stored as an empty list.
* An attribute named like one of ``GUARDED_COLUMNS`` replaces the column, and
  so does such a key inside ``metadata``, ``resource_attrs`` or
  ``attributes_extra``: a sender could name another customer's ``project_id``.
  A value among the attributes themselves wins over all of them, so
  ``span_row`` writes these columns there as well.
* A row sent again replaces the stored attributes only when ``attributes`` or
  ``metadata`` is an empty object; otherwise the two rows' attributes are
  merged and a removed one stays. So ``attributes`` is always sent empty and
  the values travel in ``attrs_string``, ``attrs_number`` and ``attrs_bool``,
  which the server puts into the same map, as the collector sends them.
* The ``metadata`` column takes the place of an attribute named ``metadata``,
  which is where traceAI puts the span's metadata, a simulation call link
  included. ``merged_metadata`` keeps both.
* One row with a time outside signed 64-bit nanoseconds refuses the insert.
* A test of ``parent_span_id`` or ``tags`` reads every span whole, 25 µs each,
  where one of an attribute is columnar: 4.9 s against 2 ms over 200,000 spans.
  So every span says in ``ROOT_MARK`` whether it is a root, and repeats its
  tags in ``TAGS_MARK``. A span without the marks is an older one.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from tracer.services.trajectdb.params import datetime_text
from tracer.utils.skill_files_read import (
    nonspan_attributes,
    stored_events,
    stored_file_attributes,
)


class AdapterError(Exception):
    """A stored row that cannot be turned into a TrajectDB row."""


# Keys kept whole in ``attributes_extra`` even when their value is a scalar:
# nested objects or arrays of LLM content.
_OVERFLOW_KEY_PREFIXES = (
    "llm.prompt",
    "llm.completion",
    "llm.messages",
    "input.value",
    "output.value",
    "retrieval.documents",
    "embedding.embeddings",
)
# Must match typedKeyExceptions in fi-collector/pkg/adapter/adapter.go.
_TYPED_KEY_EXCEPTIONS = frozenset({"llm.prompt_template.version"})

# "1" for a root and "0" for any other span; its tags as compact JSON. The
# collector writes the same (``setMarks`` in its converter).
ROOT_MARK = "fi.is_root"
TAGS_MARK = "fi.tags"

# The ``payload_encoding`` of a span whose shown input and output are whole in
# ``span_search_index``. Any other word, or none, says nothing of the index, and
# the span is searched itself. Must match PayloadIndexed in the collector's
# ``pkg/curatedwriter``.
SEARCH_INDEX_TABLE = "span_search_index"
PAYLOAD_INLINE = "inline"
PAYLOAD_INDEXED = "indexed"
# A longer input or output is left out of the index, and its span not marked.
MAX_INDEXED_BYTES = 64 * 1024

# Columns a same-named attribute would replace (see the module docstring), and
# the marks. ``span_reader`` shows none of them as an attribute of the sender.
GUARDED_COLUMNS = (
    "project_id",
    "workspace_id",
    "id",
    "trace_session_id",
    "end_user_id",
    "input",
    "output",
    "trace_name",
    "prompt_version",
    "payload_encoding",
    ROOT_MARK,
    TAGS_MARK,
)

_SAFE_INT = 9_007_199_254_740_992
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FIRST_TIME = _EPOCH + timedelta(microseconds=1)
_LAST_TIME = _EPOCH + timedelta(microseconds=(2**63 - 1) // 1000)


def _is_overflow_key(key: str) -> bool:
    if key in _TYPED_KEY_EXCEPTIONS:
        return False
    if key == "raw_log" or key.startswith("raw_log."):
        return True
    return key.startswith(_OVERFLOW_KEY_PREFIXES)


def split_attributes(
    attrs: Mapping[str, Any] | None,
) -> tuple[dict[str, str], dict[str, float], dict[str, int], dict[str, Any]]:
    """``(strings, numbers, booleans, overflow)`` of the top-level attributes.

    A null, a list, an object, a number outside ±2^53 or a non-finite one goes
    to the overflow, never into a typed map in a changed form.
    """
    s: dict[str, str] = {}
    n: dict[str, float] = {}
    b: dict[str, int] = {}
    extra: dict[str, Any] = {}
    for key, value in (attrs or {}).items():
        if not isinstance(key, str):
            extra[str(key)] = value
        elif _is_overflow_key(key):
            extra[key] = value
        elif isinstance(value, bool):  # before int: bool is a subclass of it
            b[key] = 1 if value else 0
        elif isinstance(value, int) and -_SAFE_INT <= value <= _SAFE_INT:
            n[key] = float(value)
        elif isinstance(value, float) and math.isfinite(value):
            n[key] = value
        elif isinstance(value, str):
            s[key] = value
        else:
            extra[key] = value
    derive_metadata_scalars(s, n, b, extra)
    return s, n, b, extra


# traceAI sends metadata as one JSON string under ``metadata``. Its top-level
# finite numbers and booleans are copied into the typed maps as
# ``metadata.<key>``, so the attribute filters work on them. Must match
# deriveMetadataScalars in fi-collector/pkg/adapter/metadata.go.
_METADATA_ATTRIBUTE = "metadata"
_METADATA_DERIVED_PREFIX = "metadata."
_MAX_METADATA_JSON_BYTES = 64 * 1024
_MAX_METADATA_JSON_DEPTH = 64
_MAX_DERIVED_METADATA_KEYS = 32
_MAX_METADATA_KEY_LENGTH = 128
_METADATA_KEY_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
)


class _JSONObjectPairs(list):
    """A decoded JSON object as its ordered (key, value) pairs, duplicates kept."""


def _reject_json_constant(name: str) -> Any:
    # NaN and Infinity are not JSON; the Go decoder rejects them too.
    raise ValueError(name)


_UNSAFE_INT = object()


def _metadata_int(literal: str) -> Any:
    # Python refuses integers over 4300 digits and would reject the whole
    # document, while Go skips the value. Over 17 characters is outside ±2^53.
    return _UNSAFE_INT if len(literal) > 17 else int(literal)


def _within_metadata_depth(raw: str) -> bool:
    depth, in_string, escaped = 0, False, False
    for c in raw:
        if in_string:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
            continue
        if c == '"':
            in_string = True
        elif c in "{[":
            depth += 1
            if depth > _MAX_METADATA_JSON_DEPTH:
                return False
        elif c in "}]":
            depth -= 1
    return True


def _eligible_metadata_key(key: str) -> bool:
    return 0 < len(key) <= _MAX_METADATA_KEY_LENGTH and all(
        c in _METADATA_KEY_CHARS for c in key
    )


def derive_metadata_scalars(
    s: dict[str, str], n: dict[str, float], b: dict[str, int], extra: dict[str, Any]
) -> None:
    """Add typed ``metadata.<key>`` attributes from the ``metadata`` JSON text.

    An explicit attribute of the derived name, in any map, wins. Anything
    unexpected derives nothing rather than part of the object.
    """
    raw = s.get(_METADATA_ATTRIBUTE)
    if not raw or len(raw.encode("utf-8", "surrogatepass")) > _MAX_METADATA_JSON_BYTES:
        return
    if not _within_metadata_depth(raw):
        return
    try:
        pairs = json.loads(
            raw,
            object_pairs_hook=_JSONObjectPairs,
            parse_constant=_reject_json_constant,
            parse_int=_metadata_int,
        )
    except (ValueError, RecursionError):
        return
    if not isinstance(pairs, _JSONObjectPairs):
        return
    picked: list[tuple[str, bool | float]] = []
    seen: set[str] = set()
    for key, value in pairs:
        if not _eligible_metadata_key(key):
            continue
        if key in seen:
            return  # a repeated key has no single value
        seen.add(key)
        if len(picked) >= _MAX_DERIVED_METADATA_KEYS:
            continue
        if isinstance(value, bool):
            picked.append((key, value))
        elif isinstance(value, int):
            if -_SAFE_INT <= value <= _SAFE_INT:
                picked.append((key, float(value)))
        elif isinstance(value, float) and math.isfinite(value):
            picked.append((key, value))
    for key, value in picked:
        name = _METADATA_DERIVED_PREFIX + key
        if name in s or name in n or name in b or name in extra:
            continue
        if isinstance(value, bool):
            b[name] = 1 if value else 0
        else:
            n[name] = value


# -- values ------------------------------------------------------------------


def as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def as_float(value: Any) -> float:
    try:
        number = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def as_text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def as_uuid_text(value: Any) -> str:
    """Lowercase dashed UUID text, ``""`` for none. Raises ``AdapterError``."""
    if value is None or value == "":
        return ""
    if isinstance(value, uuid.UUID):
        return str(value)
    try:
        return str(uuid.UUID(str(value)))
    except ValueError as exc:
        raise AdapterError("not a UUID") from exc


def trace_key(value: Any) -> str:
    """A trace id as every span and tombstone row holds it.

    TrajectDB compares ids as text, so the dashed, the 32-digit and the
    uppercase form of one id must become one. An id that is not a UUID stays
    as it was sent.
    """
    text = as_text(value).strip()
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def as_utc(value: Any) -> datetime | None:
    """An aware UTC datetime, ``None`` for none. Raises ``AdapterError``."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise AdapterError("unreadable time") from exc
    if not isinstance(value, datetime):
        raise AdapterError(f"a time cannot be a {type(value).__name__}")
    try:
        return (
            value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        )
    except OverflowError:
        return None


def storable_time(value: Any) -> datetime | None:
    """``value`` in UTC, ``None`` when TrajectDB would refuse it."""
    when = as_utc(value)
    return when if when is not None and _FIRST_TIME <= when <= _LAST_TIME else None


def epoch_ns(value: datetime) -> int:
    """Epoch nanoseconds of an aware datetime, without float rounding."""
    delta = value - _EPOCH
    return (
        (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    ) * 1000


def finite(value: Any) -> Any:
    """``value`` with every non-finite number replaced by ``None``: they have
    no JSON form, and the text would not parse where it is read."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [finite(item) for item in value]
    return value


def json_text(value: Any) -> str:
    return json.dumps(finite(value), default=str, ensure_ascii=False)


def content_text(value: Any) -> str:
    """Input or output: text as it is, anything else as JSON, null as ``""``."""
    if value is None:
        return ""
    return value if isinstance(value, str) else json_text(value)


def object_text(value: Any) -> str:
    """JSON object text; text that already is an object or list is kept."""
    if value is None:
        return "{}"
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        text = value.strip()
        if text and text[0] in "[{" and text[-1] in "]}":
            return value
    return json_text(value)


def _json_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return None


_ANY_VALUE_KEYS = frozenset(
    {
        "string_value",
        "stringValue",
        "int_value",
        "intValue",
        "double_value",
        "doubleValue",
        "bool_value",
        "boolValue",
    }
)


def _unwrap_tag_item(item: Any) -> Any:
    if not isinstance(item, Mapping):
        return item
    if isinstance(item.get("name"), str):
        return item["name"]
    if len(item) == 1:
        key, value = next(iter(item.items()))
        if key in _ANY_VALUE_KEYS and (
            value is None or isinstance(value, (str, int, float, bool))
        ):
            return value
    return item


def tag_names(tags: Any) -> list[str]:
    """The names of a stored tag list: a string as it is, an object's name.

    The ``tags`` column holds strings only, and the tag filter matches names.
    A protobuf/SDK wrapped list object ``{"values": [...]}`` (parsed or JSON
    text) is unwrapped to its element list, and single-key OTel ``AnyValue``
    elements (e.g. ``{"string_value": "prod"}``) are unwrapped to their values.
    """
    names: list[str] = []
    values = _json_value(tags)
    if isinstance(values, Mapping):
        values = values.get("values")
    for item in values if isinstance(values, (list, tuple)) else ():
        item = _unwrap_tag_item(item)
        if item is None or item == "":
            continue
        names.append(item if isinstance(item, str) else json_text(item))
    return names


def is_root_parent(parent_span_id: Any) -> bool:
    """Whether the server stores this parent as none: a blank or all-zero one."""
    parent = as_text(parent_span_id).strip()
    return not parent or ("0" in parent and not parent.strip("0-"))


def tags_mark(tags: list[str]) -> str:
    """``tags`` as ``query_builders.filters`` searches them: a quote that opens
    a tag comes right after ``[`` or ``,``, and one inside a tag after ``\\``."""
    return json.dumps(tags, ensure_ascii=False, separators=(",", ":"))


def _event_time(event: Mapping[str, Any]) -> int:
    for key in ("timestamp_ns", "time_unix_nano", "timeUnixNano"):
        if isinstance(event.get(key), (int, str)) and (ns := as_int(event[key])):
            return ns if 0 < ns < 2**63 else 0
    value = event.get("timestamp", event.get("time"))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Seconds, milliseconds, microseconds or nanoseconds, by magnitude.
        for scale in (10**9, 10**6, 10**3, 1):
            if 10**17 < value * scale < 2**63:
                return int(value * scale)
        return 0
    try:
        when = storable_time(value)
    except AdapterError:
        return 0
    return epoch_ns(when) if when else 0


def event_rows(events: Any) -> list[dict[str, Any]]:
    """Span events as the native ``events`` column takes them: name, time and
    attributes. Another key of an event moves into its attributes, since
    TrajectDB keeps nothing else."""
    rows: list[dict[str, Any]] = []
    for event in stored_events(events):
        if not isinstance(event, Mapping):
            continue
        attributes = event.get("attributes")
        rest = {
            key: value
            for key, value in event.items()
            if key
            not in (
                "name",
                "attributes",
                "timestamp_ns",
                "time_unix_nano",
                "timeUnixNano",
                "timestamp",
                "time",
            )
        }
        rows.append(
            {
                "name": as_text(event.get("name")),
                "timestamp_ns": _event_time(event),
                "attributes": finite(
                    {**rest, **(attributes if isinstance(attributes, Mapping) else {})}
                ),
            }
        )
    return rows


def merged_metadata(
    column: Any, attribute: Any
) -> tuple[dict[str, Any], Any]:
    """The span's own metadata joined with its ``metadata`` attribute, and what
    of the attribute that could not hold (``None`` for nothing).

    The span's own value wins where both name a key. The attribute then comes
    back whole, as it does when it is not an object: nothing a sender wrote
    there, a call link above all, is dropped.
    """
    own = nonspan_attributes(column)
    if attribute is None or attribute == "":
        return own, None
    sent = nonspan_attributes(attribute)
    decoded = _json_value(attribute)
    if not isinstance(decoded, Mapping) or not isinstance(sent, Mapping):
        return own, attribute
    clash = any(key in own and own[key] != value for key, value in sent.items())
    return {**sent, **own}, json_text(sent) if clash else None


# -- environment and release -------------------------------------------------

# Must match environmentKeys and releaseKeys in the Go converter.
_ENVIRONMENT_KEYS = (
    "langfuse.environment",
    "deployment.environment.name",
    "deployment.environment",
    "environment",
)
_RELEASE_KEYS = ("langfuse.release", "release", "service.version")


def _first_named(
    sources: Iterable[Mapping[str, Any] | None], keys: Iterable[str], default: str
) -> str:
    keys = tuple(keys)
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for key in keys:
            text = as_text(source.get(key)).strip()
            if text:
                return text
    return default


def extract_environment(
    span_attrs: Mapping[str, Any] | None,
    resource_attrs: Mapping[str, Any] | None = None,
) -> str:
    """The span's environment; its own attributes come before the resource's."""
    return _first_named((span_attrs, resource_attrs), _ENVIRONMENT_KEYS, "default")


def extract_release(
    span_attrs: Mapping[str, Any] | None,
    resource_attrs: Mapping[str, Any] | None = None,
) -> str:
    """The span's release; its own attributes come before the resource's."""
    return _first_named((span_attrs, resource_attrs), _RELEASE_KEYS, "")


# -- spans -------------------------------------------------------------------

# Fields of a stored span that ``span_row`` reads: the ``ObservationSpan``
# columns, and its trace's session and name.
SPAN_FIELDS = (
    "id",
    "project_id",
    "project_version_id",
    "trace_id",
    "parent_span_id",
    "name",
    "observation_type",
    "operation_name",
    "start_time",
    "end_time",
    "input",
    "output",
    "model",
    "model_parameters",
    "latency_ms",
    "org_id",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "status",
    "status_message",
    "tags",
    "metadata",
    "span_events",
    "provider",
    "input_images",
    "eval_input",
    "eval_attributes",
    "custom_eval_config_id",
    "eval_status",
    "end_user_id",
    "prompt_version_id",
    "prompt_label_id",
    "span_attributes",
    "resource_attributes",
    "semconv_source",
    "created_at",
    "updated_at",
    "deleted",
)
# JSON columns that are attributes in all but name; they join the overflow.
_ATTRIBUTE_COLUMNS = (
    "model_parameters",
    "input_images",
    "eval_input",
    "eval_attributes",
)


def _span_attributes(
    span: Mapping[str, Any],
) -> tuple[dict[str, str], dict[str, float], dict[str, int], dict[str, Any]]:
    """``(strings, numbers, booleans, overflow)`` of a stored span."""
    raw = span.get("span_attributes") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise AdapterError("span_attributes is not JSON") from exc
    strings, numbers, booleans, overflow = split_attributes(stored_file_attributes(raw))
    for column in _ATTRIBUTE_COLUMNS:
        value = _json_value(span.get(column))
        if column == "eval_attributes" and value is not None:
            value = stored_file_attributes(value)
        if value is not None and value not in ({}, []):
            overflow[column] = value
    if label := as_uuid_text(span.get("prompt_label_id")):
        # ``spans`` has a prompt_version column but none for the label.
        for attributes in (numbers, booleans):
            attributes.pop("prompt_label_id", None)
        strings["prompt_label_id"] = label
    return strings, numbers, booleans, overflow


def span_row(span: Mapping[str, Any], *, ingested_at_ns: int) -> dict[str, Any]:
    """The ``spans`` row of one stored span (``SPAN_FIELDS``, and
    ``trace_session_id`` and ``trace_name`` when the caller has them).

    ``_version`` is the row's ``updated_at``, so a late retry of an older state
    never replaces a newer one. ``ingested_at_ns`` is when it is sent: a
    rollback's reverse delta and as-of reads select on it.

    Raises ``AdapterError`` for a span without a project, a trace or an id, or
    with a value that has no TrajectDB form.
    """
    project_id = as_uuid_text(span.get("project_id"))
    trace_id = trace_key(span.get("trace_id"))
    span_id = as_text(span.get("id"))
    if not project_id or not trace_id or not span_id:
        raise AdapterError("a span needs a project, a trace and an id")
    created = storable_time(span.get("created_at"))
    start = storable_time(span.get("start_time")) or created
    end = storable_time(span.get("end_time"))
    start = start or end
    if start is None:
        raise AdapterError("a span needs a start time")
    updated = storable_time(span.get("updated_at")) or created or start

    strings, numbers, booleans, overflow = _span_attributes(span)
    resource = nonspan_attributes(span.get("resource_attributes"))
    sent_metadata = None
    for attributes in (strings, numbers, booleans, overflow):
        if _METADATA_ATTRIBUTE in attributes:
            sent_metadata = attributes.pop(_METADATA_ATTRIBUTE)
    metadata, unmerged = merged_metadata(span.get("metadata"), sent_metadata)
    if unmerged is not None:
        overflow[_METADATA_ATTRIBUTE] = unmerged
    prompt_tokens = max(as_int(span.get("prompt_tokens")), 0)
    completion_tokens = max(as_int(span.get("completion_tokens")), 0)
    total_tokens = max(as_int(span.get("total_tokens")), 0)
    if total_tokens != prompt_tokens + completion_tokens:
        # The server stores input + output, whatever total it is sent.
        if not any("gen_ai.usage.total_tokens" in m for m in (strings, booleans)):
            numbers.setdefault("gen_ai.usage.total_tokens", float(total_tokens))
    row: dict[str, Any] = {
        "project_id": project_id,
        "trace_id": trace_id,
        "span_id": span_id,
        "id": span_id,
        "parent_span_id": as_text(span.get("parent_span_id")),
        "name": as_text(span.get("name")),
        "trace_name": as_text(span.get("trace_name")),
        "observation_type": as_text(span.get("observation_type")) or "unknown",
        "service_name": as_text(resource.get("service.name")),
        "start_time": datetime_text(start),
        "end_time": datetime_text(end) if end else None,
        "duration_ms": max(as_int(span.get("latency_ms")), 0),
        "status": as_text(span.get("status")) or "UNSET",
        "status_message": as_text(span.get("status_message")),
        "model": as_text(span.get("model"))
        or strings.get("gen_ai.request.model")
        or strings.get("llm.model_name", ""),
        "provider": as_text(span.get("provider"))
        or strings.get("gen_ai.system")
        or strings.get("llm.provider", ""),
        "operation_name": as_text(span.get("operation_name")),
        "input_tokens": prompt_tokens,
        "output_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_usd": as_float(span.get("cost")),
        "cost_unknown": int(strings.get("fi.cost.kind") == "unknown"),
        "org_id": as_uuid_text(span.get("org_id")),
        "workspace_id": as_uuid_text(span.get("workspace_id")),
        "project_version_id": as_uuid_text(span.get("project_version_id")),
        "end_user_id": as_uuid_text(span.get("end_user_id")),
        "trace_session_id": as_uuid_text(span.get("trace_session_id")),
        "custom_eval_config_id": as_uuid_text(span.get("custom_eval_config_id")),
        "prompt_version": as_uuid_text(span.get("prompt_version_id")),
        "environment": extract_environment(strings, resource),
        "release": extract_release(strings, resource),
        "semconv_source": as_text(span.get("semconv_source")),
        "eval_status": as_text(span.get("eval_status")),
        "input": content_text(span.get("input")),
        "output": content_text(span.get("output")),
        "payload_encoding": PAYLOAD_INLINE,
        "tags": tag_names(span.get("tags")),
        "events": event_rows(span.get("span_events")),
        "resource_attrs": object_text(resource),
        "metadata": json_text(metadata),
        "_version": epoch_ns(updated),
        "ingested_at_ns": int(ingested_at_ns),
        "is_deleted": 0,
    }
    guarded = {
        **row,
        ROOT_MARK: "1" if is_root_parent(row["parent_span_id"]) else "0",
        TAGS_MARK: tags_mark(row["tags"]),
    }
    for column in GUARDED_COLUMNS:
        for attributes in (strings, numbers, booleans):
            if column in attributes:
                # The sender's own value keeps its name, where it replaces
                # nothing.
                overflow.setdefault(column, attributes.pop(column))
        strings[column] = guarded[column]
    row["attributes"] = {}
    row["attrs_string"] = strings
    row["attrs_number"] = numbers
    row["attrs_bool"] = {key: bool(value) for key, value in booleans.items()}
    row["attributes_extra"] = json_text(overflow)
    return row


# -- the search index --------------------------------------------------------


def _indexed_text(text: str) -> str | None:
    """``text`` as the lists show and search it, a JSON string without its
    quotes (``trace_view_helpers._content_sql``). ``None`` when it is too long
    for the index, or when the server could read it in another way."""
    if text.startswith('"') and text.endswith('"'):
        try:
            decoded = json.loads(text)
        except ValueError:
            return None
        if not isinstance(decoded, str):
            return None
        text = decoded
    if "\x00" in text:
        return None
    try:
        return text if len(text.encode()) <= MAX_INDEXED_BYTES else None
    except UnicodeEncodeError:
        return None


def search_index_row(row: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """The ``span_search_index`` row of a ``span_row``, and whether its texts
    are whole. One that is not has neither text: it is searched in ``spans``."""
    texts = [_indexed_text(row[side]) for side in ("input", "output")]
    whole = None not in texts
    shown_input, shown_output = texts if whole else ("", "")
    started = as_utc(row["start_time"])
    marks = row["attrs_string"]
    return {
        "project_id": row["project_id"],
        "trace_id": row["trace_id"],
        "span_id": row["span_id"],
        "start_ns": epoch_ns(started) if started else 0,
        "parent_span_id": "" if marks[ROOT_MARK] == "1" else row["parent_span_id"],
        "is_root": int(marks[ROOT_MARK] == "1"),
        "tags_text": marks[TAGS_MARK],
        "input_text": shown_input,
        "output_text": shown_output,
        "_version": row["_version"],
        "is_deleted": 0,
    }, whole


def mark_indexed(row: dict[str, Any]) -> None:
    """Say on a ``span_row`` that its texts are whole in the index."""
    row["payload_encoding"] = PAYLOAD_INDEXED
    row["attrs_string"]["payload_encoding"] = PAYLOAD_INDEXED


# -- traces ------------------------------------------------------------------


def trace_row(trace: Any, *, version_ns: int) -> dict[str, Any]:
    """The ``curated_traces`` row of a ``Trace`` (or anything with its fields).

    ``version_ns`` is taken by the caller before it reads the trace: several
    writes change a trace without moving its ``updated_at``.
    """
    now = datetime.now(UTC)
    return {
        "project_id": as_uuid_text(trace.project_id),
        "trace_id": trace_key(trace.id),
        "project_version_id": as_uuid_text(trace.project_version_id),
        "name": as_text(trace.name),
        "trace_session_id": as_uuid_text(trace.session_id),
        "external_id": as_text(trace.external_id),
        "tags": json_text(tag_names(trace.tags)),
        "metadata": object_text(trace.metadata),
        "input": content_text(trace.input),
        "output": content_text(trace.output),
        "error": content_text(trace.error),
        "error_analysis_status": as_text(trace.error_analysis_status) or "PENDING",
        "created_at": datetime_text(storable_time(trace.created_at) or now),
        "updated_at": datetime_text(storable_time(trace.updated_at) or now),
        "version": int(version_ns),
        "is_deleted": int(bool(getattr(trace, "deleted", False))),
    }


__all__ = [
    "GUARDED_COLUMNS",
    "PAYLOAD_INDEXED",
    "ROOT_MARK",
    "SEARCH_INDEX_TABLE",
    "SPAN_FIELDS",
    "TAGS_MARK",
    "AdapterError",
    "as_utc",
    "as_uuid_text",
    "content_text",
    "derive_metadata_scalars",
    "epoch_ns",
    "event_rows",
    "extract_environment",
    "extract_release",
    "is_root_parent",
    "json_text",
    "mark_indexed",
    "merged_metadata",
    "object_text",
    "search_index_row",
    "span_row",
    "split_attributes",
    "storable_time",
    "tag_names",
    "tags_mark",
    "trace_key",
    "trace_row",
]

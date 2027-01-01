"""Legacy rows in the shape, and with the trust, of the TrajectDB tables.

TrajectDB keeps a span's attributes, its resource attributes and its metadata
in one map, and reads several columns from that map before the row's own field.
The legacy store kept them apart. So an old attribute a sender named
``project_id`` would move the span into another customer's project.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timedelta
from typing import Any

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover - stdlib fallback when orjson is absent
    _orjson = None

HAS_ORJSON = _orjson is not None
_EPOCH = datetime(1970, 1, 1)


def _assert_finite(value: Any) -> None:
    """Reject non-finite floats before ``orjson.dumps``, which otherwise emits ``null``."""
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None:
        return
    if kind is float:
        if not math.isfinite(value):
            raise ValueError("Out of range float values are not JSON compliant")
        return
    if kind is dict:
        for item in value.values():
            ik = type(item)
            if ik is str or ik is int or ik is bool or item is None:
                continue
            _assert_finite(item)
        return
    if kind is list or kind is tuple:
        for item in value:
            ik = type(item)
            if ik is str or ik is int or ik is bool or item is None:
                continue
            _assert_finite(item)
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Out of range float values are not JSON compliant")
    elif isinstance(value, Mapping):
        for item in value.values():
            _assert_finite(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_finite(item)


def json_loads(raw: str | bytes | bytearray | memoryview) -> Any:
    """Fast JSON decode using ``orjson`` when available, falling back to stdlib ``json``
    so valid-UTF-8 lone surrogate escapes (``\\ud800``) and unquoted ``NaN``/``Infinity``
    decode identically to stdlib and quarantine per-row instead of aborting the stream."""
    if _orjson is not None:
        try:
            return _orjson.loads(raw)
        except ValueError:
            pass
    return json.loads(raw)


def json_dumps_bytes(
    value: Any, *, sort_keys: bool = False, allow_nan: bool = False, newline: bool = False
) -> bytes:
    """Fast compact UTF-8 JSON encode using ``orjson`` when available, with stdlib fallback."""
    if _orjson is not None:
        if not allow_nan:
            _assert_finite(value)
        opt = 0
        if sort_keys:
            opt |= _orjson.OPT_SORT_KEYS
        if newline:
            opt |= _orjson.OPT_APPEND_NEWLINE
        try:
            return _orjson.dumps(value, option=opt)
        except TypeError:
            # Fall back for >64-bit ints, non-str keys, or surrogates (which must raise ValueError).
            pass
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=sort_keys, allow_nan=allow_nan)
    return (text + "\n").encode("utf-8") if newline else text.encode("utf-8")


def json_dumps(value: Any, *, sort_keys: bool = False, allow_nan: bool = True) -> str:
    """Fast compact JSON string encode using ``orjson`` when available, with stdlib fallback."""
    if _orjson is not None:
        if not allow_nan:
            _assert_finite(value)
        opt = _orjson.OPT_SORT_KEYS if sort_keys else 0
        try:
            return _orjson.dumps(value, option=opt).decode("utf-8")
        except TypeError:
            pass
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=sort_keys, allow_nan=allow_nan)

# Keep these in lockstep with tracer/services/trajectdb/writers/adapter.py.
SEARCH_INDEX_TABLE = "span_search_index"
PAYLOAD_INDEXED = "indexed"
MAX_INDEXED_BYTES = 64 * 1024

# The names no sender may fill. Must match reservedNames in
# fi-collector/exporter/trajectdbexporter/reserved.go.
ROOT_MARK = "fi.is_root"
TAGS_MARK = "fi.tags"
RESERVED_SPAN_ATTRIBUTES = frozenset(
    """
    project_id tracer_project_id tenant_id org_id organization_id workspace_id
    customer_id id _version _peerdb_version is_deleted _peerdb_is_deleted
    ingested_at_ns trace_session_id trace_name prompt_version end_user_id
    project_version_id observation_type semconv_source input output
    attributes_extra resource_attrs custom_eval_config_id eval_status
    cost_unknown input_length output_length payload_encoding payload_envelope
    item_scope_id tool_def_hashes input_item_hashes output_item_hashes
    fi.is_root fi.tags
    """.split()
)
RESERVED_PREFIX = "attr."
_ATTRIBUTE_MAPS = ("attributes", "attrs_string", "attrs_number", "attrs_bool", "attributes_extra", "resource_attrs")
# The metadata keeps its keys, since the application shows it. An attribute of
# the same name wins over it, so the row's own values are written as attributes.
_GUARDED = ("project_id", "workspace_id", "id", "trace_session_id", "end_user_id", "input", "output")
_TRACE_TEXT = {
    "project_version_id": "", "name": "", "external_id": "", "tags": "[]", "metadata": "{}",
    "input": "", "output": "", "error": "", "error_analysis_status": "PENDING",
}


def _has_reserved(attributes: Mapping[str, Any]) -> bool:
    for key in attributes:
        name = key if isinstance(key, str) else str(key)
        if name in RESERVED_SPAN_ATTRIBUTES or (not name.islower() and name.lower() in RESERVED_SPAN_ATTRIBUTES):
            return True
    return False


def _renamed(attributes: Mapping[str, Any], *, copy_clean: bool = True) -> dict[str, Any]:
    if not attributes:
        return {} if copy_clean or not isinstance(attributes, dict) else attributes
    if not _has_reserved(attributes):
        return dict(attributes) if copy_clean or not isinstance(attributes, dict) else attributes
    kept = {k: v for k, v in attributes.items() if str(k).lower() not in RESERVED_SPAN_ATTRIBUTES}
    for key, value in attributes.items():
        if key not in kept:
            kept.setdefault(RESERVED_PREFIX + str(key), value)
    return kept


def _is_root_parent(parent_span_id: Any) -> bool:
    """Whether the server stores this parent as none: blank or all zeros."""
    parent = str(parent_span_id or "").strip()
    return not parent or ("0" in parent and not parent.strip("0-"))


def protect_span_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """The row with every reserved attribute name out of the way.

    An attribute with such a name is kept as ``attr.<name>``. ``is_deleted``,
    ``_version`` and ``ingested_at_ns`` are always the row's own, and always
    there: one span without ``is_deleted`` takes every aggregate over the table
    off the server's fast path. ``fi.is_root`` and ``fi.tags`` are stamped so
    migrated spans hit the fast attribute-index query paths on day 1. A row
    without a project is refused, because an attribute could then name one.
    """
    row = dict(row)
    if not str(row.get("project_id") or "").strip():
        raise ValueError("a span row needs a project_id")
    for column in _ATTRIBUTE_MAPS:
        value = row.get(column)
        if isinstance(value, Mapping):
            row[column] = _renamed(value)
        elif isinstance(value, str) and value.strip().startswith("{"):
            if value == "{}":
                continue
            try:
                decoded = json_loads(value)
            except ValueError as exc:
                raise ValueError(f"{column} is not JSON") from exc
            if isinstance(decoded, Mapping) and _has_reserved(decoded):
                row[column] = json_dumps(_renamed(decoded))
            elif not isinstance(decoded, Mapping):
                row[column] = json_dumps(_renamed(decoded))
    row["is_deleted"] = int(bool(row.get("is_deleted")))
    row["_version"] = int(row.get("_version") or 0)
    row["ingested_at_ns"] = int(row.get("ingested_at_ns") or 0)
    row.setdefault("id", row.get("span_id", ""))
    guards = {name: "" if row.get(name) is None else str(row[name]) for name in _GUARDED}
    raw_tags = row.get("tags")
    if isinstance(raw_tags, list) and all(isinstance(t, str) and t for t in raw_tags):
        tags_json = "[]" if not raw_tags else json_dumps(raw_tags)
    else:
        resolved_tags = tag_list(raw_tags)
        tags_json = "[]" if not resolved_tags else json_dumps(resolved_tags)
    marks = {
        ROOT_MARK: "1" if _is_root_parent(row.get("parent_span_id")) else "0",
        TAGS_MARK: tags_json,
    }
    row["attrs_string"] = {**(row.get("attrs_string") or {}), **guards, **marks}
    if isinstance(row.get("attributes"), Mapping) and row["attributes"]:
        # It is read before attrs_string, so the guards and marks go there as well.
        row["attributes"] = {**row["attributes"], **guards, **marks}
    return row


def curated_trace_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """The ``curated_traces`` row of a legacy ``traces`` row.

    The built-in ``traces`` is a rollup of ``spans``: it takes no insert, and
    has none of a trace's own fields."""
    project, trace = (str(row.get(name) or "").strip() for name in ("project_id", "id"))
    trace = trace or str(row.get("trace_id") or "").strip()
    if not project or not trace:
        raise ValueError("a trace row needs a project_id and an id")
    out = {"project_id": project, "trace_id": trace}
    for name, default in _TRACE_TEXT.items():
        value = row.get(name)
        out[name] = default if value is None or value == "" else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    out["trace_session_id"] = str(row.get("trace_session_id") or row.get("session_id") or "")
    for name in ("created_at", "updated_at"):
        if row.get(name):
            out[name] = str(row[name])
    out["version"] = int(row.get("version") or row.get("_version") or 0)
    out["is_deleted"] = int(bool(row.get("is_deleted")))
    return out


def epoch_ns(value: Any) -> int:
    """Nanoseconds since 1970 of a ClickHouse UTC timestamp, 0 for none."""
    if value in (None, ""):
        return 0
    if isinstance(value, (int, float)):
        raise ValueError("a time was expected and a number was found")
    text = str(value).replace("T", " ").removesuffix("Z").removesuffix("+00:00")
    whole, _, fraction = text.partition(".")
    if fraction and not fraction.isdigit():
        raise ValueError(f"not a UTC time: {value!r}")
    if (
        len(whole) == 19
        and whole[4] == "-"
        and whole[7] == "-"
        and whole[10] == " "
        and whole[13] == ":"
        and whole[16] == ":"
    ):
        moment = datetime.fromisoformat(whole)
    elif len(whole) == 10 and whole[4] == "-" and whole[7] == "-":
        moment = datetime.fromisoformat(whole + " 00:00:00")
    else:
        moment = datetime.strptime(whole if " " in whole else whole + " 00:00:00", "%Y-%m-%d %H:%M:%S")
    return ((moment - _EPOCH) // timedelta(seconds=1)) * 10**9 + (int((fraction + "0" * 9)[:9]) if fraction else 0)


def _decoded(value: Any, column: str) -> Any:
    if not isinstance(value, str):
        return value
    if not value or not value.strip():
        return None
    try:
        return json_loads(value)
    except ValueError as exc:
        raise ValueError(f"{column} is not JSON") from exc


def dotted(value: Any, prefix: str = "") -> dict[str, Any]:
    """An object with the keys it was sent with: ClickHouse's JSON type gives a
    key such as ``service.name`` back as nested objects."""
    found: dict[str, Any] = {}
    for key, item in (value or {}).items():
        if isinstance(item, Mapping) and item:
            found.update(dotted(item, f"{prefix}{key}."))
        else:
            found[prefix + str(key)] = item
    return found


def _dotted_checked(value: Any) -> tuple[dict[str, Any], bool]:
    """Flatten nested objects as ``dotted`` does, and report whether any key was flattened."""
    if not value:
        return {}, False
    flattened = False
    found: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, Mapping) and item:
            flattened = True
            found.update(dotted(item, f"{key}."))
        else:
            found[str(key)] = item
    return found, flattened


_ANY_VALUE_KEYS = frozenset({
    "string_value", "stringValue",
    "int_value", "intValue",
    "double_value", "doubleValue",
    "bool_value", "boolValue",
})


def _unwrap_tag_item(tag: Any) -> Any:
    """Unwrap ``{"name": "..."}`` or a single-key OTel protobuf ``AnyValue`` dict."""
    if not isinstance(tag, Mapping):
        return tag
    if isinstance(tag.get("name"), str):
        return tag["name"]
    if len(tag) == 1:
        key, val = next(iter(tag.items()))
        if key in _ANY_VALUE_KEYS:
            if val is None:
                return None
            if key in ("string_value", "stringValue") and isinstance(val, str):
                return val
            if key in ("int_value", "intValue") and isinstance(val, (int, str)) and not isinstance(val, bool):
                return val
            if key in ("double_value", "doubleValue") and isinstance(val, (int, float, str)) and not isinstance(val, bool):
                if isinstance(val, float) and not math.isfinite(val):
                    return None
                return val
            if key in ("bool_value", "boolValue") and isinstance(val, bool):
                return val
    return tag


def _raw_tags(value: Any) -> tuple[list[str], dict[str, Any] | None]:
    """Return ``(tag_names, legacy_object)`` for a span's ``tags`` value.

    Production ClickHouse rows commonly store ``tags`` as a protobuf/SDK wrapped
    object ``{"values": [...]}`` (often containing OTel ``AnyValue`` items such
    as ``{"string_value": "prod"}``). Unwrap that list identically to a JSON
    array. Any other JSON object does not crash: it yields ``[]`` (or the
    unwrapped ``values`` list when extra keys are also present) and preserves
    the raw non-empty object for ``fi.legacy``.
    """
    if value in (None, "", "[]", "{}") or value == []:
        return [], None
    tags = _decoded(value, "tags")
    if tags is None:
        return [], None
    legacy_obj: dict[str, Any] | None = None
    if isinstance(tags, Mapping):
        values = tags.get("values")
        if isinstance(values, list):
            if len(tags) > 1:
                legacy_obj = dict(tags)
            items: Any = values
        else:
            return [], dict(tags) if tags else None
    elif isinstance(tags, list):
        items = tags
    else:
        raise ValueError("tags is not a list")
    names = [_unwrap_tag_item(tag) for tag in items]
    return [name if isinstance(name, str) else json.dumps(name, ensure_ascii=False) for name in names if name not in (None, "")], legacy_obj


def tag_list(value: Any) -> list[str]:
    """TrajectDB takes tags as an array of names; text is stored as none."""
    return _raw_tags(value)[0]


_EVENT_TIMES = ("timestamp_ns", "time_unix_nano", "timeUnixNano")
_MAX_INT64 = (1 << 63) - 1
_MIN_EPOCH_NS = 10**17


def _numeric_event_ns(value: int | float) -> int:
    """Convert numeric seconds, milliseconds, microseconds or nanoseconds to ns."""
    if isinstance(value, bool):
        raise ValueError("event timestamp cannot be a boolean")
    if not math.isfinite(value):
        raise ValueError("event timestamp is not finite")
    if value == 0:
        return 0
    for scale in (10**9, 10**6, 10**3, 1):
        scaled = value * scale
        if math.isfinite(scaled) and _MIN_EPOCH_NS < scaled < (1 << 63):
            ns = int(scaled)
            if _MIN_EPOCH_NS < ns <= _MAX_INT64:
                return ns
    raise ValueError("event timestamp is out of range")


def _event_time(event: Mapping[str, Any]) -> int:
    """Epoch nanoseconds for a span event, matching writers/adapter.py:_event_time."""
    for key in _EVENT_TIMES:
        if key in event and event[key] not in (None, ""):
            raw = event[key]
            if isinstance(raw, bool):
                raise ValueError(f"{key} cannot be a boolean")
            if isinstance(raw, float) and not math.isfinite(raw):
                raise ValueError(f"{key} is not finite")
            ns = int(raw)
            if ns == 0:
                continue
            if not 0 < ns <= _MAX_INT64:
                raise ValueError(f"{key} is out of range")
            return ns
    for key in ("timestamp", "time"):
        if key in event and isinstance(event[key], bool):
            raise ValueError("event timestamp cannot be a boolean")
    value = event["timestamp"] if "timestamp" in event and event["timestamp"] not in (None, "", 0) else event.get("time")
    if value in (None, ""):
        return 0
    if isinstance(value, (int, float)):
        return _numeric_event_ns(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
            number: int | float = int(text) if "." not in text else float(text)
            return _numeric_event_ns(number)
        return epoch_ns(text)
    raise ValueError("event timestamp must be a time or epoch number")


def event_list(value: Any) -> list[dict[str, Any]]:
    """Span events as ``events`` takes them: a name, a time and attributes.
    Anything else an event has moves into its attributes, as TrajectDB would
    drop it."""
    if value in (None, "", "[]") or value == []:
        return []
    events = _decoded(value, "span_events")
    if events is None:
        return []
    if not isinstance(events, list) or not all(isinstance(event, Mapping) for event in events):
        raise ValueError("span_events is not a list of objects")
    rows = []
    for event in events:
        rest = dict(event)
        name, attributes = rest.pop("name", ""), rest.pop("attributes", None)
        rest.pop("dropped_attributes_count", None)
        at = _event_time(rest)
        for key in (*_EVENT_TIMES, "timestamp", "time"):
            rest.pop(key, None)
        attributes = _decoded(attributes, "event attributes") or {}
        if not isinstance(attributes, Mapping):
            attributes = {"attributes": attributes}
        rows.append({"name": str(name or ""), "timestamp_ns": at, "attributes": {**rest, **attributes}})
    return rows


def merged_metadata(column: Mapping[str, Any], attribute: Any) -> tuple[dict[str, Any], Any]:
    """The metadata column joined with the sender's ``metadata`` attribute, and
    what of the attribute that does not hold (``None`` for nothing).

    TrajectDB puts a filled column in the attribute's place. Must agree with
    ``merged_metadata`` in tracer/services/trajectdb/writers/adapter.py: the
    column wins where both name a key, and the attribute is then kept whole.
    """
    sent = attribute
    if isinstance(sent, str):
        try:
            sent = json_loads(sent)
        except ValueError:
            pass
    if not isinstance(sent, Mapping):
        return dict(column), attribute
    lost = any(key in column and column[key] != value for key, value in sent.items())
    return {**sent, **column}, attribute if lost else None


# legacy column -> the column of TrajectDB's spans
_SPAN_RENAMES = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens", "cost": "cost_usd", "prompt_version_id": "prompt_version"}
_SPAN_TEXT = (
    "project_id", "trace_id", "parent_span_id", "name", "observation_type", "service_name", "status", "status_message",
    "model", "provider", "operation_name", "org_id", "workspace_id", "project_version_id", "end_user_id", "trace_session_id",
    "custom_eval_config_id", "environment", "release", "semconv_source", "eval_status", "input", "output",
)
# Read from ClickHouse and written in another form.
_SPAN_CONVERTED = frozenset(
    "id start_time end_time latency_ms total_tokens attrs_string attrs_number attrs_bool attributes_extra resource_attrs "
    "metadata tags span_events created_at updated_at is_deleted _version "
    "payload_encoding payload_envelope item_scope_id input_item_hashes output_item_hashes tool_def_hashes".split()
)
# Without a column in TrajectDB: kept under this one attribute when filled.
LEGACY_ATTRIBUTE = "fi.legacy"
_CANONICAL_STATUS = {"ok": "OK", "error": "ERROR", "unset": "UNSET", "failed": "ERROR", "fail": "ERROR"}
# For a source without the two columns. Must match _ENVIRONMENT_KEYS and
# _RELEASE_KEYS in tracer/services/trajectdb/writers/adapter.py.
_ENVIRONMENT_KEYS = ("langfuse.environment", "deployment.environment.name", "deployment.environment", "environment")
_RELEASE_KEYS = ("langfuse.release", "release", "service.version")


def canonical_status(value: Any) -> str:
    """Canonical OTel status casing matching TrajectDB's span normalization."""
    text = str(value or "").strip()
    if not text:
        return "UNSET"
    return _CANONICAL_STATUS.get(text.lower(), text)


def is_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def _first_named(sources: Iterable[Mapping[str, Any]], names: Iterable[str]) -> str:
    return next((text for source in sources for name in names if (text := str(source.get(name) or "").strip())), "")


_SPAN_KEPT = ("prompt_label_id", "gen_ai_system", "gen_ai_operation", "input_gcs_url", "output_gcs_url")
SPAN_COLUMNS = frozenset(_SPAN_TEXT) | _SPAN_CONVERTED | frozenset(_SPAN_RENAMES) | frozenset(_SPAN_KEPT)
_TOTAL_TOKENS = "gen_ai.usage.total_tokens"


def legacy_span_parts(row: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Single-pass legacy-to-TrajectDB span conversion returning ``(row, extra_map)``.

    Protects reserved attribute names, stamps guards and ``fi.is_root`` / ``fi.tags``,
    reuses unchanged JSON text without re-serializing, and returns the decoded
    ``attributes_extra`` mapping so ``shard_span_row`` avoids parsing it again.
    """
    if unknown := set(row) - SPAN_COLUMNS:
        raise ValueError(f"spans has columns this tool does not know: {sorted(unknown)}")
    if not row.get("trace_id") or not row.get("id") or not row.get("start_time"):
        raise ValueError("a span needs a trace_id, an id and a start_time")
    if not str(row.get("project_id") or "").strip():
        raise ValueError("a span row needs a project_id")
    span_id = str(row["id"])
    if not span_id.strip("0"):
        # OpenTelemetry's invalid id: TrajectDB would store the span under another.
        raise ValueError(f"a span of trace {row['trace_id']} has the id {row['id']}, which TrajectDB replaces; delete it at the source")
    start_ns = epoch_ns(row["start_time"])
    if start_ns <= 0:
        raise ValueError("a span that starts at or before 1970-01-01 00:00:00, which TrajectDB refuses")
    out: dict[str, Any] = {name: str(row.get(name) or "") for name in _SPAN_TEXT}
    prompt, completion, total = (max(int(row.get(name) or 0), 0) for name in ("prompt_tokens", "completion_tokens", "total_tokens"))
    if not out["parent_span_id"].strip("0"):
        out["parent_span_id"] = ""
    raw_strings = row.get("attrs_string")
    strings = {str(k): v for k, v in raw_strings.items()} if raw_strings else {}
    numbers: dict[str, Any] = {}
    not_finite: dict[str, str] = {}
    if raw_numbers := row.get("attrs_number"):
        for k, v in raw_numbers.items():
            sk = str(k)
            if is_finite(v):
                numbers[sk] = v
            else:
                # nan and inf, which no JSON number can say: ClickHouse writes them as text or null.
                not_finite[sk] = "nan or inf" if v is None else str(v)
    raw_booleans = row.get("attrs_bool")
    booleans = {str(k): bool(v) for k, v in raw_booleans.items()} if raw_booleans else {}
    if total != prompt + completion and _TOTAL_TOKENS not in strings and _TOTAL_TOKENS not in booleans:
        numbers.setdefault(_TOTAL_TOKENS, total)  # The server stores the sum of the two.

    raw_extra = row.get("attributes_extra")
    extra_mutated = False
    if raw_extra in (None, "", "{}") or raw_extra == {}:
        extra: dict[str, Any] = {}
        extra_str: str | None = "{}"
    else:
        decoded_extra = _decoded(raw_extra, "attributes_extra")
        if decoded_extra is None:
            extra = {}
            extra_str = "{}"
        else:
            extra = dict(decoded_extra)
            extra_str = raw_extra if isinstance(raw_extra, str) else None

    raw_resource = row.get("resource_attrs")
    resource_mutated = False
    if raw_resource in (None, "", "{}") or raw_resource == {}:
        resource: dict[str, Any] = {}
        resource_str: str | None = "{}"
    else:
        decoded_resource = _decoded(raw_resource, "resource_attrs")
        resource, resource_mutated = _dotted_checked(decoded_resource)
        resource_str = raw_resource if isinstance(raw_resource, str) and not resource_mutated else None

    raw_metadata = row.get("metadata")
    metadata_mutated = False
    if raw_metadata in (None, "", "{}") or raw_metadata == {}:
        metadata = None
        metadata_str: str | None = None
    else:
        metadata = _decoded(raw_metadata, "metadata")
        metadata_str = raw_metadata if isinstance(raw_metadata, str) else None
        if metadata:
            for sent_idx, sent in enumerate((strings, numbers, booleans, resource, extra)):
                if "metadata" in sent:
                    metadata, unmerged = merged_metadata(metadata, sent.pop("metadata"))
                    metadata_mutated = True
                    if sent_idx == 3:
                        resource_mutated = True
                    elif sent_idx == 4:
                        extra_mutated = True
                    if unmerged is not None:
                        extra["metadata"] = unmerged
                        extra_mutated = True
                    break

    kept = {name: row[name] for name in _SPAN_KEPT if row.get(name)}
    tags, legacy_tags = _raw_tags(row.get("tags"))
    if legacy_tags is not None:
        kept["tags"] = legacy_tags
    end_time = row.get("end_time") or None
    if end_time and epoch_ns(end_time) < start_ns:
        kept["end_time"] = end_time  # The server stores the start instead.
    if not_finite:
        kept["not_finite"] = not_finite
    if kept:
        extra[LEGACY_ATTRIBUTE] = kept
        extra_mutated = True
    if "environment" not in row:
        out["environment"] = _first_named((strings, resource), _ENVIRONMENT_KEYS) or "default"
    if "release" not in row:
        out["release"] = _first_named((strings, resource), _RELEASE_KEYS)
    created, updated = epoch_ns(row.get("created_at")), epoch_ns(row.get("updated_at"))
    cost_raw = row.get("cost")
    cost_unknown = int(strings.get("fi.cost.kind") == "unknown")

    # Rename reserved keys in-place in one pass (avoids protect_span_row's JSON re-decode/re-encode).
    strings = _renamed(strings, copy_clean=False)
    numbers = _renamed(numbers, copy_clean=False)
    booleans = _renamed(booleans, copy_clean=False)
    if _has_reserved(extra):
        extra = _renamed(extra, copy_clean=False)
        extra_mutated = True
    if _has_reserved(resource):
        resource = _renamed(resource, copy_clean=False)
        resource_mutated = True

    extra_json = extra_str if (extra_str is not None and not extra_mutated) else ("{}" if not extra else json_dumps(extra))
    resource_json = resource_str if (resource_str is not None and not resource_mutated) else ("{}" if not resource else json_dumps(resource))

    out |= {
        "status": canonical_status(out["status"]),
        "observation_type": out["observation_type"] or "unknown",
        "id": span_id,
        "span_id": span_id,
        "start_time": row["start_time"],
        "end_time": end_time,
        "duration_ms": max(int(row.get("latency_ms") or 0), 0),
        "input_tokens": prompt,
        "output_tokens": completion,
        "total_tokens": total,
        "cost_usd": float(cost_raw or 0) if is_finite(cost_raw) else 0.0,
        "cost_unknown": cost_unknown,
        "prompt_version": str(row.get("prompt_version_id") or ""),
        "tags": tags,
        "events": event_list(row.get("span_events")),
        "attributes": {},
        "attrs_string": strings,
        "attrs_number": numbers,
        "attrs_bool": booleans,
        "attributes_extra": extra_json,
        "resource_attrs": resource_json,
        "is_deleted": int(bool(row.get("is_deleted"))),
        "_version": int(row.get("_version") or 0) or updated or created,
        # When it reached the store: a rollback's reverse delta selects on it.
        "ingested_at_ns": created or updated,
    }
    if metadata:  # An empty one would replace the sender's metadata attribute.
        out["metadata"] = metadata_str if (metadata_str is not None and not metadata_mutated) else json_dumps(metadata)

    # Stamp guards and fast-path attribute marks directly into attrs_string.
    for name in _GUARDED:
        strings[name] = out[name]
    strings[ROOT_MARK] = "1" if _is_root_parent(out["parent_span_id"]) else "0"
    strings[TAGS_MARK] = "[]" if not tags else json_dumps(tags)
    return out, extra


def legacy_span_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """The ``spans`` row of a legacy ClickHouse one, whose content is whole
    (``content.with_full_content``).

    TrajectDB answers OK and stores nothing for a column it does not know, so
    every column must be one named above.
    """
    return legacy_span_parts(row)[0]


# The columns of ``spans`` that the application's schema adds
# (schema/001_builtin_extensions.sql), which TrajectDB keeps among the attributes.
_ADDED_TEXT = (
    "project_version_id", "org_id", "workspace_id", "environment", "release", "semconv_source", "eval_status", "observation_type", "service_name",
    "custom_eval_config_id", "prompt_version",
)
_ADDED_JSON = ("metadata", "resource_attrs", "attributes_extra")


def shard_span_row(row: Mapping[str, Any], *, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """A row of ``legacy_span_row`` for ``bulk-convert``.

    The converter knows no added column: it takes ``metadata``, ``resource_attrs``
    and ``attributes_extra`` apart and drops the rest of them, and a server reads
    each as empty afterwards. An insert keeps such a column as the attribute of
    its name, and the top-level scalars of the three JSON ones as well. This says
    the same in attributes, so a shard holds what an insert would have stored.
    Pass ``extra`` when already decoded to avoid re-parsing ``attributes_extra``.
    """
    # The converter shows the keys of the other two as an insert does; of this
    # one an insert only shows the scalars.
    out = {name: value for name, value in row.items() if name != "attributes_extra"}
    strings, numbers, booleans = (dict(row.get(name) or {}) for name in ("attrs_string", "attrs_number", "attrs_bool"))

    def add(name: str, value: Any) -> None:
        if name in strings or name in numbers or name in booleans:
            return  # Among the attributes the sender's own one wins.
        if isinstance(value, bool):
            booleans[name] = value
        elif isinstance(value, (int, float)):
            numbers[name] = value
        elif isinstance(value, str):
            strings[name] = value

    for typed in (strings, numbers, booleans):
        typed.pop("service_name", None)  # But for this one, where the column does.
    for name in _ADDED_TEXT:
        add(name, str(row.get(name) or ""))
    for name in ("cost_unknown", "ingested_at_ns"):
        add(name, int(row.get(name) or 0))
    for name in _ADDED_JSON:
        if name in row:
            add(name, row[name])
    if extra is None:
        raw_extra = row.get("attributes_extra")
        extra_map = {} if raw_extra in (None, "", "{}") else json_loads(raw_extra)
    else:
        extra_map = extra
    for key, value in extra_map.items():
        add(key, value)
    return {**out, "attrs_string": strings, "attrs_number": numbers, "attrs_bool": booleans}


def _indexed_text(text: Any) -> str | None:
    """Return the text that the search index can safely hold.

    Legacy content can be a JSON string literal because it came from a
    ClickHouse JSON column.  The search index stores the decoded string.  A
    NUL or text over the indexer's byte limit deliberately makes the span use
    the full-span fallback instead.
    """
    if not isinstance(text, str):
        text = str(text or "")
    if not text:
        return ""
    if text[0] == '"' and text[-1] == '"':
        if len(text) > MAX_INDEXED_BYTES * 6 + 2:
            return None
        try:
            decoded = json_loads(text)
        except ValueError:
            return None
        if not isinstance(decoded, str):
            return None
        text = decoded
    if len(text) > MAX_INDEXED_BYTES or "\x00" in text:
        return None
    try:
        return text if len(text.encode()) <= MAX_INDEXED_BYTES else None
    except UnicodeEncodeError:
        return None


def search_index_row(row: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Build the derived ``span_search_index`` row and its whole-text flag."""
    texts = [_indexed_text(row.get(side, "")) for side in ("input", "output")]
    whole = None not in texts
    shown_input, shown_output = texts if whole else ("", "")
    marks = row.get("attrs_string") or {}
    root = str(marks.get(ROOT_MARK, "0")) == "1"
    return {
        "project_id": row["project_id"],
        "trace_id": row["trace_id"],
        "span_id": row["span_id"],
        "start_ns": epoch_ns(row["start_time"]),
        "parent_span_id": "" if root else row.get("parent_span_id", ""),
        "is_root": int(root),
        "tags_text": marks.get(TAGS_MARK, "[]"),
        "input_text": shown_input,
        "output_text": shown_output,
        "_version": row.get("_version", 0),
        "is_deleted": 0,
    }, whole


def mark_indexed(row: dict[str, Any]) -> None:
    """Stamp a span only after its whole text row reached the index."""
    row["payload_encoding"] = PAYLOAD_INDEXED
    row.setdefault("attrs_string", {})["payload_encoding"] = PAYLOAD_INDEXED
    if row.get("attributes"):
        row["attributes"]["payload_encoding"] = PAYLOAD_INDEXED


def coerced(value: Any, target_type: str, column: str = "") -> Any:
    """``value`` as a column of ``target_type`` takes it.

    TrajectDB stores text in a number column without an error, so a time that
    becomes a ``UInt64`` version has to be a number before it is sent.
    """
    nullable = target_type.startswith("Nullable(")
    kind = target_type.removeprefix("Nullable(").removesuffix(")") if nullable else target_type
    if value is None:
        if nullable:
            return None
        return [] if kind.startswith("Array") else "" if kind.startswith(("String", "LowCardinality")) else {} if kind.startswith("Map") else 0
    if kind.startswith(("UInt", "Int")):
        if isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\d", value):
            return epoch_ns(value)
        return int(value)
    if kind.startswith("Float"):
        return float(value)
    if kind.startswith(("Array", "Vector")):
        found = _decoded(value, column) or []
        if not isinstance(found, list):
            raise ValueError(f"{column} is not a list")
        return found
    if kind.startswith("Map"):
        return _decoded(value, column) or {}
    if kind.startswith("DateTime"):
        epoch_ns(value)
        return value
    if isinstance(value, (Mapping, list)):
        return json.dumps(value, ensure_ascii=False)
    return ("1" if value else "0") if isinstance(value, bool) else str(value)


def prepare_rows(source: str, rows: Iterable[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
    """The rows of a legacy table as its target table takes them."""
    shape = {"spans": protect_span_row, "traces": curated_trace_row}.get(source, dict)
    return (shape(row) for row in rows)


__all__ = [
    "HAS_ORJSON", "MAX_INDEXED_BYTES", "PAYLOAD_INDEXED", "RESERVED_PREFIX", "RESERVED_SPAN_ATTRIBUTES", "SEARCH_INDEX_TABLE",
    "_indexed_text", "canonical_status", "coerced", "curated_trace_row", "epoch_ns", "event_list", "json_dumps", "json_dumps_bytes",
    "json_loads", "legacy_span_parts", "legacy_span_row", "mark_indexed", "prepare_rows", "protect_span_row", "search_index_row",
    "shard_span_row", "tag_list",
]

"""Exported TrajectDB rows in the shape of the legacy ClickHouse tables.

The way back of ``rows.py`` and ``tables.py``. A column is only written when the
legacy table has it, with the type it has there. What ClickHouse would take for
something else without an error (a number too large for its column, a text that
is no UUID) is refused here, by name.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from .rows import _TOTAL_TOKENS, LEGACY_ATTRIBUTE, RESERVED_PREFIX, RESERVED_SPAN_ATTRIBUTES, ROOT_MARK, TAGS_MARK, dotted, epoch_ns, is_finite, tag_list
from .tables import VECTOR_COLUMNS, VECTORS, TableSpec

_EPOCH = datetime(1970, 1, 1)
# A number from here on is a time in nanoseconds and no counter.
_A_TIME = 10**17
_MARKS = (ROOT_MARK, TAGS_MARK)
# What TrajectDB has and the legacy table has no column for is kept in
# ``attributes_extra`` under this name.
STASH_ATTRIBUTE = "fi.trajectdb"
_NAMESPACE = uuid.UUID("5d1f3c1e-6c0b-5c0e-9a57-2f0f6f3b7a11")


def clickhouse_time(ns: int, digits: int = 6) -> str:
    seconds, rest = divmod(int(ns), 10**9)
    whole = (_EPOCH + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")
    return f"{whole}.{rest:09d}"[: len(whole) + 1 + digits] if digits else whole


def plain_kind(kind: str) -> tuple[str, bool]:
    """The type inside its wrappers, and whether NULL fits in."""
    nullable = False
    while found := re.fullmatch(r"(LowCardinality|Nullable|SimpleAggregateFunction)\((.*)\)", kind):
        nullable |= found[1] == "Nullable"
        kind = found[2].split(",", 1)[1].strip() if found[1] == "SimpleAggregateFunction" else found[2]
    return kind, nullable


def time_digits(kind: str) -> int:
    found = re.match(r"DateTime64\((\d)", kind)
    return int(found[1]) if found else 0


def _uuid(value: Any, column: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise ValueError(f"{column} is not a UUID") from None


def clickhouse_value(value: Any, kind: str, column: str) -> Any:
    """``value`` as a ClickHouse column of ``kind`` takes it in JSONEachRow.
    The copy wrote NULL as an empty text, so that is what one becomes again."""
    kind, nullable = plain_kind(kind)
    if value is None or (value == "" and (nullable or not kind.startswith(("String", "FixedString", "UUID")))):
        if nullable:
            return None
        value = None
    if kind == "UUID":
        return _uuid(value, column)
    if found := re.fullmatch(r"(U?)Int(\d+)", kind):
        number = int(value or 0)
        bits = int(found[2]) - (not found[1])
        if not (0 if found[1] else -(1 << bits)) <= number < 1 << bits:
            raise ValueError(f"{column} does not fit in {kind}")
        return number
    if kind.startswith("Float"):
        return float(value or 0)
    if kind.startswith("DateTime"):
        if value is None:
            raise ValueError(f"{column} has no time")
        ns = int(value) if isinstance(value, int) or str(value).isdigit() else epoch_ns(value)
        return clickhouse_time(ns, time_digits(kind))
    if kind == "Date":
        return str(value or "1970-01-01")[:10]
    if kind.startswith(("Array", "Map", "JSON", "Tuple")):
        found = json.loads(value) if isinstance(value, str) and value.strip() else value
        return found or ([] if kind.startswith("Array") else {})
    if kind.startswith("Bool"):
        return bool(value)
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(int(value))
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


# -- spans -------------------------------------------------------------------

# legacy column -> the column of TrajectDB's spans
_SPAN_PLAIN = {
    **{name: name for name in (
        "project_id", "trace_id", "id", "parent_span_id", "name", "service_name", "status", "status_message", "model", "provider",
        "operation_name", "org_id", "workspace_id", "project_version_id", "end_user_id", "trace_session_id", "custom_eval_config_id",
        "environment", "release", "semconv_source", "eval_status", "input", "output",
    )},
    "prompt_version_id": "prompt_version", "prompt_tokens": "input_tokens", "completion_tokens": "output_tokens", "cost": "cost_usd",
}
_IDENTITY = ("project_id", "trace_id", "id")
# Columns that the server shows among the attributes under their own name.
_ECHOED_COLUMNS = ("service_name", "environment", "release")


def _object(value: Any, column: str) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else {}
        except ValueError:
            raise ValueError(f"{column} is not JSON") from None
    if value is not None and not isinstance(value, Mapping):
        raise ValueError(f"{column} is not an object")
    return dict(value or {})


def _sent_name(name: str) -> str:
    """The name the sender gave an attribute that ``_renamed`` moved away. One
    of the two marks stays away: no reader may take a sender's for the server's."""
    bare = name.removeprefix(RESERVED_PREFIX)
    return bare if bare != name and bare.lower() in RESERVED_SPAN_ATTRIBUTES and bare.lower() not in _MARKS else name


def _shown_from(name: str, value: Any, objects: tuple[Mapping[str, Any], ...]) -> bool:
    """Whether an attribute only repeats a key of the metadata, the resource or
    the extra attributes, which TrajectDB shows in the same map."""
    return any(name in found and (found[name] == value or isinstance(found[name], (Mapping, list))) for found in objects)


def _span_attributes(
    row: Mapping[str, Any], objects: tuple[Mapping[str, Any], ...], extra: dict[str, Any]
) -> tuple[dict[str, str], dict[str, Any], dict[str, int]]:
    strings: dict[str, str] = {}
    numbers: dict[str, Any] = {}
    booleans: dict[str, int] = {}
    for name, value in _object(row.get("attributes"), "attributes").items():
        if value is None or name.lower() in RESERVED_SPAN_ATTRIBUTES or name in ("metadata", LEGACY_ATTRIBUTE):
            continue
        if name in _ECHOED_COLUMNS and str(value) == str(row.get(name) or ""):
            continue
        if _shown_from(name, value, objects):
            continue
        name = _sent_name(name)
        if isinstance(value, bool):
            booleans[name] = int(value)
        elif isinstance(value, (int, float)):
            numbers[name] = value
        elif isinstance(value, str):
            strings[name] = value
        else:
            extra.setdefault(name, value)
    return strings, numbers, booleans


def _leaves(value: Mapping[str, Any]) -> int:
    return sum(_leaves(item) if isinstance(item, Mapping) and item else 1 for item in value.values())


def _events(value: Any) -> list[dict[str, Any]]:
    """As the old collector stored them: a name, a time as text, attributes."""
    events = json.loads(value) if isinstance(value, str) else value
    return [
        {"name": event.get("name") or "", "timestamp": clickhouse_time(int(event.get("timestamp_ns") or 0)), "attributes": event.get("attributes") or {}}
        for event in events or ()
    ]


def clickhouse_span_row(row: Mapping[str, Any], columns: Mapping[str, str]) -> dict[str, Any]:
    """The legacy ``spans`` row of an exported one.

    TrajectDB holds a span's attributes, metadata, resource and its own columns
    in one map. An attribute that says the same as one of the others is taken
    for the server's copy of it and left out, as ``verify`` does.
    """
    if not str(row.get("trace_id") or "") or not str(row.get("id") or row.get("span_id") or ""):
        raise ValueError("a span needs a trace_id and an id")
    start, version, ingested = (int(row.get(name) or 0) for name in ("start_ns", "_version", "ingested_at_ns"))
    if start <= 0:
        raise ValueError("a span needs a start")
    row = {**row, "id": row.get("id") or row["span_id"]}
    resource, extra = _object(row.get("resource_attrs"), "resource_attrs"), _object(row.get("attributes_extra"), "attributes_extra")
    legacy = extra.pop(LEGACY_ATTRIBUTE, None)
    legacy = dict(legacy) if isinstance(legacy, Mapping) else {}
    metadata, sent = row.get("metadata"), None
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata) if metadata.strip() else {}
        except ValueError:
            pass
    if metadata is not None and not isinstance(metadata, Mapping):
        metadata, sent = {}, row["metadata"]  # The sender's attribute of that name, any text.
    shown = (metadata or {}, dict(resource), dict(extra))
    strings, numbers, booleans = _span_attributes(row, shown, extra)
    if sent is not None:
        strings["metadata"] = sent if isinstance(sent, str) else json.dumps(sent, ensure_ascii=False)
    for name, value in (legacy.pop("not_finite", None) or {}).items():
        numbers[name] = value if value in ("nan", "inf", "-inf") else "nan"
    total = numbers.get(_TOTAL_TOKENS)
    if (label := strings.get("prompt_label_id")) and "prompt_label_id" in columns:
        legacy.setdefault("prompt_label_id", label)
        del strings["prompt_label_id"]
    created = ingested if ingested >= _A_TIME else version if version >= _A_TIME else start
    legacy_tags = legacy.pop("tags", None)
    row_tags = tag_list(row.get("tags"))
    tags_value: Any = json.dumps(row_tags, ensure_ascii=False)
    if (
        isinstance(legacy_tags, Mapping)
        and "tags" in columns
        and plain_kind(columns["tags"])[0].startswith(("String", "JSON"))
        and (not row_tags or tag_list(legacy_tags) == row_tags)
    ):
        tags_value = legacy_tags
    values: dict[str, Any] = {
        **{name: row.get(column) for name, column in _SPAN_PLAIN.items()},
        # A server that is told no type says CUSTOM; the legacy word is unknown.
        "observation_type": "unknown" if row.get("observation_type") in (None, "", "CUSTOM") else row["observation_type"],
        "start_time": start,
        "end_time": legacy.pop("end_time", None) or int(row.get("end_ns") or 0) or None,
        "latency_ms": round(float(row.get("duration_ms") or 0)),
        "total_tokens": int(total) if is_finite(total) else row.get("total_tokens"),
        "attrs_string": strings, "attrs_number": numbers, "attrs_bool": booleans,
        "resource_attrs": {_sent_name(name): value for name, value in resource.items()},
        "metadata": dict(metadata or {}),
        "tags": tags_value,
        "span_events": json.dumps(_events(row.get("events")), ensure_ascii=False),
        "created_at": created,
        "updated_at": version if version >= _A_TIME else created,
        "is_deleted": int(bool(row.get("is_deleted"))),
        "_version": version,
        **legacy,
    }
    extra = {_sent_name(name): value for name, value in extra.items()}
    out, stash = {}, {}
    for name, value in values.items():
        if name not in columns:
            if value not in (None, "", 0, [], {}) and (name, value) != ("environment", "default"):
                stash[name] = value
            continue
        kind, nullable = plain_kind(columns[name])
        if name == "environment" and not value:
            continue  # ClickHouse finds it in the attributes itself.
        if kind == "UUID" and nullable and value and name not in _IDENTITY:
            try:
                value = _uuid(value, name)
            except ValueError:
                stash[name], value = value, None
        if kind == "String" and isinstance(value, Mapping):
            value = json.dumps(value, ensure_ascii=False)
        elif kind.startswith("JSON") and value:
            # To ClickHouse {"a.b": 1} and {"a": {"b": 1}} are one path, and it
            # refuses a row with both. Of "a" beside "a.b" it shows only the one.
            flat = dotted(value)
            above = {path[:at] for path in flat for at, mark in enumerate(path) if mark == "."}
            if len(flat) != _leaves(value) or above & set(flat):
                stash[name], value = value, flat
        out[name] = clickhouse_value(value, columns[name], name)
    if stash:
        extra[STASH_ATTRIBUTE] = stash
    if "attributes_extra" in columns:
        out["attributes_extra"] = extra if plain_kind(columns["attributes_extra"])[0].startswith("JSON") else json.dumps(extra, ensure_ascii=False)
    elif extra:
        raise ValueError("the legacy spans have no attributes_extra for its nested attributes")
    return out


# -- every other table ---------------------------------------------------------

_FALCON_JSON = "result_json"
# Of a vector's row, what is computed from the rest or by the server.
_VECTOR_OWN = frozenset({"id", "metadata_json", "vector_dim", "_version", "is_deleted", "item_key", "input_type"})
_TRACE_BACK = {"id": "trace_id", "session_id": "trace_session_id", "_version": "version"}


def _vector_row(spec: TableSpec, row: Mapping[str, Any]) -> dict[str, Any]:
    """The legacy vector layout, whose key and tenant are part of its metadata."""
    vector = VECTOR_COLUMNS.get(spec.target, "vector")
    meta = _object(row.get("metadata_json"), "metadata_json")
    scope = str(row.get("eval_id") or row.get("project_id" if spec.target == "error_embeddings" else "dataset_id") or meta.get("eval_id") or "")
    for name, value in row.items():
        if name in _VECTOR_OWN or name in (vector, "eval_id") or (name == "project_id" and spec.target == "error_embeddings"):
            continue
        if meta.get(name) in (None, "") and value not in (None, "", 0):
            meta[name] = value
    texts = {
        str(name): value if value is None or isinstance(value, str) else json.dumps(value, ensure_ascii=False) if isinstance(value, (Mapping, list, bool)) else str(value)
        for name, value in meta.items()
    }
    ident = row.get("id") or uuid.uuid5(_NAMESPACE, json.dumps([spec.source, *(str(row.get(n) or "") for n in ("organization_id", "metric_id", "property", "tag"))]))
    return {
        "id": str(ident), "eval_id": scope or None, "vector": row.get(vector) or [], "metadata.key": list(texts), "metadata.value": list(texts.values()),
        "deleted": int(bool(row.get("is_deleted"))),
    }


def clickhouse_row(spec: TableSpec, columns: Mapping[str, str], row: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The legacy row of an exported one of any other table, and the filled
    columns of it that the legacy table has no place for."""
    if spec.source in VECTORS and "metadata.key" in columns:
        values, lost = _vector_row(spec, row), []
        if values["eval_id"] is None:
            values["eval_id"] = str(uuid.UUID(int=0))
    else:
        renames = _TRACE_BACK if spec.source == "traces" else spec.renames
        back = {name: renames.get(name, name) for name in columns}
        values = {name: row[column] for name, column in back.items() if column in row}
        if "deleted" in columns and "is_deleted" in row and "deleted" not in row:
            values["deleted"] = row["is_deleted"]
        used = {*back.values(), "is_deleted", "_version", "version", "ingested_at_ns"}
        if spec.source == "falcon_analysis_log" and _FALCON_JSON not in columns:
            rest = _object(row.get(_FALCON_JSON), _FALCON_JSON)
            values |= {name: value for name, value in rest.items() if name in columns}
            used.add(_FALCON_JSON)
            row = {**row, **{name: value for name, value in rest.items() if name not in columns}}
        lost = sorted(name for name, value in row.items() if name not in used and value not in (None, "", 0, "0", "[]", "{}", [], {}))
    return {name: clickhouse_value(value, columns[name], name) for name, value in values.items() if name in columns}, lost


__all__ = ["STASH_ATTRIBUTE", "clickhouse_row", "clickhouse_span_row", "clickhouse_time", "clickhouse_value", "plain_kind", "time_digits"]

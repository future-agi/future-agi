"""V1 to V7 against the two live stores.

For spans the source side is built from the legacy rows here and not from what
the copier made of them, so a mistake in the copier is a difference. The other
tables, whose columns only change name or type, share the copier's reader. Every
level says how much it compared: one that compared nothing did not pass.
Mismatches name rows by id and columns by name, never a customer's content.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from . import engine as mig_engine
from .adapters import AdapterError, ClickHouseSource, TrajectDBTarget, Undecodable, batches, in_order, sql_name, sql_text
from .content import item_reader, with_full_content
from .engine import (
    Plan, Superseded, Table, TablePart, TableReader, Unit, _partition_columns, _retry_transient, _table_parts,
    canonical, differences, keys_listed, read_spans, span_units,
)
from .journal import EXIT_DRIFT, EXIT_PASS, EXIT_PREFLIGHT_FAIL
from .postgres import PostgresError
from .quarantine import ROW_ERRORS, Quarantine, reason_of, row_identity, span_identity
from .routing import ROUTING_MAP
from .rows import (
    LEGACY_ATTRIBUTE, RESERVED_PREFIX, RESERVED_SPAN_ATTRIBUTES, SPAN_COLUMNS, dotted, epoch_ns,
    json_dumps_bytes, json_loads,
)
from .tables import SPANS, TENANT_COLUMNS, VECTOR_COLUMNS, VECTORS, TableSpec, spec_for
from .vector_etl import vector_sha256

LEVELS = ("V1", "V2", "V3", "V4", "V5", "V6", "V7")
PASS, DRIFT, NOT_RUN, SKIPPED, ERROR = "PASS", "DRIFT", "NOT_RUN", "SKIPPED", "ERROR"
_SHOWN = 20
# Spans of one read from the target. TrajectDB finds the spans of a few hundred
# ids through its index; for more of them at once the time per span grows.
_PAGE = 500
_ERRORS = ("ERROR", "FAILED", "FAIL")
_CANONICAL_STATUS = {"ok": "OK", "error": "ERROR", "unset": "UNSET", "failed": "ERROR", "fail": "ERROR"}


def _canonical_status(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "UNSET"
    return _CANONICAL_STATUS.get(text.lower(), text)


@dataclass
class Level:
    level: str
    what: str
    checked: int = 0
    mismatches: int = 0
    examples: list[dict[str, Any]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    not_run: str = ""
    skipped: str = ""
    # Why a part could not be compared. That says nothing about the rows.
    error: str = ""

    @property
    def status(self) -> str:
        if self.mismatches:
            return DRIFT
        if self.error:
            return ERROR
        if self.skipped:
            return SKIPPED
        return NOT_RUN if self.not_run or not self.checked else PASS

    def differ(self, **example: Any) -> None:
        self.mismatches += 1
        self.examples.append(example)
        self.examples.sort(key=lambda found: json.dumps(found, sort_keys=True, default=str, ensure_ascii=False))
        del self.examples[_SHOWN:]

    def as_dict(self) -> dict[str, Any]:
        out = {"level": self.level, "what": self.what, "status": self.status, "checked": self.checked, "mismatches": self.mismatches}
        for name in ("examples", "details", "not_run", "skipped", "error"):
            if value := getattr(self, name):
                out[name] = value
        if self.status == NOT_RUN and not self.not_run:
            out["not_run"] = "nothing was compared"
        return out


@dataclass
class Verification:
    levels: list[Level]
    rows: int
    tables: dict[str, int]
    drifted_units: list[str]
    drifted_tables: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        found = {level.status for level in self.levels}
        if DRIFT in found:
            return EXIT_DRIFT
        if {NOT_RUN, ERROR} & found or PASS not in found or self.rows == 0:
            return EXIT_PREFLIGHT_FAIL
        return EXIT_PASS

    @property
    def status(self) -> str:
        unfinished = ERROR if any(level.status == ERROR for level in self.levels) else NOT_RUN
        return {EXIT_PASS: PASS, EXIT_DRIFT: DRIFT}.get(self.exit_code, unfinished)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "rows_compared": self.rows, "tables": self.tables,
            "drifted_units": len(self.drifted_units), "levels": [level.as_dict() for level in self.levels],
        }


# -- one span, as each store means it ------------------------------------------

# Attributes the server or the copier writes beside the sender's own.
_ECHOED = RESERVED_SPAN_ATTRIBUTES | {
    "metadata", "service_name", "environment", "release", "prompt_version", "trace_name", "gen_ai.usage.total_tokens", LEGACY_ATTRIBUTE,
}
_TEXT = (
    "parent_span_id", "name", "service_name", "status", "status_message", "model", "provider", "operation_name", "org_id",
    "project_version_id", "end_user_id", "trace_session_id", "custom_eval_config_id", "eval_status", "semconv_source",
)
_OPTIONAL = ("environment", "release", "workspace_id")  # Not in every legacy schema.
_TARGET_COLUMNS = (
    "project_id", "trace_id", "span_id", "observation_type", "start_ns", "end_ns", "input_tokens", "output_tokens", "cost_usd",
    "prompt_version", "tags", "events", "attributes", "metadata", "resource_attrs", "attributes_extra", "input", "output", "_version",
    *_TEXT, *_OPTIONAL,
)


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json_loads(value) if value.strip() else {}
    return dict(value or {})


def _json(value: Any) -> Any:
    """TrajectDB shows the sender's attribute, any text, for an empty column."""
    try:
        return json_loads(value) if isinstance(value, str) and value.strip() else value or {}
    except ValueError:
        return value


def _array(value: Any) -> list[Any]:
    if isinstance(value, str):
        value = json_loads(value) if value.strip() else []
    if value is None:
        return []
    if isinstance(value, Mapping):
        values = value.get("values")
        return list(values) if isinstance(values, list) else []
    if not isinstance(value, list):
        raise ValueError("tags is not a list")
    return list(value)


def _event_array(value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, str):
        value = json_loads(value) if value.strip() else []
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(event, Mapping) for event in value):
        raise ValueError("span_events is not a list of objects")
    return value


def _event_time_ns(event: Mapping[str, Any]) -> int:
    for key in ("timestamp_ns", "time_unix_nano", "timeUnixNano"):
        if key in event and event[key] not in (None, ""):
            raw = event[key]
            if isinstance(raw, bool):
                raise ValueError(f"{key} cannot be a boolean")
            if isinstance(raw, float) and not math.isfinite(raw):
                raise ValueError(f"{key} is not finite")
            ns = int(raw)
            if ns == 0:
                continue
            if not 0 < ns < (1 << 63):
                raise ValueError(f"{key} is out of range")
            return ns
    for key in ("timestamp", "time"):
        if key in event and isinstance(event[key], bool):
            raise ValueError("event timestamp cannot be a boolean")
    value = event["timestamp"] if "timestamp" in event and event["timestamp"] not in (None, "", 0) else event.get("time")
    if value in (None, ""):
        return 0
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
            value = int(text) if "." not in text else float(text)
        else:
            return epoch_ns(text)
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError("event timestamp is not finite")
        if value == 0:
            return 0
        for scale in (10**9, 10**6, 10**3, 1):
            scaled = value * scale
            if math.isfinite(scaled) and 10**17 < scaled < (1 << 63):
                ns = int(scaled)
                if 10**17 < ns < (1 << 63):
                    return ns
        raise ValueError("event timestamp is out of range")
    raise ValueError("event timestamp must be a time or epoch number")


_ANY_VALUE_KEYS = frozenset({
    "string_value", "stringValue",
    "int_value", "intValue",
    "double_value", "doubleValue",
    "bool_value", "boolValue",
})


def _tag_names(tags: Iterable[Any]) -> list[str]:
    names: list[str] = []
    for tag in tags:
        item = tag
        if isinstance(tag, Mapping):
            if isinstance(tag.get("name"), str):
                item = tag["name"]
            elif len(tag) == 1:
                key, val = next(iter(tag.items()))
                if key in _ANY_VALUE_KEYS:
                    if val is None:
                        item = None
                    elif key in ("string_value", "stringValue") and isinstance(val, str):
                        item = val
                    elif key in ("int_value", "intValue") and isinstance(val, (int, str)) and not isinstance(val, bool):
                        item = val
                    elif key in ("double_value", "doubleValue") and isinstance(val, (int, float, str)) and not isinstance(val, bool):
                        item = None if isinstance(val, float) and not math.isfinite(val) else val
                    elif key in ("bool_value", "boolValue") and isinstance(val, bool):
                        item = val
        if item in ("", None):
            continue
        names.append(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))
    return names


def _digest(value: Any) -> str:
    if isinstance(value, str):
        return hashlib.sha256(value.encode()).hexdigest()
    return hashlib.sha256(json_dumps_bytes(value, sort_keys=True, allow_nan=True)).hexdigest()


def _plain(value: Any) -> Any:
    """1, 1.0 and true are one attribute value; text never is a number."""
    if isinstance(value, (bool, int, float)):
        return float(value)
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    return [_plain(v) for v in value] if isinstance(value, list) else value


def _metadata(column: Any, attribute: Any) -> tuple[Any, Any]:
    """The metadata a reader of the span gets, and the attribute's own value
    where that says something else."""
    column, sent = _object(column), attribute
    if isinstance(sent, str):
        try:
            sent = json.loads(sent)
        except ValueError:
            pass
    if attribute is None or not column:
        return column or (sent if sent not in (None, "") else {}), None
    if not isinstance(sent, dict):
        return column, attribute
    return {**sent, **column}, attribute if {**column, **sent} != {**sent, **column} else None


def _keys(value: Any) -> set[str]:
    return set(value) if isinstance(value, dict) else set()


def _microseconds(ns: Any) -> int:
    return int(ns or 0) // 1000


def _span(common: dict[str, Any], tags: list[Any], events: list[Any], attributes: dict[str, Any], optional: dict[str, Any]) -> dict[str, Any]:
    return {
        **common,
        "tags": _digest(_tag_names(tags)),
        "events": _digest([(str(e.get("name") or ""), _microseconds(_event_time_ns(e))) for e in events]),
        "attributes": _digest(_plain(attributes)),
        **optional,
    }


def source_span(row: Mapping[str, Any]) -> dict[str, Any]:
    resource = dotted(_object(row.get("resource_attrs")))
    # A nan or inf, which comes as text or null, is kept beside the numbers.
    numbers = {k: v for k, v in (row.get("attrs_number") or {}).items() if isinstance(v, (int, float)) and math.isfinite(v)}
    attributes = {**(row.get("attrs_string") or {}), **numbers, **(row.get("attrs_bool") or {})}
    stored_extra = _object(row.get("attributes_extra"))
    both = bool(_object(row.get("metadata")))
    if both:
        if "metadata" in attributes:
            sent = attributes["metadata"]
        elif "metadata" in resource:
            sent = resource.pop("metadata")
        elif "metadata" in stored_extra:
            sent = stored_extra.pop("metadata")
        else:
            sent = None
    else:
        if "metadata" in attributes:
            sent = attributes["metadata"]
        elif "metadata" in resource:
            sent = resource["metadata"]
        elif "metadata" in stored_extra:
            sent = stored_extra["metadata"]
        else:
            sent = None
    metadata, apart = _metadata(row.get("metadata"), sent)
    if apart is not None:
        stored_extra["metadata"] = apart
    # TrajectDB holds the three in one map, and names no sender may use apart.
    # It also shows those of the metadata, the resource and the extra ones there;
    # each of the three is compared by itself.
    extra = {(RESERVED_PREFIX + k if k.lower() in RESERVED_SPAN_ATTRIBUTES else k): v for k, v in stored_extra.items()}
    own = {k: v for k, v in attributes.items() if k.lower() not in _ECHOED and k not in _keys(metadata) and k not in resource}
    own |= {RESERVED_PREFIX + k: v for k, v in attributes.items() if k.lower() in RESERVED_SPAN_ATTRIBUTES}
    own = {k: v for k, v in own.items() if k not in extra}
    return _span(
        {
            **{name: str(row.get(name) or "") for name in _TEXT},
            # As the application and TrajectDB canonicalize OTel statuses.
            "status": _canonical_status(row.get("status")),
            # All zeros is OpenTelemetry's way to say that there is none.
            "parent_span_id": str(row.get("parent_span_id") or "") if str(row.get("parent_span_id") or "").strip("0") else "",
            "observation_type": str(row.get("observation_type") or "unknown").lower(),
            "start": _microseconds(epoch_ns(row["start_time"])),
            # TrajectDB moves an end before the start, as clocks that disagree give, to the start.
            "end": max(_microseconds(epoch_ns(row["end_time"])), _microseconds(epoch_ns(row["start_time"]))) if row.get("end_time") else None,
            "input_tokens": max(int(row.get("prompt_tokens") or 0), 0),
            "output_tokens": max(int(row.get("completion_tokens") or 0), 0),
            "cost": cost if math.isfinite(cost := float(row.get("cost") or 0)) else 0.0,
            "prompt_version": str(row.get("prompt_version_id") or ""),
            "input": _digest(str(row.get("input") or "")),
            "output": _digest(str(row.get("output") or "")),
            "metadata": _digest(_plain(metadata)),
            "resource": _digest(_plain({(RESERVED_PREFIX + k if k.lower() in RESERVED_SPAN_ATTRIBUTES else k): v for k, v in resource.items()})),
            "extra": _digest(_plain(extra)),
            "version": int(row.get("_version") or 0),
        },
        _array(row.get("tags")), _event_array(row.get("span_events")), own,
        {name: str(row.get(name) or "") for name in _OPTIONAL if name in row},
    )


def target_span(row: Mapping[str, Any], optional: Iterable[str], *, has_end: bool) -> dict[str, Any]:
    metadata, resource = _json(row.get("metadata")), _object(row.get("resource_attrs"))
    extra = _object(row.get("attributes_extra"))
    extra.pop(LEGACY_ATTRIBUTE, None)
    attributes = {
        k: v for k, v in _object(row.get("attributes")).items()
        if v is not None and k.lower() not in _ECHOED and k not in _keys(metadata) and k not in resource and k not in extra
    }
    return _span(
        {
            **{name: str(row.get(name) or "") for name in _TEXT},
            "observation_type": str(row.get("observation_type") or "").lower(),
            "start": _microseconds(row["start_ns"]),
            "end": _microseconds(row.get("end_ns")) if has_end else None,
            "input_tokens": int(row.get("input_tokens") or 0),
            "output_tokens": int(row.get("output_tokens") or 0),
            "cost": float(row.get("cost_usd") or 0),
            "prompt_version": str(row.get("prompt_version") or ""),
            "input": _digest(str(row.get("input") or "")),
            "output": _digest(str(row.get("output") or "")),
            "metadata": _digest(_plain(metadata)),
            "resource": _digest(_plain(resource)),
            "extra": _digest(_plain(extra)),
            "version": int(row.get("_version") or 0),
        },
        _array(row.get("tags")), _event_array(row.get("events")), attributes,
        {name: str(row.get(name) or "") for name in optional},
    )


def _target_spans(target: TrajectDBTarget, unit: Unit, page: int, workers: int = 1) -> Iterator[dict[str, Any]]:
    """The unit in the order of ``read_spans``, in bounded parts.

    For a page of ``ORDER BY trace_id, span_id LIMIT n`` TrajectDB sorts the
    whole day, again for each page. Its ids alone come from the index at once,
    and so do the spans of a few ids. So the ids are listed and sorted here, and
    ``workers`` read their spans, a part ahead of the comparison.
    """
    columns = ", ".join(f"`{name}`" for name in _TARGET_COLUMNS)
    ids = sorted((row["trace_id"], row["span_id"]) for row in target.query(f"SELECT trace_id, span_id FROM spans WHERE {unit.target_where()}"))

    def read(part: list[tuple[str, str]]) -> list[dict[str, Any]]:
        wanted = set(part)
        try:
            found = [
                row for row in target.query(f"SELECT {columns} FROM spans WHERE {unit.target_where()} AND {keys_listed(('trace_id', 'span_id'), part, joined=False)}")
                if (row["trace_id"], row["span_id"]) in wanted
            ]
        except AdapterError as exc:
            if not exc.too_heavy or len(part) == 1:
                raise
            half = len(part) // 2  # Large contents: fewer at a time.
            return read(part[:half]) + read(part[half:])
        return sorted(found, key=lambda row: (row["trace_id"], row["span_id"]))

    for rows in in_order(read, batches(ids, page), workers):
        yield from rows


class Unreadable(dict):
    """A legacy span that cannot be converted and that no copy set aside."""

    reason = ""


def _paired(left: Iterator[Any], right: Iterator[Any], left_key: Callable, right_key: Callable) -> Iterator[tuple[Any, Any]]:
    """Two streams in one order, side by side, ``None`` where one lacks a row."""
    a, b = next(left, None), next(right, None)
    while a is not None or b is not None:
        if b is None or (a is not None and left_key(a) < right_key(b)):
            yield a, None
            a = next(left, None)
        elif a is None or right_key(b) < left_key(a):
            yield None, b
            b = next(right, None)
        else:
            yield a, b
            a, b = next(left, None), next(right, None)


class _Hash:
    """The same for the same rows in any order, in constant memory."""

    def __init__(self) -> None:
        self.rows, self.xor, self.sum = 0, 0, 0

    def add(self, key: Any, row: Any) -> None:
        try:
            payload = json_dumps_bytes([key, row], sort_keys=True, allow_nan=True)
        except TypeError:
            payload = json.dumps([key, row], sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode()
        number = int.from_bytes(hashlib.sha256(payload).digest(), "big")
        self.rows, self.xor, self.sum = self.rows + 1, self.xor ^ number, (self.sum + number) % (1 << 256)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Hash) and (self.rows, self.xor, self.sum) == (other.rows, other.xor, other.sum)


def _merge_level(target: Level, found: Level) -> None:
    target.checked += found.checked
    target.mismatches += found.mismatches
    if found.examples:
        target.examples.extend(found.examples)
        target.examples.sort(key=lambda value: json.dumps(value, sort_keys=True, default=str, ensure_ascii=False))
        del target.examples[_SHOWN:]
    target.details.update(found.details)
    if found.error:
        target.error = found.error


def verify_table_slice(
    source: ClickHouseSource,
    target: TrajectDBTarget,
    spec: TableSpec,
    table: Table,
    target_table: Table,
    known: set[str],
    *,
    extra_where: str = "",
    batch_workers: int = 1,
    go_on: Callable[[], None] = lambda: None,
) -> tuple[int, int, int, int, int, Level, Level]:
    """Verify one slice (whole table or disjoint key partition) of a non-span table."""
    def run_slice() -> tuple[int, int, int, int, int, Level, Level]:
        v4 = Level("V4", "every column of sampled rows")
        v7 = Level("V7", "vectors, nearest neighbours and tenants")
        aside = unreadable = read = wrong = 0

        def cannot(raw: Mapping[str, Any], error: Exception) -> None:
            nonlocal aside, unreadable
            if row_identity(raw) in known:
                aside += 1
                return
            unreadable += 1
            v4.differ(table=spec.source, row=reader.ids(raw), cannot_be_read=reader.reason(error))

        def taken() -> Iterator[dict[str, Any]]:
            nonlocal aside
            for raw, row in reader.live_rows(extra_where=extra_where):
                if known and row_identity(raw) in known:  # TrajectDB refused it.
                    aside += 1
                else:
                    yield row

        reader = TableReader(source, spec, table, target_table, bad=cannot)
        columns = reader.target.columns
        vector = VECTOR_COLUMNS.get(spec.target, "vector") if spec.source in VECTORS else ""
        tenant = TENANT_COLUMNS.get(spec.target, "organization_id")

        def compare_batch(batch: list[dict[str, Any]], stored: Mapping[tuple[str, ...], list[dict[str, Any]]]) -> None:
            nonlocal read, wrong
            for row in batch:
                read += 1
                found = stored.get(reader.key(row), [])
                columns_off = min((differences(row, old, columns) for old in found), key=len, default=None)
                if reader.version and not columns_off and found and not any(int(old[reader.version]) == row[reader.version] for old in found):
                    columns_off = [reader.version]
                if columns_off or columns_off is None:
                    wrong += 1
                    v4.differ(table=spec.source, key=_digest(repr(reader.key(row)))[:16], missing_in="" if found else "target", columns=columns_off or [])
                if vector and vector in columns:
                    v7.checked += 1
                    if not found:
                        v7.differ(table=spec.source, reason="missing", key=_digest(repr(reader.key(row)))[:16])
                    elif all(vector_sha256(old.get(vector) or []) != vector_sha256(row[vector]) for old in found):
                        v7.differ(table=spec.source, reason="float32 bytes", key=_digest(repr(reader.key(row)))[:16])
                    elif all(str(old.get(tenant) or "") != str(row.get(tenant) or "") for old in found):
                        v7.differ(table=spec.source, reason="tenant", key=_digest(repr(reader.key(row)))[:16])

        if batch_workers <= 1:
            for batch in batches(taken(), 500):
                go_on()
                compare_batch(batch, reader.lookup(target, batch))
        else:
            def fetch_stored(batch: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[tuple[str, ...], list[dict[str, Any]]]]:
                go_on()
                return batch, reader.lookup(target, batch)

            for batch, stored in in_order(fetch_stored, batches(taken(), 500), batch_workers):
                go_on()
                compare_batch(batch, stored)

        return read, wrong, aside, unreadable, reader.same_key, v4, v7

    return _retry_transient(source, run_slice)


class Verifier:
    def __init__(
        self,
        source: ClickHouseSource,
        target: TrajectDBTarget,
        plan: Plan,
        source_inventory: Mapping[str, Table],
        target_inventory: Mapping[str, Table],
        *,
        sample: int = 10_000,
        page: int = _PAGE,
        vector_queries: int = 5,
        mirror_parity: Callable[[], tuple[bool, dict[str, Any]]] | None = None,
        skip_postgres: str = "",
        quarantine: Quarantine | None = None,
        workers: int = 1,
        processes: int = 1,
    ):
        self.quarantine, self.workers, self.processes = quarantine, workers, processes
        self.aside: list[dict[str, Any]] = []  # The spans the copy set aside.
        self.source, self.target, self.plan = source, target, plan
        self.sources, self.targets = source_inventory, target_inventory
        self.sample, self.page, self.vector_queries = sample, page, vector_queries
        self.mirror_parity, self.skip_postgres = mirror_parity, skip_postgres
        self.levels = {
            "V1": Level("V1", "live rows by project and day, and by table"),
            "V2": Level("V2", "tokens, cost, errors and traces by project and day"),
            "V3": Level("V3", "streamed SHA-256 of every row"),
            "V4": Level("V4", "every column of sampled rows"),
            "V5": Level("V5", "answers to the same questions"),
            "V6": Level("V6", "PostgreSQL rows against their mirror"),
            "V7": Level("V7", "vectors, nearest neighbours and tenants"),
        }
        self.compared: dict[str, int] = {}
        self.drifted: list[str] = []
        self.drifted_tables: list[str] = []

    def run(self, levels: Iterable[str]) -> Verification:
        wanted = list(dict.fromkeys(levels))
        if not wanted or set(wanted) - set(LEVELS):
            raise ValueError(f"levels are {', '.join(LEVELS)}")
        rows = {"V1", "V2", "V3", "V4"} & set(wanted)
        for spec in self.plan.copied:
            if spec.source == SPANS:
                if rows or "V5" in wanted:
                    self._spans_parallel(self.sources[SPANS]) if self.processes > 1 else self._spans(self.sources[SPANS])
            elif rows or (spec.source in VECTORS and "V7" in wanted):
                self._table(spec)
        self._left_over()
        if "V5" in wanted:
            self._questions()
        if "V6" in wanted:
            self._mirror()
        if "V7" in wanted:
            self._vectors()
        return Verification([self.levels[name] for name in wanted], sum(self.compared.values()), dict(self.compared), self.drifted, sorted(set(self.drifted_tables)))

    # -- spans ---------------------------------------------------------------

    def _spans(
        self, table: Table, *, units: Mapping[Unit, Mapping[str, int]] | None = None,
        superseded: Superseded | None = None, include_total: bool = True,
    ) -> None:
        v1, v2, v3, v4 = (self.levels[name] for name in ("V1", "V2", "V3", "V4"))
        superseded = self.superseded = superseded or Superseded(self.source)
        units = units if units is not None else span_units(self.source, superseded)
        optional = [name for name in _OPTIONAL if name in table.columns]
        total = sum(mark["n"] for mark in units.values())
        every = max(total // self.sample, 1) if self.sample else 0
        v1.details["superseded_spans_not_copied"] = superseded.count
        self.compared[SPANS] = 0
        for unit, mark in units.items():
            before = v1.mismatches + v2.mismatches + v3.mismatches + v4.mismatches
            aside_before = len(self.aside)
            hashes = _Hash(), _Hash()
            sums = {"tokens_in": 0, "tokens_out": 0, "errors": 0}
            costs, traces = [], set()
            for left, right in _paired(
                self._source_spans(table, unit, superseded), _target_spans(self.target, unit, self.page, self.workers),
                lambda row: (row["trace_id"], row["id"]), lambda row: (row["trace_id"], row["span_id"]),
            ):
                name = (left or right)["trace_id"], left["id"] if left else right["span_id"]
                a = b = None
                if left:
                    try:
                        a = None if isinstance(left, Unreadable) else source_span(left)
                    except ROW_ERRORS as exc:
                        left, a = Unreadable(left), None
                        left.reason = reason_of(exc, SPAN_COLUMNS)
                    if a is None:  # It never can be equal, and it is no excuse either.
                        hashes[0].add(name, left.reason)
                        v4.checked += 1
                        v4.differ(table=SPANS, unit=unit.name, trace_id=name[0], span_id=name[1], cannot_be_read=left.reason)
                        continue
                    hashes[0].add(name, a)
                    sums["tokens_in"] += a["input_tokens"]
                    sums["tokens_out"] += a["output_tokens"]
                    sums["errors"] += a["status"].upper() in _ERRORS
                    costs.append(a["cost"])
                    traces.add(left["trace_id"])
                if right:
                    b = target_span(right, optional, has_end=bool(left is None or left.get("end_time")))
                    hashes[1].add(name, b)
                if every and int(_digest(repr(name))[:8], 16) % every == 0:
                    v4.checked += 1
                    if a != b:
                        columns = sorted(c for c in a if a[c] != b.get(c)) if a and b else []
                        v4.differ(table=SPANS, unit=unit.name, trace_id=name[0], span_id=name[1],
                                  missing_in="" if a and b else "target" if a else "source", columns=columns)
            stored = self.target.one(
                "SELECT count() AS n, sum(input_tokens) AS tokens_in, sum(output_tokens) AS tokens_out, sum(cost_usd) AS cost,"
                f" uniqExact(trace_id) AS traces FROM spans WHERE {unit.target_where()}"
            )
            failed = self.target.one(
                f"SELECT count() AS n FROM spans WHERE {unit.target_where()} AND status IN ({', '.join(map(sql_text, _ERRORS))})"
            )
            v1.checked += 1
            counts = {"source": mark["n"] - (len(self.aside) - aside_before), "source_read": hashes[0].rows, "target": int(stored["n"]), "target_read": hashes[1].rows}
            if len(set(counts.values())) != 1:
                v1.differ(table=SPANS, unit=unit.name, **counts)
            v2.checked += 1
            here = {**sums, "traces": len(traces)}
            there = {name: int(stored[name] or 0) for name in ("tokens_in", "tokens_out", "traces")} | {"errors": int(failed["n"])}
            cost, stored_cost = math.fsum(costs), float(stored["cost"] or 0)
            if here != there or not math.isclose(cost, stored_cost, rel_tol=1e-9, abs_tol=1e-9):
                v2.differ(table=SPANS, unit=unit.name, source={**here, "cost": cost}, target={**there, "cost": stored_cost})
            v3.checked += hashes[0].rows
            if hashes[0] != hashes[1]:
                v3.differ(table=SPANS, unit=unit.name, source=f"{hashes[0].xor:064x}", target=f"{hashes[1].xor:064x}")
            self.compared[SPANS] += hashes[0].rows
            if v1.mismatches + v2.mismatches + v3.mismatches + v4.mismatches != before:
                self.drifted.append(unit.name)
        if include_total:
            v1.checked += 1
            stored = int(self.target.one("SELECT count() AS n FROM spans")["n"])
            if stored != total - len(self.aside):  # Also finds spans of a project or day the source lacks.
                v1.differ(table=SPANS, unit="all", source=total - len(self.aside), target=stored)
            self._note_aside(SPANS, len(self.aside))

    def _spans_parallel(self, table: Table) -> None:
        """Compare span units in spawned processes, then merge their levels."""
        from .parallel import Work, in_processes, verify_part

        superseded = self.superseded = Superseded(self.source)
        units = span_units(self.source, superseded)
        if not units:
            return self._spans(table, units=units, superseded=superseded)
        known = tuple(self.quarantine.known(SPANS)) if self.quarantine else ()
        ordered = list(units.items())
        groups = [[] for _ in range(min(self.processes, len(ordered)))]
        for at, item in enumerate(ordered):
            groups[at % len(groups)].append(item)
        work = Work(
            self.source, table, superseded, self.target, verify_plan=Plan(), verify_sources=self.sources, verify_targets=self.targets,
            verify_sample=self.sample, verify_page=self.page, verify_workers=self.workers, verify_known_spans=known,
        )
        self.levels["V1"].details["superseded_spans_not_copied"] = superseded.count
        self.compared[SPANS] = 0
        for _, done in in_processes(verify_part, groups, work, self.processes):
            for name, found in done.verify_levels.items():
                current = self.levels[name]
                current.checked += found.checked
                current.mismatches += found.mismatches
                current.examples.extend(found.examples)
                current.examples.sort(key=lambda value: json.dumps(value, sort_keys=True, default=str, ensure_ascii=False))
                del current.examples[_SHOWN:]
                current.details.update(found.details)
                if found.error:
                    current.error = found.error
            for name, count in done.verify_compared.items():
                self.compared[name] = self.compared.get(name, 0) + count
            self.drifted.extend(done.verify_drifted)
            self.aside.extend(done.verify_aside)
        self.levels["V1"].checked += 1
        total = sum(mark["n"] for mark in units.values())
        stored = int(self.target.one("SELECT count() AS n FROM spans")["n"])
        if stored != total - len(self.aside):
            self.levels["V1"].differ(table=SPANS, unit="all", source=total - len(self.aside), target=stored)
        self._note_aside(SPANS, len(self.aside))
        self.drifted = sorted(set(self.drifted))

    def _note_aside(self, table: str, count: int) -> None:
        if count:
            self.levels["V1"].details.setdefault("quarantined_not_copied", {})[table] = count

    def _source_spans(self, table: Table, unit: Unit, superseded: Superseded) -> Iterator[dict[str, Any]]:
        """The unit without the spans that the copy set aside in this version.
        What is wrong with a span is no excuse here: only that list is one."""
        fetch = item_reader(self.source)
        known = self.quarantine.known(SPANS, unit.name) if self.quarantine else set()
        cursor: tuple[str, str] | None = None
        retries = max(int(getattr(self.source, "retries", 0) or 0), 0)
        max_total_retries = max(retries * 10, 50)
        sleep = getattr(self.source, "_sleep", time.sleep)
        def emit_batch(batch: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
            read, wrong = [], {}

            def cannot(row: Mapping[str, Any], error: Exception, wrong: dict = wrong) -> None:
                wrong[row["trace_id"], row["id"]] = reason_of(error, SPAN_COLUMNS)

            for row in batch:
                if known and span_identity(row) in known:
                    self.aside.append(row)
                    continue
                if isinstance(row, Undecodable):
                    cannot(row, ValueError("its text is not UTF-8"))
                read.append(row)
            whole = {
                (row["trace_id"], row["id"]): row
                for row in with_full_content([row for row in read if not isinstance(row, Undecodable)], fetch, cannot)
            }
            for row in read:
                key = row["trace_id"], row["id"]
                if key in wrong:
                    row = Unreadable(row)
                    row.reason = wrong[key]
                yield whole.get(key, row)

        attempt = total_retries = 0
        while True:
            dropped = superseded.reader()
            chunk: list[dict[str, Any]] = []
            try:
                for row in read_spans(self.source, table, unit, after=cursor):
                    if dropped(row):
                        continue
                    chunk.append(row)
                    if len(chunk) >= 500:
                        yield from emit_batch(chunk)
                        cursor = (chunk[-1]["trace_id"], chunk[-1]["id"])
                        chunk = []
                        attempt = 0
                if chunk:
                    yield from emit_batch(chunk)
                    cursor = (chunk[-1]["trace_id"], chunk[-1]["id"])
                    chunk = []
                return
            except AdapterError as exc:
                if not exc.transient or total_retries >= max_total_retries:
                    raise
                if chunk:
                    yield from emit_batch(chunk)
                    cursor = (chunk[-1]["trace_id"], chunk[-1]["id"])
                    chunk = []
                    attempt = 0
                if attempt >= retries:
                    raise
                attempt += 1
                total_retries += 1
                sleep(min(0.25 * 2**attempt, 10.0))

    # -- every other table ---------------------------------------------------

    def _table(self, spec: Any) -> None:
        v1, v3, v4, v7 = (self.levels[name] for name in ("V1", "V3", "V4", "V7"))
        before = v1.mismatches + v3.mismatches + v4.mismatches + v7.mismatches
        known = self.quarantine.known(spec.source) if self.quarantine else set()
        table = self.sources[spec.source]
        target = self.targets[spec.target]
        parts: list[TablePart] = []
        if (self.processes > 1 or self.workers > 1) and table.rows >= mig_engine.TABLE_CHUNK_THRESHOLD:
            part_cols = _partition_columns(spec, table, target)
            if part_cols:
                try:
                    parts = _table_parts(
                        self.source, spec, table, target, part_cols, "", False, mig_engine.TABLE_PART_ROWS
                    )
                except AdapterError as exc:
                    if "not UTF-8" not in str(exc):
                        raise
                    parts = []

        read = wrong = aside = unreadable = same_key = 0
        if len(parts) > 1 and self.processes > 1:
            from .parallel import Work, in_processes, verify_table_part

            work = Work(
                self.source, table, None, self.target, table_spec_source=spec.source, table_target=target,
                verify_known_table=tuple(sorted(known)),
            )
            for _, done in in_processes(verify_table_part, parts, work, self.processes):
                if not done.finished:
                    continue
                read += done.verify_table_read
                wrong += done.verify_table_wrong
                aside += done.verify_table_aside
                unreadable += done.verify_table_unreadable
                same_key += done.verify_table_same_key
                if "V4" in done.verify_levels:
                    _merge_level(v4, done.verify_levels["V4"])
                if "V7" in done.verify_levels:
                    _merge_level(v7, done.verify_levels["V7"])
        elif len(parts) > 1 and self.workers > 1:
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                futures = [
                    pool.submit(
                        verify_table_slice, self.source, self.target, spec, table, target, known,
                        extra_where=part.where_sql, batch_workers=1,
                    )
                    for part in parts
                ]
                for future in futures:
                    r_n, w_n, a_n, u_n, sk_n, pv4, pv7 = future.result()
                    read += r_n
                    wrong += w_n
                    aside += a_n
                    unreadable += u_n
                    same_key += sk_n
                    _merge_level(v4, pv4)
                    _merge_level(v7, pv7)
        else:
            batch_workers = self.workers if table.rows >= mig_engine.TABLE_CHUNK_THRESHOLD and self.workers > 1 else 1
            read, wrong, aside, unreadable, same_key, pv4, pv7 = verify_table_slice(
                self.source, self.target, spec, table, target, known, extra_where="", batch_workers=batch_workers,
            )
            _merge_level(v4, pv4)
            _merge_level(v7, pv7)

        columns = target.columns
        live = " WHERE is_deleted = 0" if "is_deleted" in columns else ""
        count = "count()"
        if spec.merged:  # Its rows are partial: one key can have several.
            # One tuple: of several arguments TrajectDB counts the first and
            # says nothing of the others.
            count = "uniqExact((" + ", ".join(f"`{name}`" for name in target.key) + "))"
        there = int(self.target.one(f"SELECT {count} AS n FROM {sql_name(spec.target)}{target.final}{live}")["n"])
        # Counted by the source itself as well, in case the reader lost a row.
        flag = f" WHERE `{table.deleted}` = 0" if table.deleted else ""
        raw = int(self.source.one(f"SELECT count() AS n FROM {sql_name(spec.source)}{table.final}{flag}")["n"]) - same_key - aside
        v1.checked += 1
        if not raw == there == read + unreadable:
            v1.differ(table=spec.source, source=raw, source_read=read + unreadable, target=there)
        self._note_aside(spec.source, aside)
        v3.checked += read
        v4.checked += read
        if wrong or unreadable:
            v3.differ(table=spec.source, rows=wrong + unreadable)
        if v1.mismatches + v3.mismatches + v4.mismatches + v7.mismatches != before:
            self.drifted_tables.append(spec.source)
        self.compared[spec.source] = read

    def _left_over(self) -> None:
        """A target table whose source has no rows must be empty as well."""
        v1, copied = self.levels["V1"], {spec.target for spec in self.plan.copied}
        for name in ROUTING_MAP:
            spec = spec_for(name)
            if spec is None or spec.source == SPANS or spec.target in copied or name in self.plan.accepted_loss or name in self.plan.rebuilt:
                continue
            table = self.targets.get(spec.target)
            if table is None or table.engine in ("View", "NativeRollup", "Dictionary"):
                continue
            copied.add(spec.target)
            live = " WHERE is_deleted = 0" if "is_deleted" in table.columns else ""
            there = int(self.target.one(f"SELECT count() AS n FROM {sql_name(spec.target)}{table.final}{live}")["n"])
            v1.checked += 1
            if there:
                v1.differ(table=name, source=0, target=there)
            if name in VECTORS:
                self.levels["V7"].checked += 1

    # -- V5 to V7 ------------------------------------------------------------

    def _questions(self) -> None:
        """What a dashboard asks, put to each store in its own words."""
        level = self.levels["V5"]
        if not self.compared.get(SPANS):
            return
        live = f"{sql_name(SPANS)} FINAL WHERE is_deleted = 0"
        lost = self._lost_traces(live)
        for name, column, legacy, new in (
            ("spans by model", "model", f"SELECT model AS k, count() AS n, sum(prompt_tokens) AS a, sum(completion_tokens) AS b FROM {live} GROUP BY k ORDER BY k",
             "SELECT model AS k, count() AS n, sum(input_tokens) AS a, sum(output_tokens) AS b FROM spans GROUP BY model ORDER BY model"),
            ("spans by status", "status", f"SELECT if(status = '', 'UNSET', status) AS k, count() AS n FROM {live} GROUP BY k ORDER BY k",
             "SELECT status AS k, count() AS n FROM spans GROUP BY status ORDER BY status"),
            ("traces by project", "project_id", f"SELECT toString(project_id) AS k, count() AS n, uniqExact(trace_id) AS a FROM {live} GROUP BY k ORDER BY k",
             "SELECT project_id AS k, count() AS n, uniqExact(trace_id) AS a FROM spans GROUP BY project_id ORDER BY project_id"),
        ):
            answers: list[dict[str, tuple[int, int, int]]] = [{}, {}]
            src_rows = _retry_transient(self.source, lambda legacy=legacy: list(self.source.query(legacy, tolerant=True)))
            tgt_rows = list(self.target.query(new))
            for side, found in enumerate((src_rows, tgt_rows)):
                for row in found:
                    raw_key = str(row["k"] or "")
                    group = _canonical_status(raw_key) if side == 0 and column == "status" else raw_key
                    prev = answers[side].get(group, (0, 0, 0))
                    add = tuple(int(row.get(c) or 0) for c in ("n", "a", "b"))
                    answers[side][group] = (prev[0] + add[0], prev[1] + add[1], prev[2] + add[2])
            # The trace of a superseded copy stays, with the newest one.
            for row in (*self.superseded.rows, *self.aside):
                group = _canonical_status(row.get(column)) if column == "status" else (row.get(column) or "")
                n, a, b = answers[0][group]
                tokens = (int(row["prompt_tokens"]), int(row["completion_tokens"])) if column == "model" else (0, 0)
                answers[0][group] = (n - 1, a - tokens[0], b - tokens[1])
            if column == "project_id":
                for project in lost:
                    n, a, b = answers[0][project]
                    answers[0][project] = (n, a - 1, b)
            answers[0] = {group: counts for group, counts in answers[0].items() if counts[0]}
            level.checked += 1
            if answers[0] != answers[1]:
                level.differ(question=name, groups=sorted(k for k in answers[0].keys() | answers[1].keys() if answers[0].get(k) != answers[1].get(k))[:5])

    def _lost_traces(self, live: str) -> list[str]:
        """The project of each trace that has no span left, because all of its
        spans were set aside."""
        gone: dict[tuple[str, str], set[str]] = {}
        for row in self.aside:
            gone.setdefault((row["project_id"], row["trace_id"]), set()).add(row["id"])
        lost = []
        for part in batches(gone, 500):
            listed = ", ".join(sorted({sql_text(trace) for _, trace in part}))
            spans: dict[tuple[str, str], set[str]] = {}
            for row in _retry_transient(
                self.source,
                lambda listed=listed: list(self.source.query(
                    f"SELECT DISTINCT toString(project_id) AS project, trace_id, id FROM {live} AND trace_id IN ({listed})", tolerant=True
                )),
            ):
                spans.setdefault((row["project"], row["trace_id"]), set()).add(row["id"])
            lost += [project for project, trace in part if spans.get((project, trace), set()) <= gone[project, trace]]
        return lost

    def _mirror(self) -> None:
        level = self.levels["V6"]
        if self.skip_postgres:
            level.skipped = self.skip_postgres
            return
        if self.mirror_parity is None:
            level.not_run = "PostgreSQL is not configured (TRAJECTDB_PG_DSN); --skip-postgres=REASON states that it is migrated apart"
            return
        try:
            same, details = self.mirror_parity()
        except (AdapterError, PostgresError, OSError, ValueError) as exc:
            level.error = f"PostgreSQL and its mirror were not compared: {exc}"
            return
        level.details = details
        level.checked = 1 if same else len(details.get("different", ()))
        if tables := [found["table"] for found in details.get("different", ())]:
            level.differ(reason="PostgreSQL and its mirror differ", tables=tables)
        if unchecked := details.get("not_checked"):
            level.error = f"not compared to the end, which says nothing about the rows: {', '.join(sorted(unchecked))}"
        elif not same and not tables:
            level.error = "the comparison did not finish"

    def _vectors(self) -> None:
        """Exact nearest neighbours of stored vectors inside their tenant."""
        level = self.levels["V7"]
        for spec in self.plan.copied:
            table = self.targets[spec.target]
            column = VECTOR_COLUMNS.get(spec.target, "vector")
            if spec.source not in VECTORS or column not in table.columns:
                continue
            tenant = TENANT_COLUMNS.get(spec.target, "organization_id")
            # Rows that cannot be read are V1's and V4's to report.
            reader = TableReader(self.source, spec, self.sources[spec.source], table, bad=lambda raw, error: None)
            if self.sources[spec.source].rows > 200_000:
                level.details[spec.source] = "too many vectors for an exact search here; their bytes are compared"
                continue
            known = self.quarantine.known(spec.source) if self.quarantine else set()
            rows = [row for raw, row in reader.live_rows() if row.get(column) and not (known and row_identity(raw) in known)]
            step = max(len(rows) // self.vector_queries, 1)
            for query in rows[::step][: self.vector_queries]:
                near = sorted(
                    (round(_cosine_distance(query[column], row[column]), 5), reader.key(row)) for row in rows
                    if row.get(tenant) == query.get(tenant) and len(row[column]) == len(query[column])
                )[:10]
                same_length = f" AND vector_dim = {len(query[column])}" if "vector_dim" in table.columns else ""
                literal = "[" + ",".join(repr(float(v)) for v in query[column]) + "]"
                keys = ", ".join(f"`{name}`" for name in table.key)
                found = list(self.target.query(
                    f"SELECT {keys}, `{tenant}` AS tenant_, cosineDistance(`{column}`, {literal}) AS distance_ FROM {sql_name(spec.target)}{table.final}"
                    f" WHERE `{tenant}` = {sql_text(query.get(tenant) or '')} AND is_deleted = 0{same_length} ORDER BY distance_ LIMIT 10"
                    if "is_deleted" in table.columns else
                    f"SELECT {keys}, `{tenant}` AS tenant_, cosineDistance(`{column}`, {literal}) AS distance_ FROM {sql_name(spec.target)}{table.final}"
                    f" WHERE `{tenant}` = {sql_text(query.get(tenant) or '')} ORDER BY distance_ LIMIT 10"
                ))
                level.checked += 1
                if any(str(row["tenant_"]) != str(query.get(tenant) or "") for row in found):
                    level.differ(table=spec.source, reason="another tenant's vector was returned")
                # By distance: which of several equally near ones comes first is open.
                there = [float(row["distance_"]) for row in found]
                if len(there) != len(near) or any(abs(a[0] - b) > 1e-4 for a, b in zip(near, there)):
                    level.differ(table=spec.source, reason="nearest neighbours")


def _cosine_distance(a: Iterable[float], b: Iterable[float]) -> float:
    a, b = list(a), list(b)
    size = math.sqrt(math.fsum(x * x for x in a) * math.fsum(x * x for x in b))
    return 1.0 - math.fsum(x * y for x, y in zip(a, b)) / size if size else 1.0


__all__ = [
    "DRIFT", "ERROR", "LEVELS", "NOT_RUN", "PASS", "SKIPPED", "Level", "Verification", "Verifier", "canonical",
    "source_span", "target_span", "verify_table_slice",
]

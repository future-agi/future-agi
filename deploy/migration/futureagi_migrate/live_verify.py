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
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from .adapters import ClickHouseSource, TrajectDBTarget, batches, sql_name, sql_text
from .content import item_reader, with_full_content
from .engine import Plan, Superseded, Table, TableReader, Unit, canonical, differences, read_spans, span_units
from .journal import EXIT_DRIFT, EXIT_PASS, EXIT_PREFLIGHT_FAIL
from .rows import LEGACY_ATTRIBUTE, RESERVED_PREFIX, RESERVED_SPAN_ATTRIBUTES, dotted, epoch_ns
from .tables import SPANS, TENANT_COLUMNS, VECTOR_COLUMNS, VECTORS
from .vector_etl import vector_sha256

LEVELS = ("V1", "V2", "V3", "V4", "V5", "V6", "V7")
PASS, DRIFT, NOT_RUN, SKIPPED = "PASS", "DRIFT", "NOT_RUN", "SKIPPED"
_SHOWN = 20
_ERRORS = ("ERROR", "FAILED", "FAIL")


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

    @property
    def status(self) -> str:
        if self.mismatches:
            return DRIFT
        if self.skipped:
            return SKIPPED
        return NOT_RUN if self.not_run or not self.checked else PASS

    def differ(self, **example: Any) -> None:
        self.mismatches += 1
        if len(self.examples) < _SHOWN:
            self.examples.append(example)

    def as_dict(self) -> dict[str, Any]:
        out = {"level": self.level, "what": self.what, "status": self.status, "checked": self.checked, "mismatches": self.mismatches}
        for name in ("examples", "details", "not_run", "skipped"):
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

    @property
    def exit_code(self) -> int:
        found = {level.status for level in self.levels}
        if DRIFT in found:
            return EXIT_DRIFT
        if NOT_RUN in found or PASS not in found or self.rows == 0:
            return EXIT_PREFLIGHT_FAIL
        return EXIT_PASS

    @property
    def status(self) -> str:
        return {EXIT_PASS: PASS, EXIT_DRIFT: DRIFT}.get(self.exit_code, NOT_RUN)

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
        value = json.loads(value) if value.strip() else {}
    return dict(value or {})


def _json(value: Any) -> Any:
    """TrajectDB shows the sender's attribute, any text, for an empty column."""
    try:
        return json.loads(value) if isinstance(value, str) and value.strip() else value or {}
    except ValueError:
        return value


def _array(value: Any) -> list[Any]:
    if isinstance(value, str):
        value = json.loads(value) if value.strip() else []
    return list(value or [])


def _digest(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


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
        return column or (sent if attribute is not None else {}), None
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
        "tags": _digest([t.get("name", t) if isinstance(t, dict) else t for t in tags if t not in ("", None)]),
        "events": _digest([str(e.get("name") or "") for e in events]),
        "attributes": _digest(_plain(attributes)),
        **optional,
    }


def source_span(row: Mapping[str, Any]) -> dict[str, Any]:
    resource = dotted(_object(row.get("resource_attrs")))
    attributes = {**(row.get("attrs_string") or {}), **(row.get("attrs_number") or {}), **(row.get("attrs_bool") or {})}
    stored_extra = _object(row.get("attributes_extra"))
    both = bool(_object(row.get("metadata")))
    sent = attributes.get("metadata", stored_extra.pop("metadata", None) if both else None)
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
            # As the application stores a span without one.
            "status": str(row.get("status") or "UNSET"),
            # All zeros is OpenTelemetry's way to say that there is none.
            "parent_span_id": str(row.get("parent_span_id") or "") if str(row.get("parent_span_id") or "").strip("0") else "",
            "observation_type": str(row.get("observation_type") or "unknown").lower(),
            "start": _microseconds(epoch_ns(row["start_time"])),
            "end": _microseconds(epoch_ns(row.get("end_time"))) or None,
            "input_tokens": max(int(row.get("prompt_tokens") or 0), 0),
            "output_tokens": max(int(row.get("completion_tokens") or 0), 0),
            "cost": float(row.get("cost") or 0),
            "prompt_version": str(row.get("prompt_version_id") or ""),
            "input": _digest(str(row.get("input") or "")),
            "output": _digest(str(row.get("output") or "")),
            "metadata": _digest(_plain(metadata)),
            "resource": _digest(_plain({(RESERVED_PREFIX + k if k.lower() in RESERVED_SPAN_ATTRIBUTES else k): v for k, v in resource.items()})),
            "extra": _digest(_plain(extra)),
            "version": int(row.get("_version") or 0),
        },
        _array(row.get("tags")), _array(row.get("span_events")), own,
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
        _array(row.get("tags")), _array(row.get("events")), attributes,
        {name: str(row.get(name) or "") for name in optional},
    )


def _target_spans(target: TrajectDBTarget, unit: Unit, page: int) -> Iterator[dict[str, Any]]:
    """The unit in the order of ``read_spans``, a bounded page at a time."""
    columns, after = ", ".join(f"`{name}`" for name in _TARGET_COLUMNS), ""
    while True:
        rows = list(target.query(f"SELECT {columns} FROM spans WHERE {unit.where()}{after} ORDER BY trace_id, span_id LIMIT {page}"))
        yield from rows
        if len(rows) < page:
            return
        after = f" AND (trace_id, span_id) > ({sql_text(rows[-1]['trace_id'])}, {sql_text(rows[-1]['span_id'])})"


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
        text = json.dumps([key, row], sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        number = int.from_bytes(hashlib.sha256(text.encode()).digest(), "big")
        self.rows, self.xor, self.sum = self.rows + 1, self.xor ^ number, (self.sum + number) % (1 << 256)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Hash) and (self.rows, self.xor, self.sum) == (other.rows, other.xor, other.sum)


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
        page: int = 1000,
        vector_queries: int = 5,
        mirror_parity: Callable[[], tuple[bool, dict[str, Any]]] | None = None,
        skip_postgres: str = "",
    ):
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

    def run(self, levels: Iterable[str]) -> Verification:
        wanted = list(dict.fromkeys(levels))
        if not wanted or set(wanted) - set(LEVELS):
            raise ValueError(f"levels are {', '.join(LEVELS)}")
        rows = {"V1", "V2", "V3", "V4"} & set(wanted)
        for spec in self.plan.copied:
            if spec.source == SPANS:
                if rows or "V5" in wanted:
                    self._spans(self.sources[SPANS])
            elif rows or (spec.source in VECTORS and "V7" in wanted):
                self._table(spec)
        self._left_over()
        if "V5" in wanted:
            self._questions()
        if "V6" in wanted:
            self._mirror()
        if "V7" in wanted:
            self._vectors()
        return Verification([self.levels[name] for name in wanted], sum(self.compared.values()), dict(self.compared), self.drifted)

    # -- spans ---------------------------------------------------------------

    def _spans(self, table: Table) -> None:
        v1, v2, v3, v4 = (self.levels[name] for name in ("V1", "V2", "V3", "V4"))
        superseded = self.superseded = Superseded(self.source)
        units = span_units(self.source, superseded)
        optional = [name for name in _OPTIONAL if name in table.columns]
        total = sum(mark["n"] for mark in units.values())
        every = max(total // self.sample, 1) if self.sample else 0
        v1.details["superseded_spans_not_copied"] = superseded.count
        self.compared[SPANS] = 0
        for unit, mark in units.items():
            before = v1.mismatches + v2.mismatches + v3.mismatches + v4.mismatches
            hashes = _Hash(), _Hash()
            sums = {"tokens_in": 0, "tokens_out": 0, "errors": 0}
            costs, traces = [], set()
            for left, right in _paired(
                self._source_spans(table, unit, superseded), _target_spans(self.target, unit, self.page),
                lambda row: (row["trace_id"], row["id"]), lambda row: (row["trace_id"], row["span_id"]),
            ):
                name = (left or right)["trace_id"], left["id"] if left else right["span_id"]
                a = b = None
                if left:
                    a = source_span(left)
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
                f" uniqExact(trace_id) AS traces FROM spans WHERE {unit.where()}"
            )
            failed = self.target.one(
                f"SELECT count() AS n FROM spans WHERE {unit.where()} AND status IN ({', '.join(map(sql_text, _ERRORS))})"
            )
            v1.checked += 1
            counts = {"source": mark["n"], "source_read": hashes[0].rows, "target": int(stored["n"]), "target_read": hashes[1].rows}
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
        v1.checked += 1
        stored = int(self.target.one("SELECT count() AS n FROM spans")["n"])
        if stored != total:  # Also finds spans of a project or day the source lacks.
            v1.differ(table=SPANS, unit="all", source=total, target=stored)

    def _source_spans(self, table: Table, unit: Unit, superseded: Superseded) -> Iterator[dict[str, Any]]:
        dropped, fetch = superseded.reader(), item_reader(self.source)
        for batch in batches((row for row in read_spans(self.source, table, unit) if not dropped(row)), 500):
            yield from with_full_content(batch, fetch)

    # -- every other table ---------------------------------------------------

    def _table(self, spec: Any) -> None:
        v1, v3, v4, v7 = (self.levels[name] for name in ("V1", "V3", "V4", "V7"))
        reader = TableReader(self.source, spec, self.sources[spec.source], self.targets[spec.target])
        columns, read, wrong = reader.target.columns, 0, 0
        vector = VECTOR_COLUMNS.get(spec.target, "vector") if spec.source in VECTORS else ""
        tenant = TENANT_COLUMNS.get(spec.target, "organization_id")
        for batch in batches(reader.live(), 500):
            stored = reader.lookup(self.target, batch)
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
        live = " WHERE is_deleted = 0" if "is_deleted" in columns else ""
        count = "count()"
        if spec.merged:  # Its rows are partial: one key can have several.
            count = "uniqExact(" + ", ".join(f"`{name}`" for name in reader.target.key) + ")"
        there = int(self.target.one(f"SELECT {count} AS n FROM {sql_name(spec.target)}{reader.target.final}{live}")["n"])
        # Counted by the source itself as well, in case the reader lost a row.
        flag = f" WHERE `{reader.table.deleted}` = 0" if reader.table.deleted else ""
        raw = int(self.source.one(f"SELECT count() AS n FROM {sql_name(spec.source)}{reader.table.final}{flag}")["n"]) - reader.same_key
        v1.checked += 1
        if not raw == there == read:
            v1.differ(table=spec.source, source=raw, source_read=read, target=there)
        v3.checked += read
        v4.checked += read
        if wrong:
            v3.differ(table=spec.source, rows=wrong)
        self.compared[spec.source] = read

    def _left_over(self) -> None:
        """A target table whose source has no rows must be empty as well."""
        v1, copied = self.levels["V1"], {spec.target for spec in self.plan.copied}
        from .routing import ROUTING_MAP
        from .tables import spec_for

        for name in ROUTING_MAP:
            spec = spec_for(name)
            if spec is None or spec.source == SPANS or spec.target in copied or name in self.plan.accepted_loss:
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
        for name, column, legacy, new in (
            ("spans by model", "model", f"SELECT model AS k, count() AS n, sum(prompt_tokens) AS a, sum(completion_tokens) AS b FROM {live} GROUP BY k ORDER BY k",
             "SELECT model AS k, count() AS n, sum(input_tokens) AS a, sum(output_tokens) AS b FROM spans GROUP BY model ORDER BY model"),
            ("spans by status", "status", f"SELECT if(status = '', 'UNSET', status) AS k, count() AS n FROM {live} GROUP BY k ORDER BY k",
             "SELECT status AS k, count() AS n FROM spans GROUP BY status ORDER BY status"),
            ("traces by project", "project_id", f"SELECT toString(project_id) AS k, count() AS n, uniqExact(trace_id) AS a FROM {live} GROUP BY k ORDER BY k",
             "SELECT project_id AS k, count() AS n, uniqExact(trace_id) AS a FROM spans GROUP BY project_id ORDER BY project_id"),
        ):
            answers = [
                {str(row["k"] or ""): tuple(int(row.get(c) or 0) for c in ("n", "a", "b")) for row in store.query(sql)}
                for store, sql in ((self.source, legacy), (self.target, new))
            ]
            for row in self.superseded.rows:  # Its trace stays, with the newest copy.
                group = row[column] or ("UNSET" if column == "status" else "")
                n, a, b = answers[0][group]
                tokens = (int(row["prompt_tokens"]), int(row["completion_tokens"])) if column == "model" else (0, 0)
                answers[0][group] = (n - 1, a - tokens[0], b - tokens[1])
            answers[0] = {group: counts for group, counts in answers[0].items() if counts[0]}
            level.checked += 1
            if answers[0] != answers[1]:
                level.differ(question=name, groups=sorted(k for k in answers[0].keys() | answers[1].keys() if answers[0].get(k) != answers[1].get(k))[:5])

    def _mirror(self) -> None:
        level = self.levels["V6"]
        if self.skip_postgres:
            level.skipped = self.skip_postgres
            return
        if self.mirror_parity is None:
            level.not_run = "PostgreSQL is not configured (TRAJECTDB_PG_DSN); --skip-postgres=REASON states that it is migrated apart"
            return
        same, details = self.mirror_parity()
        level.checked, level.details = 1, details
        if not same:
            level.differ(reason="pg-mirror --verify-parity-deep found differences")

    def _vectors(self) -> None:
        """Exact nearest neighbours of stored vectors inside their tenant."""
        level = self.levels["V7"]
        for spec in self.plan.copied:
            table = self.targets[spec.target]
            column = VECTOR_COLUMNS.get(spec.target, "vector")
            if spec.source not in VECTORS or column not in table.columns:
                continue
            tenant = TENANT_COLUMNS.get(spec.target, "organization_id")
            reader = TableReader(self.source, spec, self.sources[spec.source], table)
            if self.sources[spec.source].rows > 200_000:
                level.details[spec.source] = "too many vectors for an exact search here; their bytes are compared"
                continue
            rows = [row for row in reader.live() if row.get(column)]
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


__all__ = ["DRIFT", "LEVELS", "NOT_RUN", "PASS", "SKIPPED", "Level", "Verification", "Verifier", "canonical", "source_span", "target_span"]

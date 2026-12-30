"""Copies the legacy store into TrajectDB: planned from both live inventories,
in bounded batches, resumable, and safe to run again.

Every pass compares before it writes. A row is sent when the target has no row
with its key, or an older or different one, so an interrupted run and a catch-up
are the same operation as the first copy. The deciding facts come from the two
stores; the journal only saves the work of looking again.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .adapters import AdapterError, ClickHouseSource, Loader, TrajectDBTarget, batches, sql_name, sql_text
from .content import item_reader, with_full_content
from .journal import StateJournal
from .routing import PEERDB_PREFIX, ROUTING_MAP
from .rows import SPAN_COLUMNS, coerced, epoch_ns, legacy_span_row
from .tables import SPANS, TableSpec, spec_for
from .vector_etl import vector_sha256

CATALOG_DATABASE = "property_catalog"
_NOT_DATA = ("View", "Dictionary", "Kafka", "Null", "Buffer")
_DELETED = ("is_deleted", "deleted")
_FINGERPRINT = 1_000_003
Report = Callable[[dict[str, Any]], None]


class MigrationError(RuntimeError):
    """The run stopped before it could lose or misplace a row."""


@dataclass(frozen=True)
class Table:
    name: str
    engine: str
    rows: int
    bytes: int
    key: tuple[str, ...]
    columns: Mapping[str, str]
    # MATERIALIZED and ALIAS columns, which follow from the others.
    derived: frozenset[str] = frozenset()

    @property
    def final(self) -> str:
        return " FINAL" if any(kind in self.engine for kind in ("Replacing", "Aggregating", "Collapsing", "Summing")) else ""

    @property
    def deleted(self) -> str:
        return next((name for name in _DELETED if name in self.columns), "")


def _key(expression: str) -> tuple[str, ...]:
    return tuple(part.strip().strip("`") for part in expression.split(",") if part.strip())


def source_tables(source: ClickHouseSource) -> dict[str, Table]:
    databases = ", ".join(sql_text(name) for name in dict.fromkeys((source.database, CATALOG_DATABASE)))

    def name(row: Mapping[str, Any]) -> str:
        table = row.get("table", row.get("name"))
        return table if row["database"] == source.database else f"{row['database']}.{table}"

    columns: dict[str, dict[str, str]] = {}
    derived: dict[str, set[str]] = {}
    for row in source.query(
        f"SELECT database, `table`, name, type, default_kind FROM system.columns WHERE database IN ({databases}) ORDER BY database, `table`, position"
    ):
        if row["default_kind"] in ("MATERIALIZED", "ALIAS"):
            derived.setdefault(name(row), set()).add(row["name"])
        else:
            columns.setdefault(name(row), {})[row["name"]] = row["type"]
    found = {}
    for row in source.query(
        f"SELECT database, name, engine, sorting_key, total_rows, total_bytes FROM system.tables WHERE database IN ({databases}) ORDER BY database, name"
    ):
        if any(kind in row["engine"] for kind in _NOT_DATA) or row["name"].startswith((".inner", PEERDB_PREFIX)):
            continue
        table = name(row)
        rows = row["total_rows"]
        if rows is None:  # Not every engine keeps a count.
            rows = source.one(f"SELECT count() AS n FROM {sql_name(table)}")["n"]
        found[table] = Table(
            table, row["engine"], int(rows), int(row["total_bytes"] or 0), _key(row["sorting_key"]),
            columns.get(table, {}), frozenset(derived.get(table, ())),
        )
    return found


def target_tables(target: TrajectDBTarget) -> dict[str, Table]:
    columns: dict[str, dict[str, str]] = {}
    for row in target.query("SELECT table, name, type FROM system.columns WHERE database = 'default'"):
        columns.setdefault(row["table"], {})[row["name"]] = row["type"]
    return {
        row["name"]: Table(row["name"], row["engine"], 0, 0, _key(row["sorting_key"] or ""), columns.get(row["name"], {}))
        for row in target.query("SELECT name, engine, sorting_key FROM system.tables WHERE database = 'default'")
    }


@dataclass
class Plan:
    """What happens to every table the source has."""

    copied: list[TableSpec] = field(default_factory=list)
    postgres: dict[str, int] = field(default_factory=dict)
    not_copied: dict[str, dict[str, Any]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    accepted_loss: dict[str, int] = field(default_factory=dict)


def _table_problems(spec: TableSpec, table: Table, target: Table | None) -> list[str]:
    if target is None or target.engine in ("View", "NativeRollup", "Dictionary"):
        return [f"{table.name}: the target has no table {spec.target}; run `schema` first"]
    if states := sorted(c for c, kind in table.columns.items() if kind.startswith("AggregateFunction")):
        return [f"{table.name}: aggregate states cannot be copied: {', '.join(states)}"]
    if spec.source == SPANS:
        if unknown := set(table.columns) - SPAN_COLUMNS:
            return [f"spans: columns this tool does not know: {', '.join(sorted(unknown))}"]
    elif spec.shape is None or "metadata.key" not in table.columns and table.name not in ("traces", "falcon_analysis_log"):
        if missing := {spec.renames.get(c, c) for c in table.columns} - set(target.columns) - {"deleted"}:
            return [f"{table.name}: {spec.target} has no column for {', '.join(sorted(missing))}"]
    return []


def make_plan(
    source: Mapping[str, Table], target: Mapping[str, Table], accept_loss: Iterable[str] = ()
) -> Plan:
    """Every source table with rows is copied, comes from PostgreSQL, or is named
    as not copied and why. One that is neither is a problem, never an omission."""
    plan, accepted = Plan(), set(accept_loss)
    for name, table in source.items():
        rule, spec = ROUTING_MAP.get(name), spec_for(name)
        if name in accepted and name != SPANS:
            plan.accepted_loss[name] = table.rows
        elif spec is not None:
            if table.rows == 0:
                continue
            problems = _table_problems(spec, table, target.get(spec.target))
            plan.problems += problems
            if not problems:
                plan.copied.append(spec)
        elif rule is None:
            if table.rows:
                plan.problems.append(f"{name}: {table.rows} rows and no route in routing.py")
        elif rule.mechanism == "pg-mirror":
            plan.postgres[name] = table.rows
        else:
            plan.not_copied[name] = {"rows": table.rows, "why": rule.reason}
    if SPANS not in source:
        plan.problems.append("the source has no spans table: is this the right --source-database?")
    if SPANS in accepted:
        plan.problems.append("--accept-loss cannot name spans")
    if unused := accepted - set(source):
        plan.problems.append(f"--accept-loss names no source table: {', '.join(sorted(unused))}")
    # Spans last: a reader never finds a span before its trace, user or session.
    plan.copied.sort(key=lambda spec: (spec.source == SPANS, spec.source))
    return plan


# -- spans -------------------------------------------------------------------


@dataclass(frozen=True)
class Unit:
    """The spans of one project on one UTC day."""

    project: str
    day: str

    def where(self) -> str:
        after = (date.fromisoformat(self.day) + timedelta(days=1)).isoformat()
        return (
            f"project_id = {sql_text(self.project)} AND start_time >= '{self.day} 00:00:00.000000'"
            f" AND start_time < '{after} 00:00:00.000000'"
        )

    @property
    def name(self) -> str:
        return f"{self.project}/{self.day}"


class Superseded:
    """Copies of a span the legacy store shows beside its newest one.

    Its sorting key holds the type, the service and the hour of a span, so a
    span whose type or start changed is there twice. In TrajectDB a span is its
    project, trace and id, and only the newest is kept.
    """

    def __init__(self, source: ClickHouseSource):
        table = sql_name(SPANS)
        twice = [
            (row["trace_id"], row["id"])
            for row in source.query(
                "SELECT toString(project_id) AS project, trace_id, id, count() AS n"
                f" FROM {table} FINAL WHERE is_deleted = 0 GROUP BY project, trace_id, id HAVING n > 1"
            )
        ]
        self._newest: dict[tuple[str, str, str], tuple[int, str]] = {}
        copies: list[dict[str, Any]] = []
        for part in batches(dict.fromkeys(twice), 500):
            ids = ", ".join(f"({sql_text(trace)}, {sql_text(span)})" for trace, span in part)
            for row in source.query(
                "SELECT project_id, trace_id, id, start_time, _version, model, status, prompt_tokens, completion_tokens"
                f" FROM {table} FINAL WHERE is_deleted = 0 AND (trace_id, id) IN ({ids})"
            ):
                copies.append(row)
                span, copy = self._parts(row)
                self._newest[span] = max(copy, self._newest.get(span, copy))
        superseded = self.reader()
        self.rows = [row for row in copies if superseded(row)]
        self.count = len(self.rows)
        self.dropped: dict[tuple[str, str], list[int]] = {}
        for row in self.rows:
            self.dropped.setdefault((row["project_id"], row["start_time"][:10]), []).append(int(row["_version"]))

    @staticmethod
    def _parts(row: Mapping[str, Any]) -> tuple[tuple[str, str, str], tuple[int, str]]:
        return (row["project_id"], row["trace_id"], row["id"]), (int(row["_version"]), row["start_time"])

    def knows(self, project: str, trace: str, span: str) -> bool:
        return (project, trace, span) in self._newest

    def reader(self) -> Callable[[Mapping[str, Any]], bool]:
        """Whether a row of one pass over the source is a superseded copy."""
        if not self._newest:
            return lambda row: False
        given: set[tuple[str, str, str]] = set()

        def superseded(row: Mapping[str, Any]) -> bool:
            span, copy = self._parts(row)
            if span not in self._newest:
                return False
            if copy != self._newest[span] or span in given:
                return True
            given.add(span)
            return False

        return superseded


def span_units(source: ClickHouseSource, superseded: Superseded) -> dict[Unit, dict[str, int]]:
    """Every unit with the number of its spans and a sum over their versions,
    which changes whenever one of them does."""
    units = {}
    for row in source.query(
        f"SELECT toString(project_id) AS project, toString(toDate(start_time)) AS day, count() AS n, sum(_version % {_FINGERPRINT}) AS f"
        f" FROM {sql_name(SPANS)} FINAL WHERE is_deleted = 0 GROUP BY project, day ORDER BY project, day"
    ):
        dropped = superseded.dropped.get((row["project"], row["day"]), [])
        mark = {"n": int(row["n"]) - len(dropped), "f": int(row["f"]) - sum(v % _FINGERPRINT for v in dropped)}
        units[Unit(row["project"], row["day"])] = mark
    return units


def target_unit(target: TrajectDBTarget, unit: Unit) -> dict[str, int]:
    row = target.one(
        f"SELECT count() AS n, sum(v % {_FINGERPRINT}) AS f FROM (SELECT _version AS v FROM spans WHERE {unit.where()})"
    )
    return {"n": int(row["n"]), "f": int(row["f"] or 0)}


def read_spans(
    source: ClickHouseSource, table: Table, unit: Unit, *, after: tuple[str, str] | None = None
) -> Iterator[dict[str, Any]]:
    columns = ", ".join(sql_name(name) for name in table.columns)
    start = f" AND (trace_id, id) > ({sql_text(after[0])}, {sql_text(after[1])})" if after else ""
    return source.query(
        f"SELECT {columns} FROM {sql_name(SPANS)}{table.final} WHERE is_deleted = 0 AND {unit.where()}{start} ORDER BY trace_id, id"
    )


def span_id_digest(trace: str, span: str) -> bytes:
    return hashlib.blake2b(f"{len(trace)}:{trace}{span}".encode(), digest_size=16).digest()


class Copier:
    def __init__(
        self,
        source: ClickHouseSource,
        target: TrajectDBTarget,
        journal: StateJournal,
        *,
        batch_rows: int = 2000,
        report: Report = lambda event: None,
    ):
        if batch_rows < 1:
            raise ValueError("--batch-rows must be at least 1")
        self.source, self.target, self.journal = source, target, journal
        self.batch_rows, self.report = batch_rows, report
        # Rows written to the target before this are copies; a later one may be
        # the application's, and is never removed.
        self.started = int(journal.get_watermark("copy:started", 0) or 0)
        if not self.started:
            self.started = time.time_ns()
            journal.set_watermark("copy:started", self.started)

    # -- spans ---------------------------------------------------------------

    def copy_spans(self, table: Table, *, resume: bool = True) -> dict[str, int]:
        """Copy every unit that the journal does not show as copied in the state
        the source has now, or that ``verify`` found different."""
        superseded = Superseded(self.source)
        units = span_units(self.source, superseded)
        drifted = set(self.journal.get_watermark("spans:drifted", []) or [])
        totals = {"units": len(units), "units_copied": 0, "rows": 0, "tombstones": 0, "superseded": superseded.count}
        for unit, mark in units.items():
            state = f"spans:{unit.name}"
            seen = self.journal.get_watermark(state, {}) or {}
            if resume and seen.get("done") == mark and unit.name not in drifted:
                continue
            after = tuple(seen["after"]) if resume and seen.get("copying") == mark and seen.get("after") else None
            rows, tombstones = self._copy_unit(table, unit, mark, state, after, superseded)
            if target_unit(self.target, unit)["n"] > mark["n"]:
                tombstones += self._remove_spans(unit, superseded)
            self.journal.set_watermark(state, {"done": mark})
            drifted.discard(unit.name)
            self.journal.set_watermark("spans:drifted", sorted(drifted))
            totals["units_copied"] += 1
            totals["rows"] += rows
            totals["tombstones"] += tombstones
            self.report({"table": SPANS, "unit": unit.name, "rows": rows, "tombstones": tombstones})
        # A unit that lost its last span at the source has no line above.
        known = {unit.name for unit in units}
        emptied = {name for name, seen in self.journal.watermarks("spans:") if isinstance(seen, dict) and seen != {"done": {"n": 0, "f": 0}}}
        for name in sorted((drifted | emptied) - known - {"drifted"}):
            unit = Unit(*name.split("/"))
            totals["tombstones"] += self._tombstones(table, unit, self._stored(unit)) + self._remove_spans(unit, superseded)
            self.journal.set_watermark(f"spans:{name}", {"done": {"n": 0, "f": 0}})
        self.journal.set_watermark("spans:drifted", [])
        return totals

    def _stored(self, unit: Unit) -> dict[bytes, int]:
        return {
            span_id_digest(row["trace_id"], row["span_id"]): int(row["_version"])
            for row in self.target.query(f"SELECT trace_id, span_id, _version FROM spans WHERE {unit.where()}")
        }

    def _copy_unit(
        self, table: Table, unit: Unit, mark: Mapping[str, int], state: str, after: Any, superseded: Superseded
    ) -> tuple[int, int]:
        stored = self._stored(unit) if target_unit(self.target, unit)["n"] else {}
        dropped, fetch = superseded.reader(), item_reader(self.source)
        loader = Loader(self.target, SPANS, self.batch_rows)
        rows = (row for row in read_spans(self.source, table, unit, after=after) if not dropped(row))
        # Small enough that the content of a batch stays in memory.
        for batch in batches(rows, min(self.batch_rows, 500)):
            wanted = [
                row for row in batch
                if stored.get(span_id_digest(row["trace_id"], row["id"]), -1) < int(row["_version"])
            ]
            for row in with_full_content(wanted, fetch):
                loader.add(legacy_span_row(row))
            loader.flush()
            self.journal.set_watermark(state, {"copying": dict(mark), "after": [batch[-1]["trace_id"], batch[-1]["id"]]})
        return loader.stored, self._tombstones(table, unit, stored)

    def _tombstones(self, table: Table, unit: Unit, stored: Mapping[bytes, int]) -> int:
        """Delete in the target what was deleted at the source since its copy.
        FINAL hides those rows, so they are read without it."""
        if not stored:
            return 0
        loader = Loader(self.target, SPANS, self.batch_rows)
        for row in self.source.query(
            f"SELECT project_id, trace_id, id, start_time, max(_version) AS version FROM {sql_name(SPANS)}"
            f" WHERE is_deleted = 1 AND {unit.where()} GROUP BY project_id, trace_id, id, start_time"
        ):
            if stored.get(span_id_digest(row["trace_id"], row["id"]), 1 << 64) < int(row["version"]):
                loader.add({
                    "project_id": row["project_id"], "trace_id": row["trace_id"], "span_id": row["id"], "id": row["id"],
                    "start_time": row["start_time"], "_version": int(row["version"]), "is_deleted": 1,
                    "ingested_at_ns": time.time_ns(), "attributes": {}, "attrs_string": {"project_id": row["project_id"]},
                })
        loader.flush()
        return loader.stored

    def _remove_spans(self, unit: Unit, superseded: Superseded) -> int:
        """Delete copied spans the source has no row of any more: it was asked
        to delete the row itself, which leaves nothing to read there."""
        there = {
            span_id_digest(row["trace_id"], row["id"])
            for row in self.source.query(f"SELECT trace_id, id FROM {sql_name(SPANS)} FINAL WHERE is_deleted = 0 AND {unit.where()}")
        }
        loader = Loader(self.target, SPANS, self.batch_rows)
        for row in self.target.query(f"SELECT trace_id, span_id, start_ns, _version, ingested_at_ns FROM spans WHERE {unit.where()}"):
            if (
                span_id_digest(row["trace_id"], row["span_id"]) not in there
                and int(row["ingested_at_ns"] or 0) < self.started
                and not superseded.knows(unit.project, row["trace_id"], row["span_id"])
            ):
                loader.add({
                    "project_id": unit.project, "trace_id": row["trace_id"], "span_id": row["span_id"], "id": row["span_id"],
                    "start_time_unix_nano": int(row["start_ns"]), "_version": int(row["_version"]) + 1, "is_deleted": 1,
                    "ingested_at_ns": time.time_ns(), "attributes": {}, "attrs_string": {"project_id": unit.project},
                })
        loader.flush()
        return loader.stored

    # -- every other table ---------------------------------------------------

    def _remove_rows(self, reader: TableReader) -> int:
        """The same for another table. A row that does not say when it was
        written, or that has a time in its key, stays and is drift."""
        target, stamps = reader.target, set(self.journal.get_watermark(f"stamps:{reader.spec.source}", []) or [])
        column = reader.version or ("_version" if "_version" in target.columns else "")
        if not column or any("String" not in target.columns[name] for name in target.key):
            return 0
        there = {reader.digest(row) for row in reader.live()}
        keys = ", ".join(f"`{name}`" for name in target.key)
        live = " WHERE is_deleted = 0" if "is_deleted" in target.columns else ""
        gone = [
            reader.key(row)
            for row in self.target.query(f"SELECT {keys}, `{column}` FROM {sql_name(target.name)}{target.final}{live}")
            if reader.digest(row) not in there and (int(row[column]) < self.started if reader.version else int(row[column]) in stamps)
        ]
        for part in batches(gone, 200):
            left = f"({keys})" if len(target.key) > 1 else keys
            listed = ", ".join("(" + ", ".join(map(sql_text, key)) + ")" for key in part)
            self.target.execute(f"DELETE FROM {sql_name(target.name)} WHERE {left} IN ({listed})")
        return len(gone)

    def copy_table(self, spec: TableSpec, table: Table, target: Table) -> dict[str, int]:
        reader = TableReader(self.source, spec, table, target)
        empty = int(self.target.one(f"SELECT count() AS n FROM {sql_name(spec.target)}{target.final}")["n"]) == 0
        loader = Loader(self.target, spec.target, self.batch_rows)
        totals = {"read": 0, "rows": 0, "tombstones": 0}
        for batch in batches(reader.live(), 500):
            totals["read"] += len(batch)
            stored = {} if empty else reader.lookup(self.target, batch)
            for row in batch:
                if not reader.is_stored(row, stored.get(reader.key(row), [])):
                    loader.add(reader.stamped(row))
                    totals["rows"] += 1
        loader.flush()
        for batch in batches(reader.deleted(), 500) if table.deleted and "is_deleted" in target.columns else ():
            stored = reader.lookup(self.target, batch)
            for row in batch:
                if reader.must_delete(row, stored.get(reader.key(row), [])):
                    loader.add(reader.stamped(row))
                    totals["tombstones"] += 1
        loader.flush()
        totals["same_key"] = reader.same_key
        if not reader.version:
            stamps = self.journal.get_watermark(f"stamps:{spec.source}", []) or []
            self.journal.set_watermark(f"stamps:{spec.source}", [*stamps, reader.stamp])
        live = " WHERE is_deleted = 0" if "is_deleted" in target.columns else ""
        if int(self.target.one(f"SELECT count() AS n FROM {sql_name(spec.target)}{target.final}{live}")["n"]) > totals["read"]:
            totals["tombstones"] += self._remove_rows(reader)
        self.report({"table": spec.source, "target": spec.target, **totals})
        self.journal.set_watermark(f"table:{spec.source}", totals)
        return totals


class TableReader:
    """The rows of a legacy table as rows of its target."""

    def __init__(self, source: ClickHouseSource, spec: TableSpec, table: Table, target: Table):
        self.source, self.spec, self.table, self.target = source, spec, table, target
        self._lookup_by = [name for name in target.key if "String" in target.columns.get(name, "")]
        if not self._lookup_by:
            raise MigrationError(f"{spec.target} has no text in its sorting key to tell rows apart by")
        names = {spec.renames.get(name, name) for name in table.columns}
        self.version = spec.version or next((v for v in ("_version", "version") if v in names and v in target.columns), "")
        # One row per key is certain when the source keeps one per part of it.
        own = {spec.renames.get(name, name) for name in table.key}
        self._unique = bool(table.final) and own <= set(target.key)
        self._live: dict[bytes, bytes] = {}
        self.same_key = 0
        self.stamp = time.time_ns()

    def _shape(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        columns = self.target.columns
        try:
            row = self.spec.shape(raw) if self.spec.shape else {self.spec.renames.get(k, k): v for k, v in raw.items()}
            if "deleted" in row and "deleted" not in columns:
                row["is_deleted"] = int(bool(row.pop("deleted")))
            if unknown := set(row) - set(columns):
                raise ValueError(f"{self.spec.target} has no column for {', '.join(sorted(unknown))}")
            row = {name: coerced(value, columns[name], name) for name, value in row.items()}
        except (KeyError, TypeError, ValueError) as exc:
            raise MigrationError(f"{self.spec.source}: {exc}") from None
        if self.version and not isinstance(row.get(self.version), int):
            raise MigrationError(f"{self.spec.source}: a row has no {self.version}")
        return row

    def _read(self, final: str, where: str) -> Iterator[dict[str, Any]]:
        columns = ", ".join(f"`{name}`" for name in self.table.columns)
        for raw in self.source.query(f"SELECT {columns} FROM {sql_name(self.table.name)}{final}{where}"):
            yield self._shape(raw)

    def key(self, row: Mapping[str, Any]) -> tuple[str, ...]:
        kinds = self.target.columns
        return tuple(
            str(epoch_ns(row.get(name)) if kinds[name].startswith("DateTime") else "" if row.get(name) is None else row[name])
            for name in self.target.key
        )

    def digest(self, row: Mapping[str, Any]) -> bytes:
        return hashlib.blake2b(repr(self.key(row)).encode(), digest_size=16).digest()

    def live(self) -> Iterator[dict[str, Any]]:
        """The live rows. Two different ones with one key would leave only one
        of them in a target that keeps one per key, so they stop the run."""
        flag, self._live, self.same_key = self.table.deleted, {}, 0
        remember = not self._unique or (bool(flag) and not self.version)
        for row in self._read(self.table.final, f" WHERE `{flag}` = 0" if flag else ""):
            if remember:
                content = _content({name: value for name, value in row.items() if name != "id"})
                key = self.digest(row) if self.target.final else self.digest(row) + content
                if key in self._live:
                    if self._live[key] != content:
                        raise MigrationError(
                            f"{self.spec.source}: two different live rows would share the key"
                            f" ({', '.join(self.target.key)}) of {self.spec.target}"
                        )
                    self.same_key += 1
                    continue
                self._live[key] = content
            yield row

    def deleted(self) -> Iterator[dict[str, Any]]:
        """One row per deleted key that is not live again. FINAL hides those
        rows in some engines, so they are read without it."""
        given: set[bytes] = set()
        for row in self._read("", f" WHERE `{self.table.deleted}` = 1"):
            key = self.digest(row)
            if self.version or (key not in given and key not in self._live):
                given.add(key)
                yield row

    def stamped(self, row: dict[str, Any]) -> dict[str, Any]:
        """With a version for a target that has one and a source that has none:
        later than an earlier copy, and earlier than anything written after."""
        if self.version or "_version" not in self.target.columns:
            return row
        return {**row, "_version": self.stamp}

    def lookup(self, target: TrajectDBTarget, rows: list[dict[str, Any]]) -> dict[tuple[str, ...], list[dict[str, Any]]]:
        """The stored rows with a key of ``rows``."""
        merged, by = self.spec.merged, self._lookup_by
        shown = [f"{merged[c]}(`{c}`) AS {c}_" if c in merged else f"`{c}`" for c in self.target.columns]
        listed = ", ".join(sorted({"(" + ", ".join(sql_text(row.get(name) or "") for name in by) + ")" for row in rows}))
        left = "(" + ", ".join(by) + ")" if len(by) > 1 else by[0]
        group = " GROUP BY " + ", ".join(f"`{c}`" for c in self.target.columns if c not in merged) if merged else ""
        found: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for row in target.query(
            f"SELECT {', '.join(shown)} FROM {sql_name(self.target.name)}{self.target.final} WHERE {left} IN ({listed}){group}"
        ):
            row = {name[:-1] if name[:-1] in merged else name: value for name, value in row.items()}
            found.setdefault(self.key(row), []).append(row)
        return found

    def is_stored(self, row: Mapping[str, Any], stored: list[dict[str, Any]]) -> bool:
        """Whether the target needs no write for a live row."""
        if self.version:
            return any(int(old[self.version]) >= int(row[self.version]) for old in stored)
        return any(not differences(row, old, self.target.columns) for old in stored)

    def must_delete(self, row: Mapping[str, Any], stored: list[dict[str, Any]]) -> bool:
        return any(
            not int(old.get("is_deleted") or 0) and (not self.version or int(old[self.version]) < int(row[self.version]))
            for old in stored
        )


# -- comparing ---------------------------------------------------------------


def canonical(value: Any, kind: str) -> Any:
    """``value`` as both stores mean it. TrajectDB writes 64-bit integers as
    text, and a timestamp with six digits or none."""
    inner = kind.removeprefix("Nullable(").removesuffix(")") if kind.startswith("Nullable(") else kind
    if value is None:
        return None if inner is not kind else canonical(coerced(None, kind), kind)
    if inner.startswith("DateTime"):
        return epoch_ns(value) if isinstance(value, str) else int(value)
    if inner.startswith(("UInt", "Int")):
        return int(value)
    if inner.startswith("Float"):
        return float(value)
    if inner.startswith(("Array(Float", "Vector")):
        return ["f32", vector_sha256(value)] if "32" in inner or inner.startswith("Vector") else [float(v) for v in value]
    if isinstance(value, bool):
        return int(value)
    return value


def differences(row: Mapping[str, Any], stored: Mapping[str, Any], columns: Mapping[str, str]) -> list[str]:
    """The columns of ``row`` whose stored value is another one."""
    return [
        name for name, value in row.items()
        if name in columns and name != "_version" and canonical(value, columns[name]) != canonical(stored.get(name), columns[name])
    ]


def _content(row: Mapping[str, Any]) -> bytes:
    text = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.blake2b(text.encode(), digest_size=16).digest()


__all__ = [
    "AdapterError", "Copier", "MigrationError", "Plan", "Superseded", "Table", "TableReader", "Unit", "canonical", "differences",
    "make_plan", "read_spans", "source_tables", "span_units", "target_tables", "target_unit",
]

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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .adapters import AdapterError, ClickHouseSource, Loader, TrajectDBTarget, Undecodable, batches, sql_name, sql_text
from .content import item_reader, with_full_content
from .journal import StateJournal
from .quarantine import ROW_ERRORS, Quarantine, reason_of, row_identity, span_identity
from .routing import PEERDB_PREFIX, REBUILT_METRIC_TABLES, ROUTING_MAP, SAVED_METRIC_TABLES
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
    # Left out with --skip-rebuildable-derived-metrics.
    rebuilt: dict[str, int] = field(default_factory=dict)

    def left_out(self) -> dict[str, Any]:
        """For the result of a phase: every table that is not copied."""
        return {"not_copied": self.not_copied, "accepted_loss": self.accepted_loss, "rebuilt_after_the_switch": self.rebuilt}


REBUILT_WHY = (
    "The metrics worker computes them from spans: after the switch each metric needs a new backfill, which this tool does not start."
    " PostgreSQL still records them as computed until then. A project above METRICS_BACKFILL_MAX_SPANS gets no history"
)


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
            hint = "; run `schema` again, which adds them" if table.name in SAVED_METRIC_TABLES else ""
            return [f"{table.name}: {spec.target} has no column for {', '.join(sorted(missing))}{hint}"]
    return []


def make_plan(
    source: Mapping[str, Table], target: Mapping[str, Table], accept_loss: Iterable[str] = (), *, skip_rebuildable: bool = False
) -> Plan:
    """Every source table with rows is copied, comes from PostgreSQL, or is named
    as not copied and why. One that is neither is a problem, never an omission."""
    plan, accepted, rebuildable = Plan(), set(accept_loss), []
    for name, table in source.items():
        rule, spec = ROUTING_MAP.get(name), spec_for(name)
        if name in accepted and name != SPANS:
            plan.accepted_loss[name] = table.rows
        elif skip_rebuildable and name in REBUILT_METRIC_TABLES:
            # All of them: totals without their checkpoint would read as complete.
            if table.rows:
                plan.rebuilt[name] = table.rows
        elif spec is not None:
            if table.rows == 0:
                continue
            problems = _table_problems(spec, table, target.get(spec.target))
            plan.problems += problems
            if problems and name in REBUILT_METRIC_TABLES:
                rebuildable.append(name)
            if not problems:
                plan.copied.append(spec)
        elif rule is None:
            if table.rows:
                plan.problems.append(f"{name}: {table.rows} rows and no route in routing.py")
        elif rule.mechanism == "pg-mirror":
            plan.postgres[name] = table.rows
        else:
            plan.not_copied[name] = {"rows": table.rows, "why": rule.reason}
    if rebuildable:
        plan.problems.append(
            f"--skip-rebuildable-derived-metrics leaves out the metric tables that can be made again ({', '.join(rebuildable)}). {REBUILT_WHY}"
        )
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

    @property
    def _next_day(self) -> str:
        return (date.fromisoformat(self.day) + timedelta(days=1)).isoformat()

    def source_where(self) -> str:
        return (
            f"project_id = {sql_text(self.project)} AND start_time >= '{self.day} 00:00:00.000000'"
            f" AND start_time < '{self._next_day} 00:00:00.000000'"
        )

    def target_where(self) -> str:
        """The same spans in TrajectDB, by the integer it stores. 1.14.2 answers
        to ``start_time`` as well, but to a column a version does not have it
        answers with no rows and no error, so this relies on the stored one."""
        return (
            f"project_id = {sql_text(self.project)} AND start_ns >= {epoch_ns(self.day)}"
            f" AND start_ns < {epoch_ns(self._next_day)}"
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


def target_count(target: TrajectDBTarget, unit: Unit) -> int:
    """The number of a day's spans, which TrajectDB counts from its index."""
    return int(target.one(f"SELECT count() AS n FROM spans WHERE {unit.target_where()}")["n"])


def target_marks(target: TrajectDBTarget, unit: Unit, *names: str) -> list[dict[str, Any]]:
    """The ids of a day's spans with their ``_version`` and the asked columns.

    An added column such as ``_version`` makes TrajectDB read each span whole,
    seconds for a day; the attribute of that name, as it is, comes from the
    index. A span written without one has none there and 0 in the column, so
    then the columns are read after all.
    """
    where = unit.target_where()
    shown = ", ".join(("trace_id", "span_id", *(name if name == "start_ns" else f"attributes['{name}'] AS {name}" for name in ("_version", *names))))
    found = list(target.query(f"SELECT {shown} FROM spans WHERE {where}"))
    if any(row.get("_version") is None for row in found):
        found = list(target.query(f"SELECT {', '.join(('trace_id', 'span_id', '_version', *names))} FROM spans WHERE {where}"))
    return found


def keys_listed(columns: Sequence[str], keys: Iterable[Sequence[Any]], *, joined: bool = True) -> str:
    """A condition that is true for every row with one of ``keys``, each column
    against its own list. ``joined`` keeps most rows out that only have parts of
    different keys; it does not promise to keep out all."""
    keys = list(keys)

    def listed(values: Iterable[Any]) -> str:
        return ", ".join(sorted({sql_text(value) for value in values}))

    parts = [f"`{name}` IN ({listed(key[at] for key in keys)})" for at, name in enumerate(columns)]
    if joined and len(columns) > 1:
        text = "concat(" + ", '|', ".join(f"`{name}`" for name in columns) + ")"
        parts.append(f"{text} IN ({listed('|'.join(map(str, key)) for key in keys)})")
    return " AND ".join(parts)


def read_spans(
    source: ClickHouseSource, table: Table, unit: Unit, *, after: tuple[str, str] | None = None
) -> Iterator[dict[str, Any]]:
    """A day's live spans in the order of their ids. One that is not UTF-8 comes
    as ``Undecodable``, and nan and inf come as text."""
    columns = ", ".join(sql_name(name) for name in table.columns)
    start = f" AND (trace_id, id) > ({sql_text(after[0])}, {sql_text(after[1])})" if after else ""
    return source.query(
        f"SELECT {columns} FROM {sql_name(SPANS)}{table.final} WHERE is_deleted = 0 AND {unit.source_where()}{start} ORDER BY trace_id, id",
        tolerant=True, output_format_json_quote_denormals="1",
    )


def span_ids(row: Mapping[str, Any]) -> dict[str, Any]:
    """What names a span in the quarantine."""
    return {name: row.get(name) for name in ("project_id", "trace_id", "id", "start_time", "_version")}


def converted_spans(
    rows: Iterable[Mapping[str, Any]], fetch: Callable, bad: Callable[[Mapping[str, Any], Exception], None]
) -> Iterator[tuple[Mapping[str, Any], dict[str, Any]]]:
    """Each legacy span and its row for TrajectDB. One that has none goes to
    ``bad`` with the reason."""
    readable = []
    for row in rows:
        if isinstance(row, Undecodable):
            bad(row, ValueError("its text is not UTF-8"))
        else:
            readable.append(row)
    for row in with_full_content(readable, fetch, bad):
        try:
            shaped = legacy_span_row(row)
        except ROW_ERRORS as exc:
            bad(row, exc)
            continue
        yield row, shaped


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
        occupied: Iterable[str] = (),
        workers: int = 1,
        quarantine: Quarantine | None = None,
    ):
        if batch_rows < 1:
            raise ValueError("--batch-rows must be at least 1")
        if workers < 1:
            raise ValueError("--workers must be at least 1")
        self.source, self.target, self.journal = source, target, journal
        self.batch_rows, self.report, self.workers = batch_rows, report, workers
        self.quarantine = quarantine or Quarantine(journal, limit=0)
        self._failed: list[BaseException] = []
        # Rows written to the target before this are copies; a later one may be
        # the application's, and is never removed.
        self.started = int(journal.get_watermark("copy:started", 0) or 0)
        # Tables that had rows before the first copy, as when the new release
        # ran before the migration did. A row there that the source lacks may be
        # the application's, however old, so none is removed or written over.
        self.occupied = set(journal.get_watermark("copy:occupied", occupied) or ())
        if not self.started:
            journal.set_watermark("copy:occupied", sorted(self.occupied))
            self.started = time.time_ns()
            journal.set_watermark("copy:started", self.started)

    # -- several at once -------------------------------------------------------

    def each(self, run: Callable[[Any], Any], items: Iterable[Any]) -> Iterator[Any]:
        """``run`` of every item with ``workers`` at work, as each one ends.
        After the first that fails no other starts, those at work stop at their
        next batch, and that first error is the one that is raised."""
        def guarded(item: Any) -> Any:
            self._go_on()
            try:
                return run(item)
            except BaseException as exc:
                self._failed.append(exc)
                raise

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            waiting = [pool.submit(guarded, item) for item in items]
            try:
                for done in as_completed(waiting):
                    yield done.result()
            except BaseException as exc:
                self._failed.append(exc)
                for future in waiting:
                    future.cancel()
                if self._failed[0] is exc:
                    raise
                raise self._failed[0] from None

    def _go_on(self) -> None:
        if self._failed:
            raise MigrationError("stopped, because another part of the copy failed")

    # -- spans ---------------------------------------------------------------

    def copy_spans(self, table: Table, *, resume: bool = True) -> dict[str, int]:
        """Copy every unit that the journal does not show as copied in the state
        the source has now, that ``verify`` found different, or that has a span
        set aside: what was wrong with that one may be put right by now."""
        superseded = Superseded(self.source)
        units = span_units(self.source, superseded)
        drifted = set(self.journal.get_watermark("spans:drifted", []) or [])
        aside = self.quarantine.scopes(SPANS)
        totals = {"units": len(units), "units_copied": 0, "rows": 0, "tombstones": 0, "superseded": superseded.count}
        waiting = []
        for unit, mark in units.items():
            seen = self.journal.get_watermark(f"spans:{unit.name}", {}) or {}
            if resume and seen.get("done") == mark and unit.name not in drifted and unit.name not in aside:
                continue
            after = tuple(seen["after"]) if resume and seen.get("copying") == mark and seen.get("after") else None
            waiting.append((unit, mark, after))

        def copy_one(item: tuple[Unit, dict[str, int], Any]) -> tuple[Unit, int, int]:
            unit, mark, after = item
            state = f"spans:{unit.name}"
            rows, tombstones = self._copy_unit(table, unit, mark, state, after, superseded)
            if target_count(self.target, unit) > mark["n"] - len(self.quarantine.known(SPANS, unit.name)):
                tombstones += self._remove_spans(unit, superseded)
            self.journal.set_watermark(state, {"done": mark})
            return unit, rows, tombstones

        for unit, rows, tombstones in self.each(copy_one, waiting):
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
            self.quarantine.clear(SPANS, name)
            totals["tombstones"] += self._tombstones(table, unit, self._stored(unit)) + self._remove_spans(unit, superseded)
            self.journal.set_watermark(f"spans:{name}", {"done": {"n": 0, "f": 0}})
        self.journal.set_watermark("spans:drifted", [])
        totals["quarantined"] = self.quarantine.count(SPANS)
        return totals

    def _stored(self, unit: Unit) -> dict[bytes, int]:
        return {span_id_digest(row["trace_id"], row["span_id"]): int(row["_version"] or 0) for row in target_marks(self.target, unit)}

    def _copy_unit(
        self, table: Table, unit: Unit, mark: Mapping[str, int], state: str, after: Any, superseded: Superseded
    ) -> tuple[int, int]:
        stale: list[tuple[Mapping[str, Any], int]] = []

        def set_aside(row: Mapping[str, Any], error: Exception) -> None:
            self.quarantine.add(SPANS, span_identity(row), span_ids(row), reason_of(error, SPAN_COLUMNS), scope=unit.name)
            if (version := stored.get(span_id_digest(row["trace_id"], row["id"]))) is not None:
                stale.append((row, version))

        if after is None:  # Else those before it were judged by the run that broke off.
            self.quarantine.clear(SPANS, unit.name)
        stored = self._stored(unit) if target_count(self.target, unit) else {}
        dropped, fetch = superseded.reader(), item_reader(self.source)
        loader = Loader(self.target, SPANS, self.batch_rows, refused=set_aside)
        rows = (row for row in read_spans(self.source, table, unit, after=after) if not dropped(row))
        # Small enough that the content of a batch stays in memory.
        for batch in batches(rows, min(self.batch_rows, 500)):
            self._go_on()
            wanted = [
                row for row in batch
                if stored.get(span_id_digest(row["trace_id"], row["id"]), -1) < int(row["_version"])
            ]
            for raw, row in converted_spans(wanted, fetch, set_aside):
                loader.add(row, raw)
            loader.flush()
            self.journal.set_watermark(state, {"copying": dict(mark), "after": [batch[-1]["trace_id"], batch[-1]["id"]]})
        return loader.stored, self._tombstones(table, unit, stored) + self._withdraw(stale)

    def _withdraw(self, stale: Iterable[tuple[Mapping[str, Any], int]]) -> int:
        """Delete the older copy of a span whose newest state is set aside: it
        would pass for the span as it is."""
        if SPANS in self.occupied:
            return 0
        loader = Loader(self.target, SPANS, self.batch_rows)
        for row, version in stale:
            loader.add({
                "project_id": row["project_id"], "trace_id": row["trace_id"], "span_id": row["id"], "id": row["id"],
                "start_time": row["start_time"], "_version": version + 1, "is_deleted": 1,
                "ingested_at_ns": time.time_ns(), "attributes": {}, "attrs_string": {"project_id": row["project_id"]},
            })
        loader.flush()
        return loader.stored

    def _tombstones(self, table: Table, unit: Unit, stored: Mapping[bytes, int]) -> int:
        """Delete in the target what was deleted at the source since its copy.
        FINAL hides those rows, so they are read without it."""
        if not stored:
            return 0
        loader = Loader(self.target, SPANS, self.batch_rows)
        for row in self.source.query(
            f"SELECT project_id, trace_id, id, start_time, max(_version) AS version FROM {sql_name(SPANS)}"
            f" WHERE is_deleted = 1 AND {unit.source_where()} GROUP BY project_id, trace_id, id, start_time",
            tolerant=True,  # An id that is not UTF-8 was never copied, so it matches nothing.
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
        if SPANS in self.occupied:
            return 0
        there = {
            span_id_digest(row["trace_id"], row["id"])
            for row in self.source.query(f"SELECT trace_id, id FROM {sql_name(SPANS)} FINAL WHERE is_deleted = 0 AND {unit.source_where()}", tolerant=True)
        }
        loader = Loader(self.target, SPANS, self.batch_rows)
        for row in target_marks(self.target, unit, "start_ns", "ingested_at_ns"):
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
        if target.name in self.occupied or not column or any("String" not in target.columns[name] for name in target.key):
            return 0
        # An older copy of a row that is set aside now goes as well.
        aside = self.quarantine.known(reader.spec.source)
        there = {reader.digest(row) for raw, row in reader.live_rows() if not aside or row_identity(raw) not in aside}
        keys = ", ".join(f"`{name}`" for name in target.key)
        live = " WHERE is_deleted = 0" if "is_deleted" in target.columns else ""
        gone = [
            reader.key(row)
            for row in self.target.query(f"SELECT {keys}, `{column}` FROM {sql_name(target.name)}{target.final}{live}")
            if reader.digest(row) not in there and (int(row[column]) < self.started if reader.version else int(row[column]) in stamps)
        ]
        for part in batches(gone, 200):
            # The lists find the rows fast; the pairs keep a row that only has
            # the parts of two different keys.
            where = keys_listed(target.key, part, joined=False)
            if len(target.key) > 1:
                where += f" AND ({keys}) IN (" + ", ".join("(" + ", ".join(map(sql_text, key)) + ")" for key in part) + ")"
            self.target.execute(f"DELETE FROM {sql_name(target.name)} WHERE {where}")
        return len(gone)

    def copy_table(self, spec: TableSpec, table: Table, target: Table) -> dict[str, int]:
        def set_aside(raw: Mapping[str, Any], error: Exception) -> None:
            self.quarantine.add(spec.source, row_identity(raw), reader.ids(raw), reader.reason(error))

        def refused(raw: Mapping[str, Any], error: Exception) -> None:
            totals["rows"] -= 1
            set_aside(raw, error)

        reader = TableReader(self.source, spec, table, target, bad=set_aside)
        self.quarantine.clear(spec.source)
        empty = int(self.target.one(f"SELECT count() AS n FROM {sql_name(spec.target)}{target.final}")["n"]) == 0
        loader = Loader(self.target, spec.target, self.batch_rows, refused=refused)
        totals = {"read": 0, "rows": 0, "tombstones": 0}
        if not reader.version:
            # Before the first row is sent: an interrupted run's rows are copies too.
            stamps = [*(self.journal.get_watermark(f"stamps:{spec.source}", []) or []), reader.stamp]
            self.journal.set_watermark(f"stamps:{spec.source}", stamps)
        # Without a version of the source's own, which of two rows is newer is not known.
        guarded = target.name in self.occupied and not reader.version and "_version" in target.columns

        def the_applications(old: list[dict[str, Any]]) -> bool:
            return guarded and any(int(row["_version"]) not in stamps for row in old)

        for batch in batches(reader.live_rows(), 500):
            self._go_on()
            totals["read"] += len(batch)
            stored = {} if empty else reader.lookup(self.target, [row for _, row in batch])
            for raw, row in batch:
                old = stored.get(reader.key(row), [])
                if not reader.is_stored(row, old) and not the_applications(old):
                    totals["rows"] += 1
                    loader.add(reader.stamped(row), raw)
        loader.flush()
        deletions = Loader(self.target, spec.target, self.batch_rows)
        for batch in batches(reader.deleted(), 500) if table.deleted and "is_deleted" in target.columns else ():
            self._go_on()
            stored = reader.lookup(self.target, batch)
            for row in batch:
                old = stored.get(reader.key(row), [])
                if reader.must_delete(row, old) and not the_applications(old):
                    deletions.add(reader.stamped(row))
                    totals["tombstones"] += 1
        deletions.flush()
        totals["same_key"] = reader.same_key
        totals["quarantined"] = aside = self.quarantine.count(spec.source)
        live = " WHERE is_deleted = 0" if "is_deleted" in target.columns else ""
        there = int(self.target.one(f"SELECT count() AS n FROM {sql_name(spec.target)}{target.final}{live}")["n"])
        if there > totals["read"] or (aside and there):
            totals["tombstones"] += self._remove_rows(reader)
        self.report({"table": spec.source, "target": spec.target, **totals})
        self.journal.set_watermark(f"table:{spec.source}", totals)
        return totals


class TableReader:
    """The rows of a legacy table as rows of its target."""

    def __init__(
        self, source: ClickHouseSource, spec: TableSpec, table: Table, target: Table,
        bad: Callable[[Mapping[str, Any], Exception], None] | None = None,
    ):
        self.source, self.spec, self.table, self.target = source, spec, table, target
        # Called with a live row that cannot be copied; without it one stops the run.
        self.bad = bad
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
        if isinstance(raw, Undecodable):
            raise ValueError("its text is not UTF-8")
        row = self.spec.shape(raw) if self.spec.shape else {self.spec.renames.get(k, k): v for k, v in raw.items()}
        if "deleted" in row and "deleted" not in columns:
            row["is_deleted"] = int(bool(row.pop("deleted")))
        if unknown := set(row) - set(columns):
            raise ValueError(f"{self.spec.target} has no column for {', '.join(sorted(unknown))}")
        row = {name: coerced(value, columns[name], name) for name, value in row.items()}
        if self.version and not isinstance(row.get(self.version), int):
            raise TypeError(f"it has no {self.version}")
        return row

    def ids(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        """What names a row at the source: its key there, and its id."""
        return {name: raw[name] for name in dict.fromkeys((*self.table.key, "id")) if name in raw}

    def reason(self, error: Exception) -> str:
        return reason_of(error, {*self.table.columns, *self.target.columns})

    def _bad(self, raw: Mapping[str, Any], error: Exception) -> None:
        if self.bad is None:
            raise MigrationError(f"{self.spec.source} {self.ids(raw)}: {self.reason(error)}")
        self.bad(raw, error)

    def _read(self, final: str, where: str, order: str = "") -> Iterator[tuple[dict[str, Any], dict[str, Any] | Exception]]:
        """Each row as the source has it, and as the target takes it or why not."""
        columns = ", ".join(f"`{name}`" for name in self.table.columns)
        for raw in self.source.query(f"SELECT {columns} FROM {sql_name(self.table.name)}{final}{where}{order}", tolerant=True):
            try:
                yield raw, self._shape(raw)
            except ROW_ERRORS as exc:
                yield raw, exc

    def key(self, row: Mapping[str, Any]) -> tuple[str, ...]:
        kinds = self.target.columns
        return tuple(
            str(epoch_ns(row.get(name)) if kinds[name].startswith("DateTime") else "" if row.get(name) is None else row[name])
            for name in self.target.key
        )

    def digest(self, row: Mapping[str, Any]) -> bytes:
        return hashlib.blake2b(repr(self.key(row)).encode(), digest_size=16).digest()

    def live(self) -> Iterator[dict[str, Any]]:
        return (row for _, row in self.live_rows())

    def live_rows(self) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
        """The live rows, each with the one of the source it comes from. Of two
        different ones with one key a target that keeps one per key would hold
        only one, so the second is set aside like a row that cannot be copied.
        They are read in one order, for every pass to choose the same one."""
        flag, self._live, self.same_key = self.table.deleted, {}, 0
        remember = not self._unique or (bool(flag) and not self.version)
        plain = [name for name in dict.fromkeys((*self.table.key, "id")) if name in self.table.columns]
        order = " ORDER BY " + ", ".join(f"`{name}`" for name in plain) if plain and not self._unique and self.target.final else ""
        for raw, row in self._read(self.table.final, f" WHERE `{flag}` = 0" if flag else "", order):
            if isinstance(row, Exception):
                self._bad(raw, row)
                continue
            if remember:
                content = _content({name: value for name, value in row.items() if name != "id"})
                key = self.digest(row) if self.target.final else self.digest(row) + content
                if key in self._live:
                    if self._live[key] == content:
                        self.same_key += 1
                    else:
                        self._bad(raw, ValueError(
                            f"another live row with other content has the same key ({', '.join(self.target.key)}) of {self.spec.target}"
                        ))
                    continue
                self._live[key] = content
            yield raw, row

    def deleted(self) -> Iterator[dict[str, Any]]:
        """One row per deleted key that is not live again. FINAL hides those
        rows in some engines, so they are read without it. A deleted row that
        cannot be converted never was in the target."""
        given: set[bytes] = set()
        for _, row in self._read("", f" WHERE `{self.table.deleted}` = 1"):
            if isinstance(row, Exception):
                continue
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
        """The stored rows with a key of ``rows``.

        TrajectDB compares ``(a, b) IN (500 pairs)`` with every row of the table
        pair by pair, and a list for each column with an index. The lists also
        let through ``a`` of one row with ``b`` of another, so which rows were
        asked for is decided here."""
        merged = self.spec.merged
        shown = [f"{merged[c]}(`{c}`) AS {c}_" if c in merged else f"`{c}`" for c in self.target.columns]
        group = " GROUP BY " + ", ".join(f"`{c}`" for c in self.target.columns if c not in merged) if merged else ""
        asked = {self.key(row) for row in rows}
        found: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for row in target.query(
            f"SELECT {', '.join(shown)} FROM {sql_name(self.target.name)}{self.target.final}"
            f" WHERE {keys_listed(self._lookup_by, [[row.get(name) or '' for name in self._lookup_by] for row in rows])}{group}"
        ):
            row = {name[:-1] if name[:-1] in merged else name: value for name, value in row.items()}
            if (key := self.key(row)) in asked:
                found.setdefault(key, []).append(row)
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
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest()


__all__ = [
    "AdapterError", "Copier", "MigrationError", "Plan", "Superseded", "Table", "TableReader", "Unit", "canonical", "converted_spans",
    "differences", "keys_listed", "make_plan", "read_spans", "source_tables", "span_units", "target_count", "target_marks", "target_tables",
]

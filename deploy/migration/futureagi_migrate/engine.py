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
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .adapters import AdapterError, ClickHouseSource, Loader, TrajectDBTarget, Undecodable, batches, in_order, sql_name, sql_text
from .content import item_reader, with_full_content
from .journal import StateJournal
from .quarantine import ROW_ERRORS, Quarantine, reason_of, row_identity, span_identity
from .routing import PEERDB_PREFIX, REBUILT_METRIC_TABLES, ROUTING_MAP, SAVED_METRIC_TABLES
from .rows import (
    SEARCH_INDEX_TABLE, SPAN_COLUMNS, coerced, epoch_ns, legacy_span_parts, legacy_span_row, mark_indexed, search_index_row,
)
from .tables import SPANS, TableSpec, spec_for
from .vector_etl import vector_sha256

CATALOG_DATABASE = "property_catalog"
_NOT_DATA = ("View", "Dictionary", "Kafka", "Null", "Buffer")
_DELETED = ("is_deleted", "deleted")
_FINGERPRINT = 1_000_003
TABLE_CHUNK_THRESHOLD = 10_000
TABLE_PART_ROWS = 50_000
_MAX_SPLIT_CARDINALITY = 2000
_TABLE_WATERMARK_COLUMNS = (
    "last_seen", "updated_at", "last_updated", "committed_at", "as_of", "completed_at", "started_at", "created_at", "persisted_at",
)
_SUBSTR_SPLIT_SUFFIXES = ("_fingerprint", "_hash", "_id")
_SPAN_BYTE_COLUMNS = ("input", "output", "attributes_extra", "span_events", "tags", "status_message", "name", "metadata", "resource_attrs")
_SPAN_ROW_OVERHEAD_BYTES = 1024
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
    for row in _retry_transient(
        source,
        lambda: list(source.query(
            f"SELECT database, `table`, name, type, default_kind FROM system.columns WHERE database IN ({databases}) ORDER BY database, `table`, position"
        )),
    ):
        if row["default_kind"] in ("MATERIALIZED", "ALIAS"):
            derived.setdefault(name(row), set()).add(row["name"])
        else:
            columns.setdefault(name(row), {})[row["name"]] = row["type"]
    found = {}
    for row in _retry_transient(
        source,
        lambda: list(source.query(
            f"SELECT database, name, engine, sorting_key, total_rows, total_bytes FROM system.tables WHERE database IN ({databases}) ORDER BY database, name"
        )),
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
        twice = _retry_transient(
            source,
            lambda: [
                (row["trace_id"], row["id"])
                for row in source.query(
                    "SELECT toString(project_id) AS project, trace_id, id, count() AS n"
                    f" FROM {table} FINAL WHERE is_deleted = 0 GROUP BY project, trace_id, id HAVING n > 1"
                )
            ],
        )
        self._newest: dict[tuple[str, str, str], tuple[int, str]] = {}
        copies: list[dict[str, Any]] = []
        for part in batches(dict.fromkeys(twice), 500):
            ids = ", ".join(f"({sql_text(trace)}, {sql_text(span)})" for trace, span in part)
            for row in _retry_transient(
                source,
                lambda ids=ids: list(source.query(
                    "SELECT project_id, trace_id, id, start_time, _version, model, status, prompt_tokens, completion_tokens"
                    f" FROM {table} FINAL WHERE is_deleted = 0 AND (trace_id, id) IN ({ids})"
                )),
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
    for row in _retry_transient(
        source,
        lambda: list(source.query(
            f"SELECT toString(project_id) AS project, toString(toDate(start_time)) AS day, count() AS n, sum(_version % {_FINGERPRINT}) AS f"
            f" FROM {sql_name(SPANS)} FINAL WHERE is_deleted = 0 GROUP BY project, day ORDER BY project, day"
        )),
    ):
        dropped = superseded.dropped.get((row["project"], row["day"]), [])
        mark = {"n": int(row["n"]) - len(dropped), "f": int(row["f"]) - sum(v % _FINGERPRINT for v in dropped)}
        units[Unit(row["project"], row["day"])] = mark
    return units


def _span_bytes_expr(table: Table) -> str:
    cols = [
        name for name in _SPAN_BYTE_COLUMNS
        if name in table.columns and _unwrap_type(table.columns[name])[0] == "String"
    ]
    base = f"count() * {_SPAN_ROW_OVERHEAD_BYTES}"
    if not cols:
        return base
    return base + " + sum(" + " + ".join(f"length(coalesce(`{name}`, ''))" for name in cols) + ")"


def span_unit_bytes(source: ClickHouseSource, table: Table) -> dict[Unit, int]:
    """Estimated uncompressed bytes per project-day (streamed without ``FINAL``)."""
    expr = _span_bytes_expr(table)
    rows = _retry_transient(
        source,
        lambda: list(source.query(
            f"SELECT toString(project_id) AS project, toString(toDate(start_time)) AS day, {expr} AS b"
            f" FROM {sql_name(SPANS)} WHERE is_deleted = 0 GROUP BY project, day"
        )),
    )
    return {Unit(row["project"], row["day"]): max(int(row["b"] or 0), 0) for row in rows}


def span_unit_hours(source: ClickHouseSource, table: Table, unit: Unit) -> dict[int, tuple[int, int]]:
    """Estimated ``(rows, uncompressed_bytes)`` per UTC hour for one heavy unit."""
    expr = _span_bytes_expr(table)
    rows = _retry_transient(
        source,
        lambda: list(source.query(
            f"SELECT substr(toString(start_time), 12, 2) AS hour, count() AS n, {expr} AS b"
            f" FROM {sql_name(SPANS)} WHERE is_deleted = 0 AND {unit.source_where()} GROUP BY hour ORDER BY hour"
        )),
    )
    found: dict[int, tuple[int, int]] = {}
    for row in rows:
        try:
            hour = int(row["hour"])
        except (TypeError, ValueError):
            continue
        if 0 <= hour < 24:
            found[hour] = (int(row["n"] or 0), max(int(row["b"] or 0), 0))
    return found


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


def _retry_transient(source: ClickHouseSource, run: Callable[[], Any]) -> Any:
    """Retry a bounded ClickHouse read cleanly on mid-stream socket/HTTP drops."""
    retries = max(int(getattr(source, "retries", 0) or 0), 0)
    sleep = getattr(source, "_sleep", time.sleep)
    for attempt in range(retries + 1):
        try:
            return run()
        except AdapterError as exc:
            if not exc.transient or attempt == retries:
                raise
            sleep(min(0.25 * 2**attempt, 10.0))
    raise AssertionError("unreachable")


def read_spans(
    source: ClickHouseSource,
    table: Table,
    unit: Unit,
    *,
    after: tuple[str, str] | None = None,
    ordered: bool = True,
) -> Iterator[dict[str, Any]]:
    """A day's live spans, optionally in the order of their ids. One that is not
    UTF-8 comes as ``Undecodable``, and nan and inf come as text."""
    columns = ", ".join(sql_name(name) for name in table.columns)
    if after and not ordered:
        raise ValueError("after cursor requires ordered=True")
    start = f" AND (trace_id, id) > ({sql_text(after[0])}, {sql_text(after[1])})" if after else ""
    order = " ORDER BY trace_id, id" if ordered else ""
    return source.query(
        f"SELECT {columns} FROM {sql_name(SPANS)}{table.final} WHERE is_deleted = 0 AND {unit.source_where()}{start}{order}",
        tolerant=True, output_format_json_quote_denormals="1",
    )


def span_ids(row: Mapping[str, Any]) -> dict[str, Any]:
    """What names a span in the quarantine."""
    return {name: row.get(name) for name in ("project_id", "trace_id", "id", "start_time", "_version")}


def converted_span_parts(
    rows: Iterable[Mapping[str, Any]], fetch: Callable, bad: Callable[[Mapping[str, Any], Exception], None]
) -> Iterator[tuple[Mapping[str, Any], dict[str, Any], dict[str, Any]]]:
    """Each legacy span, its TrajectDB row, and its decoded ``attributes_extra`` map."""
    readable = []
    for row in rows:
        if isinstance(row, Undecodable):
            bad(row, ValueError("its text is not UTF-8"))
        else:
            readable.append(row)
    for row in with_full_content(readable, fetch, bad):
        try:
            shaped, extra = legacy_span_parts(row)
        except ROW_ERRORS as exc:
            bad(row, exc)
            continue
        yield row, shaped, extra


def converted_spans(
    rows: Iterable[Mapping[str, Any]], fetch: Callable, bad: Callable[[Mapping[str, Any], Exception], None]
) -> Iterator[tuple[Mapping[str, Any], dict[str, Any]]]:
    """Each legacy span and its row for TrajectDB. One that has none goes to
    ``bad`` with the reason."""
    for raw, shaped, _ in converted_span_parts(rows, fetch, bad):
        yield raw, shaped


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
        processes: int = 1,
        has_search_index: bool = False,
        go_on: Callable[[], None] = lambda: None,
        table_chunk_threshold: int = TABLE_CHUNK_THRESHOLD,
        table_part_rows: int = TABLE_PART_ROWS,
    ):
        if batch_rows < 1:
            raise ValueError("--batch-rows must be at least 1")
        if workers < 1:
            raise ValueError("--workers must be at least 1")
        self.source, self.target, self.journal = source, target, journal
        self.batch_rows, self.report, self.workers = batch_rows, report, workers
        # Above 1, spans and large non-span tables are converted in processes of
        # their own (parallel.py); ``go_on`` is how such a one hears that it has to stop.
        self.processes, self._may_go_on = processes, go_on
        self.has_search_index = has_search_index
        self.table_chunk_threshold = table_chunk_threshold
        self.table_part_rows = table_part_rows
        self.quarantine = quarantine or Quarantine(journal, limit=0)
        self._failed: list[BaseException] = []
        self._journal_lock = threading.Lock()
        self._process_lock = threading.Lock()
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
        self._may_go_on()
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
        seen_map = {name: val for name, val in self.journal.watermarks("spans:") if isinstance(val, dict)}
        waiting = []
        for unit, mark in units.items():
            seen = seen_map.get(unit.name, {})
            if resume and seen.get("done") == mark and unit.name not in drifted and unit.name not in aside:
                continue
            after = tuple(seen["after"]) if resume and seen.get("copying") == mark and seen.get("after") else None
            waiting.append((unit, mark, after))

        def copy_one(item: tuple[Unit, dict[str, int], Any]) -> tuple[Unit, int, int]:
            unit, mark, after = item
            state = f"spans:{unit.name}"
            rows, tombstones = self._copy_unit(table, unit, mark, state, after, superseded)
            return unit, rows, tombstones + self._finish_unit(unit, mark, superseded)

        copied = self._in_processes(table, waiting, superseded) if self.processes > 1 and waiting else self.each(copy_one, waiting)
        for unit, rows, tombstones in copied:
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

    def _finish_unit(self, unit: Unit, mark: Mapping[str, int], superseded: Superseded) -> int:
        """After the last row of a unit: what the target has too many of goes,
        and the journal says that the unit is copied."""
        removed = 0
        if target_count(self.target, unit) > mark["n"] - len(self.quarantine.known(SPANS, unit.name)):
            removed = self._remove_spans(unit, superseded)
        self.journal.set_watermark(f"spans:{unit.name}", {"done": dict(mark)})
        return removed

    def _in_processes(self, table: Table, waiting: list[tuple[Unit, dict[str, int], Any]], superseded: Superseded) -> Iterator[tuple[Unit, int, int]]:
        """The same with a process for each part of a unit. A unit that broke off
        starts over, which compares its rows and sends only what is missing."""
        from .parallel import Work, copy_part, in_processes, parts_of  # It needs this module.

        marks = {unit: mark for unit, mark, _ in waiting}
        parts = [(unit, part) for unit, mark in marks.items() for part in parts_of(unit, mark["n"])]
        left: dict[Unit, int] = {}
        for unit, _ in parts:
            left[unit] = left.get(unit, 0) + 1
        sums = {unit: [0, 0] for unit in marks}
        begun: set[Unit] = set()
        work = Work(
            self.source, table, superseded, self.target, batch_rows=self.batch_rows, occupied=tuple(self.occupied), max_quarantine_rows=self.quarantine.limit,
            has_search_index=self.has_search_index,
        )
        for at, done in in_processes(copy_part, [part for _, part in parts], work, self.processes):
            unit = parts[at][0]
            if unit not in begun:
                # Not copied from here on, so a run that breaks off judges it again.
                begun.add(unit)
                self.journal.set_watermark(f"spans:{unit.name}", {"copying": dict(marks[unit])})
                self.quarantine.clear(SPANS, unit.name)
            for identity, ids, reason, scope in done.aside:
                self.quarantine.add(SPANS, identity, ids, reason, scope=scope)
            sums[unit][0] += done.rows
            sums[unit][1] += done.tombstones
            if not done.finished:
                continue  # The error is raised once those still at work have stopped.
            left[unit] -= 1
            if not left[unit]:
                yield unit, sums[unit][0], sums[unit][1] + self._finish_unit(unit, marks[unit], superseded)

    def copy_part(self, table: Table, part: Unit, superseded: Superseded) -> tuple[int, int]:
        """Copy one part of a unit; the rest is up to the one who gave it out."""
        return self._copy_unit(table, part, {}, "part", None, superseded)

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
        fetch = item_reader(self.source)
        loader = Loader(self.target, SPANS, self.batch_rows, refused=set_aside)
        index_loader = Loader(self.target, SEARCH_INDEX_TABLE, self.batch_rows) if self.has_search_index else None
        cursor = tuple(after) if after else None
        retries = max(int(getattr(self.source, "retries", 0) or 0), 0)
        max_total_retries = max(retries * 10, 50)
        sleep = getattr(self.source, "_sleep", time.sleep)
        chunk_size = min(self.batch_rows, 500)
        attempt = total_retries = 0
        while True:
            waiting = 0
            last_seen = cursor
            dropped = superseded.reader()
            chunk: list[dict[str, Any]] = []

            def flush_chunk(batch: list[dict[str, Any]], *, force: bool = False) -> None:
                nonlocal waiting, last_seen, cursor, attempt
                if not batch:
                    return
                self._go_on()
                wanted = [
                    row for row in batch
                    if stored.get(span_id_digest(row["trace_id"], row["id"]), -1) < int(row["_version"])
                ]
                converted = list(converted_spans(wanted, fetch, set_aside))
                if index_loader is not None and converted:
                    indexed: list[tuple[dict[str, Any], bool]] = []
                    for _, row in converted:
                        index_row, whole = search_index_row(row)
                        index_loader.add(index_row)
                        indexed.append((row, whole))
                    # The derived row is durable before a span claims that its
                    # payload is indexed. A failed index insert leaves spans
                    # untouched and preserves the full-span fallback.
                    index_loader.flush()
                    for row, whole in indexed:
                        if whole:
                            mark_indexed(row)
                for raw, row in converted:
                    loader.add(row, raw)
                last_seen = (batch[-1]["trace_id"], batch[-1]["id"])
                waiting += len(batch)
                if force or (index_loader is not None and converted) or waiting >= self.batch_rows:
                    loader.flush()
                    waiting = 0
                    cursor = last_seen
                    attempt = 0
                    self.journal.set_watermark(state, {"copying": dict(mark), "after": list(cursor)})

            try:
                for row in read_spans(self.source, table, unit, after=cursor):
                    if dropped(row):
                        continue
                    chunk.append(row)
                    if len(chunk) >= chunk_size:
                        flush_chunk(chunk)
                        chunk = []
                if chunk:
                    flush_chunk(chunk)
                    chunk = []
                loader.flush()
                break
            except AdapterError as exc:
                if not exc.transient or total_retries >= max_total_retries:
                    raise
                # Commit any already-received partial chunk before restarting from the exact cursor,
                # so even sub-batch drops guarantee forward progress.
                prev_cursor = cursor
                if chunk:
                    flush_chunk(chunk, force=True)
                    chunk = []
                else:
                    loader.flush()
                    if last_seen is not None and last_seen != cursor:
                        cursor = last_seen
                        self.journal.set_watermark(state, {"copying": dict(mark), "after": list(cursor)})
                        attempt = 0
                if cursor != prev_cursor:
                    attempt = 0
                if attempt >= retries:
                    raise
                attempt += 1
                total_retries += 1
                sleep(min(0.25 * 2**attempt, 10.0))
        return loader.stored, self._tombstones(table, unit, stored) + self._withdraw(stale)

    def _withdraw(self, stale: Iterable[tuple[Mapping[str, Any], int]]) -> int:
        """Delete the older copy of a span whose newest state is set aside: it
        would pass for the span as it is."""
        if SPANS in self.occupied:
            return 0
        loader = Loader(self.target, SPANS, self.batch_rows)
        removed: list[tuple[Any, Any, Any, int]] = []
        for row, version in stale:
            next_version = version + 1
            loader.add({
                "project_id": row["project_id"], "trace_id": row["trace_id"], "span_id": row["id"], "id": row["id"],
                "start_time": row["start_time"], "_version": next_version, "is_deleted": 1,
                "ingested_at_ns": time.time_ns(), "attributes": {}, "attrs_string": {"project_id": row["project_id"]},
            })
            removed.append((row["project_id"], row["trace_id"], row["id"], next_version))
        loader.flush()
        self._delete_search_index(removed)
        return loader.stored

    def _tombstones(self, table: Table, unit: Unit, stored: Mapping[bytes, int]) -> int:
        """Delete in the target what was deleted at the source since its copy.
        FINAL hides those rows, so they are read without it."""
        if not stored:
            return 0
        deleted_rows = _retry_transient(
            self.source,
            lambda: list(self.source.query(
                f"SELECT project_id, trace_id, id, start_time, max(_version) AS version FROM {sql_name(SPANS)}"
                f" WHERE is_deleted = 1 AND {unit.source_where()} GROUP BY project_id, trace_id, id, start_time",
                tolerant=True,  # An id that is not UTF-8 was never copied, so it matches nothing.
            )),
        )
        loader = Loader(self.target, SPANS, self.batch_rows)
        removed: list[tuple[Any, Any, Any, int]] = []
        for row in deleted_rows:
            version = int(row["version"])
            if stored.get(span_id_digest(row["trace_id"], row["id"]), 1 << 64) < version:
                loader.add({
                    "project_id": row["project_id"], "trace_id": row["trace_id"], "span_id": row["id"], "id": row["id"],
                    "start_time": row["start_time"], "_version": version, "is_deleted": 1,
                    "ingested_at_ns": time.time_ns(), "attributes": {}, "attrs_string": {"project_id": row["project_id"]},
                })
                removed.append((row["project_id"], row["trace_id"], row["id"], version))
        loader.flush()
        self._delete_search_index(removed)
        return loader.stored

    def _remove_spans(self, unit: Unit, superseded: Superseded) -> int:
        """Delete copied spans the source has no row of any more: it was asked
        to delete the row itself, which leaves nothing to read there."""
        if SPANS in self.occupied:
            return 0
        there = _retry_transient(
            self.source,
            lambda: {
                span_id_digest(row["trace_id"], row["id"])
                for row in self.source.query(
                    f"SELECT trace_id, id FROM {sql_name(SPANS)} FINAL WHERE is_deleted = 0 AND {unit.source_where()}",
                    tolerant=True,
                )
            },
        )
        loader = Loader(self.target, SPANS, self.batch_rows)
        removed: list[tuple[Any, Any, Any, int]] = []
        for row in target_marks(self.target, unit, "start_ns", "ingested_at_ns"):
            if (
                span_id_digest(row["trace_id"], row["span_id"]) not in there
                and int(row["ingested_at_ns"] or 0) < self.started
                and not superseded.knows(unit.project, row["trace_id"], row["span_id"])
            ):
                next_version = int(row["_version"]) + 1
                loader.add({
                    "project_id": unit.project, "trace_id": row["trace_id"], "span_id": row["span_id"], "id": row["span_id"],
                    "start_time_unix_nano": int(row["start_ns"]), "_version": next_version, "is_deleted": 1,
                    "ingested_at_ns": time.time_ns(), "attributes": {}, "attrs_string": {"project_id": unit.project},
                })
                removed.append((unit.project, row["trace_id"], row["span_id"], next_version))
        loader.flush()
        self._delete_search_index(removed)
        return loader.stored

    @staticmethod
    def _trace_forms(trace: Any) -> tuple[str, ...]:
        text = str(trace or "")
        compact = text.replace("-", "")
        forms = {text, compact}
        if len(compact) == 32 and all(char in "0123456789abcdefABCDEF" for char in compact):
            forms.add(f"{compact[:8]}-{compact[8:12]}-{compact[12:16]}-{compact[16:20]}-{compact[20:]}")
        return tuple(sorted(forms))

    def _delete_search_index(self, rows: Iterable[tuple[Any, Any, Any, int]]) -> None:
        """Tombstone derived rows for removed spans via ReplacingMergeTree(_version, is_deleted).

        Inserting tombstones with ``is_deleted = 1`` and a newer ``_version`` hides the
        rows immediately from both ``FINAL`` and plain reads without acquiring the
        table-wide ``DELETE FROM span_search_index`` write lock.
        """
        if not self.has_search_index:
            return
        versions: dict[tuple[str, str, str], int] = {}
        for project, trace, span, version in rows:
            for trace_form in self._trace_forms(trace):
                key = (str(project), trace_form, str(span))
                versions[key] = max(versions.get(key, 0), int(version))
        if not versions:
            return
        loader = Loader(self.target, SEARCH_INDEX_TABLE, self.batch_rows)
        for (project, trace_form, span), version in versions.items():
            loader.add({
                "project_id": project,
                "trace_id": trace_form,
                "span_id": span,
                "start_ns": 0,
                "parent_span_id": "",
                "is_root": 0,
                "tags_text": "[]",
                "input_text": "",
                "output_text": "",
                "_version": version,
                "is_deleted": 1,
            })
        loader.flush()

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
        there = _retry_transient(
            self.source,
            lambda: {reader.digest(row) for raw, row in reader.live_rows() if not aside or row_identity(raw) not in aside},
        )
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

    def _target_live_count(self, spec: TableSpec, target: Table) -> int:
        live = " WHERE is_deleted = 0" if "is_deleted" in target.columns else ""
        if spec.merged and not target.final:
            count = "uniqExact((" + ", ".join(f"`{name}`" for name in target.key) + "))"
        else:
            count = "count()"
        return int(self.target.one(f"SELECT {count} AS n FROM {sql_name(spec.target)}{target.final}{live}")["n"])

    def _copy_table_stream(
        self,
        reader: TableReader,
        spec: TableSpec,
        target: Table,
        *,
        empty: bool,
        extra_where: str = "",
        scope: str = "",
        stamps: set[int] = frozenset(),
        guarded: bool = False,
        batch_workers: int = 1,
    ) -> tuple[int, int]:
        def set_aside(raw: Mapping[str, Any], error: Exception) -> None:
            self.quarantine.add(spec.source, row_identity(raw), reader.ids(raw), reader.reason(error), scope=scope)

        reader.bad = set_aside

        def the_applications(old: list[dict[str, Any]]) -> bool:
            return guarded and any(int(row["_version"]) not in stamps for row in old)

        retries = max(int(getattr(self.source, "retries", 0) or 0), 0)
        sleep = getattr(self.source, "_sleep", time.sleep)
        cur_empty = empty
        total_inserted = 0
        for attempt in range(retries + 1):
            try:
                if batch_workers <= 1:
                    loader = Loader(self.target, spec.target, self.batch_rows, refused=set_aside)
                    read_count = 0
                    batch_size = max(self.batch_rows, 500) if cur_empty else 500
                    for batch in batches(reader.live_rows(extra_where=extra_where), batch_size):
                        self._go_on()
                        read_count += len(batch)
                        stored = {} if cur_empty else reader.lookup(self.target, [row for _, row in batch])
                        for raw, row in batch:
                            old = stored.get(reader.key(row), [])
                            if not reader.is_stored(row, old) and not the_applications(old):
                                loader.add(reader.stamped(row), raw)
                    loader.flush()
                    return read_count, total_inserted + loader.stored

                def handle_batch(batch: list[tuple[Mapping[str, Any], dict[str, Any]]]) -> tuple[int, int]:
                    self._go_on()
                    try:
                        stored = {} if cur_empty else reader.lookup(self.target, [row for _, row in batch])
                        local = Loader(self.target, spec.target, self.batch_rows, refused=set_aside)
                        for raw, row in batch:
                            old = stored.get(reader.key(row), [])
                            if not reader.is_stored(row, old) and not the_applications(old):
                                local.add(reader.stamped(row), raw)
                        local.flush()
                        return len(batch), local.stored
                    except BaseException as exc:
                        if not (isinstance(exc, AdapterError) and exc.transient):
                            self._failed.append(exc)
                        raise

                batch_size = self.batch_rows if cur_empty else 500
                read_count = inserted = 0
                for read_n, stored_n in in_order(handle_batch, batches(reader.live_rows(extra_where=extra_where), batch_size), batch_workers):
                    read_count += read_n
                    inserted += stored_n
                return read_count, total_inserted + inserted
            except AdapterError as exc:
                if not exc.transient or attempt >= retries:
                    raise
                if batch_workers <= 1:
                    loader.flush()
                    total_inserted += loader.stored
                else:
                    total_inserted += inserted
                cur_empty = False
                sleep(min(0.25 * 2**attempt, 10.0))
        raise AssertionError("unreachable")

    def copy_table_part(
        self,
        spec: TableSpec,
        table: Table,
        target: Table,
        part: TablePart,
        *,
        empty: bool = False,
        stamps: Sequence[int] = (),
        stamp: int = 0,
    ) -> tuple[int, int, int]:
        """Copy one partition of a non-span table; returns ``(read, rows, same_key)``."""
        part_empty = empty
        if not part_empty and part.target_where_sql:
            part_empty = int(
                self.target.one(f"SELECT count() AS n FROM {sql_name(spec.target)}{target.final} WHERE {part.target_where_sql}")["n"]
            ) == 0
        reader = TableReader(self.source, spec, table, target)
        if stamp:
            reader.stamp = stamp
        guarded = target.name in self.occupied and not reader.version and "_version" in target.columns
        read_count, inserted = self._copy_table_stream(
            reader, spec, target, empty=part_empty, extra_where=part.where_sql, scope=part.part_id,
            stamps=set(stamps), guarded=guarded, batch_workers=1,
        )
        return read_count, inserted, reader.same_key

    def _run_table_parts(
        self,
        spec: TableSpec,
        table: Table,
        target: Table,
        parts: list[TablePart],
        *,
        empty: bool,
        stamps: list[int],
        stamp: int,
        part_prefix: str,
    ) -> tuple[int, int, int]:
        read_total = rows_total = same_key_total = 0
        if self.processes > 1 and len(parts) > 1:
            from .parallel import Work, copy_table_part, in_processes

            work = Work(
                self.source, table, None, self.target, batch_rows=self.batch_rows, occupied=tuple(self.occupied),
                max_quarantine_rows=self.quarantine.limit, table_spec_source=spec.source, table_target=target,
                table_empty=empty, table_stamps=tuple(stamps), table_stamp=stamp,
            )
            with self._process_lock:
                for at, done in in_processes(copy_table_part, parts, work, self.processes):
                    part = parts[at]
                    self.quarantine.clear(spec.source, part.part_id)
                    for identity, ids, reason, scope in done.aside:
                        self.quarantine.add(spec.source, identity, ids, reason, scope=scope)
                    if not done.finished:
                        continue
                    part_aside = len(self.quarantine.known(spec.source, part.part_id))
                    state: dict[str, Any] = {"read": done.table_read, "same_key": done.table_same_key, "quarantined": part_aside}
                    if part_aside == 0:
                        state["done"] = part.mark
                    self.journal.set_watermark(f"{part_prefix}{part.part_id}", state)
                    read_total += done.table_read
                    rows_total += done.rows
                    same_key_total += done.table_same_key
            return read_total, rows_total, same_key_total

        def run_one(part: TablePart, *, batch_workers: int = 1) -> tuple[TablePart, int, int, int]:
            self._go_on()
            self.quarantine.clear(spec.source, part.part_id)
            part_empty = empty
            if not part_empty and part.target_where_sql:
                part_empty = int(
                    self.target.one(f"SELECT count() AS n FROM {sql_name(spec.target)}{target.final} WHERE {part.target_where_sql}")["n"]
                ) == 0
            part_reader = TableReader(self.source, spec, table, target)
            part_reader.stamp = stamp
            guarded = target.name in self.occupied and not part_reader.version and "_version" in target.columns
            r_n, i_n = self._copy_table_stream(
                part_reader, spec, target, empty=part_empty, extra_where=part.where_sql, scope=part.part_id,
                stamps=set(stamps), guarded=guarded, batch_workers=batch_workers,
            )
            return part, r_n, i_n, part_reader.same_key

        if self.workers > 1 and len(parts) > 1:
            results = self.each(run_one, parts)
        else:
            results = (run_one(part, batch_workers=self.workers if len(parts) == 1 else 1) for part in parts)
        for part, r_n, i_n, sk_n in results:
            part_aside = len(self.quarantine.known(spec.source, part.part_id))
            state = {"read": r_n, "same_key": sk_n, "quarantined": part_aside}
            if part_aside == 0:
                state["done"] = part.mark
            self.journal.set_watermark(f"{part_prefix}{part.part_id}", state)
            read_total += r_n
            rows_total += i_n
            same_key_total += sk_n
        return read_total, rows_total, same_key_total

    def copy_table(self, spec: TableSpec, table: Table, target: Table, *, resume: bool = True) -> dict[str, int]:
        reader = TableReader(self.source, spec, table, target)
        mark_col, is_int, source_mark = _table_mark(self.source, spec, table, reader)
        with self._journal_lock:
            seen = self.journal.get_watermark(f"table:{spec.source}", {}) or {}
            drifted = set(self.journal.get_watermark("tables:drifted", []) or [])
        aside_before = self.quarantine.count(spec.source)
        if (
            resume
            and source_mark is not None
            and target.name not in self.occupied
            and spec.source not in drifted
            and aside_before == 0
            and isinstance(seen, Mapping)
            and seen.get("done") == source_mark
            and seen.get("quarantined", 0) == 0
            and seen.get("target_live") is not None
        ):
            there = self._target_live_count(spec, target)
            if there == int(seen["target_live"]):
                totals = {
                    "read": 0, "rows": 0, "tombstones": 0, "same_key": int(seen.get("same_key", 0)),
                    "quarantined": 0, "skipped": 1,
                }
                self.report({"table": spec.source, "target": spec.target, **totals})
                return totals

        empty = int(self.target.one(f"SELECT count() AS n FROM {sql_name(spec.target)}{target.final}")["n"]) == 0
        stamps: list[int] = []
        if not reader.version:
            # Before the first row is sent: an interrupted run's rows are copies too.
            with self._journal_lock:
                stamps = [*(self.journal.get_watermark(f"stamps:{spec.source}", []) or []), reader.stamp]
                self.journal.set_watermark(f"stamps:{spec.source}", stamps)
        # Without a version of the source's own, which of two rows is newer is not known.
        guarded = target.name in self.occupied and not reader.version and "_version" in target.columns

        def the_applications(old: list[dict[str, Any]]) -> bool:
            return guarded and any(int(row["_version"]) not in stamps for row in old)

        live_rows = source_mark["live"] if source_mark is not None else table.rows
        part_cols = _partition_columns(spec, table, target) if live_rows >= self.table_chunk_threshold else ()
        parts = (
            _table_parts(self.source, spec, table, target, part_cols, mark_col, is_int, self.table_part_rows)
            if part_cols else []
        )
        totals: dict[str, int] = {"read": 0, "rows": 0, "tombstones": 0}
        skipped_read = skipped_same_key = 0
        if len(parts) > 1:
            part_prefix = f"table:{spec.source}:part:"
            aside_scopes = self.quarantine.scopes(spec.source)
            unscoped_aside = "" in aside_scopes
            if unscoped_aside:
                self.quarantine.clear(spec.source, "")
            waiting: list[TablePart] = []
            skipped_parts: list[TablePart] = []
            for part in parts:
                seen_part = self.journal.get_watermark(f"{part_prefix}{part.part_id}", {}) or {}
                if (
                    resume
                    and mark_col
                    and target.name not in self.occupied
                    and not unscoped_aside
                    and spec.source not in drifted
                    and part.part_id not in aside_scopes
                    and isinstance(seen_part, Mapping)
                    and seen_part.get("done") == part.mark
                    and seen_part.get("quarantined", 0) == 0
                ):
                    skipped_parts.append(part)
                    skipped_read += int(seen_part.get("read", part.mark["live"]))
                    skipped_same_key += int(seen_part.get("same_key", 0))
                    continue
                waiting.append(part)
            r_n, i_n, sk_n = self._run_table_parts(
                spec, table, target, waiting, empty=empty, stamps=stamps, stamp=reader.stamp, part_prefix=part_prefix,
            )
            totals["read"] += r_n
            totals["rows"] += i_n
            totals["same_key"] = sk_n + skipped_same_key
            totals["parts"] = len(parts)
            totals["parts_copied"] = len(waiting)
            totals["parts_skipped"] = len(skipped_parts)
            active_ids = {part.part_id for part in parts}
            for stale_id, _ in self.journal.watermarks(part_prefix):
                if stale_id not in active_ids:
                    self.journal.write("DELETE FROM watermarks WHERE name = ?", (f"{part_prefix}{stale_id}",))
                    self.quarantine.clear(spec.source, stale_id)
        else:
            self.quarantine.clear(spec.source)
            batch_workers = self.workers if live_rows >= self.table_chunk_threshold and self.workers > 1 else 1
            r_n, i_n = self._copy_table_stream(
                reader, spec, target, empty=empty, stamps=set(stamps), guarded=guarded, batch_workers=batch_workers,
            )
            totals["read"] = r_n
            totals["rows"] = i_n
            totals["same_key"] = reader.same_key
            skipped_parts = []

        deletions = Loader(self.target, spec.target, self.batch_rows)
        deleted_rows = (
            _retry_transient(self.source, lambda: list(reader.deleted()))
            if table.deleted and "is_deleted" in target.columns else ()
        )
        for batch in batches(deleted_rows, 500):
            self._go_on()
            stored = reader.lookup(self.target, batch)
            for row in batch:
                old = stored.get(reader.key(row), [])
                if reader.must_delete(row, old) and not the_applications(old):
                    deletions.add(reader.stamped(row))
                    totals["tombstones"] += 1
        deletions.flush()
        totals["quarantined"] = aside = self.quarantine.count(spec.source)
        there = self._target_live_count(spec, target)
        total_read = totals["read"] + skipped_read
        if there < total_read and skipped_parts:
            # Target lost rows inside a skipped partition (e.g. deleted directly in TrajectDB):
            # re-sync those partitions so catchup stays self-healing.
            r2, i2, sk2 = self._run_table_parts(
                spec, table, target, skipped_parts, empty=False, stamps=stamps, stamp=reader.stamp,
                part_prefix=f"table:{spec.source}:part:",
            )
            totals["read"] += r2
            totals["rows"] += i2
            totals["same_key"] = totals["same_key"] - skipped_same_key + sk2
            totals["parts_copied"] = totals.get("parts_copied", 0) + len(skipped_parts)
            totals["parts_skipped"] = 0
            totals["quarantined"] = aside = self.quarantine.count(spec.source)
            total_read = totals["read"]
            there = self._target_live_count(spec, target)
        if there > total_read or (aside and there):
            totals["tombstones"] += self._remove_rows(reader)
            there = self._target_live_count(spec, target)
        with self._journal_lock:
            if spec.source in drifted:
                drifted.discard(spec.source)
                self.journal.set_watermark("tables:drifted", sorted(drifted))
            watermark: dict[str, Any] = dict(totals)
            expected_live = source_mark["live"] - totals["same_key"] - aside if source_mark is not None else None
            if (
                source_mark is not None
                and aside == 0
                and target.name not in self.occupied
                and there == expected_live
            ):
                watermark["done"] = source_mark
                watermark["target_live"] = there
            self.journal.set_watermark(f"table:{spec.source}", watermark)
        self.report({"table": spec.source, "target": spec.target, **totals})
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

    def live_rows(self, *, extra_where: str = "") -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
        """The live rows, each with the one of the source it comes from. Of two
        different ones with one key a target that keeps one per key would hold
        only one, so the second is set aside like a row that cannot be copied.
        They are read in one order, for every pass to choose the same one."""
        flag, self._live, self.same_key = self.table.deleted, {}, 0
        remember = not self._unique or (bool(flag) and not self.version)
        plain = [name for name in dict.fromkeys((*self.table.key, "id")) if name in self.table.columns]
        order = " ORDER BY " + ", ".join(f"`{name}`" for name in plain) if plain and not self._unique and self.target.final else ""
        clauses = []
        if flag:
            clauses.append(f"`{flag}` = 0")
        if extra_where:
            clauses.append(f"({extra_where})")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        for raw, row in self._read(self.table.final, where, order):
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


@dataclass(frozen=True)
class TablePart:
    """One disjoint key partition of a non-span table."""

    source: str
    part_id: str
    where_sql: str
    target_where_sql: str
    mark: dict[str, Any]
    rows: int


def _unwrap_type(kind: str) -> tuple[str, bool]:
    nullable = False
    while found := re.fullmatch(r"(LowCardinality|Nullable|SimpleAggregateFunction)\((.*)\)", kind):
        nullable |= found[1] == "Nullable"
        kind = found[2].split(",", 1)[1].strip() if found[1] == "SimpleAggregateFunction" else found[2]
    return kind, nullable


def _watermark_column(spec: TableSpec, table: Table, reader: TableReader) -> tuple[str, bool]:
    col = ""
    if reader.version:
        col = next((src for src, dst in spec.renames.items() if dst == reader.version and src in table.columns), "")
        if not col and reader.version in table.columns:
            col = reader.version
        elif not col and reader.version == "version" and "_version" in table.columns:
            col = "_version"
    if not col:
        col = next((name for name in _TABLE_WATERMARK_COLUMNS if name in table.columns), "")
    if not col:
        return "", False
    inner, _ = _unwrap_type(table.columns[col])
    return col, inner.startswith(("UInt", "Int"))


def _mark_select(table: Table, mark_col: str, is_int: bool) -> str:
    parts = ["count() AS n"]
    if mark_col:
        parts.append(f"toString(min(`{mark_col}`)) AS lo")
        parts.append(f"toString(max(`{mark_col}`)) AS hi")
        if is_int:
            parts.append(f"sum(coalesce(`{mark_col}`, 0) % {_FINGERPRINT}) AS f")
        if mark_col == "last_seen" and "first_seen" in table.columns:
            parts.append("toString(min(`first_seen`)) AS flo")
            parts.append("toString(max(`first_seen`)) AS fhi")
    return ", ".join(parts)


def _deleted_mark_select(mark_col: str, is_int: bool) -> str:
    parts = ["count() AS d"]
    if mark_col:
        parts.append(f"toString(max(`{mark_col}`)) AS dhi")
        if is_int:
            parts.append(f"sum(coalesce(`{mark_col}`, 0) % {_FINGERPRINT}) AS df")
    return ", ".join(parts)


def _build_mark(
    row: Mapping[str, Any], mark_col: str, is_int: bool, has_first_seen: bool, deleted_row: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    mark: dict[str, Any] = {"live": int(row["n"] or 0)}
    if mark_col:
        mark["lo"] = str(row.get("lo") or "")
        mark["hi"] = str(row.get("hi") or "")
        if is_int:
            mark["f"] = int(row.get("f") or 0)
        if has_first_seen:
            mark["flo"] = str(row.get("flo") or "")
            mark["fhi"] = str(row.get("fhi") or "")
    if deleted_row is not None:
        mark["deleted"] = int(deleted_row.get("d") or 0)
        if mark_col:
            mark["dhi"] = str(deleted_row.get("dhi") or "")
            if is_int:
                mark["df"] = int(deleted_row.get("df") or 0)
    return mark


def _table_mark(source: ClickHouseSource, spec: TableSpec, table: Table, reader: TableReader) -> tuple[str, bool, dict[str, Any] | None]:
    """Single-pass source watermark for fast catchup skipping, or ``None`` if the
    table has no version/timestamp column that safely reflects row updates."""
    mark_col, is_int = _watermark_column(spec, table, reader)
    if not mark_col:
        return "", False, None
    has_first_seen = mark_col == "last_seen" and "first_seen" in table.columns
    live_where = f" WHERE `{table.deleted}` = 0" if table.deleted else ""
    live_row = source.one(f"SELECT {_mark_select(table, mark_col, is_int)} FROM {sql_name(table.name)}{table.final}{live_where}")
    deleted_row = (
        source.one(f"SELECT {_deleted_mark_select(mark_col, is_int)} FROM {sql_name(table.name)} WHERE `{table.deleted}` = 1")
        if table.deleted else None
    )
    return mark_col, is_int, _build_mark(live_row, mark_col, is_int, has_first_seen, deleted_row)


def _partition_columns(spec: TableSpec, table: Table, target: Table) -> tuple[str, ...]:
    """Leading non-nullable string/UUID columns of ``table.key`` that map to ``target.key``."""
    if spec.shape is not None and spec.source != "traces":
        return ()
    if table.deleted:
        names = {spec.renames.get(name, name) for name in table.columns}
        version = spec.version or next((v for v in ("_version", "version") if v in names and v in target.columns), "")
        if not version:
            return ()
    cols: list[str] = []
    for col in table.key:
        if col not in table.columns:
            break
        inner, nullable = _unwrap_type(table.columns[col])
        if nullable or not (inner == "UUID" or inner.startswith(("String", "FixedString"))):
            break
        target_col = spec.renames.get(col, col)
        if target_col not in target.key or target_col not in target.columns:
            break
        _, target_nullable = _unwrap_type(target.columns[target_col])
        if target_nullable:
            break
        cols.append(col)
    return tuple(cols)


def _table_parts(
    source: ClickHouseSource,
    spec: TableSpec,
    table: Table,
    target: Table,
    part_cols: tuple[str, ...],
    mark_col: str,
    is_int: bool,
    part_rows: int,
) -> list[TablePart]:
    """Split a large non-span table into disjoint key partitions with per-part watermarks."""
    has_first_seen = mark_col == "last_seen" and "first_seen" in table.columns
    flag = table.deleted
    live_prefix = f"`{flag}` = 0" if flag else ""
    del_prefix = f"`{flag}` = 1" if flag else ""
    live_agg = _mark_select(table, mark_col, is_int)
    del_agg = _deleted_mark_select(mark_col, is_int)

    def group_query(parent_where: str, exprs: Sequence[str]) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
        aliases = [f"g{at}" for at in range(len(exprs))]
        sel = ", ".join(f"{expr} AS {alias}" for expr, alias in zip(exprs, aliases))
        by = ", ".join(aliases)
        where_parts = [c for c in (live_prefix, parent_where) if c]
        where_sql = " WHERE " + " AND ".join(where_parts) if where_parts else ""
        live_rows = _retry_transient(
            source,
            lambda: list(source.query(
                f"SELECT {sel}, {live_agg} FROM {sql_name(table.name)}{table.final}{where_sql} GROUP BY {by} ORDER BY {by}"
            )),
        )
        deleted_by_key: dict[tuple[str, ...], Mapping[str, Any]] = {}
        if flag and live_rows:
            del_parts = [c for c in (del_prefix, parent_where) if c]
            del_where = " WHERE " + " AND ".join(del_parts)
            for row in _retry_transient(
                source,
                lambda: list(source.query(f"SELECT {sel}, {del_agg} FROM {sql_name(table.name)}{del_where} GROUP BY {by}")),
            ):
                deleted_by_key[tuple(str(row[a] or "") for a in aliases)] = row
        out: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        for row in live_rows:
            key = tuple(str(row[a] or "") for a in aliases)
            drow = deleted_by_key.get(key, {"d": 0, "dhi": "", "df": 0}) if flag else None
            out.append((key, _build_mark(row, mark_col, is_int, has_first_seen, drow)))
        return out

    def split_bucket(
        where_clauses: list[str],
        target_clauses: list[str] | None,
        mark: dict[str, Any],
        rem_cols: tuple[str, ...],
        depth: int = 0,
    ) -> list[tuple[list[str], list[str] | None, dict[str, Any]]]:
        if mark["live"] <= part_rows or not rem_cols or depth >= 3:
            return [(where_clauses, target_clauses, mark)]
        parent_where = " AND ".join(where_clauses)
        for idx, col in enumerate(rem_cols):
            where_parts = [c for c in (live_prefix, parent_where) if c]
            where_sql = " WHERE " + " AND ".join(where_parts) if where_parts else ""
            distinct = int(source.one(
                f"SELECT uniqExact(toString(`{col}`)) AS k FROM {sql_name(table.name)}{table.final}{where_sql}"
            )["k"])
            if distinct <= 1:
                continue
            if distinct <= _MAX_SPLIT_CARDINALITY:
                sub = group_query(parent_where, (f"toString(`{col}`)",))
                if len(sub) > 1:
                    out: list[tuple[list[str], list[str] | None, dict[str, Any]]] = []
                    target_col = spec.renames.get(col, col)
                    for (val,), sub_mark in sub:
                        w = [*where_clauses, f"`{col}` = {sql_text(val)}"]
                        t = None if target_clauses is None else [*target_clauses, f"`{target_col}` = {sql_text(val)}"]
                        out.extend(split_bucket(w, t, sub_mark, rem_cols[idx + 1:], depth + 1))
                    return out
            inner, _ = _unwrap_type(table.columns[col])
            if inner == "UUID" or col == "id" or col.endswith(_SUBSTR_SPLIT_SUFFIXES):
                for pos in (1, -1):
                    expr = f"substr(toString(`{col}`), {pos}, 1)"
                    sub = group_query(parent_where, (expr,))
                    if len(sub) > 1:
                        return [([*where_clauses, f"{expr} = {sql_text(val)}"], None, sub_mark) for (val,), sub_mark in sub]
        return [(where_clauses, target_clauses, mark)]

    if "project_id" in part_cols:
        base_cols = part_cols[: part_cols.index("project_id") + 1]
    elif len(part_cols) > 1:
        base_cols = part_cols[:1]
    else:
        base_cols = ()

    leaves: list[tuple[list[str], list[str] | None, dict[str, Any]]] = []
    if base_cols:
        rem = part_cols[len(base_cols):]
        target_base = [spec.renames.get(c, c) for c in base_cols]
        for vals, mark in group_query("", [f"toString(`{c}`)" for c in base_cols]):
            w = [f"`{c}` = {sql_text(v)}" for c, v in zip(base_cols, vals)]
            t = [f"`{c}` = {sql_text(v)}" for c, v in zip(target_base, vals)]
            leaves.extend(split_bucket(w, t, mark, rem))
    else:
        where_sql = f" WHERE {live_prefix}" if live_prefix else ""
        root_row = source.one(f"SELECT {live_agg} FROM {sql_name(table.name)}{table.final}{where_sql}")
        root_del = source.one(f"SELECT {del_agg} FROM {sql_name(table.name)} WHERE {del_prefix}") if flag else None
        root_mark = _build_mark(root_row, mark_col, is_int, has_first_seen, root_del)
        leaves.extend(split_bucket([], [], root_mark, part_cols))

    parts: list[TablePart] = []
    for where_clauses, target_clauses, mark in leaves:
        if not where_clauses:
            continue
        where_sql = " AND ".join(where_clauses)
        target_where_sql = " AND ".join(target_clauses) if target_clauses else ""
        part_id = hashlib.blake2b(where_sql.encode(), digest_size=12).hexdigest()
        parts.append(TablePart(spec.source, part_id, where_sql, target_where_sql, mark, mark["live"]))
    return parts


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
    "TABLE_CHUNK_THRESHOLD", "TABLE_PART_ROWS", "AdapterError", "Copier", "MigrationError", "Plan", "Superseded", "Table", "TablePart",
    "TableReader", "Unit", "_partition_columns", "_retry_transient", "_table_parts", "canonical", "converted_span_parts",
    "converted_spans", "differences", "keys_listed", "make_plan", "read_spans", "source_tables", "span_unit_bytes",
    "span_unit_hours", "span_units", "target_count", "target_marks", "target_tables",
]

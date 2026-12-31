"""Brings a rollback export back into the legacy ClickHouse.

Every file is checked against the manifest, and every row converted, before the
first one is written. Like the copy the other way, a pass compares before it
writes and reads back afterwards: a row is sent when ClickHouse has none with
its key or an older one. So a run that broke off, and a second run, are the same
operation as the first, and "restored" means that the row was seen there.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from .adapters import MAX_BATCH_BYTES, RETRYABLE_HTTP, AdapterError, ClickHouseSource, batches, encoded, sql_name
from .engine import MigrationError, Table, TableReader, _content, canonical, keys_listed
from .quarantine import ROW_ERRORS, reason_of, row_identity
from .restore_rows import clickhouse_row, clickhouse_span_row, clickhouse_time, plain_kind, time_digits
from .rollback import RECEIPT_FILE, SCHEMA, file_digest
from .rows import SPAN_COLUMNS, epoch_ns
from .tables import SPANS, TableSpec

_BATCH = 500
_SHOWN = 20
# The legacy ``spans`` keeps one row for each of these, the hour of the start included.
_SPAN_KEY = ("project_id", "observation_type", "service_name", "start_time", "trace_id", "id")


class BadExport(ValueError):
    """The export is not what its manifest says. Nothing was written."""


# -- the export ----------------------------------------------------------------


@dataclass(frozen=True)
class Export:
    directory: pathlib.Path
    manifest: Mapping[str, Any]
    sha256: str
    left_out: set[str] = field(default_factory=set)

    def leave_out(self, tables: Iterable[str]) -> None:
        self.left_out.update(tables)

    @property
    def tables(self) -> list[str]:
        """Those with something in them, spans last as in the copy."""
        rows, deleted = self.manifest["rows"], self.manifest["deleted"]
        return sorted((name for name in rows if name not in self.left_out and (rows[name] or deleted.get(name))), key=lambda name: (name == SPANS, name))

    def rows(self, table: str, *, deleted: bool = False) -> Iterator[dict[str, Any]]:
        """The rows of one file, which must still be the one that was checked."""
        name = f"{table}.deleted.jsonl" if deleted else f"{table}.jsonl"
        if name not in self.manifest["sha256"]:
            return
        digest = hashlib.sha256()
        with (self.directory / name).open("rb") as handle:
            for line in handle:
                digest.update(line)
                yield json.loads(line)
        if digest.hexdigest() != self.manifest["sha256"][name]:
            raise MigrationError(f"{name} changed while it was read")


def open_export(directory: pathlib.Path) -> Export:
    """The export in ``directory``, after a look at every byte of it."""
    path = directory / RECEIPT_FILE
    if not path.is_file():
        raise BadExport(f"no {path}: this is no finished export of `rollback`")
    raw = path.read_bytes()
    try:
        manifest = json.loads(raw)
        rows, deleted, hashes, tables = (dict(manifest[name]) for name in ("rows", "deleted", "sha256", "tables"))
        counts = {**{f"{t}.jsonl": int(n) for t, n in rows.items()}, **{f"{t}.deleted.jsonl": int(n) for t, n in deleted.items() if int(n)}}
        cut = int(manifest["t_cut_ns"])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        if isinstance(exc, KeyError) and manifest.get("schema") != SCHEMA:
            raise BadExport(f"{path} has the form {manifest.get('schema')}, this version needs {SCHEMA}: run `rollback` again") from None
        raise BadExport(f"{path} cannot be read as a manifest") from None
    if manifest.get("schema") != SCHEMA:
        raise BadExport(f"{path} has the form {manifest.get('schema')}, this version needs {SCHEMA}: run `rollback` again")
    if manifest.get("verified") is not True or cut <= 0:
        raise BadExport(f"{path} does not say that the export was verified")
    if set(counts) != set(hashes) or set(rows) != set(deleted) or not set(rows) <= set(tables):
        raise BadExport(f"{path} does not name a hash and a count for each file")
    wrong = []
    for name, count in sorted(counts.items()):
        file = directory / name
        if pathlib.PurePath(name).name != name or file.is_symlink() or not file.is_file():
            wrong.append(f"{name} is missing")
        elif file_digest(file) != hashes[name]:
            wrong.append(f"{name} does not have the SHA-256 of the manifest")
        else:
            with file.open("rb") as handle:
                if (found := sum(1 for _ in handle)) != count:
                    wrong.append(f"{name} has {found} rows and the manifest says {count}")
    if wrong:
        raise BadExport("the export is damaged, nothing was written: " + "; ".join(wrong))
    return Export(directory, manifest, hashlib.sha256(raw).hexdigest())


# -- the legacy store ------------------------------------------------------------


class ClickHouseRestore(ClickHouseSource):
    """The legacy store with a way to insert. Reads stay ``readonly=2``."""

    # A column that is not there is an error, and never dropped. An answer means
    # that the rows are stored. Old spans may lie in more than 100 partitions.
    INSERT = {
        "input_format_skip_unknown_fields": "0", "async_insert": "0", "wait_end_of_query": "1", "insert_distributed_sync": "1",
        "max_partitions_per_insert_block": "0",
    }

    @classmethod
    def of(cls, source: ClickHouseSource) -> ClickHouseRestore:
        return cls(**source._made)

    def insert(self, table: str, lines: list[bytes]) -> None:
        """One try. After a lost answer the caller looks at what arrived."""
        options = urllib.parse.urlencode({**self.INSERT, "database": self.database})
        body = f"INSERT INTO {sql_name(table)} FORMAT JSONEachRow\n".encode() + b"".join(lines)
        with self.open(f"/?{options}", body, once_within=self._timeout) as response:
            if answer := response.read(1000).decode("utf-8", "replace").strip():
                raise AdapterError(f"source ClickHouse answered {answer[:200]!r} to an insert into {table}")


def _transient(error: AdapterError) -> bool:
    return error.status == 0 or (error.status in RETRYABLE_HTTP and not error.too_heavy)


@dataclass
class Rejected:
    """Exported rows that the legacy table cannot hold, by name."""

    limit: int
    count: int = 0
    examples: list[dict[str, Any]] = field(default_factory=list)
    seen: set[tuple[str, str]] = field(default_factory=set)

    def add(self, table: str, row: Mapping[str, Any], reason: str) -> None:
        identity = row_identity(row)
        if (table, identity) in self.seen:
            return
        self.seen.add((table, identity))
        self.count += 1
        if len(self.examples) < _SHOWN:
            named = {name: row[name] for name in ("project_id", "trace_id", "span_id", "id", "entity_id", "end_user_id") if row.get(name)}
            self.examples.append({"table": table, "row": named, "reason": reason})

    def has(self, table: str, row: Mapping[str, Any]) -> bool:
        return bool(self.seen) and (table, row_identity(row)) in self.seen


@dataclass
class Totals:
    exported: int = 0
    inserted: int = 0
    already_there: int = 0
    # The legacy store has a later state of the row, which stays.
    kept_newer: int = 0
    # Older copies of a restored row that ClickHouse keeps under another key.
    replaced: int = 0
    exported_deletions: int = 0
    deleted: int = 0
    already_gone: int = 0
    rejected: int = 0
    columns_without_a_place: dict[str, int] = field(default_factory=dict)


class Restorer:
    def __init__(
        self, store: ClickHouseRestore, export: Export, *, write: bool, rejected: Rejected, batch_rows: int = 2000, retries: int = 5,
        finished_before: bool = False, report: Callable[[dict[str, Any]], None] = lambda event: None, sleep: Callable[[float], None] = time.sleep,
    ):
        if batch_rows < 1:
            raise ValueError("--batch-rows must be at least 1")
        self.store, self.export, self.write, self.rejected = store, export, write, rejected
        self.batch_rows, self.retries, self.report, self.sleep = batch_rows, retries, report, sleep
        self.cut = int(export.manifest["t_cut_ns"])
        # A row without a version of its own cannot say that it is newer. After a
        # finished restore, one that differs was written by the old release.
        self.finished_before = finished_before

    # -- writing ---------------------------------------------------------------

    def _settle(self, table: str, missing: Callable[[], Iterable[tuple[dict[str, Any], Any]]], what: str) -> int:
        """Send what ``missing`` finds until it finds nothing. It looks at the
        store each time, so nothing is sent twice after a lost answer, and the
        last look is the proof. ``missing`` gives a row and its origin."""
        sent, failures, rounds = 0, 0, 0
        while True:
            try:
                found = 0
                for part in self._chunks(missing()):
                    found += len(part)
                    if self.write:
                        sent += self._send(table, part)
                if not found or not self.write:
                    return found if not self.write else sent
                rounds += 1
                if rounds > 3:
                    raise MigrationError(f"{what}: {found} rows were sent and accepted, and do not show in {table}. Is a later deletion of them there?")
                if rounds > 1:
                    self.sleep(rounds)  # Another replica may answer the read.
            except AdapterError as exc:
                failures += 1
                if not _transient(exc) or failures > self.retries:
                    raise
                self.sleep(min(0.25 * 2**failures, 10.0))

    def _chunks(self, rows: Iterable[tuple[dict[str, Any], Any]]) -> Iterator[list[tuple[bytes, Any]]]:
        part, size = [], 0
        for row, origin in rows:
            line = encoded(row)
            if part and (len(part) >= self.batch_rows or size + len(line) > MAX_BATCH_BYTES):
                yield part
                part, size = [], 0
            part.append((line, origin))
            size += len(line)
        if part:
            yield part

    def _send(self, table: str, part: list[tuple[bytes, Any]]) -> int:
        """A refused insert stored nothing, so its halves show the row."""
        try:
            self.store.insert(table, [line for line, _ in part])
            return len(part)
        except AdapterError as exc:
            if not exc.refuses_rows:
                raise
            if len(part) == 1:
                target, row = part[0][1]
                self._reject(target, row, f"ClickHouse refuses it: {reason_of(exc)}")
                return 0
            half = len(part) // 2
            return self._send(table, part[:half]) + self._send(table, part[half:])

    def _reject(self, table: str, row: Mapping[str, Any], reason: str) -> None:
        self.rejected.add(table, row, reason)
        if self.rejected.count > self.rejected.limit and self.write:
            raise MigrationError(
                f"{self.rejected.count} rows cannot be restored and --max-unrestorable-rows is {self.rejected.limit}. The last one: {self.rejected.examples[-1]}"
            )

    # -- spans -----------------------------------------------------------------

    def spans(self, table: Table) -> Totals:
        totals = Totals()
        for batch in batches(self.export.rows(SPANS), _BATCH):
            self._span_batch(table, batch, totals)
        for batch in batches(self.export.rows(SPANS, deleted=True), _BATCH):
            self._gone_batch(batch, totals)
        self.report({"table": SPANS, "restored": totals.inserted, "deleted": totals.deleted, "already_there": totals.already_there})
        return totals

    def _versions(self, rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str, str], dict[tuple, dict[str, Any]]]:
        """For each span its newest row under every sorting key it has. Read
        without FINAL, which would keep ClickHouse from using its index on the
        trace, and read the project whole for each batch."""
        keys = [(row["project_id"], row["trace_id"], row["id"]) for row in rows]
        wanted, found = set(keys), {}
        shown = "toString(project_id) AS project, observation_type, service_name, toString(start_time) AS started, trace_id, id, is_deleted, _version"
        for row in self.store.query(f"SELECT {shown} FROM {sql_name(SPANS)} WHERE {keys_listed(('project_id', 'trace_id', 'id'), keys, joined=False)}", tolerant=True):
            span = row["project"], row["trace_id"], row["id"]
            if span not in wanted:
                continue
            copies, key = found.setdefault(span, {}), (row["observation_type"], row["service_name"], row["started"][:13])
            if key not in copies or (int(row["_version"]), int(row["is_deleted"])) > (int(copies[key]["_version"]), int(copies[key]["is_deleted"])):
                copies[key] = row
        return found

    @staticmethod
    def _tombstone(copy: Mapping[str, Any]) -> dict[str, Any]:
        """A deletion replaces a row only under its whole sorting key."""
        return {
            **dict(zip(_SPAN_KEY, (copy[name] for name in ("project", "observation_type", "service_name", "started", "trace_id", "id")))),
            "name": "", "is_deleted": 1, "_version": int(copy["_version"]) + 1,
        }

    def _span_batch(self, table: Table, batch: list[dict[str, Any]], totals: Totals) -> None:
        shaped = []
        for row in batch:
            if not self.rejected.has(SPANS, row):
                shaped.append((clickhouse_span_row(row, table.columns), row))
        newer: set[int] = set()
        # Over all looks: after a lost answer the next one finds fewer missing.
        lacked: set[int] = set()
        replaced: dict[tuple, tuple[dict[str, Any], Any]] = {}

        def missing() -> Iterator[tuple[dict[str, Any], Any]]:
            stored, old = self._versions([row for row, _ in shaped]), []
            newer.clear()
            for at, (row, origin) in enumerate(shaped):
                if self.rejected.has(SPANS, origin):
                    continue
                key = row["observation_type"], row["service_name"], row["start_time"][:13]
                copies = stored.get((row["project_id"], row["trace_id"], row["id"]), {})
                if key not in copies and key[0] == "unknown" and ("", *key[1:]) in copies:
                    # The copy named an empty type so. It stays under its own key.
                    key, row = ("", *key[1:]), {**row, "observation_type": ""}
                if any(int(copy["_version"]) > row["_version"] and not copy["is_deleted"] for copy in copies.values()):
                    newer.add(at)
                    continue
                if key not in copies or int(copies[key]["_version"]) < row["_version"]:
                    lacked.add(at)
                    yield row, (SPANS, origin)
                elif copies[key]["is_deleted"]:
                    newer.add(at)  # Deleted there in a later version.
                    continue
                for other, copy in copies.items():
                    if other != key and not copy["is_deleted"]:
                        old.append((self._tombstone(copy), (SPANS, origin)))
                        replaced[row["project_id"], row["trace_id"], row["id"], other] = old[-1]
            yield from old

        self._settle(SPANS, missing, "restoring spans")
        rejected = {at for at, (_, origin) in enumerate(shaped) if self.rejected.has(SPANS, origin)}
        newer -= lacked | rejected
        totals.exported += len(batch)
        totals.rejected += len(rejected) + len(batch) - len(shaped)
        totals.kept_newer += len(newer)
        totals.inserted += len(lacked - rejected)
        totals.already_there += len(shaped) - len(lacked | rejected | newer)
        totals.replaced += len(replaced)

    def _gone_batch(self, batch: list[dict[str, Any]], totals: Totals) -> None:
        deleted: set[tuple[str, str, str]] = set()

        def missing() -> Iterator[tuple[dict[str, Any], Any]]:
            stored, gone = self._versions(batch), []
            for row in batch:
                for copy in stored.get((row["project_id"], row["trace_id"], row["id"]), {}).values():
                    # A later version is no row that the export saw deleted.
                    if not copy["is_deleted"] and int(copy["_version"]) <= int(row["_version"]):
                        gone.append((self._tombstone(copy), (SPANS, row)))
                        deleted.add((row["project_id"], row["trace_id"], row["id"]))
            yield from gone

        self._settle(SPANS, missing, "deleting spans")
        totals.exported_deletions += len(batch)
        totals.deleted += len(deleted)
        totals.already_gone += len(batch) - len(deleted)

    # -- every other table -------------------------------------------------------

    def table(self, target: Table, spec: TableSpec, table: Table) -> Totals:
        """The whole table is read once before and once after, as ``verify`` does:
        the key of a TrajectDB row is no key of every legacy table."""
        run = _TableRestore(self, target, spec, table)
        self._settle(spec.source, run.missing, f"restoring {spec.source}")
        totals = run.totals()
        self.report({"table": spec.source, "restored": totals.inserted, "deleted": totals.deleted, "already_there": totals.already_there})
        return totals


class _TableRestore:
    def __init__(self, restorer: Restorer, target: Table, spec: TableSpec, table: Table):
        self.restorer, self.target, self.spec, self.table = restorer, target, spec, table
        self.reader = TableReader(restorer.store, spec, table, target)
        # Over all looks at the store: the rows of the export by their place in it.
        self.lacked: set[int] = set()
        self.newer: set[int] = set()
        self.refused: set[int] = set()
        self.replaced: set[tuple[str, ...]] = set()
        self.deleted: set[int] = set()
        self.lost: dict[str, int] = {}

    def totals(self) -> Totals:
        name, manifest = self.target.name, self.restorer.export.manifest
        rows, gone = int(manifest["rows"][name]), int(manifest["deleted"][name])
        lacked, newer = self.lacked - self.refused, self.newer - self.lacked
        return Totals(
            exported=rows, inserted=len(lacked), already_there=rows - len(lacked) - len(newer) - len(self.refused), kept_newer=len(newer),
            replaced=len(self.replaced), exported_deletions=gone, deleted=len(self.deleted), already_gone=gone - len(self.deleted),
            rejected=len(self.refused), columns_without_a_place=self.lost,
        )

    def converted(self, row: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        """The legacy row, the same as the copy would read it back, and what has
        no place there. A row that would come back as another one is refused."""
        out, lost = clickhouse_row(self.spec, self.table.columns, row)
        back = self.reader._shape({name: out.get(name) for name in self.table.columns if name in out})
        if self.reader.key(back) != self.reader.key(row):
            raise ValueError("its key does not survive the way back")
        return out, back, lost

    def _names(self, raw: Mapping[str, Any]) -> tuple[str, ...]:
        return tuple(str(raw.get(name)) for name in self.table.key)

    def _digest(self, row: Mapping[str, Any]) -> bytes:
        kinds = self.target.columns
        return _content({name: canonical(value, kinds[name]) for name, value in row.items() if name != "_version" and name not in self.spec.merged})

    def _stored(self, wanted: set[bytes]) -> dict[bytes, list[dict[str, Any]]]:
        """The live legacy rows with a key of the export, without their content."""
        reader, found, flag = self.reader, {}, self.table.deleted
        for raw, row in reader._read(self.table.final, f" WHERE `{flag}` = 0" if flag else ""):
            if isinstance(row, Exception) or (digest := reader.digest(row)) not in wanted:
                continue
            found.setdefault(digest, []).append({
                "names": self._names(raw), "key": {name: raw[name] for name in self.table.key if name in raw}, "identity": row_identity(raw),
                "version": int(row[reader.version]) if reader.version else 0, "content": self._digest(row),
                "merged": {name: epoch_ns(row[name]) for name in self.spec.merged},
            })
        return found

    def _there(self, back: Mapping[str, Any], copy: Mapping[str, Any]) -> bool:
        if self.reader.version:
            return copy["version"] >= int(back[self.reader.version])
        if copy["content"] != self._digest(back):
            return False
        return all(
            copy["merged"][name] <= epoch_ns(back[name]) if how == "min" else copy["merged"][name] >= epoch_ns(back[name])
            for name, how in self.spec.merged.items()
        )

    def _tombstone(self, copy: Mapping[str, Any]) -> dict[str, Any]:
        out = {**copy["key"], self.table.deleted: 1}
        for name, kind in self.table.columns.items():
            if self.reader.version and self.spec.renames.get(name, name) == self.reader.version or (self.spec.source == "traces" and name == "_version"):
                inner = plain_kind(kind)[0]
                later = copy["version"] + (10 ** (9 - time_digits(inner)) if inner.startswith("DateTime") else 1)
                out[name] = clickhouse_time(later, time_digits(inner)) if inner.startswith("DateTime") else later
            elif name not in out and plain_kind(kind) == ("UUID", False):
                out[name] = "00000000-0000-0000-0000-000000000000"
        return out

    def missing(self) -> Iterator[tuple[dict[str, Any], Any]]:
        export, name, reader, restorer = self.restorer.export, self.target.name, self.reader, self.restorer
        wanted = {reader.digest(row) for deleted in (False, True) for row in export.rows(name, deleted=deleted)}
        stored, tombstones, lost_columns = self._stored(wanted), {}, {}
        for at, origin in enumerate(export.rows(name)):
            if restorer.rejected.has(name, origin):
                self.refused.add(at)
                continue
            row, back, lost = self.converted(origin)
            for column in lost:
                lost_columns[column] = lost_columns.get(column, 0) + 1
            copies = stored.get(reader.digest(back), [])
            there = [copy for copy in copies if self._there(back, copy)]
            written = int(origin.get("_version") or origin.get("version") or 0)
            if there:
                if reader.version and max(copy["version"] for copy in there) > int(back[reader.version]):
                    self.newer.add(at)
            elif copies and restorer.finished_before and not reader.version and not self.spec.merged:
                self.newer.add(at)
                continue
            else:
                self.lacked.add(at)
                yield row, (name, origin)
            if self.target.final and self.table.deleted and written >= restorer.cut and (reader.version or not restorer.finished_before):
                # The application wrote this one in place of the others.
                for copy in copies:
                    if copy not in there and copy["names"] != self._names(row):
                        tombstones[copy["names"]] = (self._tombstone(copy), (name, origin))
                        self.replaced.add(copy["names"])
        for at, key in enumerate(export.rows(name, deleted=True)):
            for copy in stored.get(reader.digest(key), []):
                if copy["identity"] == key["_identity"]:
                    self.deleted.add(at)
                    tombstones[copy["names"]] = (self._tombstone(copy), (name, key))
        self.lost = lost_columns
        yield from tombstones.values()


# -- all of it ---------------------------------------------------------------------


def check_tables(export: Export, tables: Mapping[str, tuple[Table, TableSpec, Table | None]]) -> list[str]:
    """Why a table of the export cannot go back, for each that cannot."""
    problems = []
    for name in export.tables:
        target, spec, table = tables[name]
        rows, deleted = export.manifest["rows"][name], export.manifest["deleted"][name]
        if table is None:
            problems.append(f"{name}: ClickHouse has no table {spec.source} for its {rows + deleted} rows")
            continue
        if states := sorted(c for c, kind in table.columns.items() if kind.startswith("AggregateFunction")):
            problems.append(f"{name}: aggregate states cannot be written: {', '.join(states)}")
        elif name == SPANS:
            if lacking := sorted({*_SPAN_KEY, "name", "is_deleted", "_version", "attributes_extra"} - set(table.columns)):
                problems.append(f"spans: the legacy table lacks {', '.join(lacking)}")
            if unknown := sorted(set(table.columns) - SPAN_COLUMNS):
                problems.append(f"spans: columns this tool does not know: {', '.join(unknown)}")
            if "Replacing" not in table.engine:
                problems.append(f"spans: its engine is {table.engine}, which keeps every version of a row")
        else:
            if lacking := sorted(c for c in target.key if c not in target.columns):
                problems.append(f"{name}: the manifest lacks {', '.join(lacking)}")
            if deleted and not (table.deleted and table.final):
                problems.append(f"{name}: {deleted} rows were deleted, and {spec.source} has no column to mark one")
    return problems


def convert_all(restorer: Restorer, tables: Mapping[str, tuple[Table, TableSpec, Table]]) -> None:
    """Every exported row once through the conversion, before any is written."""
    for name in restorer.export.tables:
        target, spec, table = tables[name]
        convert = (lambda row, table=table: clickhouse_span_row(row, table.columns)) if name == SPANS else _TableRestore(restorer, target, spec, table).converted
        for row in restorer.export.rows(name):
            try:
                encoded(convert(row) if name == SPANS else convert(row)[0])
            except ROW_ERRORS as exc:
                restorer.rejected.add(name, row, reason_of(exc, {*table.columns, *target.columns}))
        for row in restorer.export.rows(name, deleted=True):
            if not {"_version" if name == SPANS else "_identity"} <= set(row):
                raise BadExport(f"{name}.deleted.jsonl does not say which state of a row was deleted")


__all__ = ["BadExport", "ClickHouseRestore", "Export", "Rejected", "Restorer", "Totals", "check_tables", "convert_all", "open_export"]

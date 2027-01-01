"""The phases of the runbook. Each does its work or raises; none only says so.

A phase that changes the target leaves a receipt with what it did. A later one
relies on that receipt, and never on one that a dry run wrote.
"""

from __future__ import annotations

import json
import math
import pathlib
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from . import saved_metrics
from .adapters import AdapterError, ClickHouseSource, TrajectDBTarget, batches, encoded, sql_name, sql_text
from .commands import BASELINE_VERSION, bulk_convert_command, version_key
from .engine import (
    REBUILT_WHY, Copier, MigrationError, Plan, Superseded, Table, TableReader, Unit, keys_listed, make_plan, source_tables, span_id_digest,
    span_unit_bytes, span_unit_hours, span_units, target_tables,
)
from .journal import StateJournal
from .live_verify import PASS, SKIPPED, Verification, Verifier
from .parallel import (
    FILE_BYTES, PART_BYTES, PART_ROWS, Done, Part, Work, in_processes, load_search_index_file, load_search_index_rows,
    parts_of, parts_of_hours, require_zstd, stage_part, stage_rows,
)
from .postgres import MAX_WAL_LAG_BYTES, Mirror, PostgresError
from .quarantine import DEFAULT_LIMIT, Quarantine, row_identity, span_identity
from .restore import BadExport, ClickHouseRestore, Rejected, Restorer, Totals, check_tables, convert_all, open_export
from .rollback import export_reverse_delta
from .routing import CURATED_TARGETS, REBUILT_METRIC_TABLES, ROUTING_MAP
from .schema import apply_schema, schema_files, split_sql
from .rows import SEARCH_INDEX_TABLE
from .tables import SPANS, TableSpec, spec_for

Report = Callable[[dict[str, Any]], None]
# Each must be PASS for the cutover. V6 is asked for apart: --skip-postgres may
# state why it did not run.
CUTOVER_LEVELS = ("V1", "V2", "V3", "V4", "V5", "V7")
ORDER = "backfill, freeze, catchup, populate, verify, cutover"


class Refused(RuntimeError):
    """A phase that must not run now. Nothing was changed."""


class Unplanned(MigrationError):
    """Tables that have no way into the target, each with the reason."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = list(problems)


@dataclass
class Context:
    source: ClickHouseSource | None
    target: TrajectDBTarget | None
    journal: StateJournal
    schema_dir: pathlib.Path
    mirror: Mirror | None = None
    skip_postgres: str = ""
    accept_loss: tuple[str, ...] = ()
    batch_rows: int = 2000
    target_version: str = BASELINE_VERSION
    target_data_dir: pathlib.Path | None = None
    report: Report = lambda event: None
    now: Callable[[], float] = time.time
    skip_rebuildable: bool = False
    workers: int = 1
    # Processes that convert spans for `backfill`, `catchup` and `bulk`.
    processes: int = 1
    max_quarantine_rows: int = DEFAULT_LIMIT
    _plan: tuple[Plan, dict, dict] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.quarantine = Quarantine(self.journal, limit=self.max_quarantine_rows)

    def stores(self) -> tuple[ClickHouseSource, TrajectDBTarget]:
        if missing := [name for name, store in (("--source-url", self.source), ("--target-url", self.target)) if store is None]:
            raise Refused(f"{' and '.join(missing)} missing: this phase works on the live stores")
        return self.source, self.target

    def plan(self) -> tuple[Plan, dict, dict]:
        if self._plan is None:
            source, target = self.stores()
            sources, targets = source_tables(source), target_tables(target)
            self._plan = make_plan(sources, targets, self.accept_loss, skip_rebuildable=self.skip_rebuildable), sources, targets
        return self._plan

    def receipt(self, name: str) -> dict[str, Any]:
        rows = self.journal.read("SELECT payload FROM receipts WHERE name = ?", (name,))
        found = json.loads(rows[0][0]) if rows else {}
        # Earlier versions of this tool wrote a receipt for a phase that did nothing.
        return found if found.get("executed") is True else {}

    def done(self, phase: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        result = {"phase": phase, "executed": True, "at_ns": time.time_ns(), **payload}
        self.journal.receipt(phase, result)
        return result

    def before_cutover(self, phase: str) -> None:
        if self.receipt("cutover"):
            raise Refused(f"{phase} after the cutover could overwrite what the application wrote since")

    def forget(self, *phases: str) -> None:
        """What these receipts prove is no longer so."""
        for name in phases:
            self.journal.write("DELETE FROM receipts WHERE name = ?", (name,))


# -- preflight ----------------------------------------------------------------


def preflight(ctx: Context) -> dict[str, Any]:
    """Every check, also after one failed. ``ok`` is false when any did."""
    checks: dict[str, dict[str, Any]] = {}

    def check(name: str, run: Callable[[], dict[str, Any]]) -> None:
        try:
            checks[name] = {"ok": True, **run()}
        except Unplanned as exc:
            checks[name] = {"ok": False, "error": str(exc), "problems": exc.problems}
        except (AdapterError, MigrationError, PostgresError, Refused, OSError, ValueError, KeyError) as exc:
            checks[name] = {"ok": False, "error": str(exc)}

    source, target = ctx.stores()
    check("source", lambda: _source_answers(source))
    check("target", lambda: _target_answers(target, ctx.target_version))
    check("target_schema", lambda: _schema_present(ctx, target))
    if checks["source"]["ok"] and checks["target"]["ok"]:
        check("tables", lambda: _tables(ctx))
        check("disk", lambda: _disk(ctx, source))
    check("postgres", lambda: _postgres(ctx))
    result = {"phase": "preflight", "ok": all(c["ok"] for c in checks.values()), "checks": checks}
    ctx.journal.receipt("preflight", {**result, "executed": True, "at_ns": time.time_ns()})
    return result


def _source_answers(source: ClickHouseSource) -> dict[str, Any]:
    return {"version": source.one("SELECT version() AS version")["version"], "database": source.database}


def _target_answers(target: TrajectDBTarget, planned: str) -> dict[str, Any]:
    ready = json.loads(target.get("/readyz"))
    if ready.get("engine") != "trajectdb" or ready.get("status") != "ready":
        raise AdapterError("the target does not say that it is a ready TrajectDB")
    if target.get("/ping").strip() != "Ok.":
        raise AdapterError("the target does not answer /ping")
    version = {row["name"]: row["value"] for row in target.query("SELECT name, value FROM system.settings")}.get("version", "")
    if version_key(version) < version_key(BASELINE_VERSION):
        raise AdapterError(f"the target is TrajectDB {version}, this tool needs {BASELINE_VERSION}")
    if version_key(version) != version_key(planned):
        raise AdapterError(f"the target is TrajectDB {version} and --target-version says {planned}")
    return {"version": version}


def expected_schema(directory: pathlib.Path) -> tuple[set[str], set[str]]:
    """The tables and the added span columns the schema files create."""
    tables, columns = set(), set()
    for path in schema_files(directory):
        for statement in split_sql(path.read_text()):
            text = re.sub(r"(?s)(?:--[^\n]*|/\*.*?\*/)", " ", statement)
            if found := re.search(r"\bCREATE\s+(?:(?:TABLE|VIEW|DICTIONARY)\s+IF\s+NOT\s+EXISTS|OR\s+REPLACE\s+(?:VIEW|DICTIONARY))\s+`?(\w+)", text, re.I):
                tables.add(found[1])
            if found := re.search(r"\bALTER\s+TABLE\s+spans\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+`?(\w+)", text, re.I):
                columns.add(found[1])
    return tables, columns


def _schema_present(ctx: Context, target: TrajectDBTarget) -> dict[str, Any]:
    tables, columns = expected_schema(ctx.schema_dir)
    found = target_tables(target)
    missing = sorted(tables - set(found)) + sorted(f"spans.{c}" for c in columns - set(found.get(SPANS).columns if SPANS in found else ()))
    if missing:
        raise AdapterError(f"the target lacks {len(missing)} schema objects ({', '.join(missing)}); run `schema` first")
    return {"tables": len(tables), "span_columns": len(columns)}


def _tables(ctx: Context) -> dict[str, Any]:
    plan, sources, _ = ctx.plan()
    if plan.problems:
        raise Unplanned(plan.problems)
    return {
        "copied": {spec.source: sources[spec.source].rows for spec in plan.copied}, "from_postgres": plan.postgres, **plan.left_out(),
        **({"rebuilt_why": REBUILT_WHY} if plan.rebuilt else {}),
    }


def _disk(ctx: Context, source: ClickHouseSource) -> dict[str, Any]:
    _, sources, _ = ctx.plan()
    size = sum(table.bytes for table in sources.values())
    if ctx.target_data_dir is None:
        # TrajectDB does not report its disk, so say so instead of a guess.
        return {"source_bytes": size, "target_free_bytes": None, "note": "not checked: pass --target-data-dir on the target's host"}
    free = shutil.disk_usage(ctx.target_data_dir).free
    if free < 2 * size:
        raise AdapterError(f"the target has {free} bytes free; twice the source's {size} are needed")
    return {"source_bytes": size, "target_free_bytes": free}


def _postgres(ctx: Context) -> dict[str, Any]:
    if ctx.skip_postgres:
        return {"skipped": ctx.skip_postgres}
    if ctx.mirror is None:
        raise Refused("TRAJECTDB_PG_DSN is not set; --skip-postgres=REASON states that PostgreSQL is migrated apart")
    state = ctx.mirror.check()
    if state["wal_level"] != "logical":
        raise PostgresError(f"PostgreSQL has wal_level = {state['wal_level']}, the mirror needs logical")
    if missing := state["tables_missing_or_without_primary_key"]:
        raise PostgresError(f"no table with a primary key in PostgreSQL: {', '.join(missing)}")
    return state


# -- backfill and catch-up -----------------------------------------------------


def copy(ctx: Context, phase: str) -> dict[str, Any]:
    ctx.before_cutover(phase)
    source, target = ctx.stores()
    plan, sources, targets = ctx.plan()
    if plan.problems:
        raise Refused("; ".join(plan.problems))
    if not plan.copied:
        raise Refused("the source has no rows to copy: is this the right --source-url and --source-database?")
    if phase == "catchup" and not ctx.receipt("backfill"):
        raise Refused("catchup continues a backfill, and none has run with this --state-dir")
    has_search_index = SEARCH_INDEX_TABLE in targets
    bulk_receipt = ctx.receipt("bulk")
    if bulk_receipt.get("search_index_pending") and not has_search_index:
        raise Refused("bulk staged a search index, but the target has no span_search_index table")
    ctx.forget("verify", "populate")
    # Shards that `--mode bulk` made hold copies and nothing else.
    occupied = [] if bulk_receipt else [
        name for name in rollback_tables(targets)
        if int(target.one(f"SELECT count() AS n FROM {sql_name(name)}{targets[name].final}")["n"])
    ]
    copier = Copier(
        source, target, ctx.journal, batch_rows=ctx.batch_rows, report=ctx.report, occupied=occupied, workers=ctx.workers, quarantine=ctx.quarantine,
        processes=ctx.processes, has_search_index=has_search_index,
    )
    if copier.occupied:
        ctx.report({"warning": "the target had rows before the first copy; what the source lacks stays there, and verify will call it a difference", "tables": sorted(copier.occupied)})
    # A run with other options may have left a table out that had rows aside.
    for name in set(ctx.quarantine.by_table()) - {spec.source for spec in plan.copied}:
        ctx.quarantine.clear(name)
    tables = {}
    try:
        # Spans last: a reader never finds a span before its trace, user or session.
        others = [spec for spec in plan.copied if spec.source != SPANS]
        large = [
            spec for spec in others
            if sources[spec.source].rows >= copier.table_chunk_threshold and (copier.processes > 1 or copier.workers > 1)
        ]
        small = [spec for spec in others if spec not in large]
        for name, totals in copier.each(lambda spec: (spec.source, copier.copy_table(spec, sources[spec.source], targets[spec.target])), small):
            tables[name] = totals
        for spec in large:
            tables[spec.source] = copier.copy_table(spec, sources[spec.source], targets[spec.target])
        # Load pending bulk search-index files before copy_spans() so delta span
        # updates/tombstones supersede the bulk snapshot cleanly and unchanged
        # bulk units never delay search-index loading.
        if bulk_receipt.get("search_index_pending"):
            loaded = _load_search_index(ctx, bulk_receipt.get("search_index_files", ()))
            bulk_receipt = {**bulk_receipt, "search_index_pending": False, "search_index_loaded": loaded}
            ctx.journal.receipt("bulk", bulk_receipt)
        if len(others) < len(plan.copied):
            _verify_bulk_spans_present(ctx, target, bulk_receipt)
            tables[SPANS] = copier.copy_spans(sources[SPANS])
    finally:
        ctx.quarantine.write_receipt()
    aside = ctx.quarantine.summary()
    if aside["rows"]:
        ctx.report({"warning": "rows that cannot be copied were set aside; they stay in the legacy store only", **aside})
    return ctx.done(phase, {
        "tables": tables, "rows": sum(t["rows"] for t in tables.values()),
        "tombstones": sum(t["tombstones"] for t in tables.values()), "quarantined": aside,
        "target_had_rows": sorted(copier.occupied), "after_freeze": bool(ctx.receipt("freeze")), **plan.left_out(),
    })


# Options of ``bulk-convert`` that this tool sets itself, or that would let a
# broken shard through.
_BULK_OWN = frozenset({
    "--spans", "--spans-file", "--input-dir", "--companion", "--shards", "--num-shards", "--cutoff-ts", "--out-dir", "--object-store", "--gcs-out",
    "--report-out", "--publish-only", "--no-verify", "--broadcast-tables",
})


def _words(options: Iterable[str]) -> list[str]:
    """``--name=value`` as the two words the converter takes."""
    return [word for option in options for word in option.split("=", 1)]


def _object_store(url: str) -> None:
    """``bulk-convert`` would find out only after the export, which takes hours."""
    scheme, separator, rest = url.partition("://")
    if not separator or scheme not in ("gs", "s3", "file") or not rest.strip("/"):
        raise Refused(f"--object-store takes gs://bucket/prefix, s3://bucket/prefix or file:///directory, not {url!r}")
    if any(mark in rest for mark in "?#@"):
        raise Refused("--object-store takes no credentials and no query: the converter finds its own, as the workload's service account")


def _groups(
    parts: Iterable[Part],
    sizes: Mapping[Unit, int],
    rows: int,
    *,
    part_rows: Mapping[Part, int] | None = None,
    part_bytes: Mapping[Part, int] | None = None,
    max_bytes: int = FILE_BYTES,
) -> list[tuple[int, list[Part]]]:
    """Pack parts into staging tasks bounded by both ``rows`` and ``max_bytes``.

    Small project days share a task/file, while byte-heavy days stay split across
    parallel tasks so no single worker or output file explodes."""
    groups: list[list[Part]] = []
    room_rows = 0.0
    room_bytes = 0.0
    for part in parts:
        r_size = float(part_rows[part]) if part_rows is not None and part in part_rows else sizes[Unit(part.project, part.day)] / part.of
        b_size = float(part_bytes[part]) if part_bytes is not None and part in part_bytes else 0.0
        fits_rows = r_size <= room_rows
        fits_bytes = max_bytes <= 0 or b_size <= room_bytes
        if not groups or not fits_rows or not fits_bytes:
            groups.append([])
            room_rows = float(rows)
            room_bytes = float(max_bytes)
        groups[-1].append(part)
        room_rows -= r_size
        room_bytes -= b_size
    return list(enumerate(groups))


def _clear_bulk_watermarks(journal: StateJournal) -> None:
    journal.write("DELETE FROM watermarks WHERE name = 'bulk:plan' OR name LIKE 'bulk:task:%'")


def _clean_tmp_files(stage: pathlib.Path) -> None:
    if not stage.exists():
        return
    for path in stage.rglob("*.tmp"):
        if path.is_file():
            path.unlink(missing_ok=True)


def _stage(
    ctx: Context, work: Work, tasks: list[tuple[int, list[Part]]], *, resume: bool = False
) -> tuple[Done, int]:
    """Stage all span tasks for ``bulk-convert`` with per-task journal checkpoints."""
    found: dict[int, Done] = {}
    pending: list[tuple[int, list[Part]]] = []
    resumed_tasks = 0
    for number, parts in tasks:
        saved = ctx.journal.get_watermark(f"bulk:task:{number}", None) if resume else None
        if (
            isinstance(saved, Mapping)
            and all(pathlib.Path(p).is_file() for p in saved.get("files", ()))
            and all(pathlib.Path(p).is_file() for p in saved.get("search_index_files", ()))
            and (not work.has_search_index or saved.get("search_index_rows", 0) == saved.get("rows", 0))
        ):
            for identity, ids, reason, scope in saved.get("aside", ()):
                ctx.quarantine.add(SPANS, identity, ids, reason, scope=scope)
            found[number] = Done(
                rows=int(saved.get("rows", 0)),
                files=list(saved.get("files", ())),
                search_index_files=list(saved.get("search_index_files", ())),
                search_index_rows=int(saved.get("search_index_rows", 0)),
                finished=True,
            )
            resumed_tasks += 1
        else:
            pending.append((number, parts))

    def record_task(number: int, done: Done, aside: list[tuple[str, dict[str, Any], str, str]]) -> None:
        ctx.journal.set_watermark(
            f"bulk:task:{number}",
            {
                "rows": done.rows,
                "files": done.files,
                "search_index_files": done.search_index_files,
                "search_index_rows": done.search_index_rows,
                "aside": aside,
            },
        )
        found[number] = done
        ctx.report({"table": SPANS, "staged": done.rows, "tasks": f"{len(found)}/{len(tasks)}"})

    if ctx.processes < 2:
        for number, parts in pending:
            task_journal = StateJournal(":memory:")
            try:
                task_quarantine = Quarantine(task_journal, limit=ctx.max_quarantine_rows)
                done = Done()
                stage_rows(work, task_quarantine, done, number, parts)
                done.finished = True
                aside = [
                    (ident, json.loads(row), reason, scope)
                    for ident, row, reason, scope in task_journal.read(
                        "SELECT identity, row, reason, scope FROM quarantine WHERE source = ?", (SPANS,)
                    )
                ]
            finally:
                task_journal.close()
            for identity, ids, reason, scope in aside:
                ctx.quarantine.add(SPANS, identity, ids, reason, scope=scope)
            record_task(number, done, aside)
    elif pending:
        for at, done in in_processes(stage_part, pending, work, ctx.processes):
            number = pending[at][0]
            for identity, ids, reason, scope in done.aside:
                ctx.quarantine.add(SPANS, identity, ids, reason, scope=scope)
            if done.finished:
                record_task(number, done, list(done.aside))

    ordered = [found[number] for number, _ in tasks if number in found]
    return Done(
        rows=sum(done.rows for done in ordered),
        files=[name for done in ordered for name in done.files],
        search_index_files=[name for done in ordered for name in done.search_index_files],
        search_index_rows=sum(done.search_index_rows for done in ordered),
    ), resumed_tasks


def _verify_bulk_spans_present(ctx: Context, target: TrajectDBTarget, bulk_receipt: Mapping[str, Any]) -> None:
    """Confirm that the target serves the bulk shards before trusting ``bulk``'s
    ``spans:*`` unit watermarks (checked once per bulk run)."""
    if not bulk_receipt or ctx.receipt("backfill") or ctx.journal.get_watermark("bulk:target_verified", False):
        return
    expected = int(bulk_receipt.get("spans", 0) or 0)
    if expected > 0:
        there = int(target.one("SELECT count() AS n FROM spans")["n"])
        if there < expected:
            ctx.report({
                "warning": "target has fewer spans than the bulk receipt; clearing bulk span watermarks to copy missing spans",
                "target_spans": there,
                "bulk_spans": expected,
            })
            ctx.journal.write("DELETE FROM watermarks WHERE name LIKE 'spans:%'")
    ctx.journal.set_watermark("bulk:target_verified", True)


def _load_search_index(ctx: Context, files: Iterable[str]) -> dict[str, int]:
    """Load staged index files across ``ctx.processes``, skipping completed files
    and resuming partially loaded files from their committed batch offset."""
    if ctx.target is None:
        raise Refused("--target-url missing: staged search-index rows need a target")
    paths = [str(pathlib.Path(path)) for path in files]
    pending: list[tuple[str, int]] = []
    total_rows = resumed_files = completed_files = 0
    for path in paths:
        if not pathlib.Path(path).is_file():
            raise MigrationError(f"staged search-index file is missing: {path}")
        saved = ctx.journal.get_watermark(f"search-index:{path}", None)
        if isinstance(saved, Mapping):
            if saved.get("done"):
                total_rows += int(saved.get("rows", saved.get("offset", 0)) or 0)
                resumed_files += 1
                completed_files += 1
                continue
            offset = int(saved.get("offset", 0) or 0)
        else:
            offset = int(saved or 0)
        pending.append((path, offset))
    work = Work(
        source=None, table=Table("spans", "", 0, 0, (), {}), superseded=None, target=ctx.target,
        batch_rows=ctx.batch_rows,
    )

    def mark_complete(path: str, done: Done) -> None:
        nonlocal total_rows, completed_files
        ctx.journal.set_watermark(
            f"search-index:{path}",
            {"done": True, "offset": done.search_index_offset, "rows": done.search_index_offset},
        )
        total_rows += done.search_index_offset
        completed_files += 1
        ctx.report({"table": SEARCH_INDEX_TABLE, "loaded": done.search_index_rows, "files": f"{completed_files}/{len(paths)}"})

    if pending:
        if ctx.processes < 2:
            for path, offset in pending:
                done = Done()
                try:
                    load_search_index_rows(work, done, path, offset)
                except BaseException:
                    if done.search_index_offset > offset:
                        ctx.journal.set_watermark(
                            f"search-index:{path}",
                            {"done": False, "offset": done.search_index_offset, "rows": done.search_index_offset},
                        )
                    raise
                mark_complete(path, done)
        else:
            for at, done in in_processes(load_search_index_file, pending, work, ctx.processes):
                path, offset = pending[at]
                if done.finished:
                    mark_complete(path, done)
                elif done.search_index_offset > offset:
                    ctx.journal.set_watermark(
                        f"search-index:{path}",
                        {"done": False, "offset": done.search_index_offset, "rows": done.search_index_offset},
                    )
    return {"files": len(paths), "rows": total_rows, "resumed_files": resumed_files}


def bulk(
    ctx: Context, *, out_dir: pathlib.Path, shards: int, cutoff_ts: str, broadcast_tables: str | None,
    binary: str, object_store: str = "", file_rows: int = 500_000, extra: Iterable[str] = (), with_search_index: bool = True,
    compress: str = "none", resume: bool = False, part_rows: int = PART_ROWS, part_bytes: int = PART_BYTES,
    file_bytes: int = FILE_BYTES,
) -> dict[str, Any]:
    """Convert the spans into the storage files of new shards, for a store too
    large to insert. The other tables follow over HTTP once the shards serve.

    ``bulk-convert`` reads JSONEachRow files (plain or zstd-compressed), so the
    rows are the same ones ``backfill`` inserts, the marks of roots and tags
    included. With ``--broadcast-tables`` (from TrajectDB 1.14.10) the tables
    every shard needs are converted with them. Heavy project-days are split by
    both row and estimated uncompressed byte budgets (including hourly skew
    splitting), and interrupted staging resumes automatically on a matching
    in-progress journal plan or with ``--resume``.
    """
    if ctx.source is None:
        raise Refused("--source-url missing: this phase works on the live source")
    ctx.before_cutover("bulk")
    if file_rows < 1 or part_rows < 1 or part_bytes < 1 or file_bytes < 1:
        raise Refused("bulk row and byte budgets must be at least 1")
    if compress not in ("none", "zstd"):
        raise Refused(f"--bulk-compress takes none or zstd, not {compress!r}")
    if compress == "zstd":
        try:
            require_zstd()
        except ValueError as exc:
            raise Refused(str(exc)) from None
    bulk_meta = {
        "out_dir": str(out_dir.resolve()),
        "shards": int(shards),
        "cutoff_ts": cutoff_ts,
        "broadcast_tables": broadcast_tables or "",
        "compress": compress,
        "with_search_index": bool(with_search_index),
        "file_rows": int(file_rows),
        "part_bytes": int(part_bytes),
        "file_bytes": int(file_bytes),
    }
    saved_plan = ctx.journal.get_watermark("bulk:plan", None)
    matching_plan = isinstance(saved_plan, Mapping) and saved_plan.get("meta") == bulk_meta
    resuming = False
    if out_dir.exists() and any(out_dir.iterdir()):
        if matching_plan:
            resuming = True
        elif resume:
            raise Refused(f"cannot --resume bulk in {out_dir}: no matching in-progress bulk plan in this --state-dir")
        else:
            raise Refused(f"{out_dir} is not empty")
    elif resume:
        if matching_plan:
            resuming = True
        else:
            raise Refused(f"cannot --resume bulk in {out_dir}: no matching in-progress bulk plan in this --state-dir")
    # Before the export, which takes hours: an option the version does not have,
    # a place that is none, a program that is not there.
    if object_store:
        _object_store(object_store)
    extra = list(extra)
    if secret := [option for option in extra if option.startswith("--gcs-access-token")]:
        raise Refused(f"{secret[0].partition('=')[0]} on a command line can be read by every user of this host")
    if taken := sorted({option.partition("=")[0] for option in extra} & _BULK_OWN):
        raise Refused(f"--bulk-arg may not change {', '.join(taken)}")
    if shutil.which(binary) is None:
        raise Refused(f"no program {binary}: name the target version's with --trajectdb-binary")
    bulk_convert_command(out_dir="", shards=shards, cutoff_ts=cutoff_ts, broadcast_tables=broadcast_tables, version=ctx.target_version)
    source, sources = ctx.source, source_tables(ctx.source)
    if SPANS not in sources:
        raise Refused("the source has no spans table")
    stage = out_dir / "staged"
    stage.mkdir(parents=True, exist_ok=True)
    _clean_tmp_files(stage)
    superseded = Superseded(source)
    if resuming:
        tasks = [
            (
                int(number),
                [
                    Part(p[0], p[1], int(p[2]), int(p[3]), int(p[4]), int(p[5]))
                    if len(p) >= 6 else Part(p[0], p[1], int(p[2]), int(p[3]))
                    for p in plist
                ],
            )
            for number, plist in saved_plan["tasks"]
        ]
        units = {
            Unit(project, day): dict(mark)
            for project, day, mark in saved_plan.get("units", ())
        }
    else:
        _clear_bulk_watermarks(ctx.journal)
        units = span_units(source, superseded)
        unit_bytes = span_unit_bytes(source, sources[SPANS])
        sizes = {unit: mark["n"] for unit, mark in units.items()}
        all_parts: list[Part] = []
        est_rows: dict[Part, int] = {}
        est_bytes: dict[Part, int] = {}
        for unit, mark in units.items():
            n = mark["n"]
            b = unit_bytes.get(unit, 0)
            if n > part_rows or b > part_bytes:
                hours = span_unit_hours(source, sources[SPANS], unit)
                if hours:
                    for part, pr, pb in parts_of_hours(unit, hours, part_rows=part_rows, part_bytes=part_bytes):
                        all_parts.append(part)
                        est_rows[part] = pr
                        est_bytes[part] = pb
                else:
                    ps = parts_of(unit, n, part_rows, byte_size=b, part_bytes=part_bytes)
                    for part in ps:
                        all_parts.append(part)
                        est_rows[part] = math.ceil(n / len(ps))
                        est_bytes[part] = math.ceil(b / len(ps))
            else:
                part = Part(unit.project, unit.day, 0, 1)
                all_parts.append(part)
                est_rows[part] = n
                est_bytes[part] = b
        tasks = _groups(all_parts, sizes, file_rows, part_rows=est_rows, part_bytes=est_bytes, max_bytes=file_bytes)
        ctx.journal.set_watermark(
            "bulk:plan",
            {
                "meta": bulk_meta,
                "tasks": [
                    [
                        number,
                        [
                            [p.project, p.day, p.at, p.of]
                            if p.start_s is None
                            else [p.project, p.day, p.at, p.of, p.start_s, p.end_s]
                            for p in parts
                        ],
                    ]
                    for number, parts in tasks
                ],
                "units": [[unit.project, unit.day, dict(mark)] for unit, mark in units.items()],
            },
        )
    ctx.quarantine.clear(SPANS)
    work = Work(
        source, sources[SPANS], superseded, max_quarantine_rows=ctx.max_quarantine_rows, stage=str(stage), file_rows=file_rows,
        file_bytes=file_bytes, has_search_index=with_search_index, compress=compress,
    )
    try:
        staged, resumed_tasks = _stage(ctx, work, tasks, resume=resuming)
    finally:
        ctx.quarantine.write_receipt()
    rows, files = staged.rows, staged.files
    if not rows:
        raise Refused("the source has no spans to convert")
    companions = _companions(ctx, source, sources, stage) if broadcast_tables else {}
    shards_dir = out_dir / "shards"
    if resuming and shards_dir.exists():
        shutil.rmtree(shards_dir)
    command = bulk_convert_command(
        out_dir=str(shards_dir), shards=shards, cutoff_ts=cutoff_ts, spans=files, companions=companions,
        broadcast_tables=broadcast_tables, version=ctx.target_version, binary=binary,
    )
    report = out_dir / "report.json"
    publishing = [option for option in extra if option.startswith(("--gcs-", "--object-store-prefix"))]
    command += ["--report-out", str(report), *_words(option for option in extra if option not in publishing)]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        raise MigrationError(f"bulk-convert failed with code {done.returncode}: {done.stderr.strip()[-300:]}")
    counts = json.loads(report.read_text())
    if counts["spans_converted"] != rows or counts["spans_dropped_after_cutoff"] or not all(s["integrity_ok"] for s in counts["shards"]):
        raise MigrationError(
            f"bulk-convert kept {counts['spans_converted']} of {rows} spans"
            f" ({counts['spans_dropped_after_cutoff']} after the cutoff): nothing here may be served"
        )
    published: dict[str, Any] = {}
    if object_store:
        # Only now that the numbers are right: a reader of the store would take
        # what is there for complete.
        publish = [
            binary, "bulk-convert", "--publish-only", "--shards", str(shards), "--cutoff-ts", cutoff_ts, "--out-dir", str(shards_dir),
            "--object-store", object_store, "--report-out", str(out_dir / "published.json"), *_words(publishing),
        ]
        sent = subprocess.run(publish, capture_output=True, text=True)
        if sent.returncode:
            raise MigrationError(
                f"the shards in {shards_dir} are complete, and were not published to {object_store} (code {sent.returncode}: {sent.stderr.strip()[-300:]})."
                f" Nothing has to be converted again: {' '.join(publish)}"
            )
        told = json.loads((out_dir / "published.json").read_text())
        if told.get("num_shards") != shards or not told.get("total_objects_uploaded"):
            raise MigrationError(f"bulk-convert published {told.get('num_shards')} of {shards} shards to {object_store}")
        published = {"object_store": object_store, "objects": told["total_objects_uploaded"], "shards": [shard["object_store_prefix"] for shard in told["shards"]]}
    _clear_bulk_watermarks(ctx.journal)
    ctx.journal.write(
        "DELETE FROM watermarks WHERE name LIKE 'spans:%' OR name LIKE 'search-index:%' OR name = 'bulk:target_verified'"
    )
    ctx.journal.set_watermarks((f"spans:{unit.name}", {"done": dict(mark)}) for unit, mark in units.items())
    return ctx.done("bulk", {
        "spans": rows, "units": len(units), "tasks": len(tasks), "part_bytes": part_bytes, "file_bytes": file_bytes,
        "per_shard": counts["per_shard_counts"], "shards": str(shards_dir), "published": published, "processes": ctx.processes,
        "compress": compress, "resumed_tasks": resumed_tasks,
        "superseded_spans_not_copied": superseded.count, "broadcast_tables": sorted(companions), "quarantined": ctx.quarantine.summary(),
        "search_index_pending": bool(with_search_index),
        "search_index_files": [str(pathlib.Path(path).resolve()) for path in staged.search_index_files] if with_search_index else [],
        "search_index_rows": staged.search_index_rows if with_search_index else 0,
        "next": "serve these shards, then run `backfill` against them: it loads the staged search index, copies the other tables, and copies only span units that changed since bulk",
    })


def _companions(ctx: Context, source: ClickHouseSource, sources: Mapping[str, Any], stage: pathlib.Path) -> dict[str, str]:
    if ctx.target is None:
        raise Refused("--target-url missing: --broadcast-tables needs the columns of the target's tables")
    targets: dict[str, Table] = target_tables(ctx.target)
    files = {}
    for name in (*CURATED_TARGETS, "end_user_id_remap", "trace_session_id_remap"):
        spec = spec_for(name)
        if name not in sources or not sources[name].rows:
            continue
        ctx.quarantine.clear(name)
        reader = TableReader(source, spec, sources[name], targets[spec.target])
        reader.bad = lambda raw, error, name=name, reader=reader: ctx.quarantine.add(name, row_identity(raw), reader.ids(raw), reader.reason(error))
        path = stage / f"{spec.target}.jsonl"
        with path.open("wb") as handle:
            for row in reader.live():
                handle.write(encoded(reader.stamped(row)))
        files[spec.target] = str(path)
    return files


# -- the change window ---------------------------------------------------------


def _source_state(source: ClickHouseSource, plan: Plan, sources: Mapping[str, Any]) -> dict[str, list[Any]]:
    """Numbers for every copied table that change when a row does, and not when
    ClickHouse merges parts in the background: only FINAL counts the same then."""
    state = {}
    for spec in plan.copied:
        table = sources[spec.source]
        changed = next((name for name in ("_version", "version", "last_seen", "updated_at", "last_updated", "created_at") if name in table.columns), "")
        mark = f"max({changed})" if changed else "0"
        gone = f"sum({table.deleted})" if table.deleted else "0"
        row = source.one(f"SELECT count() AS n, {gone} AS gone, toString({mark}) AS changed FROM {sql_name(spec.source)}{table.final}")
        state[spec.source] = [int(row["n"]), int(row["gone"] or 0), row["changed"]]
    return state


def freeze(ctx: Context, *, quiet_seconds: float, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Prove that the legacy store is at rest: nothing queued, nothing running
    that changes it, and no table that moved for ``quiet_seconds``.

    The writers are stopped by the operator (the guide's step 1), because only
    the deployment knows them. This finds the one that was forgotten.
    """
    ctx.before_cutover("freeze")
    if not ctx.receipt("backfill"):
        raise Refused("freeze belongs after a backfill, and none has run with this --state-dir")
    source, _ = ctx.stores()
    plan, sources, _ = ctx.plan()
    waiting = {
        "mutations": source.one("SELECT count() AS n FROM system.mutations WHERE is_done = 0")["n"],
        "asynchronous_inserts": source.one("SELECT count() AS n FROM system.asynchronous_inserts")["n"],
        "running_writes": source.one(
            "SELECT count() AS n FROM system.processes WHERE query_kind IN ('Insert', 'Alter', 'Delete', 'Update')"
        )["n"],
    }
    if busy := {name: int(n) for name, n in waiting.items() if int(n)}:
        raise Refused(f"the source still has work of its own: {busy}")
    before = _source_state(source, plan, sources)
    sleep(quiet_seconds)
    after = _source_state(source, plan, sources)
    if moved := sorted(name for name in after if after[name] != before[name]):
        raise Refused(f"still being written to: {', '.join(moved)}. Stop every writer first")
    return ctx.done("freeze", {"quiet_seconds": quiet_seconds, "source_state": after})


def _refuse_pending_search_index(ctx: Context) -> None:
    pending = ctx.receipt("bulk")
    if pending.get("search_index_pending"):
        raise Refused("bulk search-index files are still pending; run backfill to load span_search_index before verify or cutover")


def verify(ctx: Context, levels: Iterable[str], *, sample: int, read_only: bool = False) -> Verification:
    """Compare the stores. The one thing it may do to the target is to compact
    the mirrored tables before V6, which changes no row; not when ``read_only``."""
    _refuse_pending_search_index(ctx)
    source, target = ctx.stores()
    plan, sources, targets = ctx.plan()
    ctx.forget("verify")
    if plan.problems:
        raise Refused("; ".join(plan.problems))
    mirror = ctx.mirror
    found = Verifier(
        source, target, plan, sources, targets, sample=sample, skip_postgres=ctx.skip_postgres, quarantine=ctx.quarantine, workers=ctx.workers,
        processes=ctx.processes, mirror_parity=(lambda: mirror.parity(target, compact=not read_only)) if mirror else None,
    ).run(levels)
    # The next catch-up copies these again.
    ctx.journal.set_watermark("spans:drifted", found.drifted_units)
    ctx.journal.set_watermark("tables:drifted", found.drifted_tables)
    if found.status == PASS:
        state = _source_state(source, plan, sources)
        ctx.done("verify", {**found.as_dict(), "source_state": state, "quarantined": ctx.quarantine.summary(), **plan.left_out()})
    return found


def populate(ctx: Context, *, max_lag_ms: int, timeout: float, max_wal_lag_bytes: int = MAX_WAL_LAG_BYTES) -> dict[str, Any]:
    """Bring in what PostgreSQL owns, then leave the store ready for readers."""
    ctx.before_cutover("populate")
    if not ctx.receipt("catchup").get("after_freeze"):
        raise Refused(f"populate belongs after `freeze` and a `catchup` that ran after it. The order is {ORDER}")
    _, target = ctx.stores()
    # It changes what a verification before it has seen.
    ctx.forget("verify", "populate")
    if ctx.skip_postgres:
        mirror: dict[str, Any] = {"skipped": ctx.skip_postgres}
    elif ctx.mirror is None:
        raise Refused("TRAJECTDB_PG_DSN is not set; --skip-postgres=REASON states that PostgreSQL is migrated apart")
    else:
        _postgres(ctx)
        mirror = ctx.mirror.bootstrap(max_lag_ms=max_lag_ms, max_wal_lag_bytes=max_wal_lag_bytes, timeout=timeout, report=ctx.report)
        mirror["compacted"] = ctx.mirror.compact(target)
    # After a load with replaced rows, reads of a whole project are slow until this.
    answer = target.optimize(SPANS)
    return ctx.done("populate", {"mirror": mirror, "optimize": answer, "schema": _schema_present(ctx, target), "smoke": smoke(ctx)})


def smoke(ctx: Context) -> dict[str, Any]:
    """Read back what the application's first page needs: the newest trace of
    the largest project, through a list, a detail and its curated row."""
    if ctx.target is None:
        raise Refused("--target-url missing")
    target = ctx.target
    if json.loads(target.get("/readyz")).get("status") != "ready":
        raise AdapterError("the target is not ready")
    top = list(target.query("SELECT project_id, count() AS n FROM spans GROUP BY project_id ORDER BY n DESC, project_id LIMIT 1"))
    if not top:
        raise MigrationError("the target has no span")
    project = sql_text(top[0]["project_id"])
    listed = list(target.query(
        f"SELECT trace_id, span_id, start_ns FROM spans WHERE project_id = {project} ORDER BY start_ns DESC, trace_id, span_id LIMIT 1"
    ))
    trace = sql_text(listed[0]["trace_id"])
    detail = list(target.query(f"SELECT project_id, trace_id, span_id, attributes FROM spans WHERE project_id = {project} AND trace_id = {trace}"))
    if not any(row["span_id"] == listed[0]["span_id"] for row in detail):
        raise MigrationError("the newest span of the largest project is not in its own trace")
    if any(row["project_id"] != top[0]["project_id"] for row in detail):
        raise MigrationError("a read of one project returned another's span")
    return {"spans_in_largest_project": int(top[0]["n"]), "spans_in_newest_trace": len(detail)}


def cutover(ctx: Context) -> dict[str, Any]:
    """The gate before the application starts on TrajectDB. It changes neither
    store: it proves that the last verification still holds, and fixes the time
    from which a rollback has to carry rows back."""
    ctx.before_cutover("cutover")
    _refuse_pending_search_index(ctx)
    source, target = ctx.stores()
    plan, sources, targets = ctx.plan()
    frozen, caught, checked, filled = (ctx.receipt(name) for name in ("freeze", "catchup", "verify", "populate"))
    if not (frozen and caught.get("after_freeze") and filled and checked):
        missing = [n for n, r in (("freeze", frozen), ("catchup after freeze", caught.get("after_freeze")), ("populate", filled), ("verify", checked)) if not r]
        raise Refused(f"not done, or done before a later step that undid it: {', '.join(missing)}. The order is {ORDER}")
    levels = {level["level"]: level["status"] for level in checked["levels"]}
    if lacking := [name for name in CUTOVER_LEVELS if levels.get(name) != PASS]:
        raise Refused(f"the last verification did not pass {', '.join(lacking)}")
    if levels.get("V6") != PASS and not (levels.get("V6") == SKIPPED and ctx.skip_postgres):
        raise Refused("the last verification did not compare PostgreSQL with its mirror to the end (V6)")
    if plan.problems:
        raise Refused("; ".join(plan.problems))
    state = _source_state(source, plan, sources)
    if moved := sorted(name for name in state if state[name] != checked["source_state"].get(name)):
        raise Refused(f"the source changed after it was verified: {', '.join(moved)}. Run catchup and verify again")
    here, there = sum(m["n"] for m in span_units(source, Superseded(source)).values()), int(target.one("SELECT count() AS n FROM spans")["n"])
    aside = ctx.quarantine.count(SPANS)
    if here - aside != there:
        raise Refused(f"the source shows {here} spans, {aside} of them set aside, and the target {there}. Run catchup and verify again")
    result = {"schema": _schema_present(ctx, target), "smoke": smoke(ctx), "spans": there, "t_cut_ns": time.time_ns(), "source_state": state,
              "rollback_tables": sorted(rollback_tables(targets)), "quarantined": ctx.quarantine.summary(), **plan.left_out(),
              "next": "stop ClickHouse, then start the new release, which writes to TrajectDB only; keep the legacy volumes until the rollback period ends"}
    return ctx.done("cutover", result)


def apply(ctx: Context, *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"phase": "schema", "dry_run": True, "files": apply_schema(None, ctx.schema_dir, dry_run=True)}
    if ctx.target is None:
        raise Refused("--target-url missing: `schema` creates tables there (--dry-run only lists the files)")
    files = apply_schema(ctx.target, ctx.schema_dir, dry_run=False)
    added = saved_metrics.statements()
    for statement in added:
        ctx.target.execute(statement)
    return ctx.done("schema", {"files": files, "saved_metric_columns": len(added), "present": _schema_present(ctx, ctx.target)})


def rollback_tables(targets: Mapping[str, Table]) -> dict[str, list[str]]:
    """Every table that the application writes in the target's place of a legacy
    one, with that one's names. Also those the source had no rows for: the
    application may have written the first ones after the cutover."""
    found: dict[str, list[str]] = {}
    for name in ROUTING_MAP:
        spec = spec_for(name)
        if spec and spec.target != SEARCH_INDEX_TABLE and spec.target in targets and targets[spec.target].engine not in ("View", "NativeRollup", "Dictionary"):
            found.setdefault(spec.target, []).append(name)
    return found


class DeltaReader:
    """The rows TrajectDB took since the cutover, for ``rollback``."""

    # A version below this is a counter and no time in nanoseconds.
    _A_TIME = 10**18

    def __init__(self, target: TrajectDBTarget):
        self.target, self.tables = target, target_tables(target)
        self._since: dict[str, str] = {}

    def _written(self, name: str) -> str:
        """The column that says when a row was written, "" for none."""
        if name not in self.tables:
            raise Refused(f"the target has no table {name}")
        if name not in self._since:
            table = self.tables[name]
            column = next((c for c in ("_version", "version") if c in table.columns), "")
            if column and name != SPANS:
                low = self.target.one(f"SELECT min(`{column}`) AS low FROM {sql_name(name)}{table.final}")["low"]
                if low is not None and int(low) < self._A_TIME:
                    column = ""
            self._since[name] = column
        return self._since[name]

    def is_whole(self, t_cut_ns: int, table: str) -> bool:
        return not self._written(table)

    def rows_after(self, t_cut_ns: int, table: str | None = None) -> Iterable[Mapping[str, Any]]:
        """Of a table that does not say when a row was written, every row: too
        many can be told apart later, and one left out cannot."""
        column, cut = self._written(table or ""), int(t_cut_ns)
        if table == SPANS:  # A late span has the version of its own time.
            if cut <= 0:
                return self.target.query("SELECT *, status_message, operation_name FROM spans")
            return self._span_rows_after(cut)
        where = f" WHERE `{column}` >= {cut}" if column else ""
        return self.target.query(f"SELECT * FROM {sql_name(table)}{self.tables[table].final}{where}")

    def _span_rows_after(self, cut: int) -> Iterator[Mapping[str, Any]]:
        """Read post-cutover spans via two indexed attribute scans, then fetch
        full rows by key. Avoids full-table span deserialization on ``OR``."""
        shown = "*, status_message, operation_name"
        ids: dict[tuple[str, str, str], None] = {}
        for attr in ("ingested_at_ns", "_version"):
            for row in self.target.query(
                f"SELECT project_id, trace_id, span_id FROM spans WHERE attributes['{attr}'] >= {cut}"
            ):
                ids[(row["project_id"], row["trace_id"], row["span_id"])] = None
            if list(self.target.query(f"SELECT span_id FROM spans WHERE attributes['{attr}'] IS NULL LIMIT 1")):
                for row in self.target.query(
                    f"SELECT project_id, trace_id, span_id FROM spans WHERE attributes['{attr}'] IS NULL AND `{attr}` >= {cut}"
                ):
                    ids[(row["project_id"], row["trace_id"], row["span_id"])] = None
        if not ids:
            return

        def fetch(part: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
            wanted = set(part)
            where = keys_listed(("project_id", "trace_id", "span_id"), part, joined=False)
            try:
                return [
                    row for row in self.target.query(f"SELECT {shown} FROM spans WHERE {where}")
                    if (row["project_id"], row["trace_id"], row["span_id"]) in wanted
                ]
            except AdapterError as exc:
                if not exc.too_heavy or len(part) == 1:
                    raise
                half = len(part) // 2
                return fetch(part[:half]) + fetch(part[half:])

        emitted: set[tuple[str, str, str]] = set()
        for part in batches(list(ids), 200):
            for row in fetch(part):
                key = (row["project_id"], row["trace_id"], row["span_id"])
                if key not in emitted:
                    emitted.add(key)
                    yield row


def deleted_since(ctx: Context, spec: TableSpec) -> Iterator[dict[str, Any]]:
    """The keys of rows that the legacy store shows and the target does not.

    TrajectDB hides a deleted row from every query, so the export cannot find
    one there. Both stores were equal at the cutover, and the legacy one has
    not changed since: what is missing now was deleted by the application.
    """
    source, target = ctx.stores()
    _, sources, targets = ctx.plan()
    # A row that was set aside is missing for another reason.
    aside = ctx.quarantine.known(spec.source)
    if spec.source != SPANS:
        reader = TableReader(source, spec, sources[spec.source], targets[spec.target], bad=lambda raw, error: None)
        live = ((raw, row) for raw, row in reader.live_rows() if not aside or row_identity(raw) not in aside)
        for batch in batches(live, 500):
            stored = reader.lookup(target, [row for _, row in batch])
            # With the state that was deleted: a later one is not this deletion's.
            yield from (
                {**{name: row.get(name) for name in reader.target.key}, "_identity": row_identity(raw)}
                for raw, row in batch if reader.key(row) not in stored
            )
        return
    for unit in span_units(source, Superseded(source)):
        there = {span_id_digest(row["trace_id"], row["span_id"]) for row in target.query(f"SELECT trace_id, span_id FROM spans WHERE {unit.target_where()}")}
        missing = (
            row for row in source.query(
                f"SELECT project_id, trace_id, id, start_time, _version FROM {sql_name(SPANS)} FINAL WHERE is_deleted = 0 AND {unit.source_where()}", tolerant=True
            )
            if span_id_digest(row["trace_id"], row["id"]) not in there and span_identity(row) not in aside
        )
        for batch in batches(missing, 500):
            # Not one whose start the application moved to another day.
            moved = {
                (row["trace_id"], row["span_id"])
                for row in target.query(
                    f"SELECT trace_id, span_id FROM spans WHERE project_id = {sql_text(unit.project)}"
                    f" AND {keys_listed(('trace_id', 'span_id'), [(row['trace_id'], row['id']) for row in batch])}"
                )
            }
            yield from (dict(row) for row in batch if (row["trace_id"], row["id"]) not in moved)


def rollback(ctx: Context, *, t_cut_ns: int, tables: Iterable[str] | None, output_dir: pathlib.Path) -> dict[str, Any]:
    """Export everything since the cutover. The legacy store is only read."""
    cut = ctx.receipt("cutover")
    since = t_cut_ns or cut.get("t_cut_ns", 0)
    if ctx.target is None or not since:
        raise Refused("rollback needs --target-url, and --t-cut-ns or the receipt of a cutover")
    if ctx.source is None:
        raise Refused("rollback needs --source-url, the legacy store started again: what was deleted since the cutover shows only in comparison with it")
    reader = DeltaReader(ctx.target)
    every = rollback_tables(reader.tables)
    if gone := sorted(set(cut.get("rollback_tables", ())) - set(every)):
        raise Refused(f"the target no longer has {', '.join(gone)}, which it had at the cutover")
    plan, waived = ctx.plan()[0], set(ctx.accept_loss)
    # Here --accept-loss may also name a table that the source never had.
    if problems := [problem for problem in plan.problems if not problem.startswith("--accept-loss")]:
        raise Refused("; ".join(problems))
    if before := cut.get("source_state"):
        # A row the old release wrote since would look like one deleted in TrajectDB.
        after = _source_state(ctx.source, plan, ctx.plan()[1])
        if moved := sorted(name for name, (n, gone, changed) in after.items() if name in before and (n > before[name][0] or [gone, changed] != before[name][1:])):
            raise Refused(f"the legacy store was written to since the cutover: {', '.join(moved)}. An export now would take its new rows for deleted ones")
    copied = {spec.target: spec for spec in plan.copied}

    def deleted(table: str) -> Iterable[Mapping[str, Any]]:
        return deleted_since(ctx, copied[table]) if table in copied else ()

    accepted = [name for name in every if waived & {name, *every[name]}]
    chosen = list(dict.fromkeys(tables)) if tables else [name for name in every if name not in accepted]
    if unknown := sorted(set(chosen) - set(every)):
        raise Refused(f"not a table of the migration: {', '.join(unknown)}")
    lost = [
        name for name in every if name not in chosen and name not in accepted
        and any(next(iter(rows), None) is not None for rows in (reader.rows_after(since, name), deleted(name)))
    ]
    if lost:
        raise Refused(f"--tables leaves out what changed since the cutover: {', '.join(lost)}. Leave --tables out for all, or accept each loss with --accept-loss TABLE")
    described = {name: {"engine": reader.tables[name].engine, "key": list(reader.tables[name].key), "columns": dict(reader.tables[name].columns)} for name in chosen}
    receipt = export_reverse_delta(reader, t_cut_ns=since, tables=chosen, output_dir=output_dir, deleted=deleted, described=described)
    if not receipt.verified:
        raise MigrationError(f"a file in {output_dir} does not hold what was written to it")
    return ctx.done("rollback", {
        **receipt.as_dict(), "status": "EXPORTED_NOT_RESTORED", "output": str(output_dir), "accepted_loss": sorted(accepted),
        "next": "nothing was written to the legacy store, and these files are the only copy of what came after the cutover:"
                " run `rollback-apply` before you start the previous release",
    })


def rollback_apply(ctx: Context, *, directory: pathlib.Path, confirm: bool, dry_run: bool, max_unrestorable: int = 0) -> dict[str, Any]:
    """Write an export of ``rollback`` into the legacy store, which has to be at
    rest. ``dry_run`` checks and converts all of it, compares, and writes nothing."""
    if not (confirm or dry_run):
        raise Refused("rollback-apply writes to the legacy ClickHouse: --confirm-restore says that you want that, --dry-run shows what it would write")
    if max_unrestorable < 0:
        raise Refused("--max-unrestorable-rows must be 0 or more")
    if ctx.source is None:
        raise Refused("--source-url missing: rollback-apply writes to the legacy ClickHouse")
    try:
        export = open_export(directory)
        exported = ctx.receipt("rollback")
        if exported and (exported.get("sha256"), exported.get("t_cut_ns")) != (export.manifest["sha256"], export.manifest["t_cut_ns"]):
            raise BadExport(f"{directory} is not the export that the journal in this --state-dir knows: its hashes are others")
        store = ClickHouseRestore.of(ctx.source)
        legacy = _source_answers(store)
        tables, left_out = _legacy_tables(ctx, export.manifest, source_tables(store))
        export.leave_out(left_out)
        if problems := check_tables(export, tables):
            raise Refused("; ".join(problems) + ". --accept-loss TABLE leaves one out")
        before = ctx.receipt("rollback-apply")
        again = before.get("manifest_sha256") == export.sha256
        rejected = Rejected(max_unrestorable)
        restorer = Restorer(
            store, export, write=not dry_run, rejected=rejected, batch_rows=ctx.batch_rows, finished_before=again, retries=ctx.source.retries, report=ctx.report,
        )
        convert_all(restorer, tables)
    except BadExport as exc:
        raise Refused(str(exc)) from None
    if rejected.count > max_unrestorable:
        raise Refused(
            f"{rejected.count} rows of the export have no place in the legacy tables and --max-unrestorable-rows is {max_unrestorable}; nothing was written."
            f" The first ones: {json.dumps(rejected.examples[:5])}"
        )
    done: dict[str, Totals] = {}
    for name in export.tables:
        target, spec, table = tables[name]
        done[name] = found = restorer.spans(table) if name == SPANS else restorer.table(target, spec, table)
        rows, gone = export.manifest["rows"][name], export.manifest["deleted"][name]
        seen = found.inserted + found.already_there + found.kept_newer + found.rejected
        if (found.exported, seen, found.exported_deletions, found.deleted + found.already_gone) != (rows, rows, gone, gone):
            raise MigrationError(f"{name}: the manifest has {rows} rows and {gone} deletions, and {seen} and {found.deleted + found.already_gone} were accounted for")
    result = {
        "status": "WOULD_RESTORE" if dry_run else "RESTORED", "legacy_store_written": not dry_run, "manifest_sha256": export.sha256, "input": str(directory),
        "known_to_the_journal": bool(exported), "clickhouse": legacy, "tables": {name: vars(found) for name, found in done.items()},
        "rows": sum(found.exported for found in done.values()), "inserted": sum(found.inserted for found in done.values()),
        "deleted": sum(found.deleted for found in done.values()), "accepted_loss": left_out, "unrestorable": {"rows": rejected.count, "examples": rejected.examples},
    }
    if dry_run:
        return {"phase": "rollback-apply", "dry_run": True, "executed": False, **result}
    return ctx.done("rollback-apply", {
        **result, "first_restored_at_ns": before.get("first_restored_at_ns", time.time_ns()) if again else time.time_ns(),
        "next": "start the previous release. For another migration later, use a new --state-dir and an empty TrajectDB",
    })


def _legacy_tables(
    ctx: Context, manifest: Mapping[str, Any], sources: Mapping[str, Table]
) -> tuple[dict[str, tuple[Table, TableSpec, Table | None]], dict[str, int]]:
    """For each exported table its description, spec and legacy table, and the
    rows of those that were left out on purpose."""
    try:
        targets = {name: Table(name, about["engine"], 0, 0, tuple(about["key"]), dict(about["columns"])) for name, about in manifest["tables"].items()}
    except (KeyError, TypeError, ValueError):
        raise BadExport("the manifest does not describe its tables") from None
    names, waived = rollback_tables(targets), set(ctx.accept_loss)
    if unknown := sorted(set(manifest["rows"]) - set(names)):
        raise BadExport(f"not a table of the migration: {', '.join(unknown)}")
    export_aliases = {alias for name, aliases in names.items() for alias in (name, *aliases)}
    prior_accepted = set((ctx.receipt("cutover") or ctx.receipt("backfill") or {}).get("accepted_loss", ()))
    if unknown := sorted(waived - export_aliases - set(sources) - prior_accepted):
        raise Refused(f"--accept-loss names no table of the export or source: {', '.join(unknown)}")
    if SPANS in waived:
        raise Refused("--accept-loss cannot name spans")
    found: dict[str, tuple[Table, TableSpec, Table | None]] = {}
    left_out = {}
    for name in manifest["rows"]:
        if waived & {name, *names[name]} or (ctx.skip_rebuildable and name in REBUILT_METRIC_TABLES):
            left_out[name] = manifest["rows"][name] + manifest["deleted"][name]
            continue
        there = [alias for alias in names[name] if alias in sources]
        filled = [alias for alias in there if sources[alias].rows]
        if len(filled) > 1 and manifest["rows"][name] + manifest["deleted"][name]:
            raise Refused(f"{name} may belong to {' or '.join(filled)}, which both have rows")
        alias = (filled or there or names[name])[0]
        found[name] = targets[name], spec_for(alias), sources.get(alias)
    return found, left_out

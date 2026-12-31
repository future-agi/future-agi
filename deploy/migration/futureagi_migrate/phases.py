"""The phases of the runbook. Each does its work or raises; none only says so.

A phase that changes the target leaves a receipt with what it did. A later one
relies on that receipt, and never on one that a dry run wrote.
"""

from __future__ import annotations

import json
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
from .content import item_reader
from .engine import (
    REBUILT_WHY, Copier, MigrationError, Plan, Superseded, Table, TableReader, converted_spans, keys_listed, make_plan, read_spans,
    source_tables, span_id_digest, span_ids, span_units, target_tables,
)
from .journal import StateJournal
from .live_verify import PASS, SKIPPED, Verification, Verifier
from .postgres import MAX_WAL_LAG_BYTES, Mirror, PostgresError
from .quarantine import DEFAULT_LIMIT, Quarantine, reason_of, row_identity, span_identity
from .rollback import export_reverse_delta
from .routing import CURATED_TARGETS, ROUTING_MAP
from .rows import SPAN_COLUMNS
from .schema import apply_schema, schema_files, split_sql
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
    ctx.forget("verify", "populate")
    # Shards that `--mode bulk` made hold copies and nothing else.
    occupied = [] if ctx.receipt("bulk") else [
        name for name in rollback_tables(targets)
        if int(target.one(f"SELECT count() AS n FROM {sql_name(name)}{targets[name].final}")["n"])
    ]
    copier = Copier(
        source, target, ctx.journal, batch_rows=ctx.batch_rows, report=ctx.report, occupied=occupied, workers=ctx.workers, quarantine=ctx.quarantine,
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
        for name, totals in copier.each(lambda spec: (spec.source, copier.copy_table(spec, sources[spec.source], targets[spec.target])), others):
            tables[name] = totals
        if len(others) < len(plan.copied):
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


def bulk(
    ctx: Context, *, out_dir: pathlib.Path, shards: int, cutoff_ts: str, broadcast_tables: str | None,
    binary: str, object_store: str = "", file_rows: int = 500_000,
) -> dict[str, Any]:
    """Convert the spans into the storage files of new shards, for a store too
    large to insert. The other tables follow over HTTP once the shards serve.

    ``bulk-convert`` reads JSONEachRow files, so the rows are the same ones
    ``backfill`` inserts. With ``--broadcast-tables`` (from TrajectDB 1.14.10)
    the tables every shard needs are converted with them.
    """
    if ctx.source is None:
        raise Refused("--source-url missing: this phase works on the live source")
    if out_dir.exists() and any(out_dir.iterdir()):
        raise Refused(f"{out_dir} is not empty")
    # Before the export, which takes hours: an option the version does not have.
    bulk_convert_command(out_dir="", shards=shards, cutoff_ts=cutoff_ts, broadcast_tables=broadcast_tables, version=ctx.target_version)
    source, sources = ctx.source, source_tables(ctx.source)
    if SPANS not in sources:
        raise Refused("the source has no spans table")
    stage = out_dir / "staged"
    stage.mkdir(parents=True)
    superseded, fetch, files, rows, handle = Superseded(source), item_reader(source), [], 0, None
    dropped = superseded.reader()
    ctx.quarantine.clear(SPANS)
    try:
        for unit in span_units(source, superseded):
            def set_aside(raw: Mapping[str, Any], error: Exception, scope: str = unit.name) -> None:
                ctx.quarantine.add(SPANS, span_identity(raw), span_ids(raw), reason_of(error, SPAN_COLUMNS), scope=scope)

            kept = (row for row in read_spans(source, sources[SPANS], unit) if not dropped(row))
            for batch in batches(kept, 500):
                for raw, row in converted_spans(batch, fetch, set_aside):
                    try:
                        line = encoded(row)
                    except ValueError as exc:
                        set_aside(raw, exc)
                        continue
                    if handle is None or rows % file_rows == 0:
                        if handle:
                            handle.close()
                        files.append(stage / f"spans-{len(files):05d}.jsonl")
                        handle = files[-1].open("wb")
                    handle.write(line)
                    rows += 1
    finally:
        if handle:
            handle.close()
        ctx.quarantine.write_receipt()
    if not rows:
        raise Refused("the source has no spans to convert")
    companions = _companions(ctx, source, sources, stage) if broadcast_tables else {}
    command = bulk_convert_command(
        out_dir=str(out_dir / "shards"), shards=shards, cutoff_ts=cutoff_ts, spans=map(str, files), companions=companions,
        broadcast_tables=broadcast_tables, version=ctx.target_version, binary=binary,
    )
    report = out_dir / "report.json"
    command += ["--report-out", str(report)]
    if object_store:
        command += ["--object-store", object_store]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        raise MigrationError(f"bulk-convert failed with code {done.returncode}: {done.stderr.strip()[-300:]}")
    counts = json.loads(report.read_text())
    if counts["spans_converted"] != rows or counts["spans_dropped_after_cutoff"] or not all(s["integrity_ok"] for s in counts["shards"]):
        raise MigrationError(
            f"bulk-convert kept {counts['spans_converted']} of {rows} spans"
            f" ({counts['spans_dropped_after_cutoff']} after the cutoff): nothing here may be served"
        )
    return ctx.done("bulk", {
        "spans": rows, "per_shard": counts["per_shard_counts"], "shards": str(out_dir / "shards"),
        "superseded_spans_not_copied": superseded.count, "broadcast_tables": sorted(companions), "quarantined": ctx.quarantine.summary(),
        "next": "serve these shards, then run `backfill` against them: it compares every span and copies the other tables",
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
        changed = next((name for name in ("_version", "version", "updated_at", "last_updated", "created_at") if name in table.columns), "")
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


def verify(ctx: Context, levels: Iterable[str], *, sample: int, read_only: bool = False) -> Verification:
    """Compare the stores. The one thing it may do to the target is to compact
    the mirrored tables before V6, which changes no row; not when ``read_only``."""
    source, target = ctx.stores()
    plan, sources, targets = ctx.plan()
    ctx.forget("verify")
    if plan.problems:
        raise Refused("; ".join(plan.problems))
    mirror = ctx.mirror
    found = Verifier(
        source, target, plan, sources, targets, sample=sample, skip_postgres=ctx.skip_postgres, quarantine=ctx.quarantine, workers=ctx.workers,
        mirror_parity=(lambda: mirror.parity(target, compact=not read_only)) if mirror else None,
    ).run(levels)
    # The next catch-up copies these again.
    ctx.journal.set_watermark("spans:drifted", found.drifted_units)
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
    result = {"schema": _schema_present(ctx, target), "smoke": smoke(ctx), "spans": there, "t_cut_ns": time.time_ns(),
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
        if spec and spec.target in targets and targets[spec.target].engine not in ("View", "NativeRollup", "Dictionary"):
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
        where = f" WHERE `{column}` >= {cut}" if column else ""
        if table == SPANS:  # A late span has the version of its own time.
            where = f" WHERE ingested_at_ns >= {cut} OR _version >= {cut}"
        return self.target.query(f"SELECT * FROM {sql_name(table)}{self.tables[table].final}{where}")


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
        live = (row for raw, row in reader.live_rows() if not aside or row_identity(raw) not in aside)
        for batch in batches(live, 500):
            stored = reader.lookup(target, batch)
            yield from ({name: row.get(name) for name in reader.target.key} for row in batch if reader.key(row) not in stored)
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
            yield from (
                {name: value for name, value in row.items() if name != "_version"} for row in batch if (row["trace_id"], row["id"]) not in moved
            )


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
    copied ={spec.target: spec for spec in plan.copied}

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
    receipt = export_reverse_delta(reader, t_cut_ns=since, tables=chosen, output_dir=output_dir, deleted=deleted)
    if not receipt.verified:
        raise MigrationError(f"a file in {output_dir} does not hold what was written to it")
    return ctx.done("rollback", {
        **receipt.as_dict(), "status": "EXPORTED_NOT_RESTORED", "output": str(output_dir), "accepted_loss": sorted(accepted),
        "next": "nothing was written to the legacy store: the previous release starts on the state of the cutover, and these files are the only copy of what came after",
    })

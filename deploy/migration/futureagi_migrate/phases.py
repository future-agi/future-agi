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
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .adapters import AdapterError, ClickHouseSource, TrajectDBTarget, batches, encoded, sql_name, sql_text
from .commands import BASELINE_VERSION, bulk_convert_command, version_key
from .content import item_reader, with_full_content
from .engine import Copier, MigrationError, Plan, Superseded, make_plan, read_spans, source_tables, span_units, target_tables
from .journal import StateJournal
from .live_verify import PASS, SKIPPED, Verification, Verifier
from .postgres import Mirror, PostgresError
from .rows import legacy_span_row
from .schema import apply_schema, schema_files, split_sql
from .tables import SPANS

Report = Callable[[dict[str, Any]], None]
# Cutover relies on these; V5 and V6 say themselves when they could not run.
CUTOVER_LEVELS = ("V1", "V2", "V3", "V4", "V7")


class Refused(RuntimeError):
    """A phase that must not run now. Nothing was changed."""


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
    _plan: tuple[Plan, dict, dict] | None = field(default=None, repr=False)

    def stores(self) -> tuple[ClickHouseSource, TrajectDBTarget]:
        if missing := [name for name, store in (("--source-url", self.source), ("--target-url", self.target)) if store is None]:
            raise Refused(f"{' and '.join(missing)} missing: this phase works on the live stores")
        return self.source, self.target

    def plan(self) -> tuple[Plan, dict, dict]:
        if self._plan is None:
            source, target = self.stores()
            sources, targets = source_tables(source), target_tables(target)
            self._plan = make_plan(sources, targets, self.accept_loss), sources, targets
        return self._plan

    def receipt(self, name: str) -> dict[str, Any]:
        row = self.journal.db.execute("SELECT payload FROM receipts WHERE name = ?", (name,)).fetchone()
        found = json.loads(row[0]) if row else {}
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
        self.journal.db.executemany("DELETE FROM receipts WHERE name = ?", [(name,) for name in phases])
        self.journal.db.commit()


# -- preflight ----------------------------------------------------------------


def preflight(ctx: Context) -> dict[str, Any]:
    """Every check, also after one failed. ``ok`` is false when any did."""
    checks: dict[str, dict[str, Any]] = {}

    def check(name: str, run: Callable[[], dict[str, Any]]) -> None:
        try:
            checks[name] = {"ok": True, **run()}
        except (AdapterError, MigrationError, PostgresError, Refused, OSError, ValueError, KeyError) as exc:
            checks[name] = {"ok": False, "error": str(exc)[:500]}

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
            if found := re.search(r"\bCREATE\s+(?:TABLE|VIEW|DICTIONARY)\s+IF\s+NOT\s+EXISTS\s+`?(\w+)", text, re.I):
                tables.add(found[1])
            if found := re.search(r"\bALTER\s+TABLE\s+spans\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+`?(\w+)", text, re.I):
                columns.add(found[1])
    return tables, columns


def _schema_present(ctx: Context, target: TrajectDBTarget) -> dict[str, Any]:
    tables, columns = expected_schema(ctx.schema_dir)
    found = target_tables(target)
    missing = sorted(tables - set(found)) + sorted(f"spans.{c}" for c in columns - set(found.get(SPANS).columns if SPANS in found else ()))
    if missing:
        raise AdapterError(f"the target lacks {len(missing)} schema objects ({', '.join(missing[:5])}); run `schema` first")
    return {"tables": len(tables), "span_columns": len(columns)}


def _tables(ctx: Context) -> dict[str, Any]:
    plan, sources, _ = ctx.plan()
    if plan.problems:
        raise MigrationError("; ".join(plan.problems))
    return {
        "copied": {spec.source: sources[spec.source].rows for spec in plan.copied},
        "from_postgres": plan.postgres, "not_copied": plan.not_copied, "accepted_loss": plan.accepted_loss,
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
    copier = Copier(source, target, ctx.journal, batch_rows=ctx.batch_rows, report=ctx.report)
    tables = {}
    for spec in plan.copied:
        table = sources[spec.source]
        tables[spec.source] = (
            copier.copy_spans(table) if spec.source == SPANS else copier.copy_table(spec, table, targets[spec.target])
        )
    return ctx.done(phase, {
        "tables": tables, "rows": sum(t["rows"] for t in tables.values()),
        "tombstones": sum(t["tombstones"] for t in tables.values()),
        "after_freeze": bool(ctx.receipt("freeze")), "not_copied": plan.not_copied, "accepted_loss": plan.accepted_loss,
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
    try:
        for unit in span_units(source, superseded):
            kept = (row for row in read_spans(source, sources[SPANS], unit) if not dropped(row))
            for batch in batches(kept, 500):
                for row in with_full_content(batch, fetch):
                    if handle is None or rows % file_rows == 0:
                        if handle:
                            handle.close()
                        files.append(stage / f"spans-{len(files):05d}.jsonl")
                        handle = files[-1].open("wb")
                    handle.write(encoded(legacy_span_row(row)))
                    rows += 1
    finally:
        if handle:
            handle.close()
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
        "superseded_spans_not_copied": superseded.count, "broadcast_tables": sorted(companions),
        "next": "serve these shards, then run `backfill` against them: it compares every span and copies the other tables",
    })


def _companions(ctx: Context, source: ClickHouseSource, sources: Mapping[str, Any], stage: pathlib.Path) -> dict[str, str]:
    from .engine import Table, TableReader
    from .routing import CURATED_TARGETS
    from .tables import spec_for

    if ctx.target is None:
        raise Refused("--target-url missing: --broadcast-tables needs the columns of the target's tables")
    targets: dict[str, Table] = target_tables(ctx.target)
    files = {}
    for name in (*CURATED_TARGETS, "end_user_id_remap", "trace_session_id_remap"):
        spec = spec_for(name)
        if name not in sources or not sources[name].rows:
            continue
        reader = TableReader(source, spec, sources[name], targets[spec.target])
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


def verify(ctx: Context, levels: Iterable[str], *, sample: int) -> Verification:
    source, target = ctx.stores()
    plan, sources, targets = ctx.plan()
    ctx.forget("verify")
    if plan.problems:
        raise Refused("; ".join(plan.problems))
    found = Verifier(
        source, target, plan, sources, targets, sample=sample, skip_postgres=ctx.skip_postgres,
        mirror_parity=ctx.mirror.parity if ctx.mirror else None,
    ).run(levels)
    # The next catch-up copies these again.
    ctx.journal.set_watermark("spans:drifted", found.drifted_units)
    if found.status == PASS:
        state = _source_state(source, plan, sources)
        ctx.done("verify", {**found.as_dict(), "source_state": state, "not_copied": plan.not_copied, "accepted_loss": plan.accepted_loss})
    return found


def populate(ctx: Context, *, max_lag_ms: int, timeout: float) -> dict[str, Any]:
    """Bring in what PostgreSQL owns, then leave the store ready for readers."""
    ctx.before_cutover("populate")
    if not ctx.receipt("catchup").get("after_freeze"):
        raise Refused("populate belongs after `freeze` and a `catchup` that ran after it")
    _, target = ctx.stores()
    if ctx.skip_postgres:
        mirror: dict[str, Any] = {"skipped": ctx.skip_postgres}
    elif ctx.mirror is None:
        raise Refused("TRAJECTDB_PG_DSN is not set; --skip-postgres=REASON states that PostgreSQL is migrated apart")
    else:
        _postgres(ctx)
        mirror = ctx.mirror.bootstrap(max_lag_ms=max_lag_ms, timeout=timeout, report=ctx.report)
    # After a load with replaced rows, reads of a whole project are slow until this.
    answer = target.execute("OPTIMIZE TABLE spans FINAL").strip()
    if "OPTIMIZED" not in answer:
        raise MigrationError(f"OPTIMIZE TABLE spans FINAL answered {answer[:200]!r}")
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
        f"SELECT trace_id, span_id, start_ns FROM spans WHERE project_id = {project} ORDER BY start_time DESC, trace_id, span_id LIMIT 1"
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
    plan, sources, _ = ctx.plan()
    frozen, caught, checked, filled = (ctx.receipt(name) for name in ("freeze", "catchup", "verify", "populate"))
    if not (frozen and caught.get("after_freeze") and filled and checked):
        missing = [n for n, r in (("freeze", frozen), ("catchup after freeze", caught.get("after_freeze")), ("populate", filled), ("verify", checked)) if not r]
        raise Refused(f"not done, or done before a later copy: {', '.join(missing)}")
    levels = {level["level"]: level["status"] for level in checked["levels"]}
    if lacking := [name for name in CUTOVER_LEVELS if levels.get(name) != PASS]:
        raise Refused(f"the last verification did not pass {', '.join(lacking)}")
    if levels.get("V6") != PASS and not (levels.get("V6") == SKIPPED and ctx.skip_postgres):
        raise Refused("the last verification did not compare PostgreSQL with its mirror (V6)")
    if plan.problems:
        raise Refused("; ".join(plan.problems))
    state = _source_state(source, plan, sources)
    if moved := sorted(name for name in state if state[name] != checked["source_state"].get(name)):
        raise Refused(f"the source changed after it was verified: {', '.join(moved)}. Run catchup and verify again")
    here, there = sum(m["n"] for m in span_units(source, Superseded(source)).values()), int(target.one("SELECT count() AS n FROM spans")["n"])
    if here != there:
        raise Refused(f"the source shows {here} spans and the target {there}. Run catchup and verify again")
    result = {"schema": _schema_present(ctx, target), "smoke": smoke(ctx), "spans": there, "t_cut_ns": time.time_ns(),
              "next": "start the new release; keep the legacy volumes until the rollback period ends"}
    return ctx.done("cutover", result)


def apply(ctx: Context, *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"phase": "schema", "dry_run": True, "files": apply_schema(None, ctx.schema_dir, dry_run=True)}
    if ctx.target is None:
        raise Refused("--target-url missing: `schema` creates tables there (--dry-run only lists the files)")
    files = apply_schema(ctx.target, ctx.schema_dir, dry_run=False)
    return ctx.done("schema", {"files": files, "present": _schema_present(ctx, ctx.target)})


class DeltaReader:
    """The rows TrajectDB took since the cutover, for ``rollback``."""

    def __init__(self, target: TrajectDBTarget):
        self.target, self.tables = target, target_tables(target)

    def rows_after(self, t_cut_ns: int, table: str | None = None) -> Iterable[Mapping[str, Any]]:
        found = self.tables.get(table or "")
        if found is None:
            raise Refused(f"the target has no table {table}")
        since = next((name for name in ("ingested_at_ns", "_version", "version") if name in found.columns), "")
        if not since:
            raise Refused(f"{table} does not say when a row was written")
        return self.target.query(f"SELECT * FROM {sql_name(found.name)}{found.final} WHERE {since} >= {int(t_cut_ns)}")

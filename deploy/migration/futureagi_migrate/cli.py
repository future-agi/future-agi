"""Command line entry point for the Future AGI migration runbook.

A phase works on the live stores unless ``--dry-run`` is given, and refuses to
start without them. Exit codes: 0 done, 1 failed, 2 the stores differ, 3 refused
or not checked, 4 another run holds the lock.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any

from . import __version__
from .adapters import AdapterError, ClickHouseSource, Credentials, TrajectDBTarget
from .commands import BASELINE_VERSION, version_key
from .engine import MigrationError
from .journal import (
    EXIT_DRIFT, EXIT_ERROR, EXIT_LOCKED, EXIT_PASS, EXIT_PREFLIGHT_FAIL, LockHeld, MigrationLock, StateJournal,
)
from .live_verify import LEVELS
from .oss import cutover_steps, topology_plan
from .phases import (
    Context, DeltaReader, Refused, apply, bulk, copy, cutover, freeze, populate, preflight, smoke, verify,
)
from .postgres import Mirror, PostgresError
from .reconcile import run_ladder
from .rollback import export_reverse_delta
from .routing import ROUTING_MAP, plan_rows
from .schema import DEFAULT_SCHEMA_DIR

COMMANDS = (
    "preflight", "plan", "schema", "backfill", "catchup", "freeze", "verify", "populate", "cutover", "smoke",
    "rollback", "decommission", "status", "report",
)
# What the offline comparison of two exported files can say.
FIXTURE_LEVELS = ("V1", "V2", "V3", "V4", "V7")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="futureagi-migrate-to-trajectdb", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    env = os.environ.get
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--state-dir", type=pathlib.Path, default=pathlib.Path("."), help="journal, lock and receipts; the same one for every phase")
    p.add_argument("--journal", type=pathlib.Path)
    p.add_argument("--lock", type=pathlib.Path)
    p.add_argument("--break-lock", action="store_true")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="only say what the phase would do")
    mode.add_argument("--execute", action="store_true", help="the default; kept for scripts that name it")
    stores = p.add_argument_group("stores")
    stores.add_argument("--source-url", default=env("CLICKHOUSE_URL"), help="HTTP(S) URL of the legacy ClickHouse (CLICKHOUSE_URL); user and password from CLICKHOUSE_USER, CLICKHOUSE_PASSWORD or --credential-file")
    stores.add_argument("--source-database", default=env("CLICKHOUSE_DATABASE", "default"))
    stores.add_argument("--target-url", "--url", dest="target_url", default=env("TRAJECTDB_URL"), help="HTTP(S) URL of TrajectDB (TRAJECTDB_URL); the key from TRAJECTDB_ADMIN_API_KEY, TRAJECTDB_API_KEY or --credential-file")
    stores.add_argument("--credential-file", type=pathlib.Path, help="mode 0600 JSON with source_user, source_password, target_api_key")
    stores.add_argument("--target-version", default=env("TRAJECTDB_TARGET_VERSION", BASELINE_VERSION), help="TrajectDB version that will run the commands; newer options are only used for a version that has them")
    stores.add_argument("--target-data-dir", type=pathlib.Path, help="the target's data directory on this host, to check its free space")
    stores.add_argument("--schema-dir", type=pathlib.Path)
    copying = p.add_argument_group("copying")
    copying.add_argument("--batch-rows", type=int, default=2000)
    copying.add_argument("--retries", type=int, default=5)
    copying.add_argument("--accept-loss", action="append", default=[], metavar="TABLE", help="do not copy this table although it has rows (repeatable; recorded in the receipts)")
    copying.add_argument("--mode", choices=("http", "bulk"), default="http", help="bulk: `backfill` converts the spans to shard files instead of inserting them")
    copying.add_argument("--bulk-out-dir", type=pathlib.Path)
    copying.add_argument("--shards", type=int, default=1)
    copying.add_argument("--cutoff-ts", help="bulk: end of the export, UTC ISO 8601")
    copying.add_argument("--object-store", default="", help="bulk: also publish the shards to s3://, gs:// or file://")
    copying.add_argument("--broadcast-tables", help="bulk: convert the tables every shard needs as well (TrajectDB 1.14.10)")
    pg = p.add_argument_group("PostgreSQL (connection from TRAJECTDB_PG_DSN)")
    pg.add_argument("--skip-postgres", default="", metavar="REASON", help="PostgreSQL is migrated apart; recorded in the receipts")
    pg.add_argument("--mirror-status-url", default=env("TRAJECTDB_PG_MIRROR_STATUS_URL", ""), help="a pg-mirror service that already runs")
    pg.add_argument("--mirror-checkpoint", type=pathlib.Path, help="the checkpoint file of the pg-mirror service")
    pg.add_argument("--mirror-max-lag-ms", type=int, default=1000)
    pg.add_argument("--mirror-timeout", type=float, default=3600)
    pg.add_argument("--mirror-arg", action="append", default=[], metavar="OPTION", help="one more pg-mirror argument, as --mirror-arg=--allow-private-endpoints")
    p.add_argument("--trajectdb-binary", default=env("TRAJECTDB_BINARY", "trajectdb"))
    checking = p.add_argument_group("checking")
    checking.add_argument("--levels", default=",".join(LEVELS))
    checking.add_argument("--sample", type=int, default=10_000, help="spans that V4 compares column by column")
    checking.add_argument("--fixtures", type=pathlib.Path, help="compare source.jsonl and target.jsonl in this directory instead of the stores")
    checking.add_argument("--quiet-seconds", type=float, default=30, help="how long `freeze` watches the source")
    p.add_argument("--output", type=pathlib.Path)
    p.add_argument("--topology", choices=("standalone-compose", "distributed-compose", "self-hosted-helm"), default="standalone-compose")
    p.add_argument("--t-cut-ns", type=int, default=0, help="default: the time in the cutover receipt")
    p.add_argument("--tables", nargs="*", default=["spans"])
    p.add_argument("command", choices=COMMANDS)
    return p


def _show(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def _context(args: argparse.Namespace, journal: StateJournal) -> Context:
    credentials = Credentials.load(args.credential_file)
    common = {"retries": args.retries}
    dsn = os.environ.get("TRAJECTDB_PG_DSN", "")
    mirror = None
    if dsn and not args.skip_postgres:
        mirror = Mirror(
            dsn=dsn, target_url=args.target_url or "", api_key=credentials.target_api_key,
            checkpoint=str(args.mirror_checkpoint or args.state_dir / "futureagi_pg_mirror.pgcd"),
            slot=os.environ.get("TRAJECTDB_PG_SLOT", "futureagi_pg_mirror"),
            publication=os.environ.get("TRAJECTDB_PG_PUBLICATION", "futureagi_publication"),
            binary=args.trajectdb_binary, version=args.target_version, status_url=args.mirror_status_url, extra=tuple(args.mirror_arg),
        )
    return Context(
        source=ClickHouseSource(args.source_url, credentials, database=args.source_database, **common) if args.source_url else None,
        target=TrajectDBTarget(args.target_url, credentials, **common) if args.target_url else None,
        journal=journal, schema_dir=args.schema_dir or DEFAULT_SCHEMA_DIR, mirror=mirror, skip_postgres=args.skip_postgres,
        accept_loss=tuple(args.accept_loss), batch_rows=args.batch_rows, target_version=args.target_version,
        target_data_dir=args.target_data_dir, report=lambda event: print(json.dumps(event, default=str), file=sys.stderr),
    )


def _dry_run(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """The plan of a phase. Reads the stores when they are given."""
    out: dict[str, Any] = {"phase": args.command, "dry_run": True, "executed": False, "topology": args.topology}
    if args.command in ("backfill", "catchup") and ctx.source and ctx.target:
        plan, sources, _ = ctx.plan()
        out |= {
            "would_copy": {spec.source: {"to": spec.target, "rows": sources[spec.source].rows} for spec in plan.copied},
            "from_postgres": plan.postgres, "not_copied": plan.not_copied, "problems": plan.problems,
        }
    else:
        out["steps"] = list(cutover_steps(args.topology))
        if args.command == "decommission":
            out["to_remove_by_hand"] = list(topology_plan(args.topology).retired_services)
    return out


def _verify_fixtures(args: argparse.Namespace) -> int:
    directory, levels = args.fixtures or args.output, _levels(args)
    data = {}
    for name in ("source", "target"):
        path = directory / f"{name}.jsonl"
        if not path.is_file():
            raise Refused(f"no {path}: nothing was compared")
        data[name] = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if missing := [level for level in levels if level not in FIXTURE_LEVELS]:
        raise Refused(f"{', '.join(missing)} cannot be checked from files: name others with --levels")
    if not data["source"]:
        raise Refused("source.jsonl has no rows: nothing was compared")
    results = run_ladder({level: (data["source"], data["target"]) for level in levels}, levels=levels)
    compared = all(result.checked for result in results)
    passed = all(result.passed for result in results)
    code = EXIT_DRIFT if not passed else EXIT_PASS if compared else EXIT_PREFLIGHT_FAIL
    status = {EXIT_PASS: "PASS", EXIT_DRIFT: "DRIFT"}.get(code, "NOT_RUN")
    # No receipt: files say nothing about the stores a cutover is about.
    _show({"phase": "verify", "status": status, "of": "fixtures", "rows_compared": len(data["source"]), "results": [r.__dict__ for r in results]})
    return code


def _levels(args: argparse.Namespace) -> list[str]:
    levels = [level.strip().upper() for level in args.levels.split(",") if level.strip()]
    if not levels or (unknown := sorted(set(levels) - set(LEVELS))):
        raise Refused(f"--levels takes {', '.join(LEVELS)}" + (f", not {', '.join(unknown)}" if levels else ": none given"))
    return levels


def _run(args: argparse.Namespace, journal: StateJournal) -> int:
    command, target = args.command, "TrajectDB v" + ".".join(map(str, version_key(args.target_version)))
    if command == "status":
        rows = journal.db.execute("SELECT phase,event,created_at FROM migration_events ORDER BY id DESC LIMIT 20").fetchall()
        _show({"phase": "status", "events": [{"phase": x[0], "event": x[1], "created_at": x[2]} for x in rows]})
        return EXIT_PASS
    if command == "report":
        rows = journal.db.execute("SELECT name,payload,created_at FROM receipts ORDER BY created_at").fetchall()
        _show({"phase": "report", "receipts": [{"name": x[0], "payload": json.loads(x[1]), "created_at": x[2]} for x in rows]})
        return EXIT_PASS
    if command == "plan":
        result = {"schema": "futureagi.migration-plan.v1", "version": __version__, "target": target, "cutoff_ts": None, "objects": plan_rows(args.target_version), "object_count": len(ROUTING_MAP), "zero_dual_write": True}
        _show(result)
        out = args.output or args.state_dir / "migration_plan.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
        journal.receipt("plan", result)
        return EXIT_PASS
    if command == "verify" and (args.fixtures or (args.output and (args.output / "source.jsonl").exists())):
        return _verify_fixtures(args)
    ctx = _context(args, journal)
    if args.dry_run and command not in ("preflight", "verify", "smoke"):  # Those only read.
        _show(apply(ctx, dry_run=True) if command == "schema" else _dry_run(ctx, args))
        return EXIT_PASS
    if command == "preflight":
        result = preflight(ctx)
        _show(result)
        return EXIT_PASS if result["ok"] else EXIT_PREFLIGHT_FAIL
    if command == "verify":
        found = verify(ctx, _levels(args), sample=args.sample)
        _show({"phase": "verify", **found.as_dict()})
        return found.exit_code
    if command == "decommission":
        plan = topology_plan(args.topology)
        raise Refused(f"removing the old store is not automated. After the rollback period, take down by hand: {', '.join(plan.retired_services)}")
    if command == "rollback":
        since = args.t_cut_ns or ctx.receipt("cutover").get("t_cut_ns", 0)
        if ctx.target is None or not since:
            raise Refused("rollback needs --target-url, and --t-cut-ns or the receipt of a cutover")
        directory = args.output or args.state_dir / "rollback"
        receipt = export_reverse_delta(DeltaReader(ctx.target), t_cut_ns=since, tables=args.tables, output_dir=directory)
        _show({**receipt.as_dict(), "phase": "rollback", "legacy_store_written": False})
        return EXIT_PASS if receipt.verified else EXIT_ERROR
    if command == "backfill" and args.mode == "bulk":
        if not args.bulk_out_dir or not args.cutoff_ts:
            raise Refused("--mode bulk needs --bulk-out-dir and --cutoff-ts")
        result = bulk(ctx, out_dir=args.bulk_out_dir, shards=args.shards, cutoff_ts=args.cutoff_ts, broadcast_tables=args.broadcast_tables, binary=args.trajectdb_binary, object_store=args.object_store)
    else:
        result = {
            "schema": lambda: apply(ctx, dry_run=False),
            "backfill": lambda: copy(ctx, "backfill"),
            "catchup": lambda: copy(ctx, "catchup"),
            "freeze": lambda: freeze(ctx, quiet_seconds=args.quiet_seconds),
            "populate": lambda: populate(ctx, max_lag_ms=args.mirror_max_lag_ms, timeout=args.mirror_timeout),
            "cutover": lambda: cutover(ctx),
            "smoke": lambda: {"phase": "smoke", **smoke(ctx)},
        }[command]()
    _show(result)
    return EXIT_PASS


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    args.state_dir.mkdir(parents=True, exist_ok=True)
    lock = MigrationLock(args.lock or args.state_dir / "migration.lock")
    journal = None
    try:
        lock.acquire(phase=args.command, break_lock=args.break_lock)
        journal = StateJournal(args.journal or args.state_dir / "migration_state.sqlite")
        journal.event(args.command, "started", {"dry_run": args.dry_run})
        code = _run(args, journal)
        journal.event(args.command, "finished", {"exit_code": code})
        return code
    except LockHeld as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_LOCKED
    except (AdapterError, MigrationError, PostgresError, Refused, ValueError, OSError, RuntimeError, KeyError) as exc:
        refused = isinstance(exc, Refused) or args.command == "preflight"
        if journal is not None:
            journal.event(args.command, "refused" if refused else "failed", {"error": str(exc)[:500]})
        print(f"{args.command} {'refused' if refused else 'failed'}: {exc}", file=sys.stderr)
        return EXIT_PREFLIGHT_FAIL if refused else EXIT_ERROR
    finally:
        if journal is not None:
            journal.close()
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())

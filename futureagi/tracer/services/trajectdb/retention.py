"""TrajectDB retention and erasure runner.

Retention never drops partitions. It purges individual trace IDs through the
native ``PURGE TRACE`` ledger and records an append-only tombstone for custom
rows. Cleanup is requested only after the purge batch has been accepted.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

from .apply_schema import TrajectDBHTTP


@dataclass(frozen=True)
class RetentionItem:
    project_id: str
    trace_id: str
    deleted_at: datetime | None = None
    reason: str = "retention"
    source: str = "retention_runner"


@dataclass(frozen=True)
class RetentionResult:
    considered: int
    purged: int
    tombstones: int
    optimized: tuple[str, ...]
    dry_run: bool


DEFAULT_CLEANUP_TABLES = (
    "saved_tags",
    "feedbacks",
    "ground_truths",
    "dataset_embeddings",
    "trace_input_embeddings",
    "error_embeddings",
    "agentcc_semantic_cache",
)


def _sql_literal(value: str) -> str:
    """``value`` as a quoted literal for ``POST /``.

    That route reads backslash escapes whatever the dialect header says, so an
    unescaped trailing backslash would run past the closing quote. Backslashes
    go first, or the ones added here would be escaped too.
    """
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


def purge_trace(client: TrajectDBHTTP, trace_id: str) -> None:
    """Purge one non-zero trace id through TrajectDB's GDPR ledger."""
    if not trace_id or not trace_id.strip("0-"):
        raise ValueError("trace_id must be non-zero")
    client.execute(f"PURGE TRACE {_sql_literal(trace_id)}")


def append_tombstones(client: TrajectDBHTTP, items: Sequence[RetentionItem]) -> int:
    if not items:
        return 0
    values = []
    for item in items:
        when = item.deleted_at or datetime.now(timezone.utc)
        timestamp = when.strftime("%Y-%m-%d %H:%M:%S.%f")
        values.append(
            "(" + ", ".join(
                (
                    _sql_literal(item.project_id),
                    _sql_literal(item.trace_id),
                    _sql_literal(timestamp),
                    _sql_literal(item.reason),
                    _sql_literal(item.source),
                )
            ) + ")"
        )
    client.execute(
        "INSERT INTO deleted_traces (project_id, trace_id, deleted_at, reason, source) VALUES " + ", ".join(values)
    )
    return len(items)


def optimize_cleanup(client: TrajectDBHTTP, tables: Iterable[str] = DEFAULT_CLEANUP_TABLES) -> tuple[str, ...]:
    optimized: list[str] = []
    for table in tables:
        if not table.replace("_", "").isalnum() or not table[0].isalpha():
            raise ValueError(f"invalid cleanup table {table!r}")
        client.execute(f"OPTIMIZE TABLE {table} FINAL CLEANUP")
        optimized.append(table)
    return tuple(optimized)


def run_retention(
    client: TrajectDBHTTP,
    items: Sequence[RetentionItem],
    *,
    dry_run: bool = True,
    cleanup_tables: Iterable[str] = DEFAULT_CLEANUP_TABLES,
) -> RetentionResult:
    """Apply one explicit retention batch.

    Callers select rows according to their organization policy. Keeping policy
    resolution outside this module makes unresolved tenants fail closed.
    """
    if dry_run:
        return RetentionResult(len(items), 0, 0, (), True)
    purged = 0
    for item in items:
        purge_trace(client, item.trace_id)
        purged += 1
    tombstones = append_tombstones(client, items)
    optimized = optimize_cleanup(client, cleanup_tables) if items else ()
    return RetentionResult(len(items), purged, tombstones, optimized, False)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default=os.environ.get("TRAJECTDB_URL", "http://127.0.0.1:4318"))
    p.add_argument("--trace", action="append", default=[], help="project_id:trace_id, repeatable")
    p.add_argument("--apply", action="store_true", help="perform purge and cleanup")
    p.add_argument("--no-cleanup", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    items = []
    for value in args.trace:
        project, sep, trace = value.partition(":")
        if not sep or not project or not trace:
            raise SystemExit("--trace must be project_id:trace_id")
        items.append(RetentionItem(project, trace))
    client = TrajectDBHTTP(args.url, api_key=os.environ.get("TRAJECTDB_API_KEY", ""))
    result = run_retention(client, items, dry_run=not args.apply, cleanup_tables=() if args.no_cleanup else DEFAULT_CLEANUP_TABLES)
    print(json.dumps({"considered": result.considered, "purged": result.purged, "tombstones": result.tombstones, "optimized": result.optimized, "dry_run": result.dry_run}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

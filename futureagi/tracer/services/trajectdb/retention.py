"""TrajectDB retention and erasure runner.

Retention never drops partitions. It records an append-only tombstone for each
trace, and then erases it through the native ``PURGE TRACE`` ledger. Cleanup is
requested only after the purge batch has been accepted.

``PURGE TRACE`` takes a trace id and nothing else, and the sender chooses the
id: it also erases what another project stored under it. So it runs only for an
id that no other project holds. The spans of a shared one are deleted by a
statement that names the project (as ``writers.deletes`` does).
"""
from __future__ import annotations

import argparse
import json
import os
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Iterable, Sequence

from .apply_schema import TrajectDBHTTP, sql_literal as _sql_literal
from .writers.adapter import trace_key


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
    "span_search_index",
)


class SpansStillLive(RuntimeError):
    """The project's spans of a trace were still readable after its erasure."""


def _count(client: TrajectDBHTTP, table: str, where: str) -> int:
    reply = client.execute(f"SELECT count() FROM {table} WHERE {where} FORMAT TSV")
    return int(reply.strip() or 0)


def _table_exists(client: TrajectDBHTTP, table: str) -> bool:
    reply = client.execute(
        f"SELECT count() FROM system.tables WHERE database = 'default' AND name = {_sql_literal(table)} FORMAT TSV"
    )
    return int(reply.strip() or 0) > 0


_INDEX_PAGE = 5_000
_INDEX_INSERT_BATCH = 2_000
_MAX_UINT64 = (1 << 64) - 1


def _trace_forms(trace_id: str) -> tuple[str, ...]:
    """The trace id and, for a UUID, both its dashed and 32-digit forms.

    Built-in ``spans`` matches either form automatically; custom tables such as
    ``span_search_index`` compare ``trace_id`` as exact text.
    """
    canonical = trace_key(trace_id)
    forms: dict[str, None] = {trace_id: None, canonical: None}
    if len(canonical) == 36 and canonical.count("-") == 4:
        forms[canonical.replace("-", "")] = None
    return tuple(forms)


def _tombstone_search_index(client: TrajectDBHTTP, where: str) -> None:
    """Tombstone matching ``span_search_index`` rows via ReplacingMergeTree.

    Inserting ``is_deleted = 1`` rows with empty texts and a newer ``_version``
    hides them immediately across plain ``SELECT``, ``FINAL``, and text-index
    (``ILIKE``) reads without acquiring the table-wide ``DELETE`` rewrite lock.
    """
    after: tuple[str, str, str] | None = None
    while True:
        cursor = ""
        if after is not None:
            ap, at, aspan = map(_sql_literal, after)
            cursor = (
                f" AND (project_id > {ap}"
                f" OR (project_id = {ap} AND trace_id > {at})"
                f" OR (project_id = {ap} AND trace_id = {at} AND span_id > {aspan}))"
            )
        body = client.execute(
            "SELECT project_id, trace_id, span_id, _version"
            " FROM span_search_index"
            f" WHERE ({where}) AND is_deleted = 0{cursor}"
            " ORDER BY project_id, trace_id, span_id"
            f" LIMIT {_INDEX_PAGE}"
            " FORMAT JSONEachRow"
        )
        rows = [json.loads(line) for line in body.splitlines() if line.strip()]
        if not rows:
            return
        now = time.time_ns()
        versions: dict[tuple[str, str, str], int] = {}
        for row in rows:
            key = (str(row["project_id"]), str(row["trace_id"]), str(row["span_id"]))
            candidate = min(max(int(row.get("_version") or 0) + 1, now), _MAX_UINT64)
            if candidate > versions.get(key, 0):
                versions[key] = candidate
        tombstones = [
            json.dumps(
                {
                    "project_id": project_id,
                    "trace_id": trace_id,
                    "span_id": span_id,
                    "start_ns": 0,
                    "parent_span_id": "",
                    "is_root": 0,
                    "tags_text": "",
                    "input_text": "",
                    "output_text": "",
                    "_version": version,
                    "is_deleted": 1,
                },
                ensure_ascii=False,
            )
            for (project_id, trace_id, span_id), version in versions.items()
        ]
        for start in range(0, len(tombstones), _INDEX_INSERT_BATCH):
            payload = "\n".join(tombstones[start : start + _INDEX_INSERT_BATCH])
            client.execute(
                f"INSERT INTO span_search_index FORMAT JSONEachRow\n{payload}"
            )
        if len(rows) < _INDEX_PAGE:
            return
        last = rows[-1]
        after = (str(last["project_id"]), str(last["trace_id"]), str(last["span_id"]))


def _held_elsewhere(client: TrajectDBHTTP, project_id: str, trace_id: str) -> bool:
    """Whether another project has spans or scores under this trace id. The
    server matches the dashed, the 32-digit and the upper-case form alike."""
    other = (
        f"trace_id = {_sql_literal(trace_id)} "
        f"AND project_id NOT IN ('', {_sql_literal(project_id)})"
    )
    return any(_count(client, table, other) for table in ("spans", "scores"))


def _erase_trace(client: TrajectDBHTTP, project_id: str, trace_id: str) -> None:
    own = (
        f"project_id = {_sql_literal(project_id)} "
        f"AND trace_id = {_sql_literal(trace_id)}"
    )
    if _held_elsewhere(client, project_id, trace_id):
        # TrajectDB 1.14.2 cannot delete ``scores`` of one project: they stay.
        client.execute(f"DELETE FROM spans WHERE {own}")
    else:
        client.execute(f"PURGE TRACE {_sql_literal(trace_id)}")
    if _count(client, "spans", own):
        raise SpansStillLive("spans of an erased trace are still live")
    if _table_exists(client, "span_search_index"):
        forms = ", ".join(_sql_literal(form) for form in _trace_forms(trace_id))
        own_index = f"project_id = {_sql_literal(project_id)} AND trace_id IN ({forms})"
        _tombstone_search_index(client, own_index)
        if _count(client, "span_search_index", own_index):
            raise SpansStillLive("span_search_index rows of an erased trace are still live")


def _checked(item: RetentionItem) -> RetentionItem:
    """``item`` with both ids as the writers store them. The collector looks a
    late span up in ``deleted_traces`` by the text of its project and trace id,
    so a tombstone in another form would let the span bring the trace back."""
    project_id, trace_id = trace_key(item.project_id), trace_key(item.trace_id)
    if not project_id:
        raise ValueError("project_id is required")
    # An all-zero id is the one every malformed trace shares.
    if not trace_id.strip("0-"):
        raise ValueError("trace_id must be non-zero")
    return replace(item, project_id=project_id, trace_id=trace_id)


def purge_trace(client: TrajectDBHTTP, project_id: str, trace_id: str, *, reason: str = "retention", source: str = "retention_runner") -> None:
    """Record one trace of the project in ``deleted_traces``, then erase it.

    Raises when a statement fails or spans are left. Repeating the call finishes
    what is left. Nothing of another project is touched."""
    run_retention(client, [RetentionItem(project_id, trace_id, reason=reason, source=source)], dry_run=False, cleanup_tables=())


def append_tombstones(client: TrajectDBHTTP, items: Sequence[RetentionItem]) -> int:
    if not items:
        return 0
    values = []
    for item in map(_checked, items):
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
    """Compact ReplacingMergeTree tables without dropping delete tombstones.

    ``CLEANUP`` would strip tombstones (`is_deleted = 1`) as well, letting an
    in-flight retry of an older write resurrect deleted vectors, tags or cache
    entries. Plain ``OPTIMIZE TABLE ... FINAL`` keeps one latest row per key
    (tombstones included) while reclaiming superseded versions safely.
    """
    optimized: list[str] = []
    for table in tables:
        if not table.replace("_", "").isalnum() or not table[0].isalpha():
            raise ValueError(f"invalid cleanup table {table!r}")
        client.execute(f"OPTIMIZE TABLE {table} FINAL")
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
    # Refused before anything is written, and the tombstones go first: a late
    # span must not bring back a trace whose erasure was interrupted.
    items = [_checked(item) for item in items]
    tombstones = append_tombstones(client, items)
    for item in items:
        _erase_trace(client, item.project_id, item.trace_id)
    optimized = optimize_cleanup(client, cleanup_tables) if items else ()
    return RetentionResult(len(items), len(items), tombstones, optimized, False)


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

"""Scheduled TrajectDB compaction of the vector tables and the attribute catalog.

``OPTIMIZE ... FINAL`` keeps the newest version of each key, the delete row of a
deleted one included. ``CLEANUP`` would drop the delete rows too, and an older write
that arrives after that (a slow insert, a retry) makes the deleted vector visible
again. Nothing says when the last such write is over, and TrajectDB does not show a
delete row to a read, so its age is unknown as well. The delete rows therefore stay.
They hold no text and no vector (``tdb_vector.TrajectDBVectorDB._tombstones``).
"""
from __future__ import annotations

import time
import uuid
from collections.abc import Iterable

import structlog

from tfc.temporal import temporal_activity

logger = structlog.get_logger(__name__)

VECTOR_TABLES: tuple[str, ...] = (
    "feedbacks", "ground_truths", "dataset_embeddings", "syn",
    "cluster_centroids", "trace_input_embeddings", "error_embeddings",
    "f6_grouping_features", "f6_grouping_buckets", "agentcc_semantic_cache",
)
# The collector writes a key or a value again whenever it sees it (schema file 003).
CATALOG_TABLES: tuple[str, ...] = (
    "fi_observed_attribute_keys", "fi_observed_attribute_values",
)
COMPACTED_TABLES: tuple[str, ...] = VECTOR_TABLES + CATALOG_TABLES


class VectorTableOptimizeError(RuntimeError):
    """At least one table was not compacted. The others were."""


def optimize_vector_tables(*, tables: Iterable[str] = COMPACTED_TABLES, client=None) -> dict[str, object]:
    """Compact each table once and continue after failures; the result names them."""
    if client is None:
        from tracer.services.trajectdb.client import get_trajectdb_client
        client = get_trajectdb_client("admin")
    results: list[dict[str, object]] = []
    for table in tables:
        started = time.monotonic()
        try:
            if not table.replace("_", "").isalnum():
                raise ValueError(f"unsafe table name {table!r}")
            client.command(f"OPTIMIZE TABLE {table} FINAL", timeout_seconds=300, idempotency_key=f"vector-optimize-{table}-{uuid.uuid4().hex}")
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000, 2)
            logger.exception("trajectdb_vector_table_optimize_failed", table=table, elapsed_ms=elapsed_ms, error=str(exc))
            results.append({"table": table, "ok": False, "elapsed_ms": elapsed_ms, "error": str(exc)})
            continue
        elapsed_ms = round((time.monotonic() - started) * 1000, 2)
        logger.info("trajectdb_vector_table_optimized", table=table, elapsed_ms=elapsed_ms)
        results.append({"table": table, "ok": True, "elapsed_ms": elapsed_ms})
    return {"tables": results, "succeeded": sum(bool(item["ok"]) for item in results), "failed": sum(not bool(item["ok"]) for item in results)}


@temporal_activity(time_limit=3600, queue="tasks_l", max_retries=3, retry_delay=60)
def optimize_vector_tables_task() -> dict[str, object]:
    """Periodic maintenance activity for all ``COMPACTED_TABLES``.

    Fails when a table did, after every table had its turn: a returned result
    would show as a success."""
    result = optimize_vector_tables()
    if result["failed"]:
        names = [str(item["table"]) for item in result["tables"] if not item["ok"]]  # type: ignore[attr-defined]
        raise VectorTableOptimizeError(f"not compacted: {', '.join(names)}")
    return result

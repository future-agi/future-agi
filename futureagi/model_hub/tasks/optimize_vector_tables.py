"""Scheduled TrajectDB vector-table compaction."""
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


def optimize_vector_tables(*, tables: Iterable[str] = VECTOR_TABLES, client=None) -> dict[str, object]:
    """Run one cleanup compaction per table and continue after failures."""
    if client is None:
        from tracer.services.trajectdb.client import get_trajectdb_client
        client = get_trajectdb_client("admin")
    results: list[dict[str, object]] = []
    for table in tables:
        started = time.monotonic()
        try:
            if not table.replace("_", "").isalnum():
                raise ValueError(f"unsafe table name {table!r}")
            client.command(f"OPTIMIZE TABLE {table} FINAL CLEANUP", timeout_seconds=300, idempotency_key=f"vector-cleanup-{table}-{uuid.uuid4().hex}")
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
    """Periodic maintenance activity for all TrajectDB vector tables."""
    return optimize_vector_tables()

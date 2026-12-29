"""Bounded ClickHouse baseline and representative-embedding readers for Error Feed."""

from __future__ import annotations

from agentic_eval.core.database.ch_vector import ClickHouseVectorDB
from tracer.models.trace_error_analysis import ErrorClusterTraces
from tracer.services.clickhouse.clustering_tables import (
    TRACE_INPUTS_TABLE,
    ensure_trace_inputs_table,
)

_TRACE_ID_BATCH = 1000
_EMBEDDING_PROBE_CHUNKS = 2
_EXCLUDE_OVERFETCH_CAP = 2000


def find_success_trace_baseline(
    query_embedding: list[float],
    project_id: str,
    k: int = 120,
    exclude_trace_ids: list[str] | None = None,
) -> list[tuple[str, float]]:
    """Return up to ``k`` nearest passing traces, excluding ``exclude_trace_ids``.

    Avoids inlining large ``NOT IN (...)`` lists into ClickHouse SQL by
    overfetching up to ``_EXCLUDE_OVERFETCH_CAP`` extra deduplicated rows and
    filtering excluded trace IDs in Python.
    """
    db = ClickHouseVectorDB()
    try:
        ensure_trace_inputs_table(db)
        vector_str = "[" + ",".join(map(str, query_embedding)) + "]"
        excluded = {str(tid) for tid in (exclude_trace_ids or ()) if tid}
        k_int = int(k)
        limit = k_int + min(len(excluded), _EXCLUDE_OVERFETCH_CAP)

        rows = db.execute_read(
            f"""
            SELECT
                trace_id,
                cosineDistance(embedding, {vector_str}) AS distance
            FROM {TRACE_INPUTS_TABLE}
            WHERE project_id = %(project_id)s
            AND has_issues = false
            ORDER BY distance ASC
            LIMIT 1 BY trace_id
            LIMIT {limit}
            """,  # noqa: S608
            {"project_id": project_id},
            max_result_rows=max(1, limit),
        )
        return [(str(tid), dist) for tid, dist in rows if str(tid) not in excluded][
            :k_int
        ]
    finally:
        db.close()


def find_nearest_success_trace(
    query_embedding: list[float],
    project_id: str,
    exclude_trace_ids: list[str] | None = None,
) -> tuple[str, float] | None:
    """Return the single nearest passing trace (``has_issues=False``) or None."""
    rows = find_success_trace_baseline(
        query_embedding, project_id, k=1, exclude_trace_ids=exclude_trace_ids
    )
    return rows[0] if rows else None


def get_cluster_trace_embeddings(
    cluster_id: str,
    project_id: str,
) -> tuple[str, list[float]] | None:
    """Return ``(trace_id, embedding)`` for the earliest embedded cluster member.

    Deduplicates cluster members in oldest-first order, caps candidates to
    ``_EMBEDDING_PROBE_CHUNKS * _TRACE_ID_BATCH``, and probes ClickHouse in
    bounded ``LIMIT 1`` chunks so large clusters never build oversized IN lists.
    """
    candidates: list[str] = []
    seen: set[str] = set()
    max_candidates = _EMBEDDING_PROBE_CHUNKS * _TRACE_ID_BATCH
    for tid in (
        ErrorClusterTraces.objects.filter(
            cluster__cluster_id=cluster_id,
            cluster__project_id=project_id,
        )
        .order_by("created_at", "id")
        .values_list("trace_id", flat=True)
    ):
        if not tid:
            continue
        trace_str = str(tid)
        if trace_str in seen:
            continue
        seen.add(trace_str)
        candidates.append(trace_str)
        if len(candidates) >= max_candidates:
            break

    if not candidates:
        return None

    db = ClickHouseVectorDB()
    try:
        ensure_trace_inputs_table(db)
        for offset in range(0, len(candidates), _TRACE_ID_BATCH):
            chunk = candidates[offset : offset + _TRACE_ID_BATCH]
            rows = db.execute_read(
                f"""
                SELECT trace_id, embedding
                FROM {TRACE_INPUTS_TABLE}
                WHERE trace_id IN %(trace_ids)s
                AND project_id = %(project_id)s
                LIMIT 1
                """,  # noqa: S608
                {"trace_ids": tuple(chunk), "project_id": project_id},
                max_result_rows=1,
            )
            if rows:
                return str(rows[0][0]), list(rows[0][1])
        return None
    finally:
        db.close()

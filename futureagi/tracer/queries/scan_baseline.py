"""Bounded TrajectDB baseline and representative-embedding readers for Error Feed."""

from __future__ import annotations

from tracer.models.trace_error_analysis import ErrorClusterTraces
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.clustering_tables import (
    TRACE_INPUTS_TABLE,
    ensure_trace_inputs_table,
    read_rows,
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

    Avoids sending large ``NOT IN (...)`` lists to TrajectDB by overfetching up
    to ``_EXCLUDE_OVERFETCH_CAP`` extra rows and filtering excluded trace IDs
    in Python. The table keeps one row per trace, so no trace comes back twice.
    """
    excluded = {str(tid) for tid in (exclude_trace_ids or ()) if tid}
    k_int = int(k)
    limit = k_int + min(len(excluded), _EXCLUDE_OVERFETCH_CAP)
    client = get_trajectdb_client()
    ensure_trace_inputs_table(client)
    rows = read_rows(
        client,
        f"""
        SELECT
            trace_id,
            cosineDistance(embedding, {{embedding:Array(Float32)}}) AS distance
        FROM {TRACE_INPUTS_TABLE}
        WHERE project_id = {{project_id:String}}
        AND has_issues = 0
        AND is_deleted = 0
        AND embedding IS NOT NULL
        ORDER BY distance ASC NULLS LAST, trace_id ASC
        LIMIT {{limit:UInt32}}
        """,  # noqa: S608
        {"embedding": query_embedding, "project_id": project_id, "limit": limit},
    )
    return [
        (str(tid), dist)
        for tid, dist in rows
        if dist is not None and str(tid) not in excluded
    ][:k_int]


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
    ``_EMBEDDING_PROBE_CHUNKS * _TRACE_ID_BATCH``, and probes TrajectDB in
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

    client = get_trajectdb_client()
    ensure_trace_inputs_table(client)
    for offset in range(0, len(candidates), _TRACE_ID_BATCH):
        rows = read_rows(
            client,
            f"""
            SELECT trace_id, embedding
            FROM {TRACE_INPUTS_TABLE}
            WHERE project_id = {{project_id:String}}
            AND trace_id IN {{trace_ids:Array(String)}}
            AND is_deleted = 0
            AND embedding IS NOT NULL
            LIMIT 1
            """,  # noqa: S608
            {
                "project_id": project_id,
                "trace_ids": candidates[offset : offset + _TRACE_ID_BATCH],
            },
        )
        if rows:
            return str(rows[0][0]), list(rows[0][1])
    return None

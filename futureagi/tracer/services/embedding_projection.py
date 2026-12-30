"""Embedding projector: a 2-D view of a project's trace input embeddings.

The scanner/Insights clustering pipeline already embeds each trace's root
input and stores it in TrajectDB (``trace_input_embeddings``, written by
``scan_clustering.store_trace_input_embeddings``). This module reads a bounded,
hash-ordered sample of those vectors for one project and window, projects
them to two dimensions with PCA, and caches the coordinates per project and
window. Only trace ids, 2-D coordinates and colouring keys leave the server;
the raw vectors never do.

UMAP is not a dependency of this app, so PCA is the only projection.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import cast

import numpy as np
import structlog
from django.core.cache import cache
from django.db.models import Avg
from django.utils.dateparse import parse_datetime

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.clustering_tables import (
    TRACE_INPUTS_TABLE,
    ensure_trace_inputs_table,
)

logger = structlog.get_logger(__name__)

MAX_SAMPLE = 5000
SAMPLE_SEED = 0
CACHE_TTL_SECONDS = 6 * 3600
PENDING_TTL_SECONDS = 15 * 60
FAILED_TTL_SECONDS = 10 * 60
MAX_IN_FLIGHT_PER_PROJECT = 3
METHOD = "pca"


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def project_2d(vectors) -> np.ndarray:
    """PCA to two dimensions; deterministic for the same input.

    Runs in float32 and takes the top two components from the smaller of the
    d x d covariance and the n x n Gram matrix, so wide vectors never need a
    full SVD. Each axis's sign is fixed so its largest-magnitude coordinate is
    positive and coordinates are scaled to [-1, 1].
    """
    X = np.asarray(vectors, dtype=np.float32)
    n = X.shape[0] if X.ndim else 0
    if n == 0:
        return np.zeros((0, 2), dtype=np.float32)
    X = X.reshape(n, -1)
    if n == 1:
        return np.zeros((1, 2), dtype=np.float32)
    Xc = X - X.mean(axis=0)
    if Xc.shape[1] <= n:
        _, vecs = np.linalg.eigh(Xc.T @ Xc)
        coords = Xc @ vecs[:, ::-1][:, :2]
    else:
        vals, vecs = np.linalg.eigh(Xc @ Xc.T)
        top = np.clip(vals[::-1][:2], 0, None)
        coords = vecs[:, ::-1][:, :2] * np.sqrt(top)
    coords = np.asarray(coords, dtype=np.float32)
    if coords.shape[1] < 2:
        coords = np.hstack([coords, np.zeros((n, 2 - coords.shape[1]), np.float32)])
    for axis in range(2):
        col = coords[:, axis]
        if col[np.argmax(np.abs(col))] < 0:
            coords[:, axis] = -col
    scale = np.abs(coords).max()
    if scale > 0:
        coords = coords / scale
    return cast(np.ndarray, coords.astype(np.float32, copy=False))


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def fetch_embedding_sample(
    project_id: str, start: datetime, end: datetime, limit: int = MAX_SAMPLE
) -> list[tuple[str, np.ndarray, bool]]:
    """Up to ``MAX_SAMPLE`` (trace_id, float32 embedding, has_issues) rows for
    one project, embedded within [start, end]. The ids are picked first (a hash
    order keeps the sample the same on every run), then only those vectors are
    read, so the embedding column is never scanned for the whole project."""
    limit = max(1, min(int(limit), MAX_SAMPLE))
    client = get_trajectdb_client()
    ensure_trace_inputs_table(client)
    # A background task runs this, so it has the client's own time limit.
    rows = client.query(
        f"""
        SELECT trace_id, embedding, has_issues
        FROM {TRACE_INPUTS_TABLE}
        WHERE project_id = {{project_id:String}}
        AND is_deleted = 0
        AND embedding IS NOT NULL
        AND trace_id IN (
            SELECT trace_id
            FROM {TRACE_INPUTS_TABLE}
            WHERE project_id = {{project_id:String}}
            AND created_at >= {{start:DateTime64(6)}}
            AND created_at <= {{end:DateTime64(6)}}
            AND is_deleted = 0
            AND embedding IS NOT NULL
            ORDER BY sipHash64(concat(trace_id, {{seed:String}})), trace_id
            LIMIT {{limit:UInt32}}
        )
        ORDER BY sipHash64(concat(trace_id, {{seed:String}})), trace_id
        LIMIT {{limit:UInt32}}
        """,
        {
            "project_id": project_id,
            "start": start,
            "end": end,
            "seed": str(SAMPLE_SEED),
            "limit": limit,
        },
    ).rows
    return [
        (str(tid), np.asarray(emb, dtype=np.float32), bool(issues))
        for tid, emb, issues in rows
    ]


def _cluster_ids(project_id: str, trace_ids: list[str]) -> dict[str, str]:
    from tracer.models.trace_error_analysis import ErrorClusterTraces

    out: dict[str, str] = {}
    rows = (
        ErrorClusterTraces.objects.filter(
            cluster__project_id=project_id, trace_id__in=trace_ids
        )
        .order_by("cluster__cluster_id")
        .values_list("trace_id", "cluster__cluster_id")
    )
    for trace_id, cluster_id in rows:
        out.setdefault(str(trace_id), cluster_id)
    return out


def _eval_scores(project_id: str, trace_ids: list[str]) -> dict[str, float]:
    """Mean float eval score per trace. A late span's eval, or a late-input
    skip, is not assessed: it is left out of the mean, so a trace with only
    such evals has no score (never a zero)."""
    from tracer.models.observation_span import EvalLogger
    from tracer.services.eval_quality import pg_scored_q

    rows = (
        EvalLogger.objects.filter(
            trace__project_id=project_id,
            trace_id__in=trace_ids,
            output_float__isnull=False,
            error=False,
        )
        .filter(pg_scored_q("observation_span__"))
        .values("trace_id")
        .annotate(score=Avg("output_float"))
    )
    return {str(r["trace_id"]): float(r["score"]) for r in rows}


def _valid_uuids(ids: list[str]) -> list[str]:
    out = []
    for value in ids:
        try:
            out.append(str(uuid.UUID(str(value))))
        except ValueError:
            continue
    return out


def _modal_dimension(rows: list) -> list:
    """Keep the rows whose vectors have the most common length (an embedder
    change leaves mixed dimensions, which cannot share one projection)."""
    if not rows:
        return rows
    counts: dict[int, int] = {}
    for row in rows:
        counts[len(row[1])] = counts.get(len(row[1]), 0) + 1
    modal = max(counts, key=lambda d: (counts[d], d))
    return [row for row in rows if len(row[1]) == modal]


def compute_projection(project_id: str, start: datetime, end: datetime) -> dict:
    sample = fetch_embedding_sample(project_id, start, end)[:MAX_SAMPLE]
    rows = _modal_dimension(sample)
    trace_ids = [r[0] for r in rows]
    coords = project_2d([r[1] for r in rows])
    lookup_ids = _valid_uuids(trace_ids)
    clusters = _cluster_ids(project_id, lookup_ids) if lookup_ids else {}
    scores = _eval_scores(project_id, lookup_ids) if lookup_ids else {}
    points = [
        {
            "trace_id": trace_id,
            "x": round(float(x), 5),
            "y": round(float(y), 5),
            "cluster_id": clusters.get(trace_id),
            "has_issues": has_issues,
            "eval_score": scores.get(trace_id),
        }
        for (trace_id, _, has_issues), (x, y) in zip(rows, coords, strict=True)
    ]
    return {
        "method": METHOD,
        "sample_size": len(points),
        "sample_limit": MAX_SAMPLE,
        "points": points,
    }


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def _version_key(project_id: str) -> str:
    return f"embedding-projection:version:{project_id}"


def _project_version(project_id: str) -> str:
    key = _version_key(project_id)
    version = cache.get(key)
    if version is None:
        candidate = uuid.uuid4().hex
        cache.add(key, candidate, None)
        version = cache.get(key) or candidate
    return str(version)


def _window_suffix(start: datetime, end: datetime) -> str:
    return f"{start.isoformat()}:{end.isoformat()}"


def _cache_key(project_id: str, start: datetime, end: datetime) -> str:
    version = _project_version(project_id)
    return f"embedding-projection:{project_id}:{version}:{_window_suffix(start, end)}"


def _last_key(project_id: str, start: datetime, end: datetime) -> str:
    # Not versioned: the last ready result, served stale while a rebuild runs.
    return f"embedding-projection:last:{project_id}:{_window_suffix(start, end)}"


def _failed_key(project_id: str, start: datetime, end: datetime) -> str:
    # Not versioned either, so new scan batches do not defeat the cool-off.
    return f"embedding-projection:failed:{project_id}:{_window_suffix(start, end)}"


def _inflight_key(project_id: str) -> str:
    return f"embedding-projection:inflight:{project_id}"


def invalidate_projection(project_id: str) -> None:
    """New embeddings for the project: every cached window is stale."""
    cache.set(_version_key(str(project_id)), uuid.uuid4().hex, None)


def get_cached_projection(
    project_id: str, start: datetime, end: datetime
) -> dict | None:
    start, end = round_window(start, end)
    cached = cache.get(_cache_key(project_id, start, end))
    return cached if isinstance(cached, dict) else None


def _parse(value) -> datetime:
    if isinstance(value, datetime):
        return value
    parsed = parse_datetime(value)
    if parsed is None:
        raise ValueError(f"Invalid projection timestamp: {value!r}")
    return parsed


def round_window(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """Widen a window to whole hours (start down, end up), so a client cannot
    mint a new cache key and job per second."""
    start = start.replace(minute=0, second=0, microsecond=0)
    if (end.minute, end.second, end.microsecond) != (0, 0, 0):
        end = end.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return start, end


def _release_slot(project_id: str) -> None:
    try:
        if (cache.get(_inflight_key(project_id)) or 0) > 0:
            cache.decr(_inflight_key(project_id))
    except Exception:  # noqa: BLE001 - best-effort cache slot cleanup in finally; never mask build error
        logger.warning("embedding_projection_slot_release_failed")


def build_projection(project_id: str, start: str, end: str) -> dict:
    """Compute and cache one window (the background task's body). A failed
    build is remembered for ``FAILED_TTL_SECONDS`` so it is not re-queued."""
    start_dt, end_dt = round_window(_parse(start), _parse(end))
    key = _cache_key(project_id, start_dt, end_dt)
    try:
        result = compute_projection(project_id, start_dt, end_dt)
        cache.set(key, result, CACHE_TTL_SECONDS)
        cache.set(_last_key(project_id, start_dt, end_dt), result, CACHE_TTL_SECONDS)
        cache.delete(_failed_key(project_id, start_dt, end_dt))
        return result
    except Exception:
        cache.set(_failed_key(project_id, start_dt, end_dt), 1, FAILED_TTL_SECONDS)
        logger.exception("embedding_projection_build_failed", project_id=project_id)
        raise
    finally:
        cache.delete(f"{key}:pending")
        _release_slot(project_id)


def _enqueue(project_id: str, start: datetime, end: datetime) -> None:
    from tracer.tasks.embedding_projection import compute_embedding_projection

    compute_embedding_projection.delay(project_id, start.isoformat(), end.isoformat())


def _empty(status: str) -> dict:
    return {
        "status": status,
        "stale": False,
        "method": METHOD,
        "sample_size": 0,
        "sample_limit": MAX_SAMPLE,
        "points": [],
    }


def _queue_build(project_id: str, key: str, start: datetime, end: datetime) -> str:
    """Queue one build unless it is already queued or the project is at its
    in-flight cap. Returns ``queued`` (a build is queued or already running)
    or ``busy`` (the cap refused it, so no build exists for this window)."""
    if not cache.add(f"{key}:pending", 1, PENDING_TTL_SECONDS):
        return "queued"
    inflight = _inflight_key(project_id)
    cache.add(inflight, 0, PENDING_TTL_SECONDS)
    try:
        try:
            count = cache.incr(inflight)
        except ValueError:
            # The counter expired between add and incr: this build is its first.
            cache.set(inflight, 1, PENDING_TTL_SECONDS)
            count = 1
        if count > MAX_IN_FLIGHT_PER_PROJECT:
            _release_slot(project_id)
            cache.delete(f"{key}:pending")
            return "busy"
        _enqueue(project_id, start, end)
        return "queued"
    except Exception:
        _release_slot(project_id)
        cache.delete(f"{key}:pending")
        logger.exception("embedding_projection_enqueue_failed")
        raise


def request_projection(project_id: str, start: datetime, end: datetime) -> dict:
    """The cached projection; the last one marked ``stale`` while a rebuild
    runs (and only then, so a client never waits on a rebuild that is not
    running); ``failed`` during a cool-off; ``busy`` when the project is at its
    in-flight cap; else ``pending`` after queueing one build."""
    start, end = round_window(start, end)
    key = _cache_key(project_id, start, end)
    cached = cache.get(key)
    if cached is not None:
        return {"status": "ready", "stale": False, **cached}
    failed = bool(cache.get(_failed_key(project_id, start, end)))
    queued = "failed" if failed else _queue_build(project_id, key, start, end)
    last = cache.get(_last_key(project_id, start, end))
    if last is not None:
        return {"status": "ready", **last, "stale": queued == "queued"}
    return _empty({"failed": "failed", "busy": "busy"}.get(queued, "pending"))

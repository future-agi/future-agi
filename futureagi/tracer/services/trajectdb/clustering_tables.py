"""TrajectDB tables of the Error Feed clustering, baseline and grouping stores.

The column lists equal those in ``schema/005_vector_tables.sql``, which the
schema applier runs at install; ``test_clustering_grouping_live.py`` fails when
the two drift apart. The ``ensure_*`` functions cover a server the applier has
not reached yet.

``cluster_centroids``, ``trace_input_embeddings`` and ``error_embeddings`` are
append-only. A change is a new row with a higher ``_version`` under the same
sorting key, and a delete is such a row with ``is_deleted = 1`` and a NULL
vector. TrajectDB collapses the versions of a key on every read, before the
filters, so a SELECT never sees an old version.

What the writers here take care of, because TrajectDB does not raise for it:

* Timestamps are always written. A ``DEFAULT now64(6)`` is stored in another
  form than a timestamp that is sent.
* ``has_issues`` and ``clustered`` are ``UInt8``: compare them with 0 and 1.
  ``has_issues = false`` matches no row.
* ``cosineDistance`` is NULL for a zero vector or another dimension, and where
  NULL sorts depends on the shape of the query. Readers order by distance with
  ``NULLS LAST`` and must not compare a NULL distance.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4
from weakref import WeakKeyDictionary

from tracer.services.trajectdb.client import TrajectDbClient

CENTROIDS_TABLE = "cluster_centroids"
TRACE_INPUTS_TABLE = "trace_input_embeddings"
ERROR_EMBEDDINGS_TABLE = "error_embeddings"
GROUPING_FEATURES_TABLE = "f6_grouping_features"
GROUPING_BUCKETS_TABLE = "f6_grouping_buckets"

# Wall limit of one vector read. Feed pages wait for some of them.
VECTOR_READ_TIMEOUT_SECONDS = 9.5

_CLEANUP = "SETTINGS allow_experimental_replacing_merge_with_cleanup = 1"

CLUSTERING_DDL: dict[str, str] = {
    CENTROIDS_TABLE: f"""CREATE TABLE IF NOT EXISTS {CENTROIDS_TABLE} (
    organization_id String DEFAULT '',
    project_id String,
    cluster_id String,
    family String DEFAULT '',
    centroid Nullable(Vector(384)),
    member_count UInt32 DEFAULT 0,
    last_updated DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    _version Int64 DEFAULT 0,
    is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, cluster_id)
{_CLEANUP}""",
    TRACE_INPUTS_TABLE: f"""CREATE TABLE IF NOT EXISTS {TRACE_INPUTS_TABLE} (
    organization_id String DEFAULT '',
    project_id String,
    trace_id String,
    embedding Nullable(Vector(384)),
    has_issues UInt8 DEFAULT 0,
    created_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    _version Int64 DEFAULT 0,
    is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, trace_id)
TTL created_at + INTERVAL 90 DAY DELETE
{_CLEANUP}""",
    ERROR_EMBEDDINGS_TABLE: f"""CREATE TABLE IF NOT EXISTS {ERROR_EMBEDDINGS_TABLE} (
    organization_id String DEFAULT '',
    project_id String,
    error_detail_pk String,
    id String,
    error_id String DEFAULT '',
    trace_id String DEFAULT '',
    category String DEFAULT 'Uncategorized',
    family String DEFAULT 'Uncategorized',
    clustered UInt8 DEFAULT 0,
    vector Nullable(Vector(384)),
    embedded_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    metadata_json String DEFAULT '{{}}',
    _version Int64 DEFAULT 0,
    is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, error_detail_pk)
{_CLEANUP}""",
}

# A grouping feature is never changed or deleted: its digest covers the whole
# record, so a second row under one sorting key is the same record again.
GROUPING_DDL: dict[str, str] = {
    GROUPING_FEATURES_TABLE: f"""CREATE TABLE IF NOT EXISTS {GROUPING_FEATURES_TABLE} (
    organization_id String,
    project_id String,
    occurrence_id String,
    view String,
    source_digest String,
    text_digest String,
    feature_digest String,
    model String,
    model_revision Nullable(String),
    serving_release String,
    dimension UInt16 DEFAULT 0,
    vector Array(Float64),
    stored_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
) ENGINE = ReplacingMergeTree(stored_at)
ORDER BY (organization_id, project_id, occurrence_id, view, source_digest, feature_digest)
{_CLEANUP}""",
    GROUPING_BUCKETS_TABLE: f"""CREATE TABLE IF NOT EXISTS {GROUPING_BUCKETS_TABLE} (
    organization_id String,
    project_id String,
    bucket_key String,
    occurrence_id String,
    view String,
    source_digest String,
    feature_digest String,
    stored_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
) ENGINE = ReplacingMergeTree(stored_at)
ORDER BY (organization_id, project_id, bucket_key, occurrence_id, view, source_digest, feature_digest)
{_CLEANUP}""",
}


# -- versions ----------------------------------------------------------------

_version_lock = threading.Lock()
_last_version = 0


def next_version(after: int = 0) -> int:
    """A ``_version`` above ``after`` and above every earlier one here.

    Pass the version of the row that is being replaced: another host with a
    faster clock may have written it.
    """
    global _last_version
    with _version_lock:
        _last_version = max(time.time_ns(), _last_version + 1, after + 1)
        return _last_version


# -- DDL ---------------------------------------------------------------------

# Every CREATE TABLE is an audited write on the server, also when the table
# exists, so each client sends it once.
_ensured: WeakKeyDictionary[Any, set[str]] = WeakKeyDictionary()


def _ensure(client: TrajectDbClient, table: str) -> None:
    done = _ensured.setdefault(client, set())
    if table not in done:
        client.command(CLUSTERING_DDL[table])
        done.add(table)


def ensure_centroid_table(client: TrajectDbClient) -> None:
    """Create ``cluster_centroids`` (scanner, error and eval clustering)."""
    _ensure(client, CENTROIDS_TABLE)


def ensure_trace_inputs_table(client: TrajectDbClient) -> None:
    """Create ``trace_input_embeddings`` (passing-trace search, projection)."""
    _ensure(client, TRACE_INPUTS_TABLE)


def ensure_error_embeddings_table(client: TrajectDbClient) -> None:
    """Create ``error_embeddings`` (embeddings of analysed trace errors)."""
    _ensure(client, ERROR_EMBEDDINGS_TABLE)


# -- reads -------------------------------------------------------------------


def read_rows(
    client: TrajectDbClient, sql: str, params: Mapping[str, Any]
) -> list[tuple[Any, ...]]:
    """Rows of one vector read, within ``VECTOR_READ_TIMEOUT_SECONDS``."""
    return client.query(sql, params, timeout_seconds=VECTOR_READ_TIMEOUT_SECONDS).rows


# -- writes ------------------------------------------------------------------


def write_centroid(
    client: TrajectDbClient,
    *,
    project_id: Any,
    cluster_id: str,
    family: str,
    centroid: Sequence[float],
    member_count: int,
    after_version: int = 0,
) -> None:
    """Store the current centroid of a cluster."""
    client.insert_rows(
        CENTROIDS_TABLE,
        [
            {
                "project_id": str(project_id),
                "cluster_id": cluster_id,
                "family": family,
                "centroid": list(centroid),
                "member_count": member_count,
                "last_updated": datetime.now(UTC),
                "_version": next_version(after_version),
                "is_deleted": 0,
            }
        ],
    )


def tombstone_centroid(
    client: TrajectDbClient, *, project_id: Any, cluster_id: str
) -> None:
    """Delete a cluster's centroid. Without one it changes nothing visible."""
    client.insert_rows(
        CENTROIDS_TABLE,
        [
            {
                "project_id": str(project_id),
                "cluster_id": cluster_id,
                "centroid": None,
                "last_updated": datetime.now(UTC),
                "_version": next_version(),
                "is_deleted": 1,
            }
        ],
    )


def write_trace_inputs(
    client: TrajectDbClient, rows: Sequence[Mapping[str, Any]]
) -> int:
    """Store root-input embeddings, one row per trace.

    Each row has ``project_id``, ``trace_id``, ``embedding`` and
    ``has_issues``. A trace that was stored before is replaced.
    """
    now = datetime.now(UTC)
    return client.insert_rows(
        TRACE_INPUTS_TABLE,
        [
            {
                "project_id": str(row["project_id"]),
                "trace_id": str(row["trace_id"]),
                "embedding": list(row["embedding"]),
                "has_issues": int(bool(row["has_issues"])),
                "created_at": now,
                "_version": next_version(),
                "is_deleted": 0,
            }
            for row in rows
        ],
    )


def write_error_embeddings(
    client: TrajectDbClient,
    *,
    organization_id: Any,
    project_id: Any,
    rows: Sequence[Mapping[str, Any]],
) -> int:
    """Store embeddings that are not in a cluster yet, one row per error.

    Each row has ``error_detail_pk``, ``error_id``, ``trace_id``, ``category``,
    ``family`` and ``vector``. An error that was stored before is replaced.
    """
    now = datetime.now(UTC)
    return client.insert_rows(
        ERROR_EMBEDDINGS_TABLE,
        [
            {
                "organization_id": str(organization_id or ""),
                "project_id": str(project_id),
                "error_detail_pk": str(row["error_detail_pk"]),
                "id": str(uuid4()),
                "error_id": str(row["error_id"] or ""),
                "trace_id": str(row["trace_id"]),
                "category": row["category"],
                "family": row["family"],
                "clustered": 0,
                "vector": list(row["vector"]),
                "embedded_at": now,
                "metadata_json": json.dumps({"input_type": "text"}),
                "_version": next_version(),
                "is_deleted": 0,
            }
            for row in rows
        ],
    )


__all__ = [
    "CENTROIDS_TABLE",
    "CLUSTERING_DDL",
    "ERROR_EMBEDDINGS_TABLE",
    "GROUPING_BUCKETS_TABLE",
    "GROUPING_DDL",
    "GROUPING_FEATURES_TABLE",
    "TRACE_INPUTS_TABLE",
    "VECTOR_READ_TIMEOUT_SECONDS",
    "ensure_centroid_table",
    "ensure_error_embeddings_table",
    "ensure_trace_inputs_table",
    "next_version",
    "read_rows",
    "tombstone_centroid",
    "write_centroid",
    "write_error_embeddings",
    "write_trace_inputs",
]

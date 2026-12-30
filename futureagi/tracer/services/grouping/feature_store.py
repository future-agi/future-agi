"""Versioned MiniLM vectors and F6 LSH bucket entries in TrajectDB.

DDL is deliberately separate from request handling. Provision these tables in
the operator migration path before enabling feature claims; runtime fails
closed if they are absent. PostgreSQL visibility receipts are written only
after both TrajectDB inserts can be read back.
"""

import math
import re
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from tracer.services.trajectdb.client import TrajectDbClient, get_trajectdb_client
from tracer.services.trajectdb.clustering_tables import GROUPING_DDL
from tracer.services.trajectdb.errors import TrajectDbError

VECTOR_TABLE = "f6_grouping_features"
BUCKET_TABLE = "f6_grouping_buckets"
MAX_FEATURES_PER_REPORT = 200
MAX_BUCKETS_PER_FEATURE = 8
# Pending vectors compared per statement. It bounds the time and the memory of
# one statement; the total cost stays pending x candidates.
PENDING_PER_STATEMENT = 25
# TrajectDB refuses a statement over 16 MiB with this ClickHouse code. Digest
# lists are part of the statement (~67 bytes each).
_STATEMENT_TOO_LARGE_CODE = 456
SOURCE_DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")
HEX_DIGEST = re.compile(r"^[a-f0-9]{64}$")


def nearest_sql(pending_count: int) -> str:
    """Exact cosine top-``limit`` per pending vector in one candidate scan.

    Binds the pending vectors as ``vector_1`` ... ``vector_N`` and their
    occurrences, in that order, as ``pending_ids``. Each candidate row is read
    once and keeps one minimum distance per pending vector, and only a running
    top ``limit`` per pending vector is sorted. Reading the pending vectors in
    a CTE instead and joining it to the candidates copies all of them into
    every candidate row, which grows with the square of the pending count.

    Several features of one occurrence keep the nearest one. Self is scored
    1e308 so it never takes a top-``limit`` slot: ``inf`` is NULL in TrajectDB.
    A pair without a distance is scored -1, which sorts first, so the caller
    sees it and can refuse the result.

    ``ARRAY JOIN a, b`` would be a cross product in TrajectDB, so the two
    arrays are zipped and unfolded one after the other.
    """
    distances = ", ".join(
        f"ifNull(cosineDistance(vector, {{vector_{index}:Array(Float64)}}), -1)"
        for index in range(1, pending_count + 1)
    )
    return f"""WITH candidate_distances AS (
    SELECT occurrence_id, minForEach([{distances}]) AS distances
    FROM {VECTOR_TABLE}
    WHERE organization_id = {{org:String}} AND project_id = {{project:String}}
      AND view = {{view:String}} AND feature_digest IN {{candidates:Array(String)}}
    GROUP BY occurrence_id
), ranked_by_pending AS (
    SELECT groupArraySortedForEach({{limit:UInt32}})(arrayMap(
        (d, p) -> (if(p = occurrence_id, 1e308, d), occurrence_id),
        distances, {{pending_ids:Array(String)}})) AS ranked
    FROM candidate_distances
)
SELECT pair.1 AS pending_id, nearest.2 AS candidate_id, nearest.1 AS distance
FROM ranked_by_pending
ARRAY JOIN arrayZip({{pending_ids:Array(String)}}, ranked) AS pair
ARRAY JOIN pair.2 AS nearest
WHERE candidate_id != pending_id
ORDER BY pending_id, distance, candidate_id"""


def _bucket_key(view: str, item: dict) -> str:
    if (
        set(item) != {"table", "signature"}
        or type(item["table"]) is not int
        or type(item["signature"]) is not int
    ):
        raise ValueError("invalid LSH bucket")
    if not 0 <= item["table"] < 8 or not 0 <= item["signature"] <= 255:
        raise ValueError("invalid LSH bucket")
    return f"{view}:{item['table']}:{item['signature']}"


def _identity(row: dict) -> tuple[str, str, str, str]:
    """What names one stored feature inside its project."""
    return (
        str(uuid.UUID(row["occurrence_id"])),
        row["view"],
        row["source_digest"],
        row["feature_digest"],
    )


def grouping_feature_ddl() -> tuple[str, str]:
    """Operator-provisioned schema; no lazy request-time CREATE TABLE."""
    return GROUPING_DDL[VECTOR_TABLE], GROUPING_DDL[BUCKET_TABLE]


def validate_feature_rows(*, rows: Sequence[dict], occurrence_ids: set[str]) -> None:
    if not 1 <= len(rows) <= MAX_FEATURES_PER_REPORT:
        raise ValueError("feature row count exceeds report bound")
    seen = set()
    for row in rows:
        if set(row) != {
            "occurrence_id",
            "view",
            "source_digest",
            "evidence_revision",
            "text_digest",
            "feature_digest",
            "model",
            "model_revision",
            "serving_release",
            "dimension",
            "vector",
            "index_buckets",
        }:
            raise ValueError("feature row has unknown or missing fields")
        if row["occurrence_id"] not in occurrence_ids or row["view"] not in {
            "semantics",
            "task",
        }:
            raise ValueError("feature row is not a claimed occurrence/view")
        identity = (row["occurrence_id"], row["view"])
        if identity in seen:
            raise ValueError("duplicate feature row")
        seen.add(identity)
        if (
            not SOURCE_DIGEST.fullmatch(row["source_digest"])
            or not SOURCE_DIGEST.fullmatch(row["evidence_revision"])
            or any(
                not HEX_DIGEST.fullmatch(row[key])
                for key in ("text_digest", "feature_digest")
            )
        ):
            raise ValueError("feature digest invalid")
        if row["model"] != "all-MiniLM-L6-v2" or row["model_revision"] is not None:
            raise ValueError("feature model identity is unsupported or fabricated")
        if (
            not isinstance(row["serving_release"], str)
            or not 1 <= len(row["serving_release"]) <= 128
        ):
            raise ValueError("feature serving release must be operator-pinned")
        if (
            row["dimension"] != 384
            or not isinstance(row["vector"], list)
            or len(row["vector"]) != 384
        ):
            raise ValueError("feature vector dimension mismatch")
        if not all(
            type(value) in {int, float} and math.isfinite(value)
            for value in row["vector"]
        ):
            raise ValueError("feature vector is not finite")
        if math.hypot(*row["vector"]) <= 0:
            raise ValueError("feature vector is zero")
        buckets = row["index_buckets"]
        if (
            not isinstance(buckets, list)
            or len(buckets) != MAX_BUCKETS_PER_FEATURE
            or any(not isinstance(item, dict) for item in buckets)
        ):
            raise ValueError("feature LSH bucket set is invalid")
        keys = [_bucket_key(row["view"], item) for item in buckets]
        if len(set(keys)) != 8 or {item["table"] for item in buckets} != set(range(8)):
            raise ValueError("feature LSH tables are incomplete")
    if {item for item, view in seen if view == "semantics"} != occurrence_ids:
        raise ValueError("feature report is incomplete")


class GroupingFeatureStore:
    def __init__(self, client: TrajectDbClient | None = None):
        self.client = client or get_trajectdb_client()

    def write_and_verify(
        self, *, organization_id: uuid.UUID, project_id: uuid.UUID, rows: Sequence[dict]
    ) -> None:
        # Ids are text in TrajectDB, so they are stored in their one canonical
        # form.
        scope = {
            "organization_id": str(organization_id),
            "project_id": str(project_id),
        }
        stored_at = datetime.now(UTC)
        vectors = [
            {
                **scope,
                "occurrence_id": str(uuid.UUID(row["occurrence_id"])),
                "view": row["view"],
                "source_digest": row["source_digest"],
                "text_digest": row["text_digest"],
                "feature_digest": row["feature_digest"],
                "model": row["model"],
                "model_revision": None,
                "serving_release": row["serving_release"],
                "dimension": 384,
                "vector": row["vector"],
                "stored_at": stored_at,
            }
            for row in rows
        ]
        buckets = [
            {
                **scope,
                "bucket_key": _bucket_key(row["view"], bucket),
                "occurrence_id": str(uuid.UUID(row["occurrence_id"])),
                "view": row["view"],
                "source_digest": row["source_digest"],
                "feature_digest": row["feature_digest"],
                "stored_at": stored_at,
            }
            for row in rows
            for bucket in row["index_buckets"]
        ]
        self.client.insert_rows(VECTOR_TABLE, vectors)
        self.client.insert_rows(BUCKET_TABLE, buckets)
        # Read-after-write is required; PG must not mark ready after only one
        # of the two writes. The exact source/feature version is part of WHERE.
        identities = {_identity(row) for row in vectors}
        stored_vectors = self._stored_counts(VECTOR_TABLE, scope, identities)
        stored_buckets = self._stored_counts(BUCKET_TABLE, scope, identities)
        if any(
            stored_vectors.get(identity, 0) < 1
            or stored_buckets.get(identity, 0) < MAX_BUCKETS_PER_FEATURE
            for identity in identities
        ):
            raise RuntimeError("grouping feature index is not yet readable")

    def _stored_counts(
        self, table: str, scope: dict[str, str], identities: set[tuple[str, ...]]
    ) -> dict[tuple[str, ...], int]:
        """How many rows ``table`` returns per feature identity."""
        rows = self.client.query(
            f"""SELECT occurrence_id, view, source_digest, feature_digest,
                count() AS stored
            FROM {table}
            WHERE organization_id = {{org:String}} AND project_id = {{project:String}}
              AND (occurrence_id, view, source_digest, feature_digest) IN %(identities)s
            GROUP BY occurrence_id, view, source_digest, feature_digest""",
            {
                "org": scope["organization_id"],
                "project": scope["project_id"],
                "identities": tuple(sorted(identities)),
            },
        ).rows
        return {tuple(row[:4]): row[4] for row in rows}

    def read_vectors(
        self,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        receipts: Sequence[dict],
    ) -> list[dict]:
        if len(receipts) > MAX_FEATURES_PER_REPORT * 4:
            raise ValueError("feature read exceeds bound")
        if not receipts:
            return []
        identities = [_identity(receipt) for receipt in receipts]
        if len(set(identities)) != len(identities):
            raise ValueError("feature read identities are duplicated")
        rows = self.client.query(
            f"""SELECT occurrence_id, view, source_digest, feature_digest, vector,
                dimension, model, model_revision, serving_release
            FROM {VECTOR_TABLE}
            WHERE organization_id = {{org:String}} AND project_id = {{project:String}}
              AND (occurrence_id, view, source_digest, feature_digest) IN %(identities)s
            LIMIT {{limit:UInt32}}""",
            {
                "org": organization_id,
                "project": project_id,
                "identities": tuple(identities),
                "limit": len(identities) + 1,
            },
        ).rows
        if len(rows) != len(identities):
            raise RuntimeError("grouping vector is missing or ambiguous")
        by_identity = {}
        for row in rows:
            key = (row[0], row[1], row[2], row[3])
            vector = row[4]
            if (
                key not in identities
                or key in by_identity
                or row[5] != 384
                or not isinstance(vector, (list, tuple))
                or len(vector) != 384
                or any(
                    type(value) not in (int, float) or not math.isfinite(value)
                    for value in vector
                )
                or math.hypot(*vector) <= 0
            ):
                raise RuntimeError("grouping vector is missing or ambiguous")
            by_identity[key] = row
        if len(by_identity) != len(identities):
            raise RuntimeError("grouping vector is missing or ambiguous")
        return [
            {
                **receipt,
                "vector": list(by_identity[key][4]),
                "dimension": by_identity[key][5],
                "model": by_identity[key][6],
                "model_revision": by_identity[key][7],
                "serving_release": by_identity[key][8],
            }
            for receipt, key in zip(receipts, identities, strict=True)
        ]

    def candidate_occurrences(
        self,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        pending: Sequence[dict],
        candidates: Sequence[dict],
        limit: int,
    ) -> dict[tuple[str, str], list[str]]:
        """Exact cosine top-``limit`` candidates per pending occurrence and view.

        ``pending`` and ``candidates`` are ready feature receipts (``view`` and
        ``feature_digest``). The caller restricts candidates to eligible
        features, so the bound is the requested neighbours, not the index size.
        Each list is nearest first, ties broken by id. A pending feature that
        is not stored fails the call instead of coming back without neighbours.
        """
        if limit < 1:
            raise ValueError("candidate limit must be positive")
        digests = defaultdict(lambda: ([], []))
        for side, rows in ((0, pending), (1, candidates)):
            for row in rows:
                if row["view"] not in {"semantics", "task"} or not HEX_DIGEST.fullmatch(
                    row["feature_digest"]
                ):
                    raise ValueError("invalid candidate feature receipt")
                digests[row["view"]][side].append(row["feature_digest"])
        nearest = defaultdict(list)
        for view, (pending_digests, candidate_digests) in sorted(digests.items()):
            if not pending_digests or not candidate_digests:
                continue
            scope = {"org": organization_id, "project": project_id, "view": view}
            vectors = self._pending_vectors(scope, sorted(set(pending_digests)))
            rows = []
            for start in range(0, len(vectors), PENDING_PER_STATEMENT):
                rows += self._nearest(
                    scope,
                    vectors[start : start + PENDING_PER_STATEMENT],
                    candidate_digests,
                    limit,
                )
            for pending_id, candidate_id, _ in sorted(
                rows, key=lambda row: (row[0], row[2], row[1])
            ):
                nearest[(pending_id, view)].append(candidate_id)
        return dict(nearest)

    def _pending_vectors(
        self, scope: dict[str, Any], digests: list[str]
    ) -> list[tuple[str, list[float]]]:
        """``(occurrence_id, vector)`` of every digest, in the given order."""
        rows = self.client.query(
            f"""SELECT feature_digest, any(occurrence_id) AS pending_occurrence,
                any(vector) AS pending_vector
            FROM {VECTOR_TABLE}
            WHERE organization_id = {{org:String}} AND project_id = {{project:String}}
              AND view = {{view:String}} AND feature_digest IN {{pending:Array(String)}}
            GROUP BY feature_digest""",
            {**scope, "pending": digests},
        ).rows
        stored = {row[0]: (row[1], row[2]) for row in rows}
        if any(digest not in stored for digest in digests):
            raise RuntimeError("pending grouping vector is missing")
        return [stored[digest] for digest in digests]

    def _nearest(
        self,
        scope: dict[str, Any],
        pending: list[tuple[str, list[float]]],
        candidate_digests: list[str],
        limit: int,
    ) -> list[tuple[str, str, float]]:
        """``(pending_id, candidate_id, distance)`` rows of one statement."""
        try:
            rows = self.client.query(
                nearest_sql(len(pending)),
                {
                    **scope,
                    "pending_ids": [occurrence_id for occurrence_id, _ in pending],
                    "candidates": candidate_digests,
                    "limit": limit,
                    **{
                        f"vector_{index}": vector
                        for index, (_, vector) in enumerate(pending, start=1)
                    },
                },
            ).rows
        except TrajectDbError as exc:
            if exc.code == _STATEMENT_TOO_LARGE_CODE:
                raise RuntimeError(
                    "candidate digest list exceeds TrajectDB's statement size limit"
                ) from exc
            raise
        # A cosine distance is between 0 and 2, give or take rounding.
        if any(row[2] is None or not -0.5 < row[2] < 2.5 for row in rows):
            raise RuntimeError("grouping candidate distance is invalid")
        return rows

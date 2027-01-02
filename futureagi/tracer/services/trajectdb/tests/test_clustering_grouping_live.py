"""Clustering, baseline and F6 grouping stores against a real TrajectDB.

Starts a throwaway ``trajectdb serve`` with an API key file, so the ``app``
credential does what the application does and only ``admin`` compacts. The
binary is ``TRAJECTDB_TEST_BINARY``, ``trajectdb`` on ``PATH`` or
``bin/trajectdb`` beside the repository; without one the live tests are
skipped. No PostgreSQL is needed:

    uv run --no-project --with pytest --with urllib3 --with pyjwt \
        --with structlog python -m pytest -c /dev/null --rootdir . \
        --noconftest \
        tracer/services/trajectdb/tests/test_clustering_grouping_live.py

The tests of the query modules import Django models. They run when Django is
set up and are skipped otherwise.
"""

from __future__ import annotations

import hashlib
import math
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from operator import mul
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.services.grouping.feature_store import (
    MAX_BUCKETS_PER_FEATURE,
    GroupingFeatureStore,
    grouping_feature_ddl,
    nearest_sql,
)
from tracer.services.trajectdb import clustering_tables as tables
from tracer.services.trajectdb.apply_schema import split_statements
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbPermissionError

pytestmark = pytest.mark.unit

SCHEMA_FILE = Path(__file__).parents[1] / "schema" / "005_vector_tables.sql"
WORKSPACE = Path(__file__).resolve().parents[6]
PREFERRED_PORT = 14425
KEYS = {"app": "test-app-key-" + "a" * 32, "admin": "test-admin-key-" + "b" * 32}
DIMENSION = 384


# -- server ------------------------------------------------------------------


def _binary() -> str | None:
    beside = WORKSPACE / "bin" / "trajectdb"
    return (
        os.environ.get("TRAJECTDB_TEST_BINARY")
        or shutil.which("trajectdb")
        or (str(beside) if beside.is_file() else None)
    )


def _port() -> int:
    """14425, or a free port when another server has it."""
    for wanted in (PREFERRED_PORT, 0):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", wanted))
            except OSError:
                continue
            return probe.getsockname()[1]
    raise RuntimeError("no free port")


@pytest.fixture(scope="module")
def server() -> Iterator[SimpleNamespace]:
    binary = _binary()
    if binary is None:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    folder = Path(tempfile.mkdtemp(prefix="tdb-v2-test-", dir="/tmp"))  # noqa: S108
    keys = folder / "keys"
    keys.write_text("".join(f"{role}:{key}\n" for role, key in KEYS.items()))
    keys.chmod(0o600)
    port = _port()
    log = (folder / "server.log").open("wb")
    process = subprocess.Popen(
        [
            binary,
            "serve",
            "--data",
            str(folder / "data"),
            "--bind",
            f"127.0.0.1:{port}",
            "--health-bind",
            "127.0.0.1:0",
            "--api-keys-file",
            str(keys),
        ],
        env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
        stdout=log,
        stderr=subprocess.STDOUT,
    )

    def connect(role: str) -> TrajectDbClient:
        return TrajectDbClient(
            f"http://127.0.0.1:{port}",
            credential=lambda: KEYS[role],
            timeout_seconds=30,
        )

    app, admin = connect("app"), connect("admin")
    try:
        expires = time.monotonic() + 30
        while True:
            try:
                app.select_one()
                break
            except Exception:
                if process.poll() is not None or time.monotonic() > expires:
                    log.flush()
                    text = (folder / "server.log").read_text()[-2000:]
                    pytest.fail(f"trajectdb did not start: {text}")
                time.sleep(0.1)
        # The order of a deployment: the schema applier first.
        for statement in split_statements(SCHEMA_FILE.read_text()):
            admin.command(statement)
        yield SimpleNamespace(app=app, admin=admin)
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log.close()
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def app(server: SimpleNamespace) -> TrajectDbClient:
    client = server.app
    tables.ensure_centroid_table(client)
    tables.ensure_trace_inputs_table(client)
    tables.ensure_error_embeddings_table(client)
    return client


@pytest.fixture
def project() -> str:
    """Every test has its own project, so the tables can be shared."""
    return str(uuid.uuid4())


# -- vectors -----------------------------------------------------------------


def _random_vectors(seed: int, count: int) -> list[list[float]]:
    rng = random.Random(seed)
    return [[rng.gauss(0, 1) for _ in range(DIMENSION)] for _ in range(count)]


def _plane(x: float, y: float) -> list[float]:
    return [float(x), float(y), *([0.0] * (DIMENSION - 2))]


def _cosine_distance(a: list[float], b: list[float]) -> float:
    return 1 - sum(map(mul, a, b)) / (math.hypot(*a) * math.hypot(*b))


KNN_SQL = """
SELECT {key}, cosineDistance({vector}, {{query:Array(Float32)}}) AS distance
FROM {table}
WHERE project_id = {{project_id:String}} {where}
AND is_deleted = 0 AND {vector} IS NOT NULL
ORDER BY distance ASC NULLS LAST, {key} ASC
LIMIT {{limit:UInt32}}
"""


def _knn(client, table, key, vector, query, project, where="", limit=1000):
    sql = KNN_SQL.format(table=table, key=key, vector=vector, where=where)
    return client.query(
        sql, {"query": query, "project_id": project, "limit": limit}
    ).rows


def _count(client: TrajectDbClient, table: str, project: str, where: str = "") -> int:
    return client.query(
        f"SELECT count() FROM {table} WHERE project_id = {{p:String}} {where}",
        {"p": project},
    ).scalar()


def _cleanup(server: SimpleNamespace, table: str) -> tuple:
    """``(table, status, rows before, rows after, dropped tombstones)``."""
    return server.admin.command(f"OPTIMIZE TABLE {table} FINAL CLEANUP").rows[0]


# -- schema and versions -----------------------------------------------------


def _parsed(statement: str) -> tuple[str, list[str], str]:
    """``(table, columns, everything after them)`` with single spaces."""
    text = re.sub(r"\s+", " ", re.sub(r"--[^\n]*", "", statement)).strip()
    table, columns, tail = re.fullmatch(
        r"CREATE TABLE IF NOT EXISTS (\w+) \((.*)\) (ENGINE = .*)", text
    ).groups()
    return table, re.split(r", (?=\w+ [A-Z])", columns.strip()), tail


def test_ddl_equals_the_schema_file():
    """Whichever of the two creates a table first decides its columns."""
    schema = {
        table: (columns, tail)
        for table, columns, tail in (
            _parsed(statement)
            for statement in split_statements(SCHEMA_FILE.read_text())
        )
    }
    ours = {**tables.CLUSTERING_DDL, **tables.GROUPING_DDL}
    assert len(ours) == 5
    for name, statement in ours.items():
        table, columns, tail = _parsed(statement)
        assert table == name
        assert columns == schema[name][0], name
        # Both engine forms hide a winning ``is_deleted = 1`` row in TrajectDB.
        assert tail.replace("(_version, is_deleted)", "(_version)") == schema[name][
            1
        ].replace("(_version, is_deleted)", "(_version)"), name


def test_versions_increase_across_threads_and_above_the_replaced_row():
    seen: list[int] = []

    def take() -> None:
        seen.extend(tables.next_version() for _ in range(500))

    threads = [threading.Thread(target=take) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(set(seen)) == 2000
    ahead = time.time_ns() + 10**12
    assert tables.next_version(after=ahead) == ahead + 1
    assert tables.next_version() > ahead + 1


def test_tables_are_created_once_per_client():
    client = MagicMock()
    for _ in range(3):
        tables.ensure_centroid_table(client)
    client.command.assert_called_once_with(
        tables.CLUSTERING_DDL[tables.CENTROIDS_TABLE]
    )


# -- cluster_centroids -------------------------------------------------------


def _put_centroid(client, project, cluster_id, centroid, family="Tool", count=1):
    tables.write_centroid(
        client,
        project_id=project,
        cluster_id=cluster_id,
        family=family,
        centroid=centroid,
        member_count=count,
    )


def test_centroids_insert_filtered_knn_tombstone_and_cleanup(server, app, project):
    vectors = _random_vectors(1, 30)
    query = _random_vectors(2, 1)[0]
    stranger = str(uuid.uuid4())
    for index, vector in enumerate(vectors):
        _put_centroid(
            app, project, f"S-{index:02}", vector, "Tool" if index % 2 else "Prompt"
        )
    _put_centroid(app, stranger, "S-99", query)

    def nearest(family):
        return _knn(
            app,
            tables.CENTROIDS_TABLE,
            "cluster_id",
            "centroid",
            query,
            project,
            f"AND family = '{family}'",
        )

    expected = sorted(
        (_cosine_distance(vector, query), f"S-{index:02}")
        for index, vector in enumerate(vectors)
        if index % 2
    )
    rows = nearest("Tool")
    assert [row[0] for row in rows] == [name for _, name in expected]
    # Centroids are stored as Float32.
    assert [row[1] for row in rows] == pytest.approx(
        [distance for distance, _ in expected], abs=1e-6
    )

    best = rows[0][0]
    tables.tombstone_centroid(app, project_id=project, cluster_id=best)
    assert [row[0] for row in nearest("Tool")] == [row[0] for row in rows[1:]]
    # Also without the ``is_deleted`` filter.
    assert _count(app, tables.CENTROIDS_TABLE, project) == 29

    with pytest.raises(TrajectDbPermissionError):
        app.command(f"OPTIMIZE TABLE {tables.CENTROIDS_TABLE} FINAL CLEANUP")
    _, status, before, after, dropped = _cleanup(server, tables.CENTROIDS_TABLE)
    assert (status, before - after, dropped) == ("OPTIMIZED", 2, 1)
    assert [row[0] for row in nearest("Tool")] == [row[0] for row in rows[1:]]
    assert _count(app, tables.CENTROIDS_TABLE, stranger) == 1

    # The same failure can come back after its cluster was deleted.
    _put_centroid(app, project, best, query)
    assert nearest("Tool")[0][0] == best


def test_a_zero_centroid_does_not_hide_the_nearest_one(app, project):
    _put_centroid(app, project, "S-ZERO", _plane(0, 0))
    _put_centroid(app, project, "S-FAR", _plane(0, 1))
    _put_centroid(app, project, "S-NEAR", _plane(1, 0.1))
    rows = _knn(
        app,
        tables.CENTROIDS_TABLE,
        "cluster_id",
        "centroid",
        _plane(1, 0),
        project,
    )
    assert [row[0] for row in rows] == ["S-NEAR", "S-FAR", "S-ZERO"]
    assert rows[-1][1] is None


# -- trace_input_embeddings --------------------------------------------------


def _put_trace(client, project, trace_id, embedding, has_issues=False):
    tables.write_trace_inputs(
        client,
        [
            {
                "project_id": project,
                "trace_id": trace_id,
                "embedding": embedding,
                "has_issues": has_issues,
            }
        ],
    )


def test_trace_inputs_insert_filtered_knn_tombstone_and_cleanup(server, app, project):
    vectors = _random_vectors(3, 60)
    query = _random_vectors(4, 1)[0]
    ids = [f"trace-{index:02}" for index in range(60)]
    stored = tables.write_trace_inputs(
        app,
        [
            {
                "project_id": project,
                "trace_id": trace_id,
                "embedding": vector,
                "has_issues": index % 3 == 0,
            }
            for index, (trace_id, vector) in enumerate(zip(ids, vectors, strict=True))
        ],
    )
    assert stored == 60

    def passing():
        return [
            row[0]
            for row in _knn(
                app,
                tables.TRACE_INPUTS_TABLE,
                "trace_id",
                "embedding",
                query,
                project,
                "AND has_issues = 0",
            )
        ]

    expected = [
        trace_id
        for _, trace_id in sorted(
            (_cosine_distance(vector, query), trace_id)
            for index, (trace_id, vector) in enumerate(zip(ids, vectors, strict=True))
            if index % 3
        )
    ]
    assert passing() == expected

    # A rescan that finds an issue takes the trace out of the passing set, in
    # every state the older row can be in on the server.
    flipped = expected[0]
    server.admin.command("FLUSH")
    _put_trace(app, project, flipped, vectors[ids.index(flipped)], has_issues=True)
    assert passing() == expected[1:]
    server.admin.command("FLUSH")
    assert passing() == expected[1:]

    deleted = expected[1]
    app.insert_rows(
        tables.TRACE_INPUTS_TABLE,
        [
            {
                "project_id": project,
                "trace_id": deleted,
                "embedding": None,
                "created_at": datetime.now(UTC),
                "_version": tables.next_version(),
                "is_deleted": 1,
            }
        ],
    )
    assert passing() == expected[2:]
    _, status, _, _, dropped = _cleanup(server, tables.TRACE_INPUTS_TABLE)
    assert (status, dropped) == ("OPTIMIZED", 1)
    assert passing() == expected[2:]
    assert _count(app, tables.TRACE_INPUTS_TABLE, project) == 59


def test_trace_inputs_expire_after_90_days(server, app, project):
    vector = _random_vectors(5, 1)[0]
    for name, age in (("old", 91), ("recent", 89)):
        app.insert_rows(
            tables.TRACE_INPUTS_TABLE,
            [
                {
                    "project_id": project,
                    "trace_id": name,
                    "embedding": vector,
                    "created_at": datetime.now(UTC) - timedelta(days=age),
                    "_version": tables.next_version(),
                }
            ],
        )
    _cleanup(server, tables.TRACE_INPUTS_TABLE)
    rows = app.query(
        f"SELECT trace_id FROM {tables.TRACE_INPUTS_TABLE} "
        "WHERE project_id = {p:String}",
        {"p": project},
    ).rows
    assert rows == [("recent",)]


# -- error_embeddings --------------------------------------------------------


def _put_errors(client, project, vectors, category="Tool Failures"):
    return tables.write_error_embeddings(
        client,
        organization_id=uuid.uuid4(),
        project_id=project,
        rows=[
            {
                "error_detail_pk": f"detail-{index:02}",
                "error_id": f"E{index}",
                "trace_id": f"trace-{index}",
                "category": category,
                "family": "tool",
                "vector": vector,
            }
            for index, vector in enumerate(vectors)
        ],
    )


def test_error_embeddings_insert_filtered_knn_tombstone_and_cleanup(
    server, app, project
):
    vectors = _random_vectors(6, 20)
    query = _random_vectors(7, 1)[0]
    assert _put_errors(app, project, vectors) == 20
    # Storing an error again replaces it.
    assert _put_errors(app, project, vectors[:5]) == 5

    def unclustered():
        return [
            row[0]
            for row in _knn(
                app,
                tables.ERROR_EMBEDDINGS_TABLE,
                "error_detail_pk",
                "vector",
                query,
                project,
                "AND clustered = 0",
            )
        ]

    expected = [
        name
        for _, name in sorted(
            (_cosine_distance(vector, query), f"detail-{index:02}")
            for index, vector in enumerate(vectors)
        )
    ]
    assert unclustered() == expected

    app.insert_rows(
        tables.ERROR_EMBEDDINGS_TABLE,
        [
            {
                "project_id": project,
                "error_detail_pk": expected[0],
                "id": "gone",
                "vector": None,
                "embedded_at": datetime.now(UTC),
                "_version": tables.next_version(),
                "is_deleted": 1,
            }
        ],
    )
    assert unclustered() == expected[1:]
    _, status, before, after, dropped = _cleanup(server, tables.ERROR_EMBEDDINGS_TABLE)
    assert (status, before - after, dropped) == ("OPTIMIZED", 7, 1)
    assert unclustered() == expected[1:]


# -- f6 grouping -------------------------------------------------------------


def _digest(*parts: object) -> str:
    return hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()


def _feature(occurrence_id, vector, view="semantics", version="v1", signature=0):
    return {
        "occurrence_id": str(occurrence_id),
        "view": view,
        "source_digest": "sha256:" + _digest("source", version),
        "text_digest": _digest("text"),
        "feature_digest": _digest(occurrence_id, view, version),
        "model": "all-MiniLM-L6-v2",
        "model_revision": None,
        "serving_release": "test-release",
        "dimension": DIMENSION,
        "vector": vector,
        "index_buckets": [
            {"table": table, "signature": signature}
            for table in range(MAX_BUCKETS_PER_FEATURE)
        ],
    }


def _receipt(row: dict) -> dict:
    return {
        key: row[key]
        for key in ("occurrence_id", "view", "source_digest", "feature_digest")
    }


@pytest.fixture
def store(app: TrajectDbClient) -> SimpleNamespace:
    for statement in grouping_feature_ddl():
        app.command(statement)
    return SimpleNamespace(
        store=GroupingFeatureStore(app),
        scope={"organization_id": uuid.uuid4(), "project_id": uuid.uuid4()},
    )


def test_features_are_read_back_and_read_exactly(store):
    vectors = _random_vectors(8, 3)
    rows = [
        _feature(uuid.uuid4(), vectors[0]),
        _feature(uuid.uuid4(), vectors[1]),
        _feature(uuid.uuid4(), vectors[2], view="task"),
    ]
    # A worker may repeat a completion.
    for _ in range(2):
        store.store.write_and_verify(**store.scope, rows=rows)
    receipts = [_receipt(row) for row in reversed(rows)]
    features = store.store.read_vectors(**store.scope, receipts=receipts)
    # Array(Float64) gives back the same floats.
    assert [row["vector"] for row in features] == list(reversed(vectors))
    assert {row["serving_release"] for row in features} == {"test-release"}
    assert {row["model_revision"] for row in features} == {None}

    with pytest.raises(RuntimeError, match="missing or ambiguous"):
        store.store.read_vectors(
            **store.scope,
            receipts=[{**receipts[0], "feature_digest": _digest("never stored")}],
        )
    with pytest.raises(RuntimeError, match="missing or ambiguous"):
        store.store.read_vectors(
            organization_id=store.scope["organization_id"],
            project_id=uuid.uuid4(),
            receipts=receipts,
        )


def test_nearest_sql_matches_a_python_reference_on_50_by_500(app, store):
    """50 pending x 500 candidates, all pending among the candidates."""
    limit = 20
    rng = random.Random(9)
    ids = [str(uuid.UUID(int=rng.getrandbits(128))) for _ in range(500)]
    vectors = _random_vectors(10, 500)
    # Exact ties: two occurrences with the vector of a third one.
    vectors[70] = list(vectors[3])
    vectors[71] = list(vectors[3])
    rows = [_feature(i, v) for i, v in zip(ids, vectors, strict=True)]
    for start in range(0, len(rows), 200):
        store.store.write_and_verify(**store.scope, rows=rows[start : start + 200])
    pending = rows[:50]

    norms = [math.hypot(*vector) for vector in vectors]
    reference: dict[str, list[tuple[float, str]]] = {}
    for index, row in enumerate(pending):
        scored = sorted(
            # Rounded, so that the last bit does not order two equal vectors.
            (
                round(1 - sum(map(mul, vectors[index], v)) / (norms[index] * n), 12),
                candidate_id,
            )
            for candidate_id, v, n in zip(ids, vectors, norms, strict=True)
            if candidate_id != row["occurrence_id"]
        )
        reference[row["occurrence_id"]] = scored[:limit]

    # The statement itself, with all 50 pending vectors at once.
    result = app.query(
        nearest_sql(len(pending)),
        {
            "org": store.scope["organization_id"],
            "project": store.scope["project_id"],
            "view": "semantics",
            "candidates": [row["feature_digest"] for row in rows],
            "pending_ids": [row["occurrence_id"] for row in pending],
            "limit": limit,
            **{f"vector_{i}": row["vector"] for i, row in enumerate(pending, start=1)},
        },
    )
    assert result.columns == ("pending_id", "candidate_id", "distance")
    assert len(result.rows) == 50 * limit
    found: dict[str, list[tuple[str, float]]] = {}
    for pending_id, candidate_id, distance in result.rows:
        found.setdefault(pending_id, []).append((candidate_id, distance))
    assert found.keys() == reference.keys()
    for pending_id, expected in reference.items():
        assert [name for name, _ in found[pending_id]] == [name for _, name in expected]
        assert [distance for _, distance in found[pending_id]] == pytest.approx(
            [distance for distance, _ in expected], abs=1e-9
        )
    tied = sorted([ids[70], ids[71]])
    assert [name for name, _ in found[ids[3]][:2]] == tied

    # The store reads the pending vectors itself and splits them into
    # statements.
    receipts = [_receipt(row) for row in rows]
    nearest = store.store.candidate_occurrences(
        **store.scope, pending=receipts[:50], candidates=receipts, limit=limit
    )
    assert nearest == {
        (pending_id, "semantics"): [name for _, name in expected]
        for pending_id, expected in reference.items()
    }


def test_nearest_candidates_fail_closed(store):
    good = _feature(uuid.uuid4(), _plane(1, 0))
    zero = _feature(uuid.uuid4(), _plane(0, 0))
    store.store.write_and_verify(**store.scope, rows=[good, zero])
    lost = {"view": "semantics", "feature_digest": _digest("never stored")}
    with pytest.raises(RuntimeError, match="pending grouping vector is missing"):
        store.store.candidate_occurrences(
            **store.scope,
            pending=[_receipt(good), lost],
            candidates=[_receipt(good)],
            limit=5,
        )
    # No distance exists to a zero vector. It must not just drop out.
    with pytest.raises(RuntimeError, match="distance is invalid"):
        store.store.candidate_occurrences(
            **store.scope,
            pending=[_receipt(good)],
            candidates=[_receipt(good), _receipt(zero)],
            limit=5,
        )
    # Above TrajectDB's 16 MiB per statement.
    with pytest.raises(RuntimeError, match="statement size limit"):
        store.store.candidate_occurrences(
            **store.scope,
            pending=[_receipt(good)],
            candidates=[{"view": "semantics", "feature_digest": "a" * 64}] * 260_000,
            limit=5,
        )


def test_buckets_rank_candidates_by_collisions(app, store):
    pytest.importorskip("django")
    from tracer.services.grouping.lsh_narrowing import (
        expand_lsh_probe_keys,
        lsh_bucket_sql,
    )

    same = _feature(uuid.uuid4(), _plane(1, 0), signature=0)
    partial = _feature(uuid.uuid4(), _plane(1, 1), signature=0)
    partial["index_buckets"] = [
        {"table": table, "signature": 0 if table < 3 else 255} for table in range(8)
    ]
    other = _feature(uuid.uuid4(), _plane(0, 1), signature=255)
    store.store.write_and_verify(**store.scope, rows=[partial, other, same])
    rows = app.query(
        lsh_bucket_sql(),
        {
            "org": store.scope["organization_id"],
            "project": store.scope["project_id"],
            "view": "semantics",
            "buckets": expand_lsh_probe_keys("semantics", same["index_buckets"]),
            "bucket_limit": 10,
        },
    ).rows
    assert rows == [(same["feature_digest"], 8), (partial["feature_digest"], 3)]


# -- query modules -----------------------------------------------------------


@pytest.fixture
def django_ready() -> None:
    apps = pytest.importorskip("django.apps").apps
    if not apps.ready:
        pytest.skip("Django is not set up")


@pytest.fixture
def scan(django_ready, app, monkeypatch):
    from tracer.queries import scan_clustering

    monkeypatch.setattr(scan_clustering, "get_trajectdb_client", lambda: app)
    return scan_clustering


def _centroid(client, project, cluster_id):
    return client.query(
        f"SELECT centroid, member_count, family FROM {tables.CENTROIDS_TABLE} "
        "WHERE project_id = {p:String} AND cluster_id = {c:String}",
        {"p": project, "c": cluster_id},
    ).rows


def test_scanner_clustering_uses_the_current_centroid(scan, app, project):
    """Three members move the centroid; only its last position may match."""
    from tracer.types.scan_types import ClusterableIssue

    issue = ClusterableIssue(
        issue_id=str(uuid.uuid4()),
        trace_id=str(uuid.uuid4()),
        project_id=project,
        category="Tool",
        group="Tool Failures",
        fix_layer="Prompt",
        brief="answered without calling the tool",
        confidence="H",
    )
    cluster = MagicMock(error_count=0, total_events=0)
    cluster.clusters.values.return_value.distinct.return_value.count.return_value = 3
    with (
        patch.object(scan, "TraceErrorGroup") as group,
        patch.object(scan, "TraceScanIssue"),
        patch.object(scan, "is_grouping_issue", return_value=False),
        patch("tracer.services.feed_alerts.events.issue_snapshot"),
        patch("tracer.services.feed_alerts.events.record_issue_event"),
        patch("tracer.services.feed_escalation_publication.bind_scan_occurrence"),
    ):
        group.objects.get.return_value = cluster
        for vector in (_plane(1, 0), _plane(0, 1), _plane(0, 1)):
            scan.assign_to_cluster("S-MOVED", project, issue, vector)

    ((centroid, count, family),) = _centroid(app, project, "S-MOVED")
    assert (count, family) == (3, "Tool")
    assert centroid[:2] == pytest.approx([1 / 3, 2 / 3])
    match = scan.find_nearest_centroid(_plane(1, 2), project, "Tool")
    assert match == ("S-MOVED", pytest.approx(0, abs=1e-6))
    # [1, 0] is where the first member had put it.
    assert scan.find_nearest_centroid(_plane(1, 0), project, "Tool") is None
    assert scan.find_nearest_centroid(_plane(1, 2), project, "Prompt") is None
    assert scan.find_nearest_centroid(_plane(1, 2), str(uuid.uuid4()), "Tool") is None

    _put_centroid(app, project, "S-SMALL", _plane(1, 0), count=1)
    scan._absorb_centroid("S-MOVED", "S-SMALL", project)
    ((centroid, count, _),) = _centroid(app, project, "S-MOVED")
    assert count == 4
    assert centroid[:2] == pytest.approx([0.5, 0.5])

    scan.delete_centroid("S-MOVED", project)
    assert _centroid(app, project, "S-MOVED") == []
    assert scan.find_nearest_centroid(_plane(1, 1), project, "Tool") == (
        "S-SMALL",
        pytest.approx(1 - 1 / math.sqrt(2), abs=1e-6),
    )


def test_eval_clustering_reads_its_own_family(django_ready, app, project, monkeypatch):
    from tracer.queries import eval_clustering

    monkeypatch.setattr(eval_clustering, "get_trajectdb_client", lambda: app)
    _put_centroid(app, project, "E-SPAN", _plane(1, 0), "eval:tone")
    _put_centroid(app, project, "E-TRACE", _plane(1, 0), "eval:trace:tone")
    find = eval_clustering.find_nearest_centroid
    assert find(_plane(1, 0), project, "tone")[0] == "E-SPAN"
    assert find(_plane(1, 0), project, "tone", "trace")[0] == "E-TRACE"
    assert find(_plane(1, 0), project, "tone", "session") is None
    assert find(_plane(0, 1), project, "tone") is None


def test_passing_trace_baseline(scan, app, project, monkeypatch):
    from tracer.queries import scan_baseline
    from tracer.types.scan_types import TraceInputData

    monkeypatch.setattr(scan_baseline, "get_trajectdb_client", lambda: app)
    ids = [str(uuid.UUID(int=index + 1)) for index in range(5)]
    vectors = [_plane(1, 0), _plane(1, 0.1), _plane(1, 0.2), _plane(1, 0.3)]
    inputs = [
        TraceInputData(
            trace_id=trace_id,
            project_id=project,
            input_text="text",
            has_issues=index == 0,
        )
        for index, trace_id in enumerate(ids[:4])
    ]
    assert scan.store_trace_input_embeddings(inputs, vectors) == 4
    assert scan.store_trace_input_embeddings([], []) == 0
    for module in (scan, scan_baseline):
        found = module.find_success_trace_baseline(_plane(1, 0), project)
        assert [trace_id for trace_id, _ in found] == ids[1:4]
        found = module.find_success_trace_baseline(
            _plane(1, 0), project, k=1, exclude_trace_ids=[ids[1]]
        )
        assert [trace_id for trace_id, _ in found] == [ids[2]]
        assert module.find_nearest_success_trace(_plane(1, 0), project)[0] == ids[1]
        with patch.object(module, "ErrorClusterTraces") as members:
            rows = members.objects.filter.return_value
            rows.values_list.return_value = [None, ids[4], ids[2]]
            rows.order_by.return_value = rows
            trace_id, embedding = module.get_cluster_trace_embeddings("C", project)
        assert trace_id == ids[2]
        assert embedding[:2] == pytest.approx([1, 0.2])


def test_projection_sample_is_stable_and_bounded(
    django_ready, app, project, monkeypatch
):
    from tracer.services import embedding_projection

    monkeypatch.setattr(embedding_projection, "get_trajectdb_client", lambda: app)
    now = datetime.now(UTC)
    app.insert_rows(
        tables.TRACE_INPUTS_TABLE,
        [
            {
                "project_id": project,
                "trace_id": f"trace-{index}",
                "embedding": vector,
                "has_issues": index % 2,
                "created_at": now - timedelta(days=index),
                "_version": tables.next_version(),
            }
            for index, vector in enumerate(_random_vectors(11, 12))
        ],
    )
    start, end = now - timedelta(days=8, hours=1), now + timedelta(hours=1)
    fetch = embedding_projection.fetch_embedding_sample
    everything = fetch(project, start, end)
    assert {row[0] for row in everything} == {f"trace-{i}" for i in range(9)}
    assert all(row[2] == bool(int(row[0][6:]) % 2) for row in everything)
    assert all(row[1].shape == (DIMENSION,) for row in everything)
    # A smaller sample is the start of the same order, on every run.
    for _ in range(2):
        sample = fetch(project, start, end, limit=4)
        assert [row[0] for row in sample] == [row[0] for row in everything[:4]]


def test_error_clustering_marks_embeddings_once(
    django_ready, app, project, monkeypatch
):
    from tracer.queries import error_analysis, error_clustering

    monkeypatch.setattr(error_clustering, "get_trajectdb_client", lambda: app)
    monkeypatch.setattr(error_analysis, "get_trajectdb_client", lambda: app)
    clusterer = MagicMock()
    clusterer.return_value._normalize_category_family.side_effect = str.lower
    monkeypatch.setattr(error_clustering, "ErrorEmbeddingClusterer", clusterer)
    vectors = _random_vectors(12, 4)
    _put_errors(app, project, vectors)

    db = error_clustering.ErrorClusteringDB()
    found = db.get_unclustered_embeddings(project)
    assert {row["error_detail_pk"] for row in found} == {
        f"detail-{index:02}" for index in range(4)
    }
    assert {row["family"] for row in found} == {"tool failures"}

    done = [row["id"] for row in found if row["error_detail_pk"] <= "detail-01"]
    db.mark_embeddings_as_clustered(done, project)
    left = db.get_unclustered_embeddings(project)
    assert {row["error_detail_pk"] for row in left} == {"detail-02", "detail-03"}
    # Marking replaces the row and keeps everything else in it.
    row = app.query(
        f"SELECT clustered, id, error_id, trace_id, category, vector "
        f"FROM {tables.ERROR_EMBEDDINGS_TABLE} WHERE project_id = {{p:String}} "
        "AND error_detail_pk = 'detail-00'",
        {"p": project},
    ).rows
    assert len(row) == 1
    assert row[0][0] == 1 and row[0][1] in done
    assert row[0][2:5] == ("E0", "trace-0", "Tool Failures")
    assert row[0][5] == pytest.approx(vectors[0], abs=1e-6)

    analysis = error_analysis.TraceErrorAnalysisDB()
    assert analysis._embedding_exists_for_detail("detail-00", project_id=project)
    assert not analysis._embedding_exists_for_detail("detail-99", project_id=project)
    assert not analysis._embedding_exists_for_detail(
        "detail-00", project_id=uuid.uuid4()
    )

    _put_centroid(app, project, "K-1", _plane(1, 0), "tool failures", 7)
    centroids = db.get_existing_cluster_centroids(project)
    assert centroids["tool failures"][0]["cluster_id"] == "K-1"
    assert centroids["tool failures"][0]["count"] == 7

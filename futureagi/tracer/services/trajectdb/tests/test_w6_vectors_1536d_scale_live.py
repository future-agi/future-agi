"""Live regression for bounded 1536-dimensional vector searches.

The normal run uses 2,000 rows so it stays suitable for pytest.  The rehearsal
run sets ``TDB_VECTOR_SCALE_N=30000`` and uses the same isolated server and
512 MB per-query limit as production.
"""

from __future__ import annotations

import contextlib
import concurrent.futures
import math
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_eval.core.database.tdb_vector import TrajectDBVectorDB

BINARY = (
    os.environ.get("TRAJECTDB_TEST_BINARY")
    or os.environ.get("TRAJECTDB_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TDB_VECTOR_PORT", "14580"))
DATA = Path("/tmp/fagi-w8-l3/w6")
N = max(20, int(os.environ.get("TDB_VECTOR_SCALE_N", "2000")))
REGRESSION_N = max(1_000, int(os.environ.get("TDB_VECTOR_REGRESSION_N", "2000")))


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _server() -> Iterator[SimpleNamespace]:
    if not BINARY or not Path(BINARY).exists():
        pytest.skip("set TRAJECTDB_BINARY to the TrajectDB v1.14.2 binary")
    shutil.rmtree(DATA, ignore_errors=True)
    DATA.mkdir(parents=True)
    log = DATA / "server.log"
    port = PORT
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            pytest.skip(f"port {port} is already in use")
    env = {key: value for key, value in os.environ.items() if not key.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with log.open("w") as output:
        process = subprocess.Popen(
            [
                BINARY,
                "serve",
                "--data",
                str(DATA / "db"),
                "--bind",
                f"127.0.0.1:{port}",
                "--health-bind",
                f"127.0.0.1:{_free_port()}",
                "--max-query-memory-mb",
                "512",
                "--wal-fsync-every",
                "0",
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    store = TrajectDBVectorDB(config={"url": f"http://127.0.0.1:{port}"})
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail(log.read_text()[-4000:])
            try:
                store.execute_read("SELECT 1")
                break
            except Exception:
                time.sleep(0.05)
        else:
            pytest.fail("TrajectDB did not become ready")
        yield SimpleNamespace(store=store, process=process, log=log)
    finally:
        store.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        shutil.rmtree(DATA, ignore_errors=True)
        try:
            DATA.parent.rmdir()
        except OSError:
            pass


def _vector(index: int, dim: int) -> list[float]:
    values = [0.0] * dim
    # Keep neighboring exact distances separated beyond Float32 rounding in
    # TrajectDB, so Recall@10 compares the mathematical top-ten set rather than
    # an implementation-specific tie order.
    angle = index * 0.01
    values[0] = math.cos(angle)
    values[1] = math.sin(angle)
    return values


def _cosine_distance(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm_left = math.sqrt(sum(value * value for value in left))
    norm_right = math.sqrt(sum(value * value for value in right))
    return 1.0 - dot / (norm_left * norm_right) if norm_left and norm_right else 1.0


def _exact_top10(
    vectors: list[tuple[str, str, list[float]]],
    *,
    owner: str,
    query: list[float],
    deleted: set[str] | None = None,
) -> list[str]:
    deleted = deleted or set()
    ranked = sorted(
        (
            _cosine_distance(vector, query),
            item_id,
        )
        for item_id, row_owner, vector in vectors
        if row_owner == owner and item_id not in deleted and len(vector) == len(query)
    )
    return [item_id for _, item_id in ranked[:10]]


def _rss_bytes(pid: int) -> int | None:
    try:
        import psutil

        rss = int(psutil.Process(pid).memory_info().rss)
        if rss:
            return rss
    except (ImportError, OSError):
        pass
    try:
        output = subprocess.check_output(
            ["ps", "-o", "rss=", "-p", str(pid)], text=True
        ).strip()
        return int(output) * 1024 if output else None
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None


def test_1536d_search_is_bounded_and_tenant_safe():
    with _server() as running:
        store: TrajectDBVectorDB = running.store
        store.create_table("syn")
        deleted = {N // 5, N // 3}
        inserted: list[tuple[str, str, list[float]]] = []
        # Keep the peak client-side allocation bounded while still exercising
        # the same 30k-row path used by the rehearsal.
        for start in range(0, N, 250):
            stop = min(N, start + 250)
            vectors: list[list[float]] = []
            metadata: list[dict[str, str]] = []
            for index in range(start, stop):
                owner = "tenant-a" if index % 2 == 0 else "tenant-b"
                vectors.append(_vector(index, 1536 if index % 7 else 384))
                metadata.append(
                    {
                        "organization_id": owner,
                        "file_id": f"file-{index}",
                        "chunk_id": f"chunk-{index}",
                        "chunk_text": f"item-{index}",
                        "item_id": str(index),
                    }
                )
                inserted.append((str(index), owner, vectors[-1]))
            store.bulk_upsert_vectors("syn", f"scale-{start}", vectors, metadata, [])
            # Tombstones are written after the live batch and therefore cannot
            # be resurrected by a later replacement or cleanup.
            for index in sorted(deleted & set(range(start, stop))):
                store.mark_deleted_by_metadata(
                    "syn",
                    {
                        "organization_id": "tenant-a" if index % 2 == 0 else "tenant-b",
                        "chunk_id": f"chunk-{index}",
                    },
                    eval_id=f"scale-{start}",
                )

        latencies: list[float] = []
        recalls: list[float] = []
        peak_rss = _rss_bytes(running.process.pid)
        query_indices = [
            index
            for index in range(1, N)
            if index not in deleted and index % 7
        ][:10]
        for index in query_indices:
            owner = "tenant-a" if index % 2 == 0 else "tenant-b"
            query = _vector(index, 1536)
            started = time.perf_counter()
            found = store.vector_similarity_search(
                "syn", query, {"organization_id": owner}, None, None, 10
            )
            latencies.append((time.perf_counter() - started) * 1000)
            peak_rss = max(peak_rss or 0, _rss_bytes(running.process.pid) or 0)
            assert all(row[2].get("organization_id") == owner for row in found)
            returned = [str(row[2].get("item_id")) for row in found]
            exact = _exact_top10(
                inserted,
                owner=owner,
                query=query,
                deleted={str(item) for item in deleted},
            )
            assert set(returned) == set(exact)
            assert len(found) == 10
            recalls.append(len(set(returned) & set(exact)) / 10.0)

        for index in deleted:
            owner = "tenant-a" if index % 2 == 0 else "tenant-b"
            found = store.vector_similarity_search("syn", _vector(index, 1536), {"organization_id": owner}, None, None, 10)
            assert all(row[2].get("item_id") != str(index) for row in found)

        assert running.process.poll() is None, "TrajectDB exited during bounded searches"
        latencies.sort()
        p50 = latencies[len(latencies) // 2]
        p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))]
        rss = "unavailable" if peak_rss is None else f"{peak_rss / (1024 * 1024):.1f} MiB"
        recall = sum(recalls) / len(recalls)
        assert recall == pytest.approx(1.0, abs=0.0)
        print(f"W6 vectors N={N} p50_ms={p50:.2f} p95_ms={p95:.2f} peak_rss={rss} recall_at_10={recall:.3f} tenant_leaks=0 deleted=0")


def test_p1_6_syn_same_chunk_id_partitions_by_file_and_keeps_exact_recall():
    with _server() as running:
        store: TrajectDBVectorDB = running.store
        store.create_table("syn")
        owner, other, eval_id = "tenant-p1-6", "tenant-other", "same-chunk"
        inserted: list[tuple[str, str, list[float]]] = []
        deleted = {REGRESSION_N // 7, REGRESSION_N // 5}
        for start in range(0, REGRESSION_N, 100):
            stop = min(REGRESSION_N, start + 100)
            vectors = [_vector(index, 1536) for index in range(start, stop)]
            metadata = [
                {
                    "organization_id": owner if index % 2 == 0 else other,
                    "file_id": f"file-{index}",
                    "chunk_id": "0",
                    "item_id": f"item-{index}",
                    "chunk_text": f"chunk-{index}",
                }
                for index in range(start, stop)
            ]
            inserted.extend(
                (f"item-{index}", metadata[index - start]["organization_id"], vectors[index - start])
                for index in range(start, stop)
            )
            store.bulk_upsert_vectors("syn", eval_id, vectors, metadata, [])
        for index in sorted(deleted):
            store.mark_deleted_by_metadata(
                "syn",
                {"organization_id": owner if index % 2 == 0 else other, "file_id": f"file-{index}"},
                eval_id=eval_id,
            )

        query_index = next(index for index in range(REGRESSION_N) if index not in deleted and index % 2 == 0)
        query = _vector(query_index, 1536)
        found = store.vector_similarity_search("syn", query, {"organization_id": owner}, None, eval_id, 10)
        returned = [str(row[2].get("item_id")) for row in found]
        exact = _exact_top10(
            inserted,
            owner=owner,
            query=query,
            deleted={f"item-{index}" for index in deleted},
        )
        assert set(returned) == set(exact)
        assert len(found) == 10
        assert all(row[2].get("organization_id") == owner for row in found)
        assert not {str(row[2].get("item_id")) for row in found} & {f"item-{index}" for index in deleted}
        assert running.process.poll() is None
        assert "Code: 241" not in running.log.read_text()
        recall = len(set(returned) & set(exact)) / 10.0
        assert recall == pytest.approx(1.0, abs=0.0)


def test_four_concurrent_1536d_searches_do_not_starve_read_admission():
    with _server() as running:
        store: TrajectDBVectorDB = running.store
        store.create_table("syn")
        owner, eval_id = "tenant-concurrent", "concurrent"
        inserted: list[tuple[str, str, list[float]]] = []
        total = max(1_000, min(REGRESSION_N, 2_000))
        for start in range(0, total, 100):
            stop = min(total, start + 100)
            vectors = [_vector(index, 1536) for index in range(start, stop)]
            metadata = [
                {
                    "organization_id": owner,
                    "file_id": f"concurrent-file-{index}",
                    "chunk_id": "0",
                    "item_id": f"concurrent-item-{index}",
                }
                for index in range(start, stop)
            ]
            inserted.extend(
                (f"concurrent-item-{index}", owner, vectors[index - start])
                for index in range(start, stop)
            )
            store.bulk_upsert_vectors("syn", eval_id, vectors, metadata, [])

        indices = [1, 11, 21, 31]

        def search(index: int) -> tuple[list[str], list[str]]:
            query = _vector(index, 1536)
            found = store.vector_similarity_search("syn", query, {"organization_id": owner}, None, eval_id, 10)
            return [str(row[2].get("item_id")) for row in found], _exact_top10(inserted, owner=owner, query=query)

        started = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(search, indices, timeout=60))
        assert time.perf_counter() - started < 60
        for returned, exact in results:
            assert set(returned) == set(exact)
            assert len(returned) == 10
        assert running.process.poll() is None

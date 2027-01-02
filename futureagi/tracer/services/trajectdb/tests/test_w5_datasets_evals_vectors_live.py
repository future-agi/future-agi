"""Datasets, evals, prompt metrics, the metrics schema and the vector stores on a real
TrajectDB: one test for each defect the live QA and the data review of 30 Dec 2026 found.

TrajectDB answers a wrong read without an error (an unknown column is NULL, a count is
text), so every test compares contents worked out by hand.

    pytest --noconftest tracer/services/trajectdb/tests/test_w5_datasets_evals_vectors_live.py

The binary is ``TRAJECTDB_TEST_BINARY``, or ``trajectdb`` on ``PATH``; without one the
tests are skipped. The server is started here on 127.0.0.1:14484 (``TRAJECTDB_W5_PORT``),
or on a free port when that one is taken, and is killed with its data at the end. The
tests that need Postgres start one of their own, and are skipped where it is not
installed.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import (
    TrajectDbClient,
    close_trajectdb_clients,
)
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns, span_row

BINARY = (
    os.environ.get("TRAJECTDB_TEST_BINARY")
    or os.environ.get("TRAJECTDB_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_W5_PORT", "14581"))
DATA = Path("/tmp/fagi-w8-l3/w5")
BACKEND = Path(__file__).resolve().parents[4]
AT = datetime(2026, 12, 1, 10, tzinfo=UTC)
S = timedelta(seconds=1)


def uid(name: str) -> str:
    """A stable UUID for ``name``."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ws-w5/{name}"))


# -- the servers -----------------------------------------------------------------


def _taken(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _trajectdb(port: int, data: Path) -> Iterator[SimpleNamespace]:
    data.mkdir(parents=True)
    log = data / "server.log"
    # The server also reads TRAJECTDB_* variables; keep the caller's out.
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    url = f"http://127.0.0.1:{port}"
    with log.open("w") as output:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(data / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--max-query-memory-mb", "512", "--wal-fsync-every", "0"],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(url, timeout_seconds=30)
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail(f"TrajectDB stopped: {log.read_text()[-2000:]}")
            try:
                client.select_one()
                break
            except TrajectDbError:
                time.sleep(0.05)
        else:
            pytest.fail("TrajectDB did not become ready")
        yield SimpleNamespace(client=client, url=url)
    finally:
        client.close()
        process.kill()
        process.wait()
        shutil.rmtree(data, ignore_errors=True)


def _application_on(url: str):
    """The settings that point the application at ``url``."""
    from django.conf import settings
    from django.test import override_settings

    keys = {key: "" for key in settings.TRAJECTDB if "KEY" in key or "CERT" in key}
    return override_settings(
        TRAJECTDB={**settings.TRAJECTDB, **keys, "TRAJECTDB_URL": url},
        METRICS_ENABLED=1,
    )


@pytest.fixture(scope="module")
def server():
    if not BINARY:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    own = "PYTEST_XDIST_WORKER" in os.environ or _taken(PORT) or DATA.exists()
    port = _free_port() if own else PORT
    data = DATA / "run" if not own else Path(tempfile.mkdtemp(dir="/tmp")) / "run"
    try:
        with _trajectdb(port, data) as started, _application_on(started.url):
            close_trajectdb_clients()
            assert apply_schema(["--url", started.url]) == 0
            yield started
    finally:
        close_trajectdb_clients()
        shutil.rmtree(data.parent, ignore_errors=True)


@pytest.fixture
def bare():
    """A TrajectDB without any schema."""
    if not BINARY:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    folder = Path(tempfile.mkdtemp(prefix="fagi-w5-", dir="/tmp"))
    try:
        with _trajectdb(_free_port(), folder / "run") as started:
            with _application_on(started.url):
                close_trajectdb_clients()
                yield started
    finally:
        close_trajectdb_clients()
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def vectors(server):
    from agentic_eval.core.database.tdb_vector import TrajectDBVectorDB

    store = TrajectDBVectorDB()
    assert store.base_url == server.url, "the address comes from the settings"
    yield store
    store.close()


# -- vector stores ---------------------------------------------------------------


def unit(dim: int, *weights: float) -> list[float]:
    return [*weights, *[0.0] * (dim - len(weights))]


def chunk(org: str, name: str, **more: str) -> dict[str, str]:
    return {
        "organization_id": org,
        "file_id": f"file-{name}",
        "chunk_id": f"file-{name}_0_0",
        "chunk_text": name,
        **more,
    }


def test_a_knowledge_base_takes_vectors_of_any_size(vectors):
    org, other, kb = uid("org-dims"), uid("org-dims-other"), str(uuid.uuid4())
    for dim in (384, 768, 1536):
        for name, weights in (("near", (1.0, 0.1)), ("far", (0.1, 1.0))):
            item = chunk(org, f"{name}-{dim}")
            vectors.upsert_vector("syn", kb, unit(dim, *weights), item, [])
        vectors.upsert_vector("syn", kb, unit(dim, 1.0), chunk(other, f"theirs-{dim}"), [])

    for dim in (384, 768, 1536):
        found = vectors.vector_similarity_search(
            "syn", unit(dim, 1.0), {"organization_id": org}, "chunk_text", kb, 10
        )
        assert [row[2]["chunk_text"] for row in found] == [f"near-{dim}", f"far-{dim}"]
        assert found[0][3] == pytest.approx(1 - 1 / math.sqrt(1.01), abs=1e-6)
        assert len(found[0][1]) == dim
        # The threshold is part of the WHERE, beside vectors of the other sizes.
        close = vectors.vector_similarity_search_with_threshold(
            "syn", unit(dim, 1.0), {"organization_id": org}, None, kb, 10, 0.35
        )
        assert [row["metadata"]["chunk_text"] for row in close] == [f"near-{dim}"]
    assert vectors.vector_similarity_search("syn", unit(512, 1.0), {}, None, kb) == []


def test_a_store_with_384_wide_knowledge_bases_is_converted(bare):
    from agentic_eval.core.database.tdb_vector import TrajectDBVectorDB

    bare.client.command(
        "CREATE TABLE syn (organization_id String, eval_id String, file_id String, "
        "chunk_id String, id String, item_id String DEFAULT '', source_dataset_id String "
        "DEFAULT '', chunk_text String DEFAULT '', vector Nullable(Vector(384)), "
        "metadata_json String DEFAULT '{}', _version Int64 DEFAULT 0, is_deleted UInt8 "
        "DEFAULT 0) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, "
        "eval_id, file_id, chunk_id) "
        "SETTINGS allow_experimental_replacing_merge_with_cleanup = 1"
    )
    row = {"organization_id": "o", "eval_id": "kb", "file_id": "f", "chunk_text": "old"}
    bare.client.insert_rows(
        "syn", [{**row, "chunk_id": "c", "id": "old", "vector": unit(384, 1.0)}]
    )
    schema = SchemaApplier(TrajectDBHTTP(bare.url))
    for _ in range(2):
        schema.apply(selected=("005_vector_tables.sql",), force=True)

    store = TrajectDBVectorDB()
    store.upsert_vector("syn", "kb", unit(768, 1.0), chunk("o", "new"), [])
    for dim, name in ((384, "old"), (768, "new")):
        [found] = store.vector_similarity_search("syn", unit(dim, 1.0), None, None, "kb")
        assert (found[2]["chunk_text"], len(found[1])) == (name, dim)
    store.close()


def test_a_search_read_in_ranges_is_the_exact_search(vectors, monkeypatch):
    from agentic_eval.core.database import tdb_vector

    rng = random.Random(7)
    org, kb = uid("org-ranges"), str(uuid.uuid4())
    items = [chunk(org, f"{i}-größe") for i in range(1200)]
    points = [[round(rng.gauss(0, 1), 4) for _ in range(8)] for _ in items]
    vectors.bulk_upsert_vectors("syn", kb, points, items, [])
    vectors.bulk_upsert_vectors("syn", kb, points[:50], [chunk("x", str(i)) for i in range(50)], [])

    def distance(a, b):
        dot = sum(x * y for x, y in zip(a, b, strict=True))
        return 1 - dot / math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))

    asked = [rng.gauss(0, 1) for _ in range(8)]
    exact = sorted(
        (distance(point, asked), item["chunk_text"])
        for point, item in zip(points, items, strict=True)
    )
    statements: list[str] = []
    read = vectors.execute_read

    def counted(sql, params=None, **kwargs):
        statements.append(sql)
        return read(sql, params, **kwargs)

    monkeypatch.setattr(vectors, "execute_read", counted)
    for numbers in (10**9, 8 * 200, 8 * 10):
        monkeypatch.setattr(tdb_vector, "_SCAN_NUMBERS", numbers)
        statements.clear()
        found = vectors.vector_similarity_search(
            "syn", asked, {"organization_id": org}, None, kb, 25
        )
        assert [row[2]["chunk_text"] for row in found] == [name for _, name in exact[:25]]
        assert [row[3] for row in found] == pytest.approx([d for d, _ in exact[:25]], abs=1e-5)
        scans = sum("cosineDistance" in sql for sql in statements)
        assert scans == 1 if numbers == 10**9 else scans > 3


def test_a_search_without_a_scope_is_refused(vectors):
    with pytest.raises(ValueError, match="organization"):
        vectors.vector_similarity_search("syn", unit(384, 1.0))


def test_a_write_that_fails_keeps_the_vectors_it_would_replace(vectors, monkeypatch):
    org, template = uid("org-replace"), str(uuid.uuid4())
    row = {
        "organization_id": org,
        "workspace_id": "w",
        "column_name": "q",
        "item_id": "item",
    }
    vectors.bulk_upsert_vectors("ground_truths", template, [unit(384, 1.0)], [row], ["item_id"])
    vectors.upsert_vector("syn", template, unit(384, 1.0), chunk(org, "kept", item_id="i"), [])
    send = vectors._request

    def refuse(query, **kwargs):
        if kwargs.get("body") is not None:
            raise RuntimeError("TrajectDB HTTP 503: busy")
        return send(query, **kwargs)

    monkeypatch.setattr(vectors, "_request", refuse)
    with pytest.raises(RuntimeError, match="busy"):
        vectors.bulk_upsert_vectors(
            "ground_truths", template, [unit(384, 0.0, 1.0)], [row], ["item_id"]
        )
    with pytest.raises(RuntimeError, match="busy"):
        vectors.upsert_vector(
            "syn", template, unit(384, 0.0, 1.0), chunk(org, "new", item_id="i"), ["item_id"]
        )
    monkeypatch.setattr(vectors, "_request", send)

    for table in ("ground_truths", "syn"):
        [found] = vectors._matching_rows(table, {"organization_id": org}, eval_id=template)
        assert found["vector"][0] == 1.0

    # And one that does not fail leaves only the new vector, under either key.
    new = {**row, "column_name": "q"}
    vectors.bulk_upsert_vectors("ground_truths", template, [unit(768, 0, 1.0)], [new], ["item_id"])
    vectors.upsert_vector(
        "syn", template, unit(768, 0, 1.0), chunk(org, "new", item_id="i"), ["item_id"]
    )
    for table in ("ground_truths", "syn"):
        [found] = vectors._matching_rows(table, {"organization_id": org}, eval_id=template)
        assert found["vector"][:2] == [0.0, 1.0]


def test_maintenance_never_brings_a_deleted_vector_back(server, vectors):
    from model_hub.tasks import optimize_vector_tables as task

    org, kb = uid("org-late"), str(uuid.uuid4())
    item = {**chunk(org, "a"), "chunk_text": "secret text"}
    vectors.upsert_vector("syn", kb, unit(384, 1.0), item, [])
    [stored] = vectors._matching_rows("syn", {"organization_id": org})
    vectors.mark_deleted_by_metadata("syn", {"organization_id": org}, eval_id=kb)

    result = task.optimize_vector_tables_task()
    assert (result["succeeded"], result["failed"]) == (len(task.COMPACTED_TABLES), 0)

    # The write that stored it arrives again: a retry whose first answer was lost.
    server.client.insert_rows("syn", [stored])
    assert vectors._matching_rows("syn", {"organization_id": org}) == []

    # What stays of a deleted chunk is its ids.
    seen = []
    write = vectors._write_rows
    vectors._write_rows = lambda table, rows: seen.extend(rows) or write(table, rows)
    vectors.upsert_vector("syn", kb, unit(384, 1.0), item, [])
    assert "secret" in json.dumps(seen)
    seen.clear()
    vectors.mark_deleted_by_metadata("syn", {"organization_id": org}, eval_id=kb)
    assert "secret" not in json.dumps(seen)
    assert [(row["vector"], row["is_deleted"]) for row in seen] == [([], 1)]


def test_maintenance_that_misses_a_table_fails(server, monkeypatch):
    from model_hub.tasks import optimize_vector_tables as task

    monkeypatch.setattr(
        task.optimize_vector_tables,
        "__kwdefaults__",
        {"tables": ("no_such_vector_table", "f6_grouping_features"), "client": None},
    )
    with pytest.raises(task.VectorTableOptimizeError, match=r": no_such_vector_table$"):
        task.optimize_vector_tables_task()


# -- embeddings ------------------------------------------------------------------

# The meaning of a text, for the stub: how much of it is about refunds.
MEANING = {
    "refund policy": (1.0, 0.0),
    "refunds take five days": (1.0, 0.05),
    "enterprise refunds": (1.0, 0.1),
    "shipping times": (0.5, 1.0),
    "opening hours": (0.2, 1.0),
    "kubernetes nodes": (0.0, 1.0),
    "gpu drivers": (-0.5, 1.0),
}


@pytest.fixture
def embeddings(server, monkeypatch):
    """The embedding manager with a model whose answers are known."""
    from agentic_eval.core.embeddings import embedding_manager as module

    model = SimpleNamespace(dim=384, texts=[], failing=set())

    def embed(text):
        model.texts.append(text)
        if text in model.failing:
            raise RuntimeError("the model is gone")
        return unit(model.dim, *MEANING.get(text, (0.3, 0.3)))

    monkeypatch.setattr(module.ModelManager, "text_model", property(lambda _: embed))
    for name in ("embedding_manager", "serving_client"):
        monkeypatch.setattr(
            f"agentic_eval.core.embeddings.{name}.serving_available", lambda: True
        )
    model.module = module
    return model


def test_an_eval_without_feedback_embeds_nothing(embeddings):
    manager = embeddings.module.EmbeddingManager()
    template, org = str(uuid.uuid4()), uid("org-feedback")

    count = manager.get_feedback_count(template, org)
    assert (count, type(count)) == (0, int)
    asked = {"inputs": ["refund policy"], "input_cols": ["q"], "organization_id": org}
    assert manager.retrieve_avg_rag_based_examples(eval_id=template, **asked) == []
    assert embeddings.texts == []

    manager.db_client.upsert_vector(
        "feedbacks",
        template,
        unit(384, 1.0),
        {"organization_id": org, "feedback_id": "f", "feedback_input": "q", "item_id": "i"},
        [],
    )
    assert manager.get_feedback_count(template, org) == 1
    assert manager.retrieve_avg_rag_based_examples(eval_id=template, **asked) != []
    assert embeddings.texts == ["refund policy"]


@pytest.mark.parametrize("dim", [384, 768])
def test_a_knowledge_base_answers_with_its_most_relevant_chunks(embeddings, dim):
    from model_hub.utils.kb_indexer import KBIndexer

    embeddings.dim = dim
    indexer = KBIndexer.__new__(KBIndexer)
    indexer.embedding_manager = embeddings.module.EmbeddingManager()
    org, kb = uid("org-kb"), str(uuid.uuid4())
    texts = [text for text in MEANING if text != "refund policy"]
    ids = indexer.embedding_manager.parallel_process_metadata(
        eval_id=kb,
        metadatas=[chunk(org, text) for text in texts],
        inputs_formater=["chunk_text"],
        table_name="syn",
    )
    assert len(ids) == len(texts)
    names = {
        row["id"]: row["chunk_text"]
        for row in indexer.embedding_manager.db_client._matching_rows("syn", {}, eval_id=kb)
    }

    subset = indexer.get_subset_kb_id("refund policy", kb, org)
    assert names[subset[0]] == "refunds take five days"
    assert not {names[id_] for id_ in subset} & {"kubernetes nodes", "gpu drivers"}
    assert indexer.get_subset_kb_id("refund policy", kb, uid("org-kb-other")) == []

    # Within a threshold, the nearest come first too.
    close = indexer.get_data_subset_kb_id(["refund policy"], kb, top_k=1)
    assert [row["chunk_text"] for row in close] == ["refunds take five days"]
    found = indexer.search(kb, "refund policy", top_k=2)
    assert [row["chunk_text"] for row in found] == [
        "refunds take five days",
        "enterprise refunds",
    ]


# -- the schema ------------------------------------------------------------------


def test_the_cells_of_a_deleted_dataset_are_hidden(bare):
    from tracer.services.trajectdb.cdc_bootstrap import target_statements

    client = bare.client
    # The view as the first version of the file made it.
    client.command(target_statements()["pg_model_hub_cell"])
    client.command(
        "CREATE VIEW dataset_cells AS SELECT id, dataset_id FROM pg_model_hub_cell "
        "WHERE NOT ifNull(deleted, false)"
    )
    schema = SchemaApplier(TrajectDBHTTP(bare.url))
    schema.apply(selected=("006_cdc_dicts_and_views.sql",))

    for table in ("dataset", "column", "row"):
        client.insert_rows(
            f"pg_model_hub_{table}",
            [{"id": "live", "deleted": False}, {"id": "gone", "deleted": True}],
        )
    live = {"dataset_id": "live", "column_id": "live", "row_id": "live"}
    client.insert_rows(
        "pg_model_hub_cell",
        [
            {"id": "shown", **live, "value": "v"},
            {"id": "deleted", **live, "deleted": True},
            {"id": "of-dataset", **live, "dataset_id": "gone"},
            {"id": "of-column", **live, "column_id": "gone"},
            {"id": "of-row", **live, "row_id": "gone"},
            {"id": "ahead", **live, "dataset_id": "not-copied-yet"},
        ],
    )
    rows = client.query("SELECT id, value FROM dataset_cells ORDER BY id").rows
    assert rows == [("shown", "v")]
    # Restored in Postgres: the mirror copies the row again.
    client.insert_rows(
        "pg_model_hub_dataset", [{"id": "gone", "deleted": False, "_peerdb_version": 1}]
    )
    assert client.query("SELECT count() FROM dataset_cells").scalar() == 2

    # Pre-upgrade historical hard-deleted parent: tombstoned before 006 is
    # applied, so no MV feed ever saw it — fail-closed live-parent check still
    # excludes its cells after upgrade.
    client.insert_rows(
        "pg_model_hub_dataset",
        [{"id": "hist-gone", "deleted": False, "_peerdb_version": 1}],
    )
    client.insert_rows(
        "pg_model_hub_cell",
        [{"id": "hist-cell", **live, "dataset_id": "hist-gone", "value": "secret"}],
    )
    client.insert_rows(
        "pg_model_hub_dataset",
        [{"id": "hist-gone", "_peerdb_version": 2, "_peerdb_is_deleted": 1}],
    )
    schema.apply(selected=("006_cdc_dicts_and_views.sql",), force=True)
    hist_ids = [
        row[0]
        for row in client.query(
            "SELECT id FROM dataset_cells WHERE id = 'hist-cell'"
        ).rows
    ]
    assert hist_ids == []


def test_usage_ids_are_the_numbers_postgres_has(bare):
    client = bare.client
    client.command(
        "CREATE TABLE pg_usage_apicalllog (id String, _peerdb_version Int64 DEFAULT 0, "
        "_peerdb_is_deleted Int64 DEFAULT 0, api_call_type_id Nullable(String), "
        "config String DEFAULT '{}') ENGINE = ReplacingMergeTree(_peerdb_version, "
        "_peerdb_is_deleted) ORDER BY (id)"
    )
    client.insert_rows("pg_usage_apicalllog", [{"id": "100", "api_call_type_id": "7"}])
    schema = SchemaApplier(TrajectDBHTTP(bare.url))
    for _ in range(2):
        schema.apply(selected=("006_cdc_dicts_and_views.sql",), force=True)
    # The mirror sends the row again, and it replaces the converted one.
    client.insert_rows(
        "pg_usage_apicalllog", [{"id": 100, "_peerdb_version": 1, "api_call_type_id": 8}]
    )
    client.insert_rows("pg_usage_apicalllog", [{"id": 9}])
    read = "SELECT id, api_call_type_id FROM pg_usage_apicalllog"
    assert client.query(f"{read} ORDER BY id").rows == [(9, None), (100, 8)]
    asked = client.query(f"{read} WHERE id IN {{ids:Array(String)}}", {"ids": ["100"]})
    assert asked.rows == [(100, 8)]


def _command(url: str, *args: str) -> subprocess.CompletedProcess:
    keep = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    return subprocess.run(
        [sys.executable, "-m", "tracer.services.derived_metrics.schema_install", *args],
        cwd=BACKEND,
        env={**keep, "TRAJECTDB_URL": url, "METRICS_ENABLED": "1"},
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_an_install_has_the_metrics_schema(bare):
    from tfc.management.commands import bootstrap_install as bootstrap
    from tracer.services.derived_metrics import schema_install

    logged: list[str] = []
    bootstrap.trajectdb_schema(logged.append, 60)
    assert schema_install.missing() == []
    assert any("Metrics schema done" in line for line in logged)


def test_the_repair_command_repairs_and_says_so(bare):
    from tracer.services.derived_metrics import schema_install

    assert apply_schema(["--url", bare.url]) == 0
    assert schema_install.main(["--check"]) == 1
    # A process of its own: there nothing has loaded Django yet.
    done = _command(bare.url, "--apply")
    assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-1500:]
    assert "Metrics schema installed" in done.stdout
    assert schema_install.main(["--check"]) == 0


def test_the_metrics_view_shows_the_committed_result_of_a_run(bare, monkeypatch):
    from tracer.services.derived_metrics import schema_install, snapshots
    from tracer.services.derived_metrics.publication import MetricStore

    # The commits table and the view as the first version of the file made them.
    key = "org_id, workspace_id, project_id, metric_id, run_id"
    bare.client.command(
        f"CREATE TABLE derived_metric_commits ({' String, '.join(key.split(', '))} String, "
        "committed_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'), version UInt64 DEFAULT 0) "
        f"ENGINE = ReplacingMergeTree(version) ORDER BY ({key})"
    )
    assert schema_install.main(["--apply"]) == 0

    ids = {name: uuid.uuid4() for name in ("org", "workspace", "project")}
    run = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=ids["org"],
        workspace_id=ids["workspace"],
        project_id=ids["project"],
        definition=SimpleNamespace(metric_id=uuid.uuid4()),
    )
    scope = {f"{name}_id": str(value) for name, value in ids.items()}
    monkeypatch.setattr(
        snapshots, "scope_for", lambda _run: SimpleNamespace(parameters=lambda: dict(scope))
    )
    # The lock of the run's row in Postgres is not what this is about.
    monkeypatch.setattr(snapshots, "_write", lambda _store, _run, write, capturing: write())
    attempts = [uuid.uuid4(), uuid.uuid4()]
    at = AT.strftime("%Y-%m-%d %H:%M:%S")
    bare.client.insert_rows(
        "derived_metric_results",
        [
            {
                **scope, "metric_id": str(run.definition.metric_id), "run_id": str(run.id),
                "result_id": str(attempt), "value": value,
                "window_start": at, "window_end": at, "as_of": at,
            }
            for value, attempt in enumerate(attempts, 1)
        ],
    )  # fmt: skip
    shown = "SELECT result_id, value FROM derived_metrics"
    assert bare.client.query(shown).rows == []
    for value, attempt in enumerate(attempts, 1):
        # A repeated run commits again, and its newest commit is the one that counts.
        snapshots.write_commit(MetricStore(), run, attempt)
        assert bare.client.query(shown).rows == [(str(attempt), value)]


# -- evals -----------------------------------------------------------------------


def test_an_outage_is_never_an_empty_trace():
    from tracer.utils import eval as evals

    trace = SimpleNamespace(id=uid("t"), project_id=uid("p"), name="", created_at=None)
    session = SimpleNamespace(
        id=uid("s"), project_id=uid("p"), name="", bookmarked=False, created_at=None
    )
    with _application_on(f"http://127.0.0.1:{_free_port()}"):
        close_trajectdb_clients()
        try:
            with pytest.raises(TrajectDbError):
                evals.build_trace_context(trace)
            with pytest.raises(TrajectDbError):
                evals.build_session_context(session)
            # The digest path tells the judge that the context is missing.
            assert evals.build_trace_context(trace, digest=True) is None
        finally:
            close_trajectdb_clients()


def test_only_a_read_that_can_clear_is_retried(server):
    from tracer.services.eval_tasks.entries import writing_onto_entry
    from tracer.services.trajectdb.errors import TrajectDbUnavailableError
    from tracer.services.trajectdb.eval_loader import EvalTelemetryReadError, _read
    from tracer.utils.eval import _deferred_input_error

    def refused(read):
        with pytest.raises(EvalTelemetryReadError) as caught:
            _read("trace", read)
        return caught.value

    def busy():
        raise TrajectDbUnavailableError("busy")

    with writing_onto_entry(str(uuid.uuid4())):
        assert isinstance(_deferred_input_error(refused(busy)), EvalTelemetryReadError)
        # A statement the server refuses is refused the next time too.
        wrong = refused(lambda: server.client.query("SELECT no_such_function(1)"))
        assert _deferred_input_error(wrong) is None
    # Nothing retries a run outside the engine.
    assert _deferred_input_error(refused(busy)) is None


# -- with Postgres ---------------------------------------------------------------


def _models() -> list:
    """The models these tests store, and every model they refer to."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from model_hub.models.develop_dataset import Cell
    from model_hub.models.evals_metric import EvalGroundTruth
    from model_hub.models.run_prompt import PromptVersion
    from simulate.models import CallExecution, HostedHarnessJob
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.dataset_import import DatasetImportReceipt
    from tracer.models.observation_span import EvalLogger

    pending: list = [
        OrganizationMembership,
        WorkspaceMembership,
        Cell,
        EvalGroundTruth,
        PromptVersion,
        CallExecution,
        HostedHarnessJob,
        CustomEvalConfig,
        DatasetImportReceipt,
        EvalLogger,
    ]
    found: list = []
    while pending:
        model = pending.pop()._meta.concrete_model
        if model in found or not model._meta.managed:
            continue
        found.append(model)
        pending.extend(model._meta.parents)
        for field in (*model._meta.local_fields, *model._meta.local_many_to_many):
            if field.remote_field and field.remote_field.model:
                pending.append(field.remote_field.model)
        for field in model._meta.local_many_to_many:
            if not field.remote_field.through._meta.auto_created:
                pending.append(field.remote_field.through)
    return found


@pytest.fixture(scope="module")
def postgres(server, request):
    from django.db import connection

    # pytest-django refuses every database it did not make itself.
    if request.config.pluginmanager.hasplugin("django"):
        blocker = request.getfixturevalue("django_db_blocker")
        blocker.unblock()
        request.addfinalizer(blocker.restore)

    initdb = shutil.which("initdb") or "/opt/homebrew/bin/initdb"
    if not Path(initdb).is_file():
        pytest.skip("no PostgreSQL server binaries")
    tools = Path(initdb).parent
    # A socket path has to stay short.
    folder = Path(tempfile.mkdtemp(prefix="w5pg-", dir="/tmp"))
    port = _free_port()

    def run(tool: str, *args: str) -> None:
        command = [str(tools / tool), *args]
        subprocess.run(command, check=True, capture_output=True, timeout=60)

    run("initdb", "-D", str(folder / "pg"), "-U", "w5", "--auth=trust", "-E", "UTF8")
    options = f"-p {port} -c listen_addresses=127.0.0.1 -c fsync=off -k {folder}"
    log = str(folder / "pg.log")
    run("pg_ctl", "-D", str(folder / "pg"), "-w", "-l", log, "-o", options, "start")
    connection.close()
    before = dict(connection.settings_dict)
    connection.settings_dict.update(
        HOST="127.0.0.1", PORT=str(port), NAME="postgres", USER="w5", PASSWORD="",
        TEST={}, CONN_MAX_AGE=0,
    )  # fmt: skip
    try:
        with connection.schema_editor() as editor:
            editor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            for model in _models():
                editor.create_model(model)
        yield connection
    finally:
        connection.close()
        connection.settings_dict.clear()
        connection.settings_dict.update(before)
        run("pg_ctl", "-D", str(folder / "pg"), "-m", "immediate", "stop")
        shutil.rmtree(folder, ignore_errors=True)


class Lab:
    """One organization with a default and another workspace, and a project in each."""

    def __init__(self) -> None:
        from accounts.models import Organization, User
        from accounts.models.workspace import Workspace
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project

        name = uuid.uuid4().hex[:8]
        [self.org] = Organization.objects.bulk_create([Organization(name=f"w5-{name}")])
        [self.user] = User.objects.bulk_create(
            [User(email=f"{name}@example.com", name="W5", organization=self.org)]
        )
        self.home, self.side = Workspace.objects.bulk_create(
            [
                Workspace(
                    name=label,
                    organization=self.org,
                    is_default=label == "home",
                    is_active=True,
                    created_by=self.user,
                )
                for label in ("home", "side")
            ]
        )
        self.project, self.side_project = Project.no_workspace_objects.bulk_create(
            [
                Project(
                    name=f"p-{space.name}",
                    organization=self.org,
                    workspace=space,
                    model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                    trace_type="observe",
                )
                for space in (self.home, self.side)
            ]
        )

    def scope(self) -> Any:
        """The prompt reads as this organization's home workspace sees them."""
        from unittest.mock import patch

        resolved = (self.user, self.org, self.home, True)
        return patch(
            "model_hub.utils.workspace_scope._resolve_scope", lambda _request: resolved
        )


@pytest.fixture
def lab(postgres):
    return Lab()


def store(client: TrajectDbClient, project: Any, *spans: dict[str, Any]) -> None:
    client.insert_rows(
        "spans",
        [
            span_row(
                {
                    **dict.fromkeys(SPAN_FIELDS),
                    "project_id": str(project.id),
                    "org_id": str(project.organization_id),
                    "name": "span",
                    "observation_type": "llm",
                    "start_time": AT,
                    "end_time": (span.get("start_time") or AT) + S,
                    "latency_ms": 1000,
                    "status": "OK",
                    "created_at": AT,
                    "updated_at": AT,
                    **span,
                },
                ingested_at_ns=epoch_ns(AT + S),
            )
            for span in spans
        ],
    )


# Recordings in datasets.


class Call:
    """A simulated call whose run keeps artifacts at ``level``, and its trace."""

    def __init__(self, lab: Lab, client: TrajectDbClient, level: str) -> None:
        from simulate.models import (
            AgentDefinition,
            CallExecution,
            HostedHarnessJob,
            RunTest,
            Scenarios,
            SimulatorAgent,
            TestExecution,
        )

        tenant = {"organization": lab.org, "workspace": lab.home}

        def stored(model: Any, /, **fields: Any) -> Any:
            manager = getattr(model, "no_workspace_objects", model.objects)
            [row] = manager.bulk_create([model(**fields)])
            return row

        agent = stored(
            AgentDefinition,
            agent_name="agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            **tenant,
        )
        caller = stored(
            SimulatorAgent, name="s", prompt="p", voice_provider="elevenlabs",
            voice_name="marissa", model="gpt-4", **tenant,
        )  # fmt: skip
        run = stored(
            RunTest, name="run", agent_definition=agent, simulator_agent=caller, **tenant
        )
        execution = stored(
            TestExecution, run_test=run, status=TestExecution.ExecutionStatus.COMPLETED,
            simulator_agent=caller, agent_definition=agent,
        )  # fmt: skip
        scenario = stored(
            Scenarios, name="x", description="d", source="s", agent_definition=agent,
            scenario_type=Scenarios.ScenarioTypes.DATASET, **tenant,
        )  # fmt: skip
        self.call = stored(CallExecution, test_execution=execution, scenario=scenario)
        stored(
            HostedHarnessJob, run_id=uuid.uuid4(), idempotency_key=str(uuid.uuid4()),
            request_digest="d", schema_version="1", payload={}, seed=1, scenario_count=1,
            artifact_level=level, max_artifact_bytes=1, run_test=run,
            deadline_at=datetime.now(UTC) + timedelta(hours=1), test_execution=execution,
            **tenant,
        )  # fmt: skip
        self.url = f"https://rec.example.com/{level}-{self.call.id}.wav"
        self.trace, self.root = str(uuid.uuid4()), uuid.uuid4().hex[:16]
        self.child = uuid.uuid4().hex[:16]
        self.session = str(uuid.uuid4())
        link = {"fi.simulator.call_execution_id": str(self.call.id)}
        common = {"trace_id": self.trace, "trace_session_id": self.session}
        store(
            client,
            lab.project,
            {
                **common,
                "id": self.root,
                "observation_type": "conversation",
                "input": "hi",
                "output": json.dumps({"text": "bye", "audio": self.url}),
                "span_attributes": {**link, "recording_url": self.url, "turns": 3},
            },
            # It names no call itself: the trace decides.
            {
                **common,
                "id": self.child,
                "parent_span_id": self.root,
                "observation_type": "tts",
                "output": f"played {self.url} twice",
            },
        )


@pytest.fixture
def calls(server, lab):
    return SimpleNamespace(
        kept=Call(lab, server.client, "traces-and-recordings"),
        dropped=Call(lab, server.client, "metadata-only"),
    )


def _dataset(lab: Lab, *fields: str) -> tuple[Any, list[dict[str, str]]]:
    from model_hub.models.develop_dataset import Column, Dataset

    [dataset] = Dataset.no_workspace_objects.bulk_create(
        [Dataset(name=uuid.uuid4().hex, organization=lab.org, workspace=lab.home, user=lab.user)]
    )
    columns = Column.no_workspace_objects.bulk_create(
        [Column(name=field, data_type="text", dataset=dataset, source="OTHERS") for field in fields]
    )
    return dataset, [
        {"column_id": str(column.id), "span_field": column.name} for column in columns
    ]


def _cells(dataset: Any) -> dict[tuple[int, str], str]:
    from model_hub.models.develop_dataset import Cell

    return {
        (cell.row.order, cell.column.name): cell.value
        for cell in Cell.objects.filter(dataset=dataset).select_related("row", "column")
    }


FIELDS = ("span_attributes", "output", "input", "child_spans", "metadata", "attrs_string")


def test_an_import_leaves_withheld_recordings_out(lab, calls):
    from tracer.tasks.dataset import write_spans_to_dataset

    dataset, mapping = _dataset(lab, *FIELDS)
    kept, dropped = calls.kept, calls.dropped
    write_spans_to_dataset(
        [kept.root, dropped.root, dropped.child],
        str(dataset.id),
        mapping,
        project_id=str(lab.project.id),
        org_id=str(lab.org.id),
    )
    cells = _cells(dataset)
    assert len(cells) == 3 * len(FIELDS)
    first = min(order for order, _ in cells)
    assert json.loads(cells[first, "span_attributes"])["recording_url"] == kept.url
    assert kept.url in cells[first, "output"] and kept.url in cells[first, "child_spans"]
    assert dropped.url not in json.dumps(list(cells.values()), default=str)
    assert "https:" not in json.dumps(
        [value for (order, _), value in cells.items() if order != first]
    )
    # Everything else of the row is there.
    assert json.loads(cells[first + 1, "span_attributes"])["turns"] == 3
    assert json.loads(cells[first + 1, "output"])["text"] == "bye"
    assert cells[first + 1, "input"] == "hi"
    assert cells[first + 2, "output"].split() == ["played", "twice"]


def test_a_bulk_import_leaves_withheld_recordings_out(lab, calls):
    from tracer.services.dataset_bulk import import_spans_bulk

    dataset, mapping = _dataset(lab, "span_attributes")
    result = import_spans_bulk(
        dataset_id=dataset.id,
        project_id=str(lab.project.id),
        organization=lab.org,
        workspace=lab.home,
        span_ids=[calls.kept.root, calls.dropped.root],
        column_span_mapping=mapping,
    )
    assert result["added"] == 2
    values = "".join(_cells(dataset).values())
    assert calls.kept.url in values and calls.dropped.url not in values


def test_reviewed_imports_leave_withheld_recordings_out(lab, calls):
    from unittest.mock import patch

    from model_hub.services import dataset_imports

    kept, dropped = calls.kept, calls.dropped
    # The ids of the traces are resolved by the route's own check.
    with patch("tracer.views.dataset._root_span_ids_for_trace_ids", lambda *_: [kept.root, dropped.root]):
        rows = dataset_imports.trace_rows(None, lab.project, {"trace_ids": ["x"]})
    assert [row["trace_id"] for row in rows] == [kept.trace, dropped.trace]
    assert rows[0]["output"]["audio"] == kept.url
    assert dropped.url not in json.dumps(rows) and rows[1]["output"]["text"] == "bye"

    rows = dataset_imports._session_export(lab.project, [dropped.session, kept.session])
    assert rows[1]["turns"][0]["output"]["audio"] == kept.url
    assert dropped.url not in json.dumps(rows, default=str)
    assert rows[0]["turns"][0]["input"] == "hi"

    item = {"span_id": "s", "output": f"see {dropped.url}", "metadata": {"u": dropped.url}}
    values = dataset_imports._copied_trace_values(
        lab.project,
        [{**item, "trace_id": dropped.trace}],
        [{"field": "output"}, {"field": "metadata"}, {"empty": True}],
    )
    assert len(values) == 2 and dropped.url not in json.dumps(list(values.values()))


def test_an_import_without_a_verdict_writes_nothing(lab, calls, monkeypatch):
    from tracer.services import simulation_recordings
    from tracer.services.trajectdb.errors import TrajectDbUnavailableError
    from tracer.tasks.dataset import write_spans_to_dataset

    def fail(*_args, **_kwargs):
        raise simulation_recordings.TraceEvidenceUnavailable("no answer")

    monkeypatch.setattr(simulation_recordings, "read_trace_evidence", fail)
    scope = {"project_id": str(lab.project.id), "org_id": str(lab.org.id)}
    dataset, mapping = _dataset(lab, "span_attributes")
    with pytest.raises(TrajectDbUnavailableError):
        write_spans_to_dataset([calls.dropped.root], str(dataset.id), mapping, **scope)
    assert _cells(dataset) == {}
    # A value without a URL needs none.
    dataset, mapping = _dataset(lab, "input")
    write_spans_to_dataset([calls.dropped.root], str(dataset.id), mapping, **scope)
    assert list(_cells(dataset).values()) == ["hi"]


# Ground truth.


@pytest.mark.parametrize("with_item_id", [False, True])
def test_a_failed_reembed_keeps_the_earlier_vectors(lab, embeddings, with_item_id):
    from model_hub.models.evals_metric import EvalGroundTruth, EvalTemplate
    from model_hub.services.ground_truth_service import GroundTruthService

    [template] = EvalTemplate.no_workspace_objects.bulk_create(
        [EvalTemplate(name=uuid.uuid4().hex, organization=lab.org, workspace=lab.home)]
    )
    texts = ["refunds take five days", "shipping times", "opening hours"]
    data = [{"question": text, "answer": text.upper()} for text in texts]
    if with_item_id:
        data = [{**row, "item_id": f"row-{index}"} for index, row in enumerate(data)]
    [truth] = EvalGroundTruth.objects.bulk_create(
        [
            EvalGroundTruth(
                eval_template=template,
                name="gt",
                columns=list(data[0]),
                data=data,
                row_count=len(data),
                variable_mapping={"q": "question"},
                organization=lab.org,
                workspace=lab.home,
            )
        ]
    )
    store_ = embeddings.module.TrajectDBVectorDB()

    def live() -> dict[str, str]:
        rows = store_._matching_rows("ground_truths", {}, eval_id=str(template.id))
        return {row["id"]: json.loads(row["metadata_json"])["question"] for row in rows}

    def embed():
        return GroundTruthService.embed_dataset(gt=truth)

    assert embed().status == EvalGroundTruth.EmbeddingStatus.COMPLETED
    before = live()
    assert sorted(before.values()) == sorted(texts)

    embeddings.failing = {"opening hours"}
    failed = embed()
    assert failed.status == EvalGroundTruth.EmbeddingStatus.FAILED
    assert "2 of 3" in failed.error
    assert live() == before

    embeddings.failing = set()
    assert embed().status == EvalGroundTruth.EmbeddingStatus.COMPLETED
    after = live()
    assert sorted(after.values()) == sorted(texts)
    assert not set(after) & set(before)
    truth.refresh_from_db()
    rows, _ = GroundTruthService.retrieve_few_shot(gt=truth, inputs={"q": "refund policy"})
    assert [row["answer"] for row in rows] == ["REFUNDS TAKE FIVE DAYS"]


# Prompt metrics.


class Prompt:
    """A template with two versions and a label, and the spans that used it."""

    def __init__(self, lab: Lab, client: TrajectDbClient) -> None:
        from model_hub.models.evals_metric import EvalTemplate
        from model_hub.models.prompt_label import PromptLabel
        from model_hub.models.run_prompt import PromptTemplate, PromptVersion
        from tracer.models.custom_eval_config import CustomEvalConfig

        self.name = f"support \"größe\" {uuid.uuid4().hex[:6]}"
        [self.template] = PromptTemplate.no_workspace_objects.bulk_create(
            [
                PromptTemplate(
                    name=self.name, organization=lab.org, workspace=lab.home,
                    created_by=lab.user,
                )
            ]
        )  # fmt: skip
        self.v1, self.v2 = PromptVersion.objects.bulk_create(
            [
                PromptVersion(original_template=self.template, template_version=version)
                for version in ("v1", "v2")
            ]
        )
        PromptVersion.objects.filter(id=self.v1.id).update(created_at=AT - 9 * S)
        PromptVersion.objects.filter(id=self.v2.id).update(created_at=AT)
        [self.label] = PromptLabel.no_workspace_objects.bulk_create(
            [PromptLabel(name=f"live-{uuid.uuid4().hex[:6]}", type="custom",
                         organization=lab.org, workspace=lab.home)]
        )  # fmt: skip
        self.traces = [str(uuid.uuid4()) for _ in range(8)]

        def sent(version="v1", label=None, name=None):
            # As the collector stores what the SDK sent: names, no id.
            return {
                "gen_ai.prompt.template.name": name or self.name,
                "gen_ai.prompt.template.version": version,
                "gen_ai.prompt.template.label": label or self.label.name,
            }

        def one(index, **fields):
            tokens = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}
            return {
                "id": f"{index + 1:016x}", "trace_id": self.traces[index], "cost": 0.02,
                "input": json.dumps({"q": index}), "output": f"answer {index}",
                "start_time": AT + index * S, "name": f"call-{index}", **tokens, **fields,
            }  # fmt: skip

        store(
            client,
            lab.project,
            one(0, span_attributes=sent()),
            one(1, span_attributes=sent(), latency_ms=3000, end_time=AT + 4 * S, cost=0.04,
                prompt_tokens=20, total_tokens=24, trace_id=self.traces[0]),
            # Linked by the backend: ids, and no name.
            one(2, prompt_version_id=str(self.v2.id), prompt_label_id=str(self.label.id)),
            one(3, span_attributes=sent("v2")),
            # Not this prompt, not a model call, no such version, an unknown label.
            one(4, span_attributes=sent(name="another prompt")),
            one(5, span_attributes=sent(), observation_type="chain"),
            one(6, span_attributes=sent("v9")),
            one(7, span_attributes=sent(label="nobody made this")),
        )  # fmt: skip
        # The same name in another workspace is another prompt.
        store(client, lab.side_project, {**one(0, span_attributes=sent()), "id": "side"})

        kinds = {
            "score": ("score", []),
            "passed": ("Pass/Fail", []),
            "tone": ("choices", ["warm", "cold"]),
        }
        self.configs = {}
        for name, (output, choices) in kinds.items():
            [judge] = EvalTemplate.no_workspace_objects.bulk_create(
                [
                    EvalTemplate(
                        name=uuid.uuid4().hex, organization=lab.org, workspace=lab.home,
                        config={"output": output}, choices=choices,
                    )
                ]
            )  # fmt: skip
            [self.configs[name]] = CustomEvalConfig.objects.bulk_create(
                [CustomEvalConfig(name=name, eval_template=judge, project=lab.project)]
            )
        self.ids = {name: str(config.id) for name, config in self.configs.items()}
        rows = []

        def run(index, name, at=AT, **output):
            rows.append(
                {
                    "id": str(uuid.uuid4()), "_peerdb_version": 1, "target_type": "span",
                    "status": "completed", "error": False, "deleted": False,
                    "observation_span_id": f"{index + 1:016x}",
                    "trace_id": self.traces[0 if index == 1 else index],
                    "custom_eval_config_id": self.ids[name],
                    "created_at": at.isoformat(sep=" "), **output,
                }
            )  # fmt: skip

        run(0, "score", output_float=0.2, at=AT - S)
        run(0, "score", output_float=0.8)
        run(1, "score", output_float=0.5)
        run(1, "score", output_float=0.0, status="failed")
        run(0, "passed", output_bool=True)
        run(1, "passed", output_bool=False)
        run(0, "tone", output_str_list='["warm"]')
        run(1, "tone", output_str_list='["warm", "cold"]')
        # Another customer's eval of a span with the same id, and no trace named.
        run(0, "score", output_float=1.0)
        rows[-1].update(custom_eval_config_id=str(uuid.uuid4()), trace_id=None)
        self.foreign = rows[-1]["custom_eval_config_id"]
        client.insert_rows("pg_tracer_eval_logger", rows)

    def aggregate(self, lab: Lab, *filters: dict, **page: int) -> dict[str, Any]:
        from model_hub.schema.prompt.prompt_metrics import FetchPromptMetricsRequest
        from model_hub.services.prompt_metrics import fetch_prompt_metrics

        with lab.scope():
            return fetch_prompt_metrics(
                FetchPromptMetricsRequest(
                    prompt_template_id=str(self.template.id),
                    organization_id=str(lab.org.id),
                    filters=list(filters),
                    **page,
                )
            )

    def spans(self, lab: Lab, *filters: dict, search=None, **page: int) -> dict[str, Any]:
        from model_hub.schema.prompt.prompt_metrics import FetchPromptSpanMetricsRequest
        from model_hub.services.prompt_metrics import fetch_prompt_metrics_span_view

        with lab.scope():
            return fetch_prompt_metrics_span_view(
                FetchPromptSpanMetricsRequest(
                    prompt_template_id=str(self.template.id),
                    organization_id=str(lab.org.id),
                    filters=list(filters),
                    search_term=search,
                    **page,
                )
            )

    def found(self, lab: Lab, *filters: dict, **options: Any) -> list[str]:
        return [row["name"] for row in self.spans(lab, *filters, **options)["table"]]


@pytest.fixture
def prompt(server, lab):
    return Prompt(lab, server.client)


def where(column: str, kind: str, op: str, value: Any) -> dict[str, Any]:
    return {
        "column_id": column,
        "filter_config": {"filter_type": kind, "filter_op": op, "filter_value": value},
    }


def test_prompt_metrics_count_the_spans_the_collector_stored(lab, prompt):
    table = prompt.aggregate(lab)
    assert table["metadata"]["total_rows"] == 2
    newest, first = table["table"]
    assert (newest["prompt_template_version"], newest["total_spans"]) == ("v2", 2)
    ids = prompt.ids
    assert {key: first[key] for key in first if key not in ("first_used", "last_used")} == {
        "prompt_version_id": str(prompt.v1.id),
        "prompt_template_version": "v1",
        "prompt_label_id": str(prompt.label.id),
        "prompt_label_name": prompt.label.name,
        "avg_latency": 2000.0,
        "avg_input_tokens": 15.0,
        "avg_output_tokens": 4.0,
        "avg_cost": 0.03,
        "total_spans": 2,
        "unique_traces": 1,
        # Every run counts here: 0.2, 0.8 and 0.5.
        ids["score"]: 50.0,
        ids["passed"]: 50.0,
        f"{ids['tone']}**warm": 100.0,
        f"{ids['tone']}**cold": 50.0,
    }
    assert first["first_used"].startswith("2026-12-01T10:00:00")
    assert first["last_used"].startswith("2026-12-01T10:00:01")
    assert newest[ids["score"]] is None
    # The columns name the evals the spans have.
    assert {column["id"] for column in table["config"]} >= {ids["score"], ids["passed"]}


@pytest.mark.parametrize(
    ("column", "kind", "op", "value", "versions"),
    [
        ("prompt_template_version", "text", "equals", "v1", ["v1"]),
        ("prompt_template_version", "text", "not_equals", "v1", ["v2"]),
        ("avg_latency", "number", "greater_than", 1500, ["v1"]),
        ("avg_cost", "number", "between", [0.0, 0.025], ["v2"]),
        ("unique_traces", "number", "equals", 2, ["v2"]),
        ("first_used", "datetime", "equals", "2026-12-01", ["v2", "v1"]),
        ("last_used", "datetime", "greater_than", "2026-12-01", []),
        ("score", "number", "greater_than_or_equal", 50, ["v1"]),
        ("score", "number", "less_than", 50, []),
        ("tone**cold", "number", "equals", 50, ["v1"]),
    ],
)
def test_prompt_metrics_filters(lab, prompt, column, kind, op, value, versions):
    name, *choice = column.split("**")
    column = "**".join([prompt.ids.get(name, name), *choice])
    result = prompt.aggregate(lab, where(column, kind, op, value))
    assert [row["prompt_template_version"] for row in result["table"]] == versions
    assert result["metadata"]["total_rows"] == len(versions)


def test_prompt_metrics_read_the_evals_of_their_own_projects_only(lab, prompt):
    from model_hub.services.prompt_metrics import PromptSpans

    with lab.scope():
        spans = PromptSpans(prompt.template)
        assert {config for _, config in spans.eval_averages} == set(prompt.ids.values())
        # Not read at all, rather than left out afterwards.
        assert prompt.foreign not in spans._eval_config_ids


def test_a_bulk_import_waits_for_the_recordings_once(lab, calls, monkeypatch):
    from tracer.services import dataset_recordings
    from tracer.tasks.dataset import write_spans_to_dataset

    monkeypatch.setattr(dataset_recordings, "TRACES_PER_READ", 1)
    walls = []
    read = dataset_recordings.recordings.read_trace_evidence

    def recorded(keys, **options):
        walls.append(id(options["deadline"]))
        return read(keys, **options)

    monkeypatch.setattr(dataset_recordings.recordings, "read_trace_evidence", recorded)
    dataset, mapping = _dataset(lab, "output")
    write_spans_to_dataset(
        [calls.kept.root, calls.dropped.root],
        str(dataset.id),
        mapping,
        project_id=str(lab.project.id),
        org_id=str(lab.org.id),
    )
    assert len(walls) == 2 and len(set(walls)) == 1


def test_prompt_metrics_pages_keep_the_total(lab, prompt):
    page = prompt.aggregate(lab, page_number=1, page_size=1)
    assert [row["prompt_template_version"] for row in page["table"]] == ["v1"]
    assert page["metadata"]["total_rows"] == 2
    beyond = prompt.aggregate(lab, page_number=5, page_size=10)
    assert (beyond["table"], beyond["metadata"]["total_rows"]) == ([], 2)


def test_prompt_spans_are_listed_with_their_newest_evals(lab, prompt):
    result = prompt.spans(lab)
    assert result["metadata"]["total_rows"] == 4
    rows = {row["name"]: row for row in result["table"]}
    assert list(rows) == ["call-3", "call-2", "call-1", "call-0"]
    ids = prompt.ids
    assert (rows["call-0"][ids["score"]], rows["call-0"][ids["passed"]]) == (80.0, True)
    assert rows["call-1"][ids["passed"]] is False
    assert rows["call-1"][ids["tone"]] == ["warm", "cold"]
    assert ids["score"] not in rows["call-2"]
    assert rows["call-0"]["input"] == {"q": 0} and rows["call-0"]["output"] == "answer 0"
    assert rows["call-2"]["prompt_template_version"] == "v2"
    assert rows["call-2"]["prompt_label_name"] == prompt.label.name
    assert {row["project_id"] for row in rows.values()} == {str(lab.project.id)}
    second = prompt.spans(lab, page_number=1, page_size=3)
    assert [row["name"] for row in second["table"]] == ["call-0"]
    assert second["metadata"]["total_rows"] == 4


def test_prompt_span_filters(lab, prompt):
    def found(column, kind, op, value):
        return prompt.found(lab, where(prompt.ids.get(column, column), kind, op, value))

    assert found("name", "text", "ends_with", "L-1") == ["call-1"]
    assert found("name", "text", "not_contains", "call-1") == ["call-3", "call-2", "call-0"]
    assert found("name", "text", "equals", "call-1, call-2") == ["call-2", "call-1"]
    assert found("output", "text", "contains", "ANSWER 2") == ["call-2"]
    assert found("output", "text", "contains", "' OR 1 = 1 --") == []
    assert found("prompt_template_version", "text", "equals", "v2") == ["call-3", "call-2"]
    assert found("trace_id", "text", "equals", prompt.traces[0]) == ["call-1", "call-0"]
    assert found("created_at", "datetime", "equals", "2026-12-01") == [
        "call-3", "call-2", "call-1", "call-0",
    ]  # fmt: skip
    assert found("created_at", "datetime", "less_than", "2026-12-01") == []
    # The newest run of call-0 scored 80, an earlier one 20.
    assert found("score", "number", "greater_than", 60) == ["call-0"]
    assert found("score", "number", "less_than", 60) == ["call-1"]
    assert found("score", "number", "not_between", [70, 90]) == ["call-1"]
    assert found("passed", "boolean", "equals", True) == ["call-0"]
    assert found("passed", "boolean", "not_equals", True) == ["call-1"]
    assert found("tone", "array", "contains", ["cold"]) == ["call-1"]
    assert found("tone", "array", "not_contains", ["cold"]) == ["call-0"]
    assert prompt.found(lab, search="V2") == ["call-3", "call-2"]
    assert prompt.found(lab, search="call-0") == ["call-0"]
    assert prompt.found(lab, search="nothing like it") == []


def test_prompt_spans_leave_withheld_recordings_out(server, lab, prompt):
    call = Call(lab, server.client, "metadata-only")
    store(
        server.client,
        lab.project,
        {
            "id": "of-a-call", "trace_id": call.trace, "parent_span_id": call.root,
            "name": "of a call", "output": f"heard {call.url}",
            "prompt_version_id": str(prompt.v1.id), "prompt_label_id": str(prompt.label.id),
        },
    )  # fmt: skip
    [row] = prompt.spans(lab, search="of a call")["table"]
    assert row["output"].strip() == "heard"


def test_prompt_metrics_say_when_they_cannot_be_read(lab, prompt):
    with _application_on(f"http://127.0.0.1:{_free_port()}"):
        close_trajectdb_clients()
        try:
            with pytest.raises(TrajectDbError):
                prompt.aggregate(lab)
        finally:
            close_trajectdb_clients()

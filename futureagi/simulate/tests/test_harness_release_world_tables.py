"""A world's tables read back from its SQLite file, whatever their names."""

import gzip
import hashlib
import io
import json
import re
import sqlite3
import tarfile
import tempfile
import uuid
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
from functools import partial
from types import SimpleNamespace

import pytest
from django.db import connection
from django.db.models import Func, IntegerField, JSONField
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.models import HostedHarnessConversation, HostedHarnessJob
from simulate.services import (
    harness_designs,
    harness_releases,
    harness_starting_records,
)
from simulate.services.harness_provider import HostedHarnessProvider, serialize_job
from simulate.services.harness_releases import _world_tables
from simulate.services.harness_versioning import review_items, world_sqlite
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_validation import validate_jsonb_strings


def test_world_tables_reads_a_table_whose_name_has_a_double_quote(tmp_path):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path)
    connection.execute('CREATE TABLE "a""b" (id INTEGER, label TEXT)')
    connection.executemany('INSERT INTO "a""b" VALUES (?, ?)', [(1, "x"), (2, "y")])
    connection.execute("CREATE TABLE plain (id INTEGER)")
    connection.execute("INSERT INTO plain VALUES (7)")
    connection.commit()
    connection.close()

    tables = _world_tables(path.read_bytes())

    assert [table["name"] for table in tables] == ['a"b', "plain"]
    assert [table["rows"] for table in tables] == [2, 1]
    quoted = tables[0]
    assert quoted["columns"] == ["id", "label"]
    assert quoted["types"] == {"id": "INTEGER", "label": "TEXT"}
    assert quoted["sample"] == [[1, "x"], [2, "y"]]


def test_world_tables_reads_a_world_with_a_pragma_table_info_view(tmp_path):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE plain (id INTEGER, label TEXT)")
    connection.execute("INSERT INTO plain VALUES (1, 'x')")
    connection.execute("CREATE VIEW pragma_table_info AS SELECT 1 AS x")
    connection.close()
    (table,) = _world_tables(path.read_bytes())
    assert (table["name"], table["rows"]) == ("plain", 1)
    assert table["types"] == {"id": "INTEGER", "label": "TEXT"}


def test_world_tables_leaves_no_journal_files_beside_a_wal_world(tmp_path, monkeypatch):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE plain (id INTEGER)")
    connection.execute("INSERT INTO plain VALUES (7)")
    connection.close()
    world = path.read_bytes()
    assert world[18:20] == b"\x02\x02"  # the header still marks WAL
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    (table,) = _world_tables(world)
    assert (table["name"], table["rows"], table["sample"]) == ("plain", 1, [[7]])
    assert list(scratch.iterdir()) == []


def test_sqlite_supports_the_pragmas_world_files_need():
    assert sqlite3.sqlite_version_info >= (3, 37, 0), (
        f"SQLite {sqlite3.sqlite_version} is older than 3.37: "
        "PRAGMA table_list, sqlite_schema or PRAGMA trusted_schema is unavailable"
    )


def test_template_columns_list_only_ordinary_tables_beside_fts(tmp_path, monkeypatch):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, note TEXT)")
        connection.execute("CREATE VIRTUAL TABLE notes USING fts5(body)")
        connection.commit()

    with world_sqlite.open_world(str(path)) as connection:
        assert world_sqlite.table_names(connection, virtual=False) == ["orders"]
        assert "notes_data" in world_sqlite.table_names(connection)
    release = _template_release(path.read_bytes(), monkeypatch)
    assert harness_releases.template_source_columns(release) == {
        "orders": [("id", "INTEGER", 1), ("note", "TEXT", 0)]
    }


def test_a_wide_table_is_still_shown_within_the_sample_budget(tmp_path, monkeypatch):
    path = tmp_path / "world.sqlite"
    fields = ", ".join(f"field_{i} INTEGER" for i in range(300))
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(f"CREATE TABLE items ({fields})")
        connection.execute("INSERT INTO items (field_0, field_299) VALUES (1, 2)")
    world = path.read_bytes()

    (table,) = _world_tables(world)

    assert len(table["columns"]) == 300
    assert (table["rows"], table["sample"]) == (1, [[1, *[None] * 298, 2]])
    release = _template_release(world, monkeypatch)
    assert len(harness_releases.template_source_columns(release)["items"]) == 300


def test_undecodable_column_name_keeps_contract_and_reports_unreadable_template(
    tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE items (label TEXT)")

    class UnreadableColumn(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql == 'SELECT * FROM "items" LIMIT 0':
                # sqlite3 decodes result column names when building the description.
                b"\xff".decode("utf-8")
            if sql == 'PRAGMA table_info("items")':
                # PRAGMA returns the column name as a TEXT value instead.
                sql = "SELECT 0, CAST(? AS TEXT) AS name, 'TEXT', 0, NULL, 0"
                parameters = (b"\xff",)
            return super().execute(sql, parameters)

    monkeypatch.setattr(
        sqlite3, "connect", partial(sqlite3.connect, factory=UnreadableColumn)
    )
    _assert_contract_only_and_template_invalid(path.read_bytes(), monkeypatch)


def _assert_contract_only_and_template_invalid(world, monkeypatch):
    release = _template_release(world, monkeypatch)
    ref = {"digest": release.digest, "object_key": release.object_key}
    monkeypatch.setattr(
        harness_releases.HarnessEnvironmentRelease.no_workspace_objects,
        "filter",
        lambda **_kwargs: SimpleNamespace(first=lambda: release),
    )
    job = SimpleNamespace(
        payload={"metadata": {"release_composition": {"environment": [ref]}}}
    )

    (contract,) = harness_releases.composition_stage_outputs(job)
    assert contract["kind"] == "contract"
    assert contract["data"]["data_schema"] == {}
    with pytest.raises(HostedHarnessError) as preview:
        _world_tables(world)
    with pytest.raises(HostedHarnessError) as template:
        harness_releases.template_source_columns(release)
    assert preview.value.code == template.value.code == "release_invalid"
    assert template.value.as_dict()["retryable"] is False


@pytest.fixture
def completed_composition(user, workspace, tmp_path, monkeypatch):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        for name in ("first", "second"):
            connection.execute(f"CREATE TABLE {name} (id INTEGER, label TEXT)")
            connection.execute(f"INSERT INTO {name} VALUES (1, 'available')")
    return _completed_composition(user, workspace, path.read_bytes(), monkeypatch)


def _completed_composition(user, workspace, world, monkeypatch):
    release = _template_release(world, monkeypatch)
    ref = {"digest": release.digest, "object_key": release.object_key}
    monkeypatch.setattr(
        harness_releases.HarnessEnvironmentRelease.no_workspace_objects,
        "filter",
        lambda **_kwargs: SimpleNamespace(first=lambda: release),
    )
    return HostedHarnessJob.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key="world-preview",
        request_digest="synthetic",
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now(),
        scenario_count=1,
        state=HostedHarnessJob.State.COMPLETED,
        payload={
            "source": {},
            "metadata": {"release_composition": {"environment": [ref]}},
        },
    )


@pytest.mark.django_db
def test_cached_release_world_respects_shared_sample_budget(
    completed_composition, monkeypatch
):
    job = completed_composition
    contract, world, stores = harness_releases.composition_stage_outputs(job)
    label = "x" * 60
    for table in world["data"]["tables"]:
        table["sample"] = [[1, label]]
    authored = {"id": "checkpoint", "kind": "environment", "data": {"note": label}}
    job.stage_outputs = [contract, world, stores, authored]
    job.save(update_fields=["stage_outputs"])
    job.refresh_from_db()
    budget = 100
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", budget)

    served = serialize_job(job)["stage_outputs"]
    job.refresh_from_db()
    assert job.stage_outputs == served
    assert [served[0], *served[2:]] == [contract, stores, authored]
    tables = served[1]["data"]["tables"]
    assert [(t["name"], t["rows"]) for t in tables] == [("first", 1), ("second", 1)]
    assert all(t["columns"] == ["id", "label"] for t in tables)
    assert all(t["types"] == {"id": "INTEGER", "label": "TEXT"} for t in tables)
    assert [t["sample"] for t in tables] == [[[1, label]], [[1, None]]]
    assert sum(len(json.dumps(t["sample"])) for t in tables) <= budget
    assert serialize_job(job)["stage_outputs"] == served


@pytest.mark.django_db
@pytest.mark.parametrize("view", ["list", "detail"])
@pytest.mark.parametrize(
    "state", [HostedHarnessJob.State.COMPLETED, HostedHarnessJob.State.RUNNING]
)
def test_job_reads_fetch_only_budgeted_release_samples(
    completed_composition, monkeypatch, view, state
):
    job = completed_composition
    contract, world, stores = harness_releases.composition_stage_outputs(job)
    first, second = world["data"]["tables"]
    retained = "first-label" * 5
    omitted = "large-cell" * 20
    first["sample"] = [[omitted, retained]]
    second["sample"] = [["encoded-" + "é" * 4, "later-label"]]
    authored = {
        "id": "checkpoint",
        "kind": "environment",
        "data": {"kind": "world", "tables": [{"sample": [["c" * 120]]}]},
    }
    stored = [contract, world, authored, stores]
    job.stage_outputs = stored
    job.state = state
    job.save(update_fields=["stage_outputs", "state"])
    conversation = HostedHarnessConversation.no_workspace_objects.create(
        job=job, organization=job.organization, workspace=job.workspace
    )
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", 100)
    decode = JSONField.from_db_value
    saw_preview = False

    def check_db_value(field, value, expression, connection):
        # Inspect the database result before Django decodes any selected JSON.
        nonlocal saw_preview
        raw = str(value)
        assert omitted not in raw
        assert "encoded-" not in raw
        saw_preview |= retained in raw
        return decode(field, value, expression, connection)

    with monkeypatch.context() as reading:
        reading.setattr(JSONField, "from_db_value", check_db_value)
        provider = HostedHarnessProvider()
        if view == "list":
            (row,) = provider.list(request).data
        else:
            row = provider.retrieve(request, job.pk).data

    assert saw_preview
    assert row["conversation"]["conversation_id"] == str(conversation.pk)
    served = row["stage_outputs"]
    assert [served[0], *served[2:]] == [contract, authored, stores]
    assert served[1] == {
        **world,
        "data": {
            **world["data"],
            "tables": [
                {**first, "sample": [[None, retained]]},
                {**second, "sample": [[None, "later-label"]]},
            ],
        },
    }
    job.refresh_from_db(fields=["stage_outputs"])
    assert job.stage_outputs == (
        served if state == HostedHarnessJob.State.COMPLETED else stored
    )


@pytest.mark.django_db
@pytest.mark.parametrize("view", ["list", "detail"])
def test_running_job_reads_never_load_the_stage_outputs_column(
    completed_composition, monkeypatch, view
):
    job = completed_composition
    contract, world, stores = harness_releases.composition_stage_outputs(job)
    contract["data"]["surface"] = {
        "sites": [{"host": "live.example.com", "mode": "live"}]
    }
    world["data"]["tables"][0]["sample"] = [["large-cell" * 2000, "label"]]
    job.stage_outputs = [contract, world, stores]
    job.state = HostedHarnessJob.State.RUNNING
    job.save(update_fields=["stage_outputs", "state"])
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", 100)
    reloaded = []
    refresh = HostedHarnessJob.refresh_from_db

    def spy_refresh(instance, using=None, fields=None, **kwargs):
        # A deferred attribute is loaded through refresh_from_db(fields=[name]).
        reloaded.append(fields)
        return refresh(instance, using=using, fields=fields, **kwargs)

    monkeypatch.setattr(HostedHarnessJob, "refresh_from_db", spy_refresh)
    provider = HostedHarnessProvider()
    with CaptureQueriesContext(connection) as captured:
        if view == "list":
            (row,) = provider.list(request).data
        else:
            row = provider.retrieve(request, job.pk).data

    column_reads = [
        query["sql"]
        for query in captured.captured_queries
        if re.match(r'SELECT "[^"]+"\."stage_outputs" FROM', query["sql"])
    ]
    assert column_reads == []
    assert not [fields for fields in reloaded if "stage_outputs" in (fields or [])]
    assert row["job"]["metadata"]["rl_blocked_reason"] == "live_site"


@pytest.mark.django_db
def test_detail_read_of_a_job_without_a_world_skips_the_preview_expression(
    completed_composition,
):
    job = completed_composition
    contract, _world, _stores = harness_releases.composition_stage_outputs(job)
    job.stage_outputs = [contract]
    job.state = HostedHarnessJob.State.RUNNING
    job.save(update_fields=["stage_outputs", "state"])
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    provider = HostedHarnessProvider()
    with CaptureQueriesContext(connection) as captured:
        row = provider.retrieve(request, job.pk).data

    assert not [
        query["sql"]
        for query in captured.captured_queries
        if "world_preview_cache" in query["sql"]
    ]
    assert row["stage_outputs"] == [contract]


def _plain_job(organization, workspace, *, idempotency_key, stage_outputs, created_at):
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=idempotency_key,
        request_digest="synthetic",
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now(),
        scenario_count=1,
        state=HostedHarnessJob.State.RUNNING,
        payload={"source": {}, "metadata": {}},
        stage_outputs=stage_outputs,
    )
    HostedHarnessJob.no_workspace_objects.filter(pk=job.pk).update(
        created_at=created_at
    )
    job.refresh_from_db(fields=["created_at"])
    return job


@pytest.mark.django_db
def test_list_read_of_jobs_without_a_world_skips_the_preview_expression(
    completed_composition,
):
    job = completed_composition
    contract, _world, _stores = harness_releases.composition_stage_outputs(job)
    job.stage_outputs = [contract]
    job.state = HostedHarnessJob.State.RUNNING
    job.save(update_fields=["stage_outputs", "state"])
    plain_job = _plain_job(
        job.organization,
        job.workspace,
        idempotency_key="plain-no-world",
        stage_outputs=[{"id": "contract", "kind": "contract", "data": {}}],
        created_at=job.created_at + timedelta(seconds=1),
    )
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    provider = HostedHarnessProvider()
    with CaptureQueriesContext(connection) as captured:
        rows = provider.list(request).data

    assert not [
        query["sql"]
        for query in captured.captured_queries
        if "world_preview_cache" in query["sql"]
    ]
    assert not [
        query["sql"]
        for query in captured.captured_queries
        if "set_config('jit'" in query["sql"]
    ]
    assert [row["job"]["job_id"] for row in rows] == [str(plain_job.pk), str(job.pk)]
    assert rows[1]["stage_outputs"] == [contract]


@pytest.mark.django_db
def test_list_read_projects_only_jobs_with_a_released_world_and_preserves_order(
    completed_composition, monkeypatch
):
    world_job = completed_composition
    contract, world, stores = harness_releases.composition_stage_outputs(world_job)
    omitted = "large-cell" * 20
    retained = "small-label"
    world["data"]["tables"][0]["sample"] = [[omitted, retained]]
    world_job.stage_outputs = [contract, world, stores]
    world_job.state = HostedHarnessJob.State.RUNNING
    world_job.save(update_fields=["stage_outputs", "state"])
    newer_plain = _plain_job(
        world_job.organization,
        world_job.workspace,
        idempotency_key="newer-plain",
        stage_outputs=[{"id": "contract", "kind": "contract", "data": {"n": 1}}],
        created_at=world_job.created_at + timedelta(seconds=1),
    )
    request = SimpleNamespace(
        organization=world_job.organization, workspace=world_job.workspace
    )
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", 100)
    provider = HostedHarnessProvider()
    with CaptureQueriesContext(connection) as captured:
        rows = provider.list(request).data

    preview_queries = [
        query["sql"]
        for query in captured.captured_queries
        if "world_preview_cache" in query["sql"]
    ]
    assert len(preview_queries) == 1
    assert (
        str(world_job.pk) in preview_queries[0]
        or world_job.pk.hex in preview_queries[0]
    )
    assert str(newer_plain.pk) not in preview_queries[0]
    assert newer_plain.pk.hex not in preview_queries[0]
    assert [row["job"]["job_id"] for row in rows] == [
        str(newer_plain.pk),
        str(world_job.pk),
    ]
    assert rows[0]["stage_outputs"] == newer_plain.stage_outputs
    assert rows[1]["stage_outputs"][1]["data"]["tables"][0]["sample"] == [
        [None, retained]
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("view", ["list", "detail"])
def test_world_preview_reads_disable_and_restore_pg_jit(completed_composition, view):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL JIT check")
    job = completed_composition
    contract, world, stores = harness_releases.composition_stage_outputs(job)
    job.stage_outputs = [contract, world, stores]
    job.state = HostedHarnessJob.State.RUNNING
    job.save(update_fields=["stage_outputs", "state"])
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    provider = HostedHarnessProvider()
    with connection.cursor() as cursor:
        cursor.execute("SHOW jit")
        original_jit = cursor.fetchone()[0]
        cursor.execute("SELECT set_config('jit', 'on', true)")
    try:
        with CaptureQueriesContext(connection) as captured:
            if view == "list":
                provider.list(request)
            else:
                provider.retrieve(request, job.pk)
        sqls = [query["sql"] for query in captured.captured_queries]
        off_idx = next(
            i for i, sql in enumerate(sqls) if "set_config('jit', 'off', true)" in sql
        )
        preview_idx = next(
            i for i, sql in enumerate(sqls) if "world_preview_cache" in sql
        )
        assert off_idx < preview_idx
        with connection.cursor() as cursor:
            cursor.execute("SHOW jit")
            assert cursor.fetchone()[0] == "on"
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('jit', %s, true)", [original_jit])


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("real", "extra_cached_row"), [(1e300, False), (1e-300, False), (None, True)]
)
def test_completed_composition_preserves_numeric_samples_on_cache_read(
    user, workspace, tmp_path, monkeypatch, real, extra_cached_row
):
    if real is not None:
        fields = ", ".join(f"n{i} REAL" for i in range(64))
        row = [real] * 64
    else:
        # No column affinity: keep each cell's SQLite storage class.
        fields = ", ".join(f"n{i}" for i in range(64))
        row = [-1.125e-300, 1e-5, 1e20, 1e16, 10**16, 2**63 - 1, -(2**63), '"1e+16"']
        row *= 8
    placeholders = ", ".join("?" for _ in row)
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(f"CREATE TABLE numbers ({fields})")
        connection.executemany(
            f"INSERT INTO numbers VALUES ({placeholders})", [row] * 5
        )
    job = _completed_composition(user, workspace, path.read_bytes(), monkeypatch)
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    provider = HostedHarnessProvider()
    expected = [row] * 5
    budget = harness_releases._WORLD_SAMPLE_BYTES
    if extra_cached_row:
        budget = len(json.dumps(expected))
        monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", budget)

    def read_sample():
        response = provider.retrieve(request, job.pk)
        assert response.status_code == 200
        (table,) = response.data["stage_outputs"][1]["data"]["tables"]
        return table["sample"]

    assert not job.stage_outputs
    fresh = read_sample()
    assert json.dumps(fresh) == json.dumps(expected)
    assert len(json.dumps(fresh)) <= budget
    jobs = HostedHarnessJob.no_workspace_objects.filter(pk=job.pk)
    if extra_cached_row:
        jobs.update(
            stage_outputs=Func(
                "stage_outputs",
                template="jsonb_insert(%(expressions)s, '{1,data,tables,0,sample,5}',"
                " '[]'::jsonb)",
            )
        )

    # Extract from json, not jsonb: measure the exact projected sample text
    # inside PostgreSQL, before either Django or a JSON encoder handles it.
    wire_size = harness_releases.with_world_preview_cache(jobs).values_list(
        Func(
            "world_preview_cache",
            template="octet_length(((%(expressions)s)::json"
            " #> '{0,1,data,tables,0,sample}')::text)",
            output_field=IntegerField(),
        ),
        flat=True,
    )
    assert 0 < wire_size.get() <= len(json.dumps(expected)) <= budget
    monkeypatch.setattr(
        harness_releases, "_download", lambda _: pytest.fail("expected a cached read")
    )
    assert json.dumps(read_sample()) == json.dumps(fresh)
    job.refresh_from_db(fields=["stage_outputs"])
    stored = job.stage_outputs[1]["data"]["tables"][0]["sample"]
    assert json.loads(json.dumps(stored), parse_float=Decimal) == json.loads(
        json.dumps(expected), parse_float=Decimal
    )
    if extra_cached_row:
        assert json.dumps(read_sample()) == json.dumps(fresh)


@pytest.mark.django_db
def test_cached_read_reloads_a_real_that_an_unmarked_cache_would_null(
    user, workspace, tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE numbers (n)")
        connection.execute("INSERT INTO numbers VALUES (1e16)")
    job = _completed_composition(user, workspace, path.read_bytes(), monkeypatch)
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    provider = HostedHarnessProvider()
    # The REAL token (5 bytes) fits exactly; the unmarked integer (17) does not.
    monkeypatch.setattr(
        harness_releases, "_WORLD_SAMPLE_BYTES", len(json.dumps([[1e16]]))
    )

    def read_sample():
        response = provider.retrieve(request, job.pk)
        assert response.status_code == 200
        (table,) = response.data["stage_outputs"][1]["data"]["tables"]
        return table["sample"]

    assert read_sample() == [[1e16]]
    job.refresh_from_db(fields=["stage_outputs"])
    legacy = job.stage_outputs
    legacy[1]["data"]["tables"][0]["sample"] = [[10**16]]
    HostedHarnessJob.no_workspace_objects.filter(pk=job.pk).update(stage_outputs=legacy)

    sample = read_sample()
    assert sample == [[1e16]]
    assert isinstance(sample[0][0], float)
    job.refresh_from_db(fields=["stage_outputs"])
    stored = job.stage_outputs[1]["data"]["tables"][0]["sample"]
    assert stored == [[1e16]]
    assert isinstance(stored[0][0], float)


@pytest.mark.django_db
def test_marked_cache_with_a_number_that_cannot_fit_never_reloads(
    user, workspace, tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE numbers (n)")
        connection.execute("INSERT INTO numbers VALUES (1e16)")
    job = _completed_composition(user, workspace, path.read_bytes(), monkeypatch)
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    provider = HostedHarnessProvider()

    def read_sample():
        response = provider.retrieve(request, job.pk)
        assert response.status_code == 200
        (table,) = response.data["stage_outputs"][1]["data"]["tables"]
        return table["sample"]

    assert read_sample() == [[1e16]]
    job.refresh_from_db(fields=["stage_outputs"])
    stored = job.stage_outputs[1]["data"]["tables"][0]["sample"]
    assert isinstance(stored[0][0], float)  # the cache carries the REAL marker

    # Now the budget leaves under 5 bytes, so the REAL token cannot fit.
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", 8)
    reloads = []
    composition = harness_releases.composition_stage_outputs

    def counted(*args, **kwargs):
        reloads.append(args)
        return composition(*args, **kwargs)

    monkeypatch.setattr(harness_releases, "composition_stage_outputs", counted)
    assert read_sample() == [[None]]
    assert read_sample() == [[None]]
    assert reloads == []


@pytest.mark.django_db
def test_composition_caches_readable_cells_beside_undecodable_text(
    user, workspace, tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE items (note TEXT, label TEXT)")
        connection.execute(
            "INSERT INTO items VALUES (CAST(? AS TEXT), ?)", (b"\xff", "available")
        )
    job = _completed_composition(user, workspace, path.read_bytes(), monkeypatch)

    outputs = serialize_job(job)["stage_outputs"]
    job.refresh_from_db()
    assert job.stage_outputs == outputs
    assert [o["kind"] for o in outputs] == ["contract", "environment", "stores"]
    (table,) = outputs[1]["data"]["tables"]
    assert table["rows"] == 1
    assert table["sample"] == [[None, "available"]]


def test_template_design_reports_retryable_world_read(tmp_path, monkeypatch):
    release = _template_release(_odd_world(tmp_path / "world.sqlite"), monkeypatch)
    template = {"environment": [{"digest": release.digest}]}
    job = SimpleNamespace(
        organization=object(), payload={"metadata": {"design": {"template": template}}}
    )
    monkeypatch.setattr(harness_designs, "_visible", lambda *_: release)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "unavailable"))

    with pytest.raises(HostedHarnessError) as error:
        harness_designs.design_source_basis(job, "select", [])

    assert error.value.status_code == 503
    assert error.value.as_dict() == {
        "error": "world_read_unavailable",
        "message": "The world database could not be read now.",
        "retryable": True,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("unavailable_at", ["staging", "open"])
def test_composition_retries_temporary_world_read(
    completed_composition, monkeypatch, tmp_path, unavailable_at
):
    job = completed_composition
    provider = HostedHarnessProvider()
    request = SimpleNamespace(organization=job.organization, workspace=job.workspace)
    missing = tmp_path / "unavailable"
    with monkeypatch.context() as unavailable:
        if unavailable_at == "staging":
            unavailable.setattr(tempfile, "tempdir", str(missing))
        else:
            unavailable.setattr(
                harness_releases,
                "open_world",
                lambda _: world_sqlite.open_world(str(missing)),
            )
        response = provider.retrieve(request, job.pk)
        assert response.status_code == 200
        (contract,) = response.data["stage_outputs"]
        assert contract["kind"] == "contract"
    job.refresh_from_db()
    assert not job.stage_outputs

    outputs = provider.retrieve(request, job.pk).data["stage_outputs"]
    job.refresh_from_db()
    assert job.stage_outputs == outputs
    assert [o["kind"] for o in outputs] == ["contract", "environment", "stores"]
    tables = outputs[1]["data"]["tables"]
    assert [t["sample"] for t in tables] == [[[1, "available"]]] * 2


def test_world_preview_reads_generated_columns_using_innocuous_functions(tmp_path):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(
            "CREATE TABLE items (label TEXT, folded TEXT AS (lower(label)) VIRTUAL)"
        )
        connection.execute("INSERT INTO items (label) VALUES ('Mixed')")

    (table,) = _world_tables(path.read_bytes())
    assert table["columns"] == ["label", "folded"]
    assert table["sample"] == [["Mixed", "mixed"]]


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_world_preview_sizes_text_by_its_json_representation(tmp_path, encoding):
    path = tmp_path / "world.sqlite"
    label = "a" * 40_000
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(f"PRAGMA encoding = '{encoding}'")
        connection.execute("CREATE TABLE items (label TEXT)")
        connection.execute("INSERT INTO items VALUES (?)", (label,))
        assert connection.execute("PRAGMA encoding").fetchone() == (encoding,)

    (table,) = _world_tables(path.read_bytes())
    assert table["sample"] == [[label]]


def test_only_fitting_generated_text_crosses_the_world_cursor(tmp_path, monkeypatch):
    label = "Example" * 10
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(
            "CREATE TABLE items (label TEXT, folded TEXT AS (lower(label)), "
            "shouting TEXT AS (upper(label)))"
        )
        connection.executemany("INSERT INTO items (label) VALUES (?)", [(label,)] * 2)

    observed = []
    labels = {label, label.lower(), label.upper()}

    def observe(_cursor, row):
        observed.extend(cell for cell in row if cell in labels)
        return row

    connect = sqlite3.connect

    def observed_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.row_factory = observe
        return connection

    monkeypatch.setattr(sqlite3, "connect", observed_connect)
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", 160)
    (table,) = _world_tables(path.read_bytes())
    assert table["rows"] == 2
    assert table["sample"] == [[label, label.lower(), None]]
    assert observed == [label, label.lower()]


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_text_that_grows_when_escaped_does_not_cross_the_world_cursor(
    tmp_path, monkeypatch, encoding
):
    quotes = '"' * 80  # 80 bytes stored, 160 once JSON-escaped
    wide = "é" * 70  # 70 characters, 420 bytes once JSON-escaped
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(f"PRAGMA encoding = '{encoding}'")
        connection.execute("CREATE TABLE items (a TEXT, b TEXT, c TEXT)")
        connection.execute("INSERT INTO items VALUES (?, ?, 'ok')", (quotes, wide))

    piece = 16
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_PIECE", piece)
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", 160)
    observed = []

    def observe(_cursor, row):
        observed.extend(
            cell for cell in row if isinstance(cell, str) and set(cell) <= {'"', "é"}
        )
        return row

    connect = sqlite3.connect

    def observed_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.row_factory = observe
        return connection

    monkeypatch.setattr(sqlite3, "connect", observed_connect)
    (table,) = _world_tables(path.read_bytes())
    assert table["sample"] == [[None, None, "ok"]]
    # The quotation marks are ruled out by the stored size alone; the wide text
    # may cross only in pieces, never whole.
    assert quotes not in observed
    assert wide not in observed
    assert all(len(cell) <= piece for cell in observed)


def test_world_preview_bounds_total_sample_bytes(tmp_path, monkeypatch):
    budget = 1024
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", budget)
    path = tmp_path / "world.sqlite"
    columns = [f"field_{index}" for index in range(12)]
    fields = ", ".join(f"{column} TEXT" for column in columns)
    placeholders = ", ".join("?" for _ in columns)
    row = ["é\n" * 3] * len(columns)
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        for name in ("first", "second", "third"):
            connection.execute(f"CREATE TABLE {name} ({fields})")
            connection.executemany(
                f"INSERT INTO {name} VALUES ({placeholders})", [row, row]
            )

    tables = _world_tables(path.read_bytes())
    assert [(table["columns"], table["rows"]) for table in tables] == [(columns, 2)] * 3
    assert tables[0]["sample"] == [row, row]
    assert tables[1]["sample"]
    assert sum(len(json.dumps(table["sample"])) for table in tables) <= budget


@pytest.mark.parametrize(("budget", "sample_slots"), [(1, 0), (4, 2)])
def test_world_preview_keeps_metadata_when_sample_arrays_do_not_fit(
    tmp_path, monkeypatch, budget, sample_slots
):
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", budget)
    path = tmp_path / "world.sqlite"
    names = ["first", "second", "third"]
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        for name in names:
            connection.execute(f"CREATE TABLE {name} (id INTEGER)")
            connection.execute(f"INSERT INTO {name} VALUES (1)")

    tables = _world_tables(path.read_bytes())
    assert [table["name"] for table in tables] == names
    for table in tables:
        assert table["rows"] == 1
        assert table["columns"] == ["id"]
        assert table["types"] == {"id": "INTEGER"}
    samples = [table["sample"] for table in tables if "sample" in table]
    assert samples == [[] for _ in range(sample_slots)]
    assert sum(len(json.dumps(sample).encode()) for sample in samples) <= budget


def test_world_preview_serializes_binary_cells_as_null(tmp_path, monkeypatch):
    expected = [[None, "available"]]
    budget = len(json.dumps(expected).encode())
    monkeypatch.setattr(harness_releases, "_WORLD_SAMPLE_BYTES", budget)
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE items (body BLOB, label TEXT)")
        connection.execute("INSERT INTO items VALUES (?, ?)", (b"\xff", "available"))
    release = _template_release(path.read_bytes(), monkeypatch)

    outputs, _ = harness_releases._world_outputs([release])
    preview = json.loads(json.dumps(outputs, allow_nan=False))
    (table,) = preview[0]["data"]["tables"]
    assert table["sample"] == expected
    assert table["rows"] == 1


def test_world_preview_keeps_jsonb_storable_siblings(tmp_path, monkeypatch):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE items (amount REAL, note TEXT, label TEXT)")
        connection.execute(
            "INSERT INTO items VALUES (?, ?, ?)", (float("inf"), "a\x00b", "available")
        )
    release = _template_release(path.read_bytes(), monkeypatch)

    outputs, _ = harness_releases._world_outputs([release])
    validate_jsonb_strings(outputs, field="Stage outputs")
    (table,) = outputs[0]["data"]["tables"]
    assert table["sample"] == [[None, None, "available"]]
    assert table["rows"] == 1


def test_world_preview_is_refused_whole_when_a_cell_exceeds_the_length_limit(
    tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute('CREATE TABLE items (body TEXT, "item""name" TEXT)')
        connection.execute('CREATE INDEX labels ON items ("item""name")')
        connection.executemany(
            "INSERT INTO items VALUES (?, ?)",
            [("x" * (1024 * 1024 + 1), "z"), ("short", "a")],
        )

    with pytest.raises(HostedHarnessError) as refused:
        _world_tables(path.read_bytes())
    assert refused.value.code == "release_invalid"
    assert isinstance(refused.value.__cause__, sqlite3.DataError)
    assert refused.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_TOOBIG

    # No partial preview: the release shows no world, only what it can still read.
    release = _template_release(path.read_bytes(), monkeypatch)
    assert harness_releases._world_outputs([release]) == ([], [])


def test_world_preview_preserves_without_rowid_records_across_index_orders(tmp_path):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(
            "CREATE TABLE items (kind TEXT COLLATE NOCASE, seq INTEGER, "
            "label TEXT, qty INTEGER, PRIMARY KEY (kind COLLATE BINARY, seq DESC)) "
            "WITHOUT ROWID"
        )
        connection.execute("CREATE INDEX labels ON items (label)")
        connection.executemany(
            "INSERT INTO items VALUES (?, ?, ?, ?)",
            [("a", 1, "a", 10), ("A", 1, "m", 20), ("A", 2, "z", 30)],
        )

    (table,) = _world_tables(path.read_bytes())
    assert table["rows"] == 3
    assert table["sample"] == [["A", 2, "z", 30], ["A", 1, "m", 20], ["a", 1, "a", 10]]


def test_open_world_rejects_non_innocuous_view_functions_and_writes(tmp_path):
    calls = []

    def side_effect():
        calls.append(1)
        return 1

    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.create_function("side_effect", 0, side_effect)
    connection.execute("CREATE TABLE items (v TEXT)")
    connection.execute("CREATE TABLE seen (v TEXT)")
    connection.execute("CREATE VIEW calls AS SELECT side_effect() AS x")
    connection.execute(
        "CREATE TRIGGER on_insert AFTER INSERT ON items "
        "BEGIN INSERT INTO seen VALUES (side_effect()); END"
    )
    connection.close()
    assert calls == []

    # A connection that trusts the file's schema runs the function the view calls.
    control = sqlite3.connect(path)
    control.execute("PRAGMA trusted_schema=ON")
    control.create_function("side_effect", 0, side_effect)
    assert control.execute("SELECT x FROM calls").fetchall() == [(1,)]
    control.close()
    assert calls == [1]
    calls.clear()

    with world_sqlite.open_world(str(path)) as reader:
        reader.create_function("side_effect", 0, side_effect)
        with pytest.raises(sqlite3.DatabaseError):
            reader.execute("SELECT x FROM calls").fetchall()
        with pytest.raises(sqlite3.DatabaseError):
            reader.execute("INSERT INTO items VALUES ('x')")
    assert calls == []


def test_open_world_leaves_the_file_as_it_was(tmp_path):
    folder = tmp_path / "world"
    folder.mkdir()
    # Characters that end or escape a URI path unless the path is quoted.
    path = folder / "w o?r#l%d.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE items (v TEXT)")
    connection.execute("INSERT INTO items VALUES ('x')")
    connection.close()
    before = (path.read_bytes(), path.stat().st_mtime_ns, sorted(folder.iterdir()))
    assert before[0][18:20] == b"\x02\x02"  # the header still marks WAL

    with world_sqlite.open_world(str(path)) as reader:
        assert reader.execute("PRAGMA trusted_schema").fetchone() == (0,)
        assert reader.execute("PRAGMA query_only").fetchone() == (1,)
        assert reader.execute("SELECT v FROM items").fetchall() == [("x",)]
        with pytest.raises(sqlite3.DatabaseError):
            reader.execute("INSERT INTO items VALUES ('y')")
        # No -wal or -shm file beside it, even while it is open.
        assert sorted(folder.iterdir()) == before[2]

    after = (path.read_bytes(), path.stat().st_mtime_ns, sorted(folder.iterdir()))
    assert after == before


# Names a careless read takes for SQL, for a pragma, or for the end of a quoted name.
_ODD_TABLES = {
    "pragma_table_info": "pragma_table_info",
    "select": '"select"',
    'a"b': '"a""b"',
    "my table ☕": '"my table ☕"',
}


def _odd_world(path):
    connection = sqlite3.connect(path, isolation_level=None)
    for name, sql_name in _ODD_TABLES.items():
        connection.execute(
            f"CREATE TABLE {sql_name} (id INTEGER PRIMARY KEY, label TEXT)"
        )
        connection.execute(f"INSERT INTO {sql_name} VALUES (1, ?)", (name,))
    connection.close()
    return path.read_bytes()


def test_every_reader_reads_tables_named_like_sql(tmp_path, monkeypatch):
    world = _odd_world(tmp_path / "world.sqlite")

    shown = [
        (table["name"], table["rows"], table["types"], table["sample"])
        for table in _world_tables(world)
    ]
    assert shown == [
        (name, 1, {"id": "INTEGER", "label": "TEXT"}, [[1, name]])
        for name in sorted(_ODD_TABLES)
    ]
    columns = harness_releases.template_source_columns(
        _template_release(world, monkeypatch)
    )
    assert columns == {
        name: [("id", "INTEGER", 1), ("label", "TEXT", 0)] for name in _ODD_TABLES
    }
    assert review_items._world_tables("world/world.sqlite", world) == {
        name: {"1": _row_digest({"id": 1, "label": name})} for name in _ODD_TABLES
    }


def _sqlite_master_view_world(path):
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE items (sku TEXT PRIMARY KEY, qty INTEGER)")
    connection.execute("INSERT INTO items VALUES ('A-1', 3)")
    connection.execute("CREATE TABLE planted (v TEXT)")
    # A view that lists only "planted"; CREATE VIEW refuses the name, so it is
    # written into the schema table directly.
    connection.execute("PRAGMA writable_schema=ON")
    connection.execute(
        "INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) VALUES "
        "('view', 'sqlite_master', 'sqlite_master', 0, "
        "'CREATE VIEW sqlite_master AS SELECT ''table'' AS type, "
        "''planted'' AS name, ''planted'' AS tbl_name, 0 AS rootpage, "
        "'''' AS sql')"
    )
    connection.close()
    return path.read_bytes()


def test_every_reader_ignores_a_view_planted_as_sqlite_master(tmp_path, monkeypatch):
    world = _sqlite_master_view_world(tmp_path / "world.sqlite")

    # SQLite refuses the file as malformed or reads its own schema table; the
    # planted view never decides which tables are read.
    names = _outcome(lambda: [table["name"] for table in _world_tables(world)])
    assert names in ("release_invalid", ["items", "planted"])
    release = _template_release(world, monkeypatch)
    columns = _outcome(lambda: harness_releases.template_source_columns(release))
    assert columns in (
        "release_invalid",
        {
            "items": [("sku", "TEXT", 1), ("qty", "INTEGER", 0)],
            "planted": [("v", "TEXT", 0)],
        },
    )
    assert review_items._world_tables("world/world.sqlite", world) in (
        None,
        {
            "items": {"A-1": _row_digest({"sku": "A-1", "qty": 3})},
            "planted": {},
        },
    )
    assert _starting_tables(world) in (
        (None, harness_starting_records._UNREADABLE),
        (
            [("items", ["qty", "sku"], ["sku"], ["sku"]), ("planted", ["v"], [], [])],
            None,
        ),
    )


def _starting_tables(world):
    """Each table the starting-records reader finds in a world file, with its fields and
    keys, and why the file can't be read when it can't."""

    def shape(tables):
        return [
            (
                table.name,
                sorted(table.fields),
                sorted(table.primary),
                sorted(table.unique),
            )
            for table in tables
        ]

    return harness_starting_records._with_tables({"world.sqlite": world}, shape)


def test_starting_records_read_keys_past_tables_named_like_pragmas(tmp_path):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(
        "CREATE TABLE users (rider_id TEXT PRIMARY KEY, phone TEXT UNIQUE, "
        "city TEXT, a TEXT, b TEXT)"
    )
    connection.execute("INSERT INTO users VALUES ('rdr_1', '+1', 'Pune', 'x', 'y')")
    # Neither index names a row by one fact: one is not unique, one spans two columns.
    connection.execute("CREATE INDEX users_city ON users (city)")
    connection.execute("CREATE UNIQUE INDEX users_a_b ON users (a, b)")
    # A double quote in the table's name, so in its automatic index's name, and in an
    # index's own name.
    connection.execute(
        'CREATE TABLE "a""b" (id INTEGER PRIMARY KEY, code TEXT UNIQUE, label TEXT)'
    )
    connection.execute('CREATE UNIQUE INDEX "i""x" ON "a""b" (label)')
    connection.execute('INSERT INTO "a""b" VALUES (?, ?, ?)', (1, "c-1", "first"))
    for name in ("pragma_table_info", "pragma_index_list", "pragma_index_info"):
        connection.execute(f"CREATE TABLE {name} (name TEXT, pk INTEGER)")
    connection.close()
    world = path.read_bytes()

    def read(tables):
        held = {table.name: table for table in tables}
        settings = tables[0].connection
        return (
            held["users"].lookup("rider_id", "rdr_1"),
            held['a"b'].lookup("code", "c-1"),
            settings.execute("PRAGMA trusted_schema").fetchone()[0],
            settings.execute("PRAGMA query_only").fetchone()[0],
        )

    assert _starting_tables(world) == (
        [
            ('a"b', ["code", "id", "label"], ["id"], ["code", "label"]),
            ("pragma_index_info", ["name", "pk"], [], []),
            ("pragma_index_list", ["name", "pk"], [], []),
            ("pragma_table_info", ["name", "pk"], [], []),
            (
                "users",
                ["a", "b", "city", "phone", "rider_id"],
                ["rider_id"],
                ["phone", "rider_id"],
            ),
        ],
        None,
    )
    assert harness_starting_records._with_tables({"world.sqlite": world}, read) == (
        (
            {"rider_id": "rdr_1", "phone": "+1", "city": "Pune", "a": "x", "b": "y"},
            {"id": 1, "code": "c-1", "label": "first"},
            0,
            1,
        ),
        None,
    )


def _targz(files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return gzip.compress(raw.getvalue(), mtime=0)


def _template_release(body, monkeypatch):
    """A registered release whose sealed archive holds ``body`` as its world file."""
    name = f"{harness_releases.WORLD}/world.sqlite"
    manifest = {
        "kind": "environment",
        "name": "template-sample",
        "files": [
            {
                "path": name,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        ],
    }
    archive = _targz({name: body})
    object_key = "releases/template-sample.tar.gz"

    def download(key):
        assert key == object_key
        return archive

    monkeypatch.setattr(harness_releases, "_download", download)
    return SimpleNamespace(
        manifest=manifest,
        digest=harness_releases._release_digest(manifest),
        object_key=object_key,
        name=manifest["name"],
        tools=[],
        policy={},
    )


@pytest.mark.parametrize(
    ("view", "lookalike"),
    [
        ("pragma_table_info", "pragma_table_list"),
        ("pragma_table_list", "pragma_table_info"),
    ],
)
def test_template_source_columns_reads_tables_named_like_built_ins(
    tmp_path, monkeypatch, view, lookalike
):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, note TEXT NOT NULL, extra TEXT)"
    )
    connection.execute("INSERT INTO orders VALUES (1, 'first', NULL)")
    connection.execute(f"CREATE VIEW {view} AS SELECT 1 AS x")
    connection.execute(f"CREATE TABLE {lookalike} (label TEXT, weight REAL)")
    connection.execute(f"INSERT INTO {lookalike} VALUES ('a', 1.5)")
    connection.execute("CREATE TABLE clock (now TEXT)")
    # Left out as by LIKE 'sqlite_%': any name of seven or more characters
    # starting with "sqlite"; a table named exactly "sqlite" is kept.
    connection.execute("CREATE TABLE SqliteX (v TEXT)")
    connection.execute("CREATE TABLE sqlite (v TEXT)")
    connection.execute("INSERT INTO sqlite VALUES ('before')")
    # Names that only read back when quoted.
    connection.execute('CREATE TABLE "a""b" (id INTEGER NOT NULL)')
    connection.execute('CREATE TABLE "my table" (v TEXT)')
    connection.close()
    before = path.read_bytes()
    release = _template_release(before, monkeypatch)

    tables = harness_releases.template_source_columns(release)

    assert tables == {
        "orders": [("id", "INTEGER", 1), ("note", "TEXT", 1), ("extra", "TEXT", 0)],
        lookalike: [("label", "TEXT", 0), ("weight", "REAL", 0)],
        "sqlite": [("v", "TEXT", 0)],
        'a"b': [("id", "INTEGER", 1)],
        "my table": [("v", "TEXT", 0)],
    }
    assert {table["name"] for table in _world_tables(before)} == set(tables)

    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("UPDATE sqlite SET v = 'after'")
        connection.execute("INSERT INTO SqliteX VALUES ('after')")
    assert review_items.world_rows("world/world.sqlite", before, path.read_bytes()) == [
        {"table": "sqlite", "added": 0, "removed": 0, "changed": 1}
    ]


def _row_digest(record):
    return hashlib.sha256(repr(sorted(record.items())).encode()).hexdigest()


def test_review_world_tables_reads_a_world_with_a_pragma_table_info_view(tmp_path):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE items (sku TEXT PRIMARY KEY, qty INTEGER)")
    connection.executemany("INSERT INTO items VALUES (?, ?)", [("A-1", 3), ("B-2", 5)])
    connection.execute("CREATE VIEW pragma_table_info AS SELECT 1 AS x")
    connection.execute('CREATE TABLE "a""b" (code TEXT PRIMARY KEY)')
    connection.execute('INSERT INTO "a""b" VALUES (?)', ("z",))
    connection.close()

    tables = review_items._world_tables("world/world.sqlite", path.read_bytes())

    assert tables == {
        "items": {
            "A-1": _row_digest({"sku": "A-1", "qty": 3}),
            "B-2": _row_digest({"sku": "B-2", "qty": 5}),
        },
        'a"b': {"z": _row_digest({"code": "z"})},
    }


def test_review_world_tables_leaves_no_journal_files_beside_a_wal_world(
    tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE items (sku TEXT PRIMARY KEY, qty INTEGER)")
    connection.execute("INSERT INTO items VALUES ('A-1', 3)")
    connection.close()
    world = path.read_bytes()
    assert world[18:20] == b"\x02\x02"  # the header still marks WAL
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    tables = review_items._world_tables("world/world.sqlite", world)

    assert tables == {"items": {"A-1": _row_digest({"sku": "A-1", "qty": 3})}}
    assert list(scratch.iterdir()) == []


# A name no SQL statement can carry: SQL text ends at its NUL.
_NUL_NAME = "a\x00b"


def test_quoted_refuses_a_name_holding_a_nul():
    with pytest.raises(world_sqlite.UnquotableNameError) as refused:
        world_sqlite.quoted(_NUL_NAME)
    # Readers that take a malformed world file as unreadable take this one the same way.
    assert isinstance(refused.value, sqlite3.DatabaseError)
    assert "\x00" not in str(refused.value)


def _also_listing_a_nul_name(table_names):
    """``table_names`` that also lists a table whose name holds a NUL character."""

    def listed(connection, *, virtual=True):
        return sorted([*table_names(connection, virtual=virtual), _NUL_NAME])

    return listed


def test_every_reader_ends_cleanly_when_a_listed_table_name_holds_a_nul(
    tmp_path, monkeypatch
):
    world = _odd_world(tmp_path / "world.sqlite")
    release = _template_release(world, monkeypatch)
    listed = _also_listing_a_nul_name(world_sqlite.table_names)
    # The release readers hold the function under their own name; the others call it
    # on the module.
    monkeypatch.setattr(harness_releases, "table_names", listed)
    monkeypatch.setattr(world_sqlite, "table_names", listed)

    with pytest.raises(HostedHarnessError) as preview:
        _world_tables(world)
    with pytest.raises(HostedHarnessError) as columns:
        harness_releases.template_source_columns(release)
    for refused in (preview.value, columns.value):
        assert refused.code == "release_invalid"
        assert "\x00" not in refused.message
    assert review_items._world_tables("world/world.sqlite", world) is None
    assert _starting_tables(world) == (None, harness_starting_records._UNREADABLE)


def test_starting_records_take_a_contract_key_holding_a_nul_as_unreadable(tmp_path):
    path = tmp_path / "world.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE users (rider_id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO users VALUES ('rdr_1')")
    # The contract declares a key field the world file cannot hold.
    schema = {"users": {_NUL_NAME: "TEXT PRIMARY KEY"}}
    contract = json.dumps({"data_schema": schema}).encode()
    files = {"contract.json": contract, "world.sqlite": path.read_bytes()}

    def read(tables):
        (users,) = tables
        assert _NUL_NAME in users.primary
        return users.lookup(_NUL_NAME, "rdr_1")

    unreadable = (None, harness_starting_records._UNREADABLE)
    assert harness_starting_records._with_tables(files, read) == unreadable


def _nul_named_world(path):
    """A world whose schema row names a table ``a``, a NUL, then ``b``. SQL text ends at
    a NUL, so the name is written into the schema table directly; SQLite builds the
    table itself from its CREATE statement, which names it ``a``."""
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE a (id INTEGER PRIMARY KEY, label TEXT)")
    connection.execute("INSERT INTO a VALUES (1, 'x')")
    connection.execute("CREATE TABLE plain (id INTEGER PRIMARY KEY, label TEXT)")
    connection.execute("INSERT INTO plain VALUES (7, 'y')")
    connection.execute("PRAGMA writable_schema=ON")
    connection.execute(
        "UPDATE sqlite_master SET name = ?, tbl_name = ? WHERE name = 'a'",
        (_NUL_NAME, _NUL_NAME),
    )
    connection.close()
    return path.read_bytes()


def _outcome(read):
    """What a reader makes of a world file: its result, the code it refuses the release
    with, or None when SQLite refuses the file as malformed. A name refusal escaping
    the reader is told apart, so it never passes for SQLite's."""
    try:
        return read()
    except HostedHarnessError as refused:
        return refused.code
    except sqlite3.DatabaseError as malformed:
        if isinstance(malformed, world_sqlite.UnquotableNameError):
            return "unquotable name escaped"
        return None


def test_every_reader_ends_cleanly_on_a_world_file_naming_a_table_with_a_nul(
    tmp_path, monkeypatch
):
    path = tmp_path / "world.sqlite"
    world = _nul_named_world(path)

    def listed():
        with world_sqlite.open_world(str(path)) as connection:
            return (
                world_sqlite.table_names(connection),
                world_sqlite.table_names(connection, virtual=False),
            )

    # SQLite refuses the file as malformed, or lists the schema row's name with its NUL;
    # the ordinary tables it built leave that name out.
    names = _outcome(listed)
    assert names in (None, ([_NUL_NAME, "plain"], ["plain"]))
    read = names is not None
    preview = _outcome(lambda: _world_tables(world))
    assert preview == "release_invalid"
    # Template columns read only the ordinary tables, so the row is never quoted there.
    release = _template_release(world, monkeypatch)
    template = _outcome(lambda: harness_releases.template_source_columns(release))
    plain = {"plain": [("id", "INTEGER", 1), ("label", "TEXT", 0)]}
    assert template == (plain if read else "release_invalid")
    assert review_items._world_tables("world/world.sqlite", world) is None
    assert _starting_tables(world) == (None, harness_starting_records._UNREADABLE)

"""Public trace delete API, round 2.

Covers the reviewer findings on the first cut: traces that exist only in
ClickHouse (collector ingest writes no Postgres ``Trace`` row), a write-scope
gate for API keys, a bounded and retried ClickHouse mirror, and the ``v1``
route prefix that matches the read API.

ClickHouse is replaced by a small in-memory fake at the two boundaries the
delete path uses: ``V2AnalyticsQueryService.execute_ch_query`` (reads) and
``trace_writer.insert_rows`` (tombstone writes), except in the last section,
which deletes a collector trace on the live test ClickHouse (an owned
database on the sidecar) so the fake cannot hide a real read or write
failure. No real data is touched.
"""

import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_port,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import span_writer, trace_writer
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.views import trace as trace_views

BASE = "/tracer/public/v1/projects"

pytestmark = pytest.mark.django_db


def _new_key(organization, user):
    secret = f"secret_{uuid.uuid4().hex}"
    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"td2_{uuid.uuid4().hex}",
        secret_key=secret,
        name="Trace Delete R2 Key",
        enabled=True,
        type="user",
    )
    return key, secret


@pytest.fixture
def key_client(organization, user):
    key, secret = _new_key(organization, user)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


def _project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _pg_trace(project, spans=1):
    trace = Trace.no_workspace_objects.create(project=project, name="pg-trace")
    for i in range(spans):
        ObservationSpan.no_workspace_objects.create(
            id=uuid.uuid4().hex,
            project=project,
            trace=trace,
            name=f"span-{i}",
            observation_type="llm",
            start_time=timezone.now() - timedelta(minutes=10),
        )
    return trace


@pytest.fixture
def world(organization, workspace):
    return SimpleNamespace(
        project=_project(organization, workspace, "R2"),
        other=_project(organization, workspace, "R2 Other"),
    )


# ---------------------------------------------------------------------------
# an in-memory ClickHouse for collector-ingested (CH-only) traces
# ---------------------------------------------------------------------------


class FakeClickHouse:
    """Spans keyed by (project_id, span id); newest ``_version`` wins."""

    def __init__(self):
        self.rows = {}
        self.inserts = []

    def seed(self, project, trace_id=None, n_spans=2):
        trace_id = trace_id or str(uuid.uuid4())
        for i in range(n_spans):
            row = dict.fromkeys(CH_INSERT_COLUMNS)
            row.update(
                project_id=str(project.id),
                trace_id=trace_id,
                id=uuid.uuid4().hex[:16],
                name=f"ch-span-{i}",
                observation_type="llm",
                start_time=timezone.now() - timedelta(minutes=10),
                is_deleted=0,
            )
            self.rows[(row["project_id"], row["id"])] = (row, 1_000)
        return trace_id

    def live_trace_ids(self, project):
        return {
            r["trace_id"]
            for (pid, _), (r, _v) in self.rows.items()
            if pid == str(project.id) and not r["is_deleted"]
        }

    # -- boundaries ---------------------------------------------------------
    def execute_ch_query(self, sql, params=None, **kwargs):
        params = params or {}
        assert "spans" in sql, "the delete path reads the spans table"
        project_id = str(params["project_id"])
        wanted = {str(t) for t in params["trace_ids"]}
        live = [
            (r, v)
            for (pid, _), (r, v) in self.rows.items()
            if pid == project_id and r["trace_id"] in wanted and not r["is_deleted"]
        ]
        if "span_row" in sql:
            keys = params.get("keys")
            wanted_keys = None if keys is None else {tuple(k) for k in keys}
            data = [
                {
                    "span_row": tuple(r[c] for c in CH_INSERT_COLUMNS),
                    "span_version": v,
                }
                for r, v in live
                if wanted_keys is None or (r["trace_id"], r["id"], v) in wanted_keys
            ]
        elif "n_spans" not in sql:
            # keys-only page read: (trace_id, id, max(_version)) of live spans
            data = [
                {"trace_id": r["trace_id"], "id": r["id"], "span_version": v}
                for r, v in live
            ]
        else:
            counts = {}
            for r, _v in live:
                counts[r["trace_id"]] = counts.get(r["trace_id"], 0) + 1
            data = [{"trace_id": t, "n_spans": n} for t, n in counts.items()]
        return SimpleNamespace(data=data)

    def insert_rows(self, table, rows, column_names):
        self.inserts.append((table, rows, list(column_names)))
        if table != "spans":
            return
        for tup in rows:
            row = dict(zip(column_names, tup, strict=False))
            version = row.pop("_version")
            key = (row["project_id"], row["id"])
            if key not in self.rows or version > self.rows[key][1]:
                self.rows[key] = (row, version)


@pytest.fixture
def ch(monkeypatch, settings):
    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ENABLED": True}
    fake = FakeClickHouse()
    monkeypatch.setattr(
        V2AnalyticsQueryService, "execute_ch_query", fake.execute_ch_query
    )
    monkeypatch.setattr(trace_writer, "insert_rows", fake.insert_rows)
    monkeypatch.setattr(trace_writer, "dual_write_enabled", lambda: True)
    return fake


# ---------------------------------------------------------------------------
# P1: traces that exist only in ClickHouse
# ---------------------------------------------------------------------------


class TestClickHouseOnlyTraces:
    def test_single_delete_tombstones_a_ch_only_trace(
        self, key_client, world, ch, django_capture_on_commit_callbacks
    ):
        trace_id = ch.seed(world.project, n_spans=2)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        span_inserts = [i for i in ch.inserts if i[0] == "spans"]
        assert span_inserts, "tombstones must be written through the span writer"
        written = [
            dict(zip(cols, tup, strict=False))
            for _t, rows, cols in span_inserts
            for tup in rows
        ]
        assert len(written) == 2
        assert all(r["is_deleted"] == 1 for r in written)
        assert all(r["_version"] > 1_000 for r in written)
        assert {r["project_id"] for r in written} == {str(world.project.id)}

    def test_deleted_ch_only_trace_leaves_the_live_set(
        self, key_client, world, ch, django_capture_on_commit_callbacks
    ):
        trace_id = ch.seed(world.project)
        keep = ch.seed(world.project)
        assert ch.live_trace_ids(world.project) == {trace_id, keep}

        with django_capture_on_commit_callbacks(execute=True):
            key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert ch.live_trace_ids(world.project) == {keep}
        # idempotency contract: the second delete finds nothing live
        again = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")
        assert again.status_code == status.HTTP_404_NOT_FOUND

    def test_other_projects_ch_trace_is_a_404_and_untouched(
        self, key_client, world, ch, django_capture_on_commit_callbacks
    ):
        foreign_trace = ch.seed(world.other)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(
                f"{BASE}/{world.project.id}/traces/{foreign_trace}"
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert ch.live_trace_ids(world.other) == {foreign_trace}
        assert not [i for i in ch.inserts if i[0] == "spans"]

    def test_bulk_deletes_pg_and_ch_only_traces_together(
        self, key_client, world, ch, django_capture_on_commit_callbacks
    ):
        pg = _pg_trace(world.project)
        ch_only = ch.seed(world.project)
        missing = str(uuid.uuid4())

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.post(
                f"{BASE}/{world.project.id}/traces/delete",
                {"trace_ids": [str(pg.id), ch_only, missing]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert sorted(body["deleted"]) == sorted([str(pg.id), ch_only])
        assert body["not_found"] == [missing]
        assert Trace.all_objects.get(pk=pg.pk).deleted
        assert ch.live_trace_ids(world.project) == set()

    def test_ch_only_delete_writes_an_audit_entry_with_ids_only(
        self, key_client, world, ch, django_capture_on_commit_callbacks
    ):
        from accounts.models.audit_log import AuditLog

        trace_id = ch.seed(world.project)
        with django_capture_on_commit_callbacks(execute=True):
            key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        entry = AuditLog.objects.get(action="tracer.traces_deleted")
        assert entry.metadata["trace_ids"] == [trace_id]
        assert entry.metadata["count"] == 1

    def test_tombstone_path_never_issues_raw_deletes(
        self, key_client, world, ch, monkeypatch, django_capture_on_commit_callbacks
    ):
        """Tombstones are inserts; nothing may reach a raw SQL DELETE."""
        statements = []
        original = ch.execute_ch_query

        def watching(_self, sql, params=None, **kw):
            statements.append(sql)
            return original(sql, params, **kw)

        monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", watching)
        trace_id = ch.seed(world.project)
        with django_capture_on_commit_callbacks(execute=True):
            key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert statements
        assert not any(
            re.search(r"\b(DELETE|ALTER|TRUNCATE|DROP)\b", sql.upper())
            for sql in statements
        )


# ---------------------------------------------------------------------------
# P2: write-scope gate
# ---------------------------------------------------------------------------


class TestWriteScope:
    @pytest.fixture
    def stub_scopes(self, monkeypatch):
        # Key scope is OrgApiKey.scope: "full" or "observe:read".
        def apply(scope):
            # Set the real OrgApiKey.scope field (row 54), not a class stub.
            OrgApiKey.objects.update(scope=scope)

        return apply

    def test_full_keys_still_delete_on_this_base(self, key_client, world):
        trace = _pg_trace(world.project)
        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}")
        assert response.status_code == status.HTTP_204_NO_CONTENT

    def test_read_only_key_gets_403_on_single_delete(
        self, key_client, world, stub_scopes
    ):
        stub_scopes("observe:read")
        trace = _pg_trace(world.project)

        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not Trace.all_objects.get(pk=trace.pk).deleted

    def test_read_only_key_gets_403_on_bulk_delete(
        self, key_client, world, stub_scopes
    ):
        stub_scopes("observe:read")
        trace = _pg_trace(world.project)

        response = key_client.post(
            f"{BASE}/{world.project.id}/traces/delete",
            {"trace_ids": [str(trace.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not Trace.all_objects.get(pk=trace.pk).deleted

    def test_write_scope_is_allowed(self, key_client, world, stub_scopes):
        stub_scopes("full")
        trace = _pg_trace(world.project)
        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}")
        assert response.status_code == status.HTTP_204_NO_CONTENT

    def test_a_scope_refusal_is_not_throttled_or_audited(
        self, key_client, world, stub_scopes
    ):
        from accounts.models.audit_log import AuditLog

        stub_scopes("observe:read")
        trace = _pg_trace(world.project)
        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not AuditLog.objects.filter(action="tracer.traces_deleted").exists()


# ---------------------------------------------------------------------------
# P2: bounded, retried ClickHouse mirror
# ---------------------------------------------------------------------------


class TestBoundedMirror:
    def test_request_over_the_span_cap_is_413_and_deletes_nothing(
        self, key_client, world, settings
    ):
        settings.PUBLIC_TRACE_DELETE_MAX_SPANS = 2
        small = _pg_trace(world.project, spans=1)
        big = _pg_trace(world.project, spans=3)

        response = key_client.post(
            f"{BASE}/{world.project.id}/traces/delete",
            {"trace_ids": [str(small.id), str(big.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        assert not Trace.all_objects.get(pk=small.pk).deleted
        assert not Trace.all_objects.get(pk=big.pk).deleted

    def test_ch_only_spans_count_toward_the_cap(self, key_client, world, settings, ch):
        settings.PUBLIC_TRACE_DELETE_MAX_SPANS = 2
        trace_id = ch.seed(world.project, n_spans=3)

        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        assert ch.live_trace_ids(world.project) == {trace_id}

    def test_at_the_cap_still_deletes(self, key_client, world, settings):
        settings.PUBLIC_TRACE_DELETE_MAX_SPANS = 3
        trace = _pg_trace(world.project, spans=3)
        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}")
        assert response.status_code == status.HTTP_204_NO_CONTENT

    def test_mirror_retries_a_failed_copy_with_backoff(
        self, world, monkeypatch, django_capture_on_commit_callbacks
    ):
        """A ClickHouse blip must not leave Postgres deleted and ClickHouse
        live: the trace copy is retried until it lands."""
        calls = []

        def flaky(ids):
            calls.append(list(ids))
            return len(calls) >= 3

        sleeps = []
        monkeypatch.setattr(trace_writer, "mirror_traces_to_clickhouse", flaky)
        monkeypatch.setattr(trace_views.time, "sleep", sleeps.append)
        monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "0")
        trace = _pg_trace(world.project)

        with django_capture_on_commit_callbacks(execute=True):
            trace_views._soft_delete_trace_tree([trace])

        assert len(calls) == 3
        assert len(sleeps) == 2
        assert sleeps[1] > sleeps[0] > 0

    def test_mirror_retries_a_failed_span_batch(
        self, world, monkeypatch, django_capture_on_commit_callbacks
    ):
        attempts = []

        def flaky_spans(rows, **kw):
            attempts.append(len(rows))
            return len(attempts) >= 2

        monkeypatch.setattr(
            trace_writer, "mirror_traces_to_clickhouse", lambda ids: True
        )
        monkeypatch.setattr(span_writer, "mirror_spans_to_clickhouse", flaky_spans)
        monkeypatch.setattr(trace_views.time, "sleep", lambda s: None)
        monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "1")
        trace = _pg_trace(world.project, spans=2)

        with django_capture_on_commit_callbacks(execute=True):
            trace_views._soft_delete_trace_tree([trace])

        assert attempts == [2, 2]

    def test_mirror_gives_up_after_bounded_attempts(
        self, world, monkeypatch, django_capture_on_commit_callbacks
    ):
        calls = []
        monkeypatch.setattr(
            trace_writer,
            "mirror_traces_to_clickhouse",
            lambda ids: (calls.append(1), False)[1],
        )
        monkeypatch.setattr(trace_views.time, "sleep", lambda s: None)
        monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "0")
        trace = _pg_trace(world.project)

        with django_capture_on_commit_callbacks(execute=True):
            trace_views._soft_delete_trace_tree([trace])

        assert len(calls) == trace_views.DELETION_MIRROR_ATTEMPTS
        assert Trace.all_objects.get(pk=trace.pk).deleted


# ---------------------------------------------------------------------------
# P3: v1 route prefix
# ---------------------------------------------------------------------------


class TestV1Routes:
    def test_routes_live_under_the_v1_prefix(self, key_client, world):
        trace = _pg_trace(world.project)
        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT

    def test_bulk_route_lives_under_the_v1_prefix(self, key_client, world):
        trace = _pg_trace(world.project)
        response = key_client.post(
            f"{BASE}/{world.project.id}/traces/delete",
            {"trace_ids": [str(trace.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["deleted"] == [str(trace.id)]


# ---------------------------------------------------------------------------
# collector-only traces on the live test ClickHouse
# ---------------------------------------------------------------------------


def _live_clickhouse_expected() -> bool:
    """The test settings read ClickHouse unless ``CH_ENABLED`` is set false,
    and CI's strict schema apply means a sidecar is there. Either way a live
    test that cannot reach it fails instead of skipping."""
    truthy = ("1", "true", "yes")
    strict = os.getenv("FI_CH25_SCHEMA_APPLY_STRICT", "").lower() in truthy
    enabled = os.getenv("CH_ENABLED", "true").lower() in truthy
    return strict or enabled


def _owned_native_client(database):
    """The production native query client, bound to the owned test database.

    The port comes from the conftest resolver, and ``_ch_test_owned_database``
    has already proved that port is the test sidecar before the database it
    names exists, so no statement can reach another server."""
    from tracer.services.clickhouse.client import ClickHouseClient

    env = os.environ
    return ClickHouseClient(
        host=env.get("CH25_HOST", "127.0.0.1"),
        port=_ch_test_native_port(env).port,
        user=env.get("CH25_USER") or env.get("CH_USERNAME") or "default",
        password=env.get("CH25_PASSWORD") or env.get("CH_PASSWORD") or "",
        database=database,
        pool_size=1,
    )


class LiveClickHouse:
    def __init__(self, http):
        self.http = http

    def seed(self, project, n_spans=2) -> str:
        """Collector-style spans (no Postgres row) of one new trace."""
        from tracer.tests._ch_seed import seed_ch_spans

        trace_id = str(uuid.uuid4())
        start = datetime.now(UTC) - timedelta(minutes=10)
        root = uuid.uuid4().hex[:16]
        session_id, end_user_id = str(uuid.uuid4()), str(uuid.uuid4())
        spans = []
        for index in range(n_spans):
            spans.append(
                {
                    "id": root if index == 0 else uuid.uuid4().hex[:16],
                    "project_id": str(project.id),
                    "org_id": str(project.organization_id),
                    "trace_id": trace_id,
                    "trace_session_id": session_id,
                    "end_user_id": end_user_id,
                    "parent_span_id": None if index == 0 else root,
                    "name": f"collector-span-{index}",
                    "observation_type": "llm",
                    "status": "OK",
                    "start_time": start + timedelta(seconds=index),
                    "end_time": start + timedelta(seconds=index + 1),
                    "created_at": start,
                    "updated_at": start,
                    "span_attributes": {},
                    "eval_attributes": {},
                    "resource_attributes": {"service.name": "collector-test"},
                    "metadata": {"source": "collector-test"},
                    "input": "",
                    "output": "",
                    "span_events": [],
                }
            )
        seed_ch_spans(spans, client=self.http)
        return trace_id


@pytest.fixture
def live_ch(settings, monkeypatch):
    """The delete path's reader and writer, pointed at an owned database on
    the test ClickHouse sidecar; nothing else is stubbed."""
    from tracer.services.clickhouse.v2 import query_service

    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ENABLED": True}
    # A failed tombstone write answers at once instead of after the backoff.
    monkeypatch.setattr(trace_views.time, "sleep", lambda _seconds: None)
    owned = _ch_test_owned_database("test_public_trace_delete_live_")
    try:
        database = owned.__enter__()
    except pytest.skip.Exception as exc:
        if _live_clickhouse_expected():
            pytest.fail(f"the test ClickHouse sidecar is expected here: {exc}")
        raise
    try:
        try:
            _ch_test_apply_v2_schema(database)
            http = _open_ch_test_http_client(database=database)
        except pytest.skip.Exception as exc:
            if _live_clickhouse_expected():
                pytest.fail(f"the test ClickHouse sidecar is expected here: {exc}")
            raise
        native = _owned_native_client(database)
        writers = []

        def build_writer(**_timeouts):
            client = _open_ch_test_http_client(database=database)
            writers.append(client)
            return client

        monkeypatch.setattr(query_service, "get_v2_query_client", lambda: native)
        monkeypatch.setattr(trace_writer, "_build_client", build_writer)
        monkeypatch.setattr(trace_writer, "_client", None)
        monkeypatch.setattr(trace_writer, "_short_client", None, raising=False)
        try:
            yield LiveClickHouse(http)
        finally:
            for client in writers:
                client.close()
            http.close()
            native.close()
    finally:
        owned.__exit__(None, None, None)


class TestCollectorOnlyTracesOnLiveClickHouse:
    def test_collector_tombstones_round_trip_on_live_clickhouse(self, world, live_ch):
        """The tombstone pages read the stored span rows back and insert them
        again with ``is_deleted=1``. Called directly, a failure on a real
        ClickHouse names its cause instead of surfacing as a 503."""
        from tracer.services.clickhouse.v2 import collector_tombstones

        trace_id = live_ch.seed(world.project, n_spans=2)
        live = collector_tombstones.live_span_counts(world.project.id, [trace_id])
        assert live == {trace_id: 2}

        collect = {}
        written = collector_tombstones.tombstone_spans(
            world.project.id, [trace_id], limit=100, collect=collect
        )

        assert written == 2
        assert len(collect[trace_id]) == 2
        assert collector_tombstones.live_span_counts(world.project.id, [trace_id]) == {}

    def test_public_api_deletes_a_collector_only_trace_on_live_clickhouse(
        self, key_client, world, live_ch, django_capture_on_commit_callbacks
    ):
        from tracer.services.clickhouse.v2 import collector_tombstones

        trace_id = live_ch.seed(world.project, n_spans=2)
        keep = live_ch.seed(world.project, n_spans=1)
        detail = f"{BASE}/{world.project.id}/traces/{trace_id}/"
        # Positive control: the read API sees the collector trace first.
        assert key_client.get(detail).status_code == status.HTTP_200_OK
        assert not Trace.no_workspace_objects.filter(id=trace_id).exists()

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert collector_tombstones.live_span_counts(
            world.project.id, [trace_id, keep]
        ) == {keep: 1}
        assert key_client.get(detail).status_code == status.HTTP_404_NOT_FOUND
        again = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")
        assert again.status_code == status.HTTP_404_NOT_FOUND

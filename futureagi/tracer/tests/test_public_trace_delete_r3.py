# ruff: noqa: F811
"""Public trace delete API, round 3.

Paged ClickHouse tombstones, tombstone count against the live count, one
give-up for the mirror's span batches, a partial bulk failure that reports
what was deleted, and a write scope that reads ``OrgApiKey.scope``.

ClickHouse is the in-memory fake of the round 2 tests, extended to honour the
keyset cursor and the LIMIT of the paged read. No real data is touched.
"""

from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models import OrgApiKey
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
    span_writer,
    trace_writer,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.tests.test_public_trace_delete_r2 import (  # noqa: F401
    BASE,
    FakeClickHouse,
    _pg_trace,
    key_client,
    world,
)
from tracer.views import trace as trace_views

pytestmark = pytest.mark.django_db


class PagedFakeClickHouse(FakeClickHouse):
    """Honours ``after_trace`` / ``after_id`` / ``limit`` and records reads."""

    def __init__(self):
        super().__init__()
        self.reads = []
        self.hidden_per_read = 0
        self.hide_one_on_first_read = False
        self.fail_inserts = False

    def execute_ch_query(self, sql, params=None, **kwargs):
        result = super().execute_ch_query(sql, params, **kwargs)
        params = params or {}
        if "after_trace" not in params:
            return result
        # the paged read: keys only (round 4) or full rows (round 3)
        self.reads.append(dict(params))

        def key(r):
            if "span_row" in r:
                return (r["span_row"][_TRACE], r["span_row"][_ID])
            return (r["trace_id"], r["id"])

        rows = sorted(result.data, key=key)
        after = (params.get("after_trace", ""), params.get("after_id", ""))
        rows = [r for r in rows if key(r) > after]
        if "limit" in params:
            rows = rows[: int(params["limit"])]
        hidden = self.hidden_per_read or (
            1 if self.hide_one_on_first_read and len(self.reads) == 1 else 0
        )
        if hidden:
            rows = rows[: max(len(rows) - hidden, 0)]
        return SimpleNamespace(data=rows)

    def insert_rows(self, table, rows, column_names):
        if self.fail_inserts and table == "spans":
            raise RuntimeError("clickhouse is down")
        return super().insert_rows(table, rows, column_names)


from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS  # noqa: E402

_TRACE = CH_INSERT_COLUMNS.index("trace_id")
_ID = CH_INSERT_COLUMNS.index("id")


@pytest.fixture
def pch(monkeypatch, settings):
    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ENABLED": True}
    fake = PagedFakeClickHouse()
    monkeypatch.setattr(
        V2AnalyticsQueryService, "execute_ch_query", fake.execute_ch_query
    )
    monkeypatch.setattr(trace_writer, "insert_rows", fake.insert_rows)
    monkeypatch.setattr(trace_writer, "dual_write_enabled", lambda: True)
    monkeypatch.setattr(trace_views.time, "sleep", lambda s: None)
    return fake


def _spans_written(fake):
    return [
        dict(zip(cols, tup, strict=False))
        for table, rows, cols in fake.inserts
        if table == "spans"
        for tup in rows
    ]


class TestPagedTombstones:
    def test_the_read_chunk_is_500(self):
        assert collector_tombstones._READ_CHUNK == 500

    def test_spans_are_read_and_tombstoned_in_keyset_chunks(
        self, key_client, world, pch, monkeypatch, django_capture_on_commit_callbacks
    ):
        monkeypatch.setattr(collector_tombstones, "_READ_CHUNK", 3)
        trace_id = pch.seed(world.project, n_spans=8)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert len(pch.reads) > 1, "one unbounded read is the defect"
        assert all(read["limit"] == 3 for read in pch.reads)
        assert pch.reads[0]["after_id"] == ""
        assert pch.reads[1]["after_id"] != ""
        written = _spans_written(pch)
        assert len(written) == 8
        assert len({w["id"] for w in written}) == 8
        assert all(len(rows) <= 3 for t, rows, _c in pch.inserts if t == "spans")
        assert pch.live_trace_ids(world.project) == set()

    def test_every_span_of_several_traces_is_tombstoned_across_chunks(
        self, key_client, world, pch, monkeypatch, django_capture_on_commit_callbacks
    ):
        monkeypatch.setattr(collector_tombstones, "_READ_CHUNK", 2)
        first = pch.seed(world.project, n_spans=3)
        second = pch.seed(world.project, n_spans=4)
        keep = pch.seed(world.project, n_spans=2)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.post(
                f"{BASE}/{world.project.id}/traces/delete",
                {"trace_ids": [first, second]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert pch.live_trace_ids(world.project) == {keep}
        assert len(_spans_written(pch)) == 7


class TestTombstoneCount:
    def test_a_short_read_is_retried_until_the_live_count_is_written(
        self, key_client, world, pch, django_capture_on_commit_callbacks
    ):
        trace_id = pch.seed(world.project, n_spans=3)
        pch.hide_one_on_first_read = True

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert pch.live_trace_ids(world.project) == set()

    def test_a_persistent_shortfall_is_refused_with_503(
        self, key_client, world, pch, django_capture_on_commit_callbacks
    ):
        trace_id = pch.seed(world.project, n_spans=3)
        pch.hidden_per_read = 1

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


class TestPartialBulkFailure:
    def test_bulk_reports_deleted_and_failed_with_207(
        self, key_client, world, pch, django_capture_on_commit_callbacks
    ):
        pg = _pg_trace(world.project)
        ch_only = pch.seed(world.project)
        pch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.post(
                f"{BASE}/{world.project.id}/traces/delete",
                {"trace_ids": [str(pg.id), ch_only]},
                format="json",
            )

        assert response.status_code == status.HTTP_207_MULTI_STATUS
        body = response.json()
        assert body["deleted"] == [str(pg.id)]
        assert body["failed"] == [ch_only]
        assert body["not_found"] == []
        assert Trace.all_objects.get(pk=pg.pk).deleted

    def test_bulk_where_nothing_was_deleted_is_503(
        self, key_client, world, pch, django_capture_on_commit_callbacks
    ):
        ch_only = pch.seed(world.project)
        pch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.post(
                f"{BASE}/{world.project.id}/traces/delete",
                {"trace_ids": [ch_only]},
                format="json",
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_single_delete_is_503_when_clickhouse_cannot_be_written(
        self, key_client, world, pch, django_capture_on_commit_callbacks
    ):
        trace_id = pch.seed(world.project)
        pch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_a_retry_after_a_failure_finishes_the_ch_only_trace(
        self, key_client, world, pch, django_capture_on_commit_callbacks
    ):
        ch_only = pch.seed(world.project)
        pch.fail_inserts = True
        with django_capture_on_commit_callbacks(execute=True):
            key_client.delete(f"{BASE}/{world.project.id}/traces/{ch_only}")
        pch.fail_inserts = False

        with django_capture_on_commit_callbacks(execute=True):
            again = key_client.delete(f"{BASE}/{world.project.id}/traces/{ch_only}")

        assert again.status_code == status.HTTP_204_NO_CONTENT
        assert pch.live_trace_ids(world.project) == set()


class TestMirrorGivesUpOnce:
    def test_remaining_span_batches_stop_after_the_first_gives_up(
        self, world, monkeypatch, django_capture_on_commit_callbacks
    ):
        attempts = []
        monkeypatch.setattr(
            trace_writer, "mirror_traces_to_clickhouse", lambda ids: True
        )
        monkeypatch.setattr(
            span_writer,
            "mirror_spans_to_clickhouse",
            lambda rows, **kw: (attempts.append(len(rows)), False)[1],
        )
        monkeypatch.setattr(trace_views.time, "sleep", lambda s: None)
        monkeypatch.setattr(trace_views, "_DELETION_MIRROR_BATCH", 2)
        monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "1")
        trace = _pg_trace(world.project, spans=6)

        with django_capture_on_commit_callbacks(execute=True):
            trace_views._soft_delete_trace_tree([trace])

        assert len(attempts) == trace_views.DELETION_MIRROR_ATTEMPTS


class TestWriteScopeReadsScope:
    @pytest.fixture
    def stub_scope(self, monkeypatch):
        def apply(value):
            # Set the real OrgApiKey.scope field (row 54), not a class stub.
            OrgApiKey.objects.update(scope=value)

        return apply

    def test_observe_read_key_is_refused_before_anything_is_deleted(
        self, key_client, world, stub_scope
    ):
        stub_scope("observe:read")
        trace = _pg_trace(world.project)

        single = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}")
        bulk = key_client.post(
            f"{BASE}/{world.project.id}/traces/delete",
            {"trace_ids": [str(trace.id)]},
            format="json",
        )

        assert single.status_code == status.HTTP_403_FORBIDDEN
        assert bulk.status_code == status.HTTP_403_FORBIDDEN
        assert not Trace.all_objects.get(pk=trace.pk).deleted

    def test_full_scope_key_deletes(self, key_client, world, stub_scope):
        stub_scope("full")
        trace = _pg_trace(world.project)
        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}")
        assert response.status_code == status.HTTP_204_NO_CONTENT

    def test_the_old_scopes_list_is_no_longer_read(
        self, key_client, world, monkeypatch
    ):
        monkeypatch.setattr(OrgApiKey, "scopes", ["observe:read"], raising=False)
        trace = _pg_trace(world.project)
        response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace.id}")
        assert response.status_code == status.HTTP_204_NO_CONTENT

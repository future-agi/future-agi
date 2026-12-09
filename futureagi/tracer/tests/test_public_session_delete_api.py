# ruff: noqa: F811
"""Public session (thread) delete API.

``POST /tracer/public/v1/projects/<project_id>/threads/<session_id>/delete/``
deletes every live trace of one session, Postgres-backed and collector-only,
through ``delete_traces``.

ClickHouse is the in-memory fake of the trace delete tests, taught to answer
the session read, except in the last section, which runs the session read on
the live test ClickHouse (an owned database on the sidecar) so the fake cannot
hide what the SQL really returns. No real data is touched.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models import OrgApiKey
from accounts.models.audit_log import AuditAction, AuditLog
from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import collector_tombstones, trace_writer
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.public_query.session_traces import (
    live_session_trace_ids,
    live_span_total,
)
from tracer.services.trace_delete import DeleteTooLarge, DeleteUnavailable
from tracer.tests.test_public_trace_delete_r2 import (  # noqa: F401
    BASE,
    _pg_trace,
    _project,
    key_client,
    live_ch,
    world,
)
from tracer.tests.test_public_trace_delete_r3 import (  # noqa: F401
    PagedFakeClickHouse,
)
from tracer.views import public_query
from tracer.views import trace as trace_views

pytestmark = pytest.mark.django_db


# The two forms the session read may pick a span's latest state with. Over a
# Nullable column ClickHouse's argMax skips NULLs, so the plain form answers
# the newest NON-NULL session; a tuple is never NULL, so the tuple form
# answers the newest row's session, NULL included.
_TUPLE_WINNER = "argMax(tuple(trace_session_id, is_deleted), _version)"
_PLAIN_WINNER = "argMax(trace_session_id, _version)"


class SessionFakeClickHouse(PagedFakeClickHouse):
    """Adds ``trace_session_id`` to seeded spans and answers the session read.

    ``rows`` keeps each span's newest version (the tombstone path reads it);
    ``history`` keeps every version, so the session read can be answered the
    way ClickHouse would answer the aggregate the SQL actually uses.
    """

    def __init__(self):
        super().__init__()
        self.session_reads = []
        self.fail_session_read = False
        self.session_read_error = None
        self.history = {}

    def seed_session(self, project, session_id, n_spans=2):
        trace_id = self.seed(project, n_spans=n_spans)
        for key, (row, version) in self.rows.items():
            if key[0] == str(project.id) and row["trace_id"] == trace_id:
                row["trace_session_id"] = str(session_id)
                self.history[key] = [(dict(row), version)]
        return trace_id

    def span_ids(self, project, trace_id):
        return sorted(
            sid
            for (pid, sid), (row, _v) in self.rows.items()
            if pid == str(project.id) and row["trace_id"] == trace_id
        )

    def revise(self, project, trace_id, *, only=None, **changes):
        """Write a newer version of the trace's spans (or of span ``only``)."""
        for key, (row, version) in list(self.rows.items()):
            if key[0] != str(project.id) or row["trace_id"] != trace_id:
                continue
            if only is not None and key[1] != only:
                continue
            newer = {**row, **changes}
            self.rows[key] = (newer, version + 1)
            self.history.setdefault(key, [(dict(row), version)]).append(
                (dict(newer), version + 1)
            )

    def insert_rows(self, table, rows, column_names):
        super().insert_rows(table, rows, column_names)
        if table != "spans":
            return
        for tup in rows:
            row = dict(zip(column_names, tup, strict=False))
            version = row.pop("_version")
            key = (row["project_id"], row["id"])
            self.history.setdefault(key, []).append((row, version))

    def _latest(self, key, sql):
        """``(session, is_deleted)`` of one span, as the SQL's aggregate picks."""
        versions = self.history.get(key) or [self.rows[key]]
        newest = max(versions, key=lambda rv: rv[1])[0]
        if _TUPLE_WINNER in sql:
            return newest.get("trace_session_id"), newest["is_deleted"]
        if _PLAIN_WINNER in sql:
            tagged = [rv for rv in versions if rv[0].get("trace_session_id")]
            session = (
                max(tagged, key=lambda rv: rv[1])[0]["trace_session_id"]
                if tagged
                else None
            )
            return session, newest["is_deleted"]
        raise AssertionError("the session read picks no recognised latest state")

    def execute_ch_query(self, sql, params=None, **kwargs):
        params = params or {}
        if "public_session_id" not in params:
            return super().execute_ch_query(sql, params, **kwargs)
        self.session_reads.append(dict(params))
        if self.fail_session_read:
            raise self.session_read_error or TimeoutError("clickhouse read timed out")
        sql = " ".join(sql.split())
        ids = set()
        for key, (row, _v) in self.rows.items():
            if key[0] != params["project_id"]:
                continue
            session, is_deleted = self._latest(key, sql)
            if not is_deleted and str(session) == params["public_session_id"]:
                ids.add(row["trace_id"])
        return SimpleNamespace(
            data=[{"trace_id": t} for t in sorted(ids)][: int(params["public_limit"])]
        )


@pytest.fixture
def sch(monkeypatch, settings):
    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ENABLED": True}
    fake = SessionFakeClickHouse()
    monkeypatch.setattr(
        V2AnalyticsQueryService, "execute_ch_query", fake.execute_ch_query
    )
    monkeypatch.setattr(trace_writer, "insert_rows", fake.insert_rows)
    monkeypatch.setattr(trace_writer, "dual_write_enabled", lambda: True)
    monkeypatch.setattr(trace_views.time, "sleep", lambda s: None)
    return fake


def _session(project):
    return TraceSession.no_workspace_objects.create(project=project)


def _pg_session_trace(project, session):
    trace = _pg_trace(project)
    trace.session = session
    trace.save(update_fields=["session"])
    return trace


def _url(project, session_id):
    return f"{BASE}/{project.id}/threads/{session_id}/delete/"


def _post(client, project, session_id, body=None):
    return client.post(
        _url(project, session_id),
        {"confirm": True} if body is None else body,
        format="json",
    )


def _audited_ids(project, action=AuditAction.TRACES_DELETED):
    return sorted(
        trace_id
        for entry in AuditLog.objects.filter(action=action, target_id=project.id)
        for trace_id in entry.metadata["trace_ids"]
    )


def _live(trace):
    return not Trace.all_objects.get(pk=trace.pk).deleted


class TestSessionDelete:
    def test_a_write_key_deletes_a_session_of_pg_and_collector_traces(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)
        ch_only = sch.seed_session(world.project, session.id, n_spans=3)

        with django_capture_on_commit_callbacks(execute=True):
            response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": 2, "failed": []}
        assert not _live(pg)
        assert not ObservationSpan.all_objects.filter(
            trace_id=pg.pk, deleted=False
        ).exists()
        assert sch.live_trace_ids(world.project) == set()
        assert ch_only not in sch.live_trace_ids(world.project)

    def test_a_sibling_session_and_another_project_are_untouched(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        sibling = _session(world.project)
        foreign = _session(world.other)
        target = _pg_session_trace(world.project, session)
        sibling_pg = _pg_session_trace(world.project, sibling)
        sibling_ch = sch.seed_session(world.project, sibling.id)
        foreign_pg = _pg_session_trace(world.other, foreign)
        # the same session id in another project's ClickHouse spans
        foreign_ch = sch.seed_session(world.other, session.id)

        with django_capture_on_commit_callbacks(execute=True):
            response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": 1, "failed": []}
        assert not _live(target)
        assert _live(sibling_pg)
        assert _live(foreign_pg)
        assert sch.live_trace_ids(world.project) == {sibling_ch}
        assert sch.live_trace_ids(world.other) == {foreign_ch}

    def test_the_audit_rows_come_from_delete_traces(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)
        ch_only = sch.seed_session(world.project, session.id)

        with django_capture_on_commit_callbacks(execute=True):
            _post(key_client, world.project, session.id)

        assert _audited_ids(world.project) == sorted([str(pg.id), ch_only])
        entries = AuditLog.objects.filter(
            action=AuditAction.TRACES_DELETED, target_id=world.project.id
        )
        assert [e.metadata["source"] for e in entries] == ["public_api"] * len(entries)
        assert all(e.metadata["api_key_id"] for e in entries)
        # no second action for the session as a whole
        assert (
            not AuditLog.objects.filter(target_id=world.project.id)
            .exclude(
                action__in=[
                    AuditAction.TRACES_DELETED,
                    AuditAction.TRACES_DELETE_FAILED,
                ]
            )
            .exists()
        )

    def test_traces_go_to_delete_traces_in_chunks_of_at_most_1000(
        self, key_client, world, sch, monkeypatch
    ):
        session = _session(world.project)
        ids = sorted(str(uuid.uuid4()) for _ in range(2500))
        monkeypatch.setattr(
            public_query,
            "live_session_trace_ids",
            lambda project, session_id, limit: ids,
        )
        monkeypatch.setattr(public_query, "live_span_total", lambda p, t: 0)
        monkeypatch.setattr(public_query, "MAX_SESSION_TRACES", 5000)
        calls = []

        def fake_delete(request, project, trace_ids):
            calls.append(list(trace_ids))
            return list(trace_ids), []

        monkeypatch.setattr(public_query, "_delete_traces", fake_delete)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": 2500, "failed": []}
        assert [len(c) for c in calls] == [1000, 1000, 500]
        assert [i for c in calls for i in c] == ids


class TestSessionMembership:
    """A trace belongs to the session when any of its live spans' NEWEST
    version carries the session, as the thread read decides membership."""

    def test_a_trace_whose_spans_left_the_session_is_not_deleted(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        stays = sch.seed_session(world.project, session.id)
        left = sch.seed_session(world.project, session.id)
        # the newest version of every span of ``left`` carries no session
        sch.revise(world.project, left, trace_session_id=None)

        with django_capture_on_commit_callbacks(execute=True):
            response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": 1, "failed": []}
        assert sch.live_trace_ids(world.project) == {left}
        assert stays not in sch.live_trace_ids(world.project)

    def test_a_tombstoned_span_and_a_span_that_left_do_not_count(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        stays = sch.seed_session(world.project, session.id, n_spans=1)
        mixed = sch.seed_session(world.project, session.id, n_spans=2)
        tagged, other = sch.span_ids(world.project, mixed)
        # ``tagged`` still carries the session, but its newest version is a
        # tombstone; ``other`` is live, but its newest version left the session
        sch.revise(world.project, mixed, only=tagged, is_deleted=1)
        sch.revise(world.project, mixed, only=other, trace_session_id=None)

        with django_capture_on_commit_callbacks(execute=True):
            response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": 1, "failed": []}
        assert sch.live_trace_ids(world.project) == {mixed}
        assert stays not in sch.live_trace_ids(world.project)

    def test_a_span_whose_newest_version_is_deleted_does_not_count(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        sibling = _session(world.project)
        stays = sch.seed_session(world.project, session.id, n_spans=1)
        mixed = sch.seed_session(world.project, session.id, n_spans=2)
        tagged, other = sch.span_ids(world.project, mixed)
        sch.revise(world.project, mixed, only=tagged, is_deleted=1)
        sch.revise(world.project, mixed, only=other, trace_session_id=str(sibling.id))

        with django_capture_on_commit_callbacks(execute=True):
            response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": 1, "failed": []}
        assert sch.live_trace_ids(world.project) == {mixed}
        assert stays not in sch.live_trace_ids(world.project)

    def test_a_trace_counts_while_any_live_span_is_still_in_the_session(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        partly = sch.seed_session(world.project, session.id, n_spans=2)
        moved, _kept = sch.span_ids(world.project, partly)
        sch.revise(world.project, partly, only=moved, trace_session_id=None)

        with django_capture_on_commit_callbacks(execute=True):
            response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"deleted": 1, "failed": []}
        assert sch.live_trace_ids(world.project) == set()


class TestSessionDeleteAuth:
    def test_a_read_only_key_is_refused_and_nothing_is_deleted(
        self, key_client, world, sch
    ):
        OrgApiKey.objects.update(scope="observe:read")
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _live(pg)

    def test_a_cross_org_project_is_a_404(self, key_client, world, sch, organization):
        from accounts.models import Organization

        other_org = Organization.objects.create(name="Elsewhere")
        foreign_project = _project(other_org, None, "Foreign")
        session = _session(foreign_project)
        pg = _pg_session_trace(foreign_project, session)

        response = _post(key_client, foreign_project, session.id)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _live(pg)

    def test_an_unknown_session_is_a_404_before_the_body_is_read(
        self, key_client, world, sch
    ):
        bad_body = _post(key_client, world.project, uuid.uuid4(), {"nonsense": 1})
        good_body = _post(key_client, world.project, uuid.uuid4())

        assert bad_body.status_code == status.HTTP_404_NOT_FOUND
        assert good_body.status_code == status.HTTP_404_NOT_FOUND

    def test_a_session_of_another_project_is_a_404(self, key_client, world, sch):
        session = _session(world.other)
        pg = _pg_session_trace(world.other, session)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _live(pg)

    def test_a_session_whose_traces_are_all_deleted_is_a_404(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        _pg_session_trace(world.project, session)
        with django_capture_on_commit_callbacks(execute=True):
            assert _post(key_client, world.project, session.id).status_code == 200

        again = _post(key_client, world.project, session.id)

        assert again.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("body", [{}, {"confirm": False}, {"confirm": "no"}])
    def test_the_body_must_confirm(self, key_client, world, sch, body):
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)

        response = _post(key_client, world.project, session.id, body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _live(pg)

    @pytest.mark.parametrize(
        "value", ["yes", "1", 1, "true"], ids=["yes", "str1", "int1", "strtrue"]
    )
    def test_confirm_must_be_a_literal_json_true(self, key_client, world, sch, value):
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)

        response = _post(key_client, world.project, session.id, {"confirm": value})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _live(pg)

    def test_unknown_body_fields_are_rejected(self, key_client, world, sch):
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)

        response = _post(
            key_client, world.project, session.id, {"confirm": True, "x": 1}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _live(pg)


class TestSessionDeleteLimits:
    def test_a_session_over_the_trace_cap_is_413_and_nothing_is_deleted(
        self, key_client, world, sch, monkeypatch
    ):
        monkeypatch.setattr(public_query, "MAX_SESSION_TRACES", 2)
        session = _session(world.project)
        pg = [_pg_session_trace(world.project, session) for _ in range(2)]
        ch_only = sch.seed_session(world.project, session.id)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        assert all(_live(t) for t in pg)
        assert sch.live_trace_ids(world.project) == {ch_only}
        assert not [i for i in sch.inserts if i[0] == "spans"]
        assert not AuditLog.objects.filter(target_id=world.project.id).exists()

    def test_a_session_over_the_span_cap_is_413_and_nothing_is_deleted(
        self, key_client, world, sch, settings
    ):
        settings.PUBLIC_TRACE_DELETE_MAX_SPANS = 5
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)
        # 1 Postgres span + 5 collector spans = 6 live spans > 5, though each
        # chunk on its own would fit
        ch_only = sch.seed_session(world.project, session.id, n_spans=5)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        assert _live(pg)
        assert sch.live_trace_ids(world.project) == {ch_only}
        assert not AuditLog.objects.filter(target_id=world.project.id).exists()

    def test_a_clickhouse_time_out_on_the_session_read_is_503_and_deletes_nothing(
        self, key_client, world, sch
    ):
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)
        sch.fail_session_read = True

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert _live(pg)

    def test_the_session_read_is_bounded_by_a_deadline(
        self, key_client, world, sch, monkeypatch
    ):
        captured = {}
        original = sch.execute_ch_query

        def spy(self, sql, params=None, **kwargs):
            if "public_session_id" in (params or {}):
                captured.update(kwargs)
            return original(sql, params, **kwargs)

        monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", spy)
        session = _session(world.project)
        sch.seed_session(world.project, session.id)

        _post(key_client, world.project, session.id)

        # ``timeout_ms`` is no statement deadline; only the server execution
        # cap reaches ClickHouse (as max_execution_time).
        assert "server_execution_cap_ms" in captured, "the session read was not made"
        assert (
            captured["server_execution_cap_ms"] == collector_tombstones._READ_TIMEOUT_MS
        )

    def test_the_session_span_count_is_bounded_by_a_deadline(
        self, world, sch, monkeypatch
    ):
        calls = []
        original = sch.execute_ch_query

        def spy(self, sql, params=None, **kwargs):
            calls.append(kwargs)
            return original(sql, params, **kwargs)

        monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", spy)
        session = _session(world.project)
        ch_only = sch.seed_session(world.project, session.id, n_spans=3)

        assert live_span_total(world.project, [ch_only]) == 3
        caps = {call.get("server_execution_cap_ms") for call in calls}
        assert caps == {collector_tombstones._READ_TIMEOUT_MS}

    def test_live_span_counts_keeps_no_cap_for_its_other_callers(
        self, world, sch, monkeypatch
    ):
        calls = []
        original = sch.execute_ch_query

        def spy(self, sql, params=None, **kwargs):
            calls.append(kwargs)
            return original(sql, params, **kwargs)

        monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", spy)
        trace_id = sch.seed(world.project, n_spans=2)

        counts = collector_tombstones.live_span_counts(world.project.id, [trace_id])

        assert counts == {trace_id: 2}
        assert [call.get("server_execution_cap_ms") for call in calls] == [None]

    def test_a_read_deadline_on_the_session_read_is_503_and_deletes_nothing(
        self, key_client, world, sch
    ):
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)
        sch.fail_session_read = True
        sch.session_read_error = ReadDeadlineExceeded("execution cap exceeded")

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert _live(pg)


class TestSessionDeletePartialFailure:
    def test_a_tombstone_failure_after_a_pg_delete_is_207_with_failed_rows(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        pg = _pg_session_trace(world.project, session)
        ch_only = sch.seed_session(world.project, session.id)
        sch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_207_MULTI_STATUS
        assert response.json() == {"deleted": 1, "failed": [ch_only]}
        assert not _live(pg)
        assert _audited_ids(world.project) == [str(pg.id)]
        assert _audited_ids(world.project, AuditAction.TRACES_DELETE_FAILED) == [
            ch_only
        ]

    def test_nothing_deletable_is_503_with_failed_rows(
        self, key_client, world, sch, django_capture_on_commit_callbacks
    ):
        session = _session(world.project)
        ch_only = sch.seed_session(world.project, session.id)
        sch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert sch.live_trace_ids(world.project) == {ch_only}
        assert _audited_ids(world.project, AuditAction.TRACES_DELETE_FAILED) == [
            ch_only
        ]
        assert _audited_ids(world.project) == []


def _chunked_session(monkeypatch, n=2500):
    """A session of ``n`` (made-up) trace ids, under every cap."""
    ids = sorted(str(uuid.uuid4()) for _ in range(n))
    monkeypatch.setattr(
        public_query,
        "live_session_trace_ids",
        lambda project, session_id, limit: ids,
    )
    monkeypatch.setattr(public_query, "live_span_total", lambda p, t: 0)
    monkeypatch.setattr(public_query, "MAX_SESSION_TRACES", 5000)
    return ids


def _delete_raising_on(monkeypatch, call_no, exc):
    """Stand-in for ``delete_traces``: deletes every chunk but ``call_no``."""
    calls = []

    def fake_delete(request, project, trace_ids):
        calls.append(list(trace_ids))
        if len(calls) == call_no:
            raise exc
        return list(trace_ids), []

    monkeypatch.setattr(public_query, "_delete_traces", fake_delete)
    return calls


class TestSessionDeleteChunkFailure:
    def test_an_unexpected_error_in_chunk_2_of_3_is_207_never_500(
        self, key_client, world, sch, monkeypatch
    ):
        ids = _chunked_session(monkeypatch)
        calls = _delete_raising_on(monkeypatch, 2, RuntimeError("boom"))
        session = _session(world.project)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_207_MULTI_STATUS
        assert response.json() == {"deleted": 1000, "failed": ids[1000:]}
        assert len(calls) == 2
        # the failed chunk and every chunk after it
        failed_audit = _audited_ids(world.project, AuditAction.TRACES_DELETE_FAILED)
        assert failed_audit == ids[1000:]

    def test_an_unexpected_error_in_the_first_chunk_is_503(
        self, key_client, world, sch, monkeypatch
    ):
        ids = _chunked_session(monkeypatch)
        calls = _delete_raising_on(monkeypatch, 1, RuntimeError("boom"))
        session = _session(world.project)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert len(calls) == 1
        failed_audit = _audited_ids(world.project, AuditAction.TRACES_DELETE_FAILED)
        assert failed_audit == ids

    def test_unavailable_in_chunk_2_audits_the_chunks_never_attempted(
        self, key_client, world, sch, monkeypatch
    ):
        # ``delete_traces`` audits the chunk it refused itself; the view
        # audits only the ids it never passed on.
        ids = _chunked_session(monkeypatch)
        _delete_raising_on(monkeypatch, 2, DeleteUnavailable())
        session = _session(world.project)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_207_MULTI_STATUS
        assert response.json() == {"deleted": 1000, "failed": ids[1000:]}
        failed_audit = _audited_ids(world.project, AuditAction.TRACES_DELETE_FAILED)
        assert failed_audit == ids[2000:]

    def test_too_large_after_a_deleted_chunk_audits_the_rest(
        self, key_client, world, sch, monkeypatch
    ):
        ids = _chunked_session(monkeypatch)
        _delete_raising_on(monkeypatch, 2, DeleteTooLarge())
        session = _session(world.project)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_207_MULTI_STATUS
        assert response.json() == {"deleted": 1000, "failed": ids[1000:]}
        # ``delete_traces`` audits no refusal, so the refused chunk is here too
        failed_audit = _audited_ids(world.project, AuditAction.TRACES_DELETE_FAILED)
        assert failed_audit == ids[1000:]

    def test_too_large_on_the_first_chunk_is_413(
        self, key_client, world, sch, monkeypatch
    ):
        _chunked_session(monkeypatch)
        calls = _delete_raising_on(monkeypatch, 1, DeleteTooLarge())
        session = _session(world.project)

        response = _post(key_client, world.project, session.id)

        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        assert len(calls) == 1


# ---------------------------------------------------------------------------
# the session read on the live test ClickHouse
# ---------------------------------------------------------------------------


def _live_span(project, trace_id, span_id, session_id, at, *, deleted=False):
    """One version of a collector span (no Postgres row), stored with
    ``_version`` taken from ``at``, so a later ``at`` is a newer version."""
    # one start time for every version, so all versions share the sort key
    start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start -= timedelta(hours=1)
    return {
        "id": span_id,
        "project_id": str(project.id),
        "org_id": str(project.organization_id),
        "trace_id": trace_id,
        "trace_session_id": session_id,
        "end_user_id": str(uuid.uuid4()),
        "parent_span_id": None,
        "name": "collector-span",
        "observation_type": "llm",
        "status": "OK",
        "start_time": start,
        "end_time": start + timedelta(seconds=1),
        "created_at": at,
        "updated_at": at,
        "span_attributes": {},
        "eval_attributes": {},
        "resource_attributes": {"service.name": "collector-test"},
        "metadata": {"source": "collector-test"},
        "input": "",
        "output": "",
        "span_events": [],
        "deleted": deleted,
    }


def _seed_live(live, spans):
    from tracer.tests._ch_seed import seed_ch_spans

    seed_ch_spans(spans, client=live.http, version_from_created_at=True)


class TestSessionReadOnLiveClickHouse:
    """``live_session_trace_ids`` called directly on a real ClickHouse: a
    trace counts only when a span's NEWEST version is live and still carries
    the session."""

    def test_a_trace_whose_newest_span_version_left_the_session_is_not_read(
        self, world, live_ch
    ):
        session_id = str(uuid.uuid4())
        stays, left = str(uuid.uuid4()), str(uuid.uuid4())
        stays_span, left_span = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
        older = datetime.now(UTC) - timedelta(minutes=5)
        newer = older + timedelta(minutes=1)
        _seed_live(
            live_ch,
            [
                _live_span(world.project, stays, stays_span, session_id, older),
                _live_span(world.project, left, left_span, session_id, older),
            ],
        )
        # positive control: both traces are in the session before the move
        both = sorted([stays, left])
        assert live_session_trace_ids(world.project, session_id, 100) == both
        # the newest version of ``left``'s span carries no session
        moved = _live_span(world.project, left, left_span, None, newer)
        _seed_live(live_ch, [moved])

        assert live_session_trace_ids(world.project, session_id, 100) == [stays]

    def test_a_trace_whose_newest_span_version_is_deleted_is_not_read(
        self, world, live_ch
    ):
        session_id = str(uuid.uuid4())
        stays, gone = str(uuid.uuid4()), str(uuid.uuid4())
        stays_span, gone_span = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
        older = datetime.now(UTC) - timedelta(minutes=5)
        newer = older + timedelta(minutes=1)
        _seed_live(
            live_ch,
            [
                _live_span(world.project, stays, stays_span, session_id, older),
                _live_span(world.project, gone, gone_span, session_id, older),
            ],
        )
        both = sorted([stays, gone])
        assert live_session_trace_ids(world.project, session_id, 100) == both
        # the newest version of ``gone``'s span is a tombstone that still
        # carries the session
        tombstone = _live_span(
            world.project, gone, gone_span, session_id, newer, deleted=True
        )
        _seed_live(live_ch, [tombstone])

        assert live_session_trace_ids(world.project, session_id, 100) == [stays]

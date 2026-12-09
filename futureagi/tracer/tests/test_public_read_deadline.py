"""Every public ClickHouse read carries a server-side statement deadline.

The public runs, traces, threads and daily metrics routes read ClickHouse
through one helper. ``timeout_ms`` is no longer a statement deadline there;
only ``server_execution_cap_ms`` reaches the server (as
``max_execution_time``), so each statement must carry it. A statement the
server stops surfaces as ``ReadDeadlineExceeded`` and the route answers the
same sanitized 503 it gives any unavailable read.

The public trace delete, comment and dataset item routes read ClickHouse
elsewhere: the delete's live span count (under the Postgres row locks), the
comment target lookup and the dataset items' span reads (one of them under
the dataset lock). Each carries a server cap too, and a statement the server
stops gives the answer those routes already give for unavailable ClickHouse.

A stopped statement shows the client nothing but the fixed 503 envelope; a
stop under a lock rolls everything back and releases the lock; and the cap
belongs to its one statement or reader, never to the reads that follow.
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError as HttpDatabaseError
from clickhouse_driver.errors import ServerException
from django.db import OperationalError, connection, connections, transaction
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditAction, AuditLog
from model_hub.models.develop_dataset import Dataset, Row
from tfc.utils.api_errors import build_error_envelope
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.models.trace import Trace
from tracer.services import trace_delete
from tracer.services.clickhouse.application_read_policy import (
    _application_read_execution_cap_ms,
    application_read_settings,
)
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.public_query import service as public_service
from tracer.tests.test_public_dataset_items_api import _dataset
from tracer.tests.test_public_query_api import _client_for, _new_key, _project
from tracer.tests.test_public_trace_delete_api import _alive, _deleted
from tracer.tests.test_public_trace_delete_api import _trace as _pg_trace

BASE = "/tracer/public/v1/projects"
# Distinct from every other read default, so a match is never an accident.
PUBLIC_WALL_MS = 12_345
UNAVAILABLE = "Observe data is temporarily unavailable. Please retry."


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _metrics_window():
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return {"from": _iso(today - timedelta(days=3)), "to": _iso(today)}


# (id, path under the project, query params, status with no rows)
ROUTES = (
    ("runs-list", "runs/", {}, status.HTTP_200_OK),
    ("traces-list", "traces/", {}, status.HTTP_200_OK),
    ("run-detail", f"runs/run-{uuid.uuid4().hex}/", {}, status.HTTP_404_NOT_FOUND),
    ("trace-detail", f"traces/{uuid.uuid4()}/", {}, status.HTTP_404_NOT_FOUND),
    ("threads-list", "threads/", {}, status.HTTP_200_OK),
    ("thread-detail", f"threads/{uuid.uuid4()}/", {}, status.HTTP_404_NOT_FOUND),
    ("metrics-daily", "metrics/daily/", None, status.HTTP_200_OK),
    ("metrics-query", "metrics/", None, status.HTTP_200_OK),
)


def _params(params):
    return _metrics_window() if params is None else params


class _Spy:
    """Stands in for ``V2AnalyticsQueryService.execute_ch_query``."""

    def __init__(self):
        self.calls = []
        self.error = None
        # Called on every statement, before it answers.
        self.hook = None

    def install(self, monkeypatch):
        spy = self

        def execute_ch_query(
            self,
            query,
            params=None,
            timeout_ms=None,
            settings=None,
            *,
            server_execution_cap_ms=None,
        ):
            spy.calls.append(
                {
                    "query": query,
                    "timeout_ms": timeout_ms,
                    "server_execution_cap_ms": server_execution_cap_ms,
                }
            )
            if spy.hook is not None:
                spy.hook()
            if spy.error is not None:
                raise spy.error
            return SimpleNamespace(data=[])

        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.query_service.get_v2_query_client", Mock()
        )
        monkeypatch.setattr(
            V2AnalyticsQueryService, "execute_ch_query", execute_ch_query
        )
        return self


@pytest.fixture
def wall(settings):
    settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS = PUBLIC_WALL_MS
    assert public_service._timeout_ms() == PUBLIC_WALL_MS
    return PUBLIC_WALL_MS


@pytest.fixture
def spy(monkeypatch, wall):
    return _Spy().install(monkeypatch)


@pytest.fixture
def public_client(organization, user):
    key, secret = _new_key(organization, user, name="Public Read Deadline Key")
    return _client_for(APIClient, key, secret)


@pytest.fixture
def public_project(organization, workspace):
    return _project(organization, workspace, "Public Read Deadline")


def _get(client, project, path, params):
    return client.get(f"{BASE}/{project.id}/{path}", _params(params))


# ---------------------------------------------------------------------------
# every statement carries the server cap
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "params", "expected"),
    [route[1:] for route in ROUTES],
    ids=[route[0] for route in ROUTES],
)
def test_public_route_sends_the_server_cap(
    public_client, public_project, spy, path, params, expected
):
    response = _get(public_client, public_project, path, params)

    assert response.status_code == expected, response.content
    assert spy.calls, "the route read nothing from ClickHouse"
    # One wall per request: every cap is what is left of it, so never above
    # the statement cap and never rising from one statement to the next.
    caps = [call["server_execution_cap_ms"] for call in spy.calls]
    assert all(isinstance(cap, int) for cap in caps), caps
    assert all(0 < cap <= public_service._timeout_ms() for cap in caps), caps
    assert caps == sorted(caps, reverse=True), caps


def test_execute_sends_the_server_cap(spy):
    public_service._execute("SELECT 1", {})

    assert len(spy.calls) == 1
    assert spy.calls[0]["server_execution_cap_ms"] == PUBLIC_WALL_MS


def test_execute_sends_nothing_for_an_empty_query(spy):
    assert public_service._execute("", {}) == []
    assert spy.calls == []


class _Builder:
    """A query builder whose hydration statements are fixed text."""

    def build_public_content(self, identities):
        return "SELECT content", {"pairs": tuple(identities)}

    def build_public_trace_tags(self, trace_ids):
        return "SELECT tags", {"ids": tuple(trace_ids)}

    def build_public_thread_names(self, session_ids):
        return "SELECT names", {"ids": tuple(session_ids)}


@pytest.mark.parametrize(
    ("lookup", "rows", "fields", "query"),
    [
        (
            public_service._content_map,
            [{"trace_id": "t1", "id": "s1"}],
            ["inputs"],
            "SELECT content",
        ),
        (
            public_service._trace_tags,
            [{"trace_id": "t1"}],
            ["tags"],
            "SELECT tags",
        ),
        (
            public_service._thread_names,
            [{"session_id": str(uuid.uuid4())}],
            ["name"],
            "SELECT names",
        ),
    ],
    ids=["content", "trace-tags", "thread-names"],
)
def test_hydration_lookups_send_the_server_cap(spy, lookup, rows, fields, query):
    assert lookup(_Builder(), rows, fields) == {}

    assert [call["query"] for call in spy.calls] == [query]
    assert spy.calls[0]["server_execution_cap_ms"] == PUBLIC_WALL_MS


# ---------------------------------------------------------------------------
# a statement the server stops answers the routes' 503
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "params"),
    [route[1:3] for route in ROUTES],
    ids=[route[0] for route in ROUTES],
)
def test_server_deadline_answers_503(public_client, public_project, spy, path, params):
    spy.error = ReadDeadlineExceeded("ClickHouse statement exceeded its execution cap")

    response = _get(public_client, public_project, path, params)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = response.json()
    assert body["code"] == "service_unavailable"
    assert body["detail"] == UNAVAILABLE
    assert body["message"] == UNAVAILABLE
    assert body == build_error_envelope(
        UNAVAILABLE,
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="service_unavailable",
    )
    assert "execution cap" not in response.content.decode()
    assert len(spy.calls) == 1


def _unavailable(response, message=UNAVAILABLE):
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
    assert response.json() == build_error_envelope(
        message,
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="service_unavailable",
    )
    assert "Timeout exceeded" not in response.content.decode()
    assert "execution cap" not in response.content.decode()


# A statement the server stopped: the native lane raises ReadDeadlineExceeded,
# the HTTP lane (span readers) raises the server's TIMEOUT_EXCEEDED (159).
SERVER_STOPS = (
    pytest.param(
        lambda: ReadDeadlineExceeded("ClickHouse statement exceeded its execution cap"),
        id="read-deadline",
    ),
    pytest.param(
        lambda: HttpDatabaseError(
            "Received ClickHouse exception, code: 159, server response: "
            "Code: 159. DB::Exception: Timeout exceeded: elapsed 12.3 seconds"
        ),
        id="http-timeout-exceeded",
    ),
)


# ---------------------------------------------------------------------------
# trace delete: the live span count under the Postgres row locks
# ---------------------------------------------------------------------------


@pytest.fixture
def collector_reads(monkeypatch):
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)


def _delete(client, project, trace_id):
    return client.delete(f"{BASE}/{project.id}/traces/{trace_id}/")


def _assert_delete_cap(spy, wall):
    caps = [call["server_execution_cap_ms"] for call in spy.calls]
    assert len(caps) == 1, spy.calls
    assert isinstance(caps[0], int), caps
    assert 0 < caps[0] <= wall


@pytest.mark.django_db
def test_trace_delete_live_count_sends_a_server_cap(
    public_client, public_project, spy, collector_reads, wall
):
    response = _delete(public_client, public_project, uuid.uuid4())

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    _assert_delete_cap(spy, wall)


def test_trace_delete_recount_sends_a_server_cap(spy, wall):
    project = SimpleNamespace(id=uuid.uuid4())

    assert trace_delete._still_live(project, [str(uuid.uuid4())]) == set()
    _assert_delete_cap(spy, wall)


@pytest.mark.django_db
def test_trace_delete_server_deadline_answers_503(
    public_client, public_project, spy, collector_reads
):
    spy.error = ReadDeadlineExceeded("ClickHouse statement exceeded its execution cap")

    _unavailable(_delete(public_client, public_project, uuid.uuid4()))
    assert len(spy.calls) == 1


# ---------------------------------------------------------------------------
# span readers: the cap their statements are sent with
# ---------------------------------------------------------------------------


def _effective_cap_seconds():
    """``max_execution_time`` an application reader built now is sent with."""
    return application_read_settings({}).get("max_execution_time")


class _Reader:
    """A span reader: every lookup finds nothing, or raises ``error``."""

    def __init__(self, store):
        self._store = store
        self._client = self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def _read(self, name, value):
        self._store.reads.append(name)
        if self._store.hook is not None:
            self._store.hook()
        if self._store.error is not None:
            raise self._store.error
        return value

    def query(self, sql, parameters=None, settings=None):
        return SimpleNamespace(result_rows=self._read("query", []))

    def scope_by_ids(self, span_ids, *, project_ids=None):
        return self._read("scope_by_ids", {})

    def roots_by_trace_ids(self, trace_ids, **scope):
        return self._read("roots_by_trace_ids", list(self._store.roots))

    def list_by_ids(self, span_ids, **scope):
        return self._read("list_by_ids", [])


class _Readers:
    """Stands in for ``get_reader``; records the cap each reader is built with."""

    def __init__(self, name):
        self.name = name
        self.caps = []
        self.reads = []
        self.roots = []
        self.error = None
        # Called on every read, before it answers.
        self.hook = None

    def __call__(self):
        self.caps.append(_effective_cap_seconds())
        return _Reader(self)


@pytest.fixture
def readers(monkeypatch, wall):
    """Separate stand-ins for the shared ``get_reader`` and dataset_bulk's own."""
    shared, bulk = _Readers("shared"), _Readers("dataset_bulk")
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", shared)
    monkeypatch.setattr("tracer.services.dataset_bulk.get_reader", bulk)
    return SimpleNamespace(shared=shared, bulk=bulk)


def test_a_real_span_reader_is_built_with_the_cap(monkeypatch, wall):
    """The comment trace lookup builds a real ``CHSpanReader``; only the HTTP
    client is replaced. The client's settings carry the cap."""
    from tracer.views import observe_comment

    built = []

    class _Client:
        def query(self, sql, parameters=None, settings=None):
            return SimpleNamespace(result_rows=[])

        def close(self):
            pass

    def create_client(**kwargs):
        built.append(application_read_settings(kwargs.get("settings")))
        return _Client()

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_v2_config",
        lambda: {
            "host": "127.0.0.1",
            "http_port": 8123,
            "tcp_port": 9000,
            "user": "default",
            "password": "",
            "database": "default",
            "server_enforced_readonly": False,
        },
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.application_read_transport."
        "create_application_read_http_client",
        create_client,
    )

    assert observe_comment._trace_exists(str(uuid.uuid4()), str(uuid.uuid4())) is False
    assert [settings["max_execution_time"] for settings in built] == [wall / 1000]


# ---------------------------------------------------------------------------
# comments: the target lookup
# ---------------------------------------------------------------------------


def _comment(client, project, target):
    return client.post(
        f"{BASE}/{project.id}/comments/",
        {**target, "body": "deadline check"},
        format="json",
    )


COMMENT_TARGETS = (
    pytest.param(lambda: {"trace_id": str(uuid.uuid4())}, "query", id="trace"),
    pytest.param(
        lambda: {"span_id": f"span-{uuid.uuid4().hex}"}, "scope_by_ids", id="span"
    ),
)


@pytest.mark.django_db
@pytest.mark.parametrize(("target", "read"), COMMENT_TARGETS)
def test_comment_target_lookup_sends_the_cap(
    public_client, public_project, readers, wall, target, read
):
    response = _comment(public_client, public_project, target())

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert readers.shared.reads == [read]
    assert readers.shared.caps == [wall / 1000]


@pytest.mark.django_db
@pytest.mark.parametrize(("target", "read"), COMMENT_TARGETS)
@pytest.mark.parametrize("stop", SERVER_STOPS)
def test_comment_target_server_deadline_answers_503(
    public_client, public_project, readers, target, read, stop
):
    readers.shared.error = stop()

    _unavailable(_comment(public_client, public_project, target()))
    assert readers.shared.reads == [read]


# ---------------------------------------------------------------------------
# dataset items: the span lookup, the import under the dataset lock and the
# recheck of a span that left
# ---------------------------------------------------------------------------


DATASET_UNAVAILABLE = "The dataset is temporarily unavailable. Please retry."


@pytest.fixture
def dataset(organization, workspace, user):
    return _dataset(organization, workspace, user)


def _add_items(client, project, dataset, body):
    return client.post(
        f"{BASE}/{project.id}/datasets/{dataset.id}/items/", body, format="json"
    )


def _root(project, trace_id):
    return SimpleNamespace(id="root-span", trace_id=trace_id, project_id=project.id)


@pytest.mark.django_db
def test_dataset_items_reads_send_the_cap(
    public_client, public_project, dataset, readers, wall
):
    trace_id = str(uuid.uuid4())
    readers.shared.roots = [_root(public_project, trace_id)]

    response = _add_items(
        public_client, public_project, dataset, {"trace_ids": [trace_id]}
    )

    # The span left before the import: reported not found, nothing added.
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["not_found"] == [trace_id]
    assert readers.shared.reads == ["roots_by_trace_ids", "list_by_ids"]
    assert readers.bulk.reads == ["list_by_ids"]
    assert readers.shared.caps == [wall / 1000, wall / 1000]
    assert readers.bulk.caps == [wall / 1000]


@pytest.mark.django_db
def test_dataset_span_lookup_sends_the_cap(
    public_client, public_project, dataset, readers, wall
):
    span_id = f"span-{uuid.uuid4().hex}"

    response = _add_items(
        public_client, public_project, dataset, {"span_ids": [span_id]}
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["not_found"] == [span_id]
    assert readers.shared.reads == ["list_by_ids"]
    assert readers.shared.caps == [wall / 1000]


@pytest.mark.django_db
@pytest.mark.parametrize("stop", SERVER_STOPS)
def test_dataset_lookup_server_deadline_answers_503(
    public_client, public_project, dataset, readers, stop
):
    readers.shared.error = stop()

    _unavailable(
        _add_items(
            public_client, public_project, dataset, {"trace_ids": [str(uuid.uuid4())]}
        )
    )


@pytest.mark.django_db
@pytest.mark.parametrize("stop", SERVER_STOPS)
def test_dataset_import_server_deadline_answers_503(
    public_client, public_project, dataset, readers, stop
):
    trace_id = str(uuid.uuid4())
    readers.shared.roots = [_root(public_project, trace_id)]
    readers.bulk.error = stop()

    _unavailable(
        _add_items(public_client, public_project, dataset, {"trace_ids": [trace_id]}),
        DATASET_UNAVAILABLE,
    )
    assert readers.bulk.reads == ["list_by_ids"]


# ---------------------------------------------------------------------------
# a stopped statement shows the client the fixed 503 envelope only
# ---------------------------------------------------------------------------


# What a server's timeout can carry: the SQL, a setting, a query id, a host.
LEAKS = (
    "SELECT secret_prompt FROM spans",
    "max_execution_time=12345",
    "query_id=0d9f3c7e-leak-4b1a",
    "ch-leak-7.internal.example",
)
LEAK_TEXT = (
    "Timeout exceeded: elapsed 12.4 seconds, maximum: 12.345, while running "
    "SELECT secret_prompt FROM spans WHERE project_id = 'p' SETTINGS "
    "max_execution_time=12345 (query_id=0d9f3c7e-leak-4b1a, "
    "host ch-leak-7.internal.example)"
)
LEAKY_STOPS = (
    pytest.param(lambda: ReadDeadlineExceeded(LEAK_TEXT), id="read-deadline"),
    pytest.param(
        lambda: HttpDatabaseError(
            "Received ClickHouse exception, code: 159, server response: "
            f"Code: 159. DB::Exception: {LEAK_TEXT}. (TIMEOUT_EXCEEDED)"
        ),
        id="http-159",
    ),
    pytest.param(lambda: ServerException(LEAK_TEXT, code=159), id="native-159"),
)


def _sanitized_503(response, message=UNAVAILABLE):
    _unavailable(response, message)
    shown = [response.content.decode()]
    shown += [f"{name}: {value}" for name, value in response.headers.items()]
    for leak in LEAKS:
        assert not [text for text in shown if leak in text], leak


@pytest.mark.django_db
@pytest.mark.parametrize("stop", LEAKY_STOPS)
def test_list_route_503_shows_nothing_of_the_failure(
    public_client, public_project, spy, stop
):
    spy.error = stop()

    _sanitized_503(_get(public_client, public_project, "traces/", {}))


@pytest.mark.django_db
@pytest.mark.parametrize("stop", LEAKY_STOPS)
def test_trace_delete_503_shows_nothing_of_the_failure(
    public_client, public_project, spy, collector_reads, stop
):
    spy.error = stop()

    _sanitized_503(_delete(public_client, public_project, uuid.uuid4()))


@pytest.mark.django_db
@pytest.mark.parametrize("stop", LEAKY_STOPS)
def test_comment_503_shows_nothing_of_the_failure(
    public_client, public_project, readers, stop
):
    readers.shared.error = stop()

    _sanitized_503(
        _comment(public_client, public_project, {"trace_id": str(uuid.uuid4())})
    )


@pytest.mark.django_db
@pytest.mark.parametrize("stop", LEAKY_STOPS)
def test_dataset_lookup_503_shows_nothing_of_the_failure(
    public_client, public_project, dataset, readers, stop
):
    readers.shared.error = stop()

    _sanitized_503(
        _add_items(
            public_client, public_project, dataset, {"trace_ids": [str(uuid.uuid4())]}
        )
    )


@pytest.mark.django_db
@pytest.mark.parametrize("stop", LEAKY_STOPS)
def test_dataset_import_503_shows_nothing_of_the_failure(
    public_client, public_project, dataset, readers, stop
):
    trace_id = str(uuid.uuid4())
    readers.shared.roots = [_root(public_project, trace_id)]
    readers.bulk.error = stop()

    _sanitized_503(
        _add_items(public_client, public_project, dataset, {"trace_ids": [trace_id]}),
        DATASET_UNAVAILABLE,
    )


# ---------------------------------------------------------------------------
# a stop under a lock: nothing written, the lock released
# ---------------------------------------------------------------------------


def _lock_elsewhere(model, pk) -> dict:
    """Whether a second database connection can lock the row at once.

    ``SELECT ... FOR UPDATE NOWAIT`` on its own connection and thread:
    ``{"locked": True}`` when it got the row, ``{"locked": False, ...}`` when
    another transaction holds it.
    """
    table = connection.ops.quote_name(model._meta.db_table)
    column = connection.ops.quote_name(model._meta.pk.column)
    result = {}

    def run():
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT 1 FROM {table} WHERE {column} = %s FOR UPDATE NOWAIT",
                    [str(pk)],
                )
                result["locked"] = cursor.fetchone() is not None
        except OperationalError as exc:
            result["locked"] = False
            result["error"] = type(exc).__name__
        finally:
            connections.close_all()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(30)
    assert not thread.is_alive(), "the lock probe did not finish"
    return result


def _bulk_delete(client, project, trace_ids):
    return client.post(
        f"{BASE}/{project.id}/traces/delete", {"trace_ids": trace_ids}, format="json"
    )


def _audits(action):
    return AuditLog.objects.filter(action=action)


@pytest.fixture
def clickhouse_writes(monkeypatch):
    """Every row the span writer's insert primitive is asked to write."""
    from tracer.services.clickhouse.v2 import trace_writer

    writes = []
    monkeypatch.setattr(
        trace_writer,
        "insert_rows",
        lambda table, rows, column_names: writes.append((table, list(rows))),
    )
    return writes


def _live_count_caps(spy):
    return [
        call["server_execution_cap_ms"]
        for call in spy.calls
        if "n_spans" in call["query"]
    ]


@pytest.mark.django_db
def test_trace_delete_stopped_under_the_row_locks_deletes_nothing_and_a_retry_works(
    public_client, public_project, spy, collector_reads, clickhouse_writes, monkeypatch
):
    trace = _pg_trace(public_project)
    collector_only = str(uuid.uuid4())
    requested = [str(trace.id), collector_only]
    tombstones = []
    monkeypatch.setattr(
        collector_tombstones,
        "tombstone_spans",
        lambda *args, **kwargs: tombstones.append(args) or 0,
    )
    spy.error = ReadDeadlineExceeded("ClickHouse statement exceeded its execution cap")

    _unavailable(_bulk_delete(public_client, public_project, requested))

    assert _alive(trace)
    assert tombstones == []
    assert clickhouse_writes == []
    assert not _audits(AuditAction.TRACES_DELETED).exists()
    refused = _audits(AuditAction.TRACES_DELETE_FAILED)
    assert refused.count() == 1
    assert sorted(refused.get().metadata["trace_ids"]) == sorted(requested)

    spy.error = None
    response = _bulk_delete(public_client, public_project, requested)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json() == {
        "deleted": [str(trace.id)],
        "not_found": [collector_only],
    }
    assert _deleted(trace)
    assert tombstones == []
    assert _audits(AuditAction.TRACES_DELETED).count() == 1
    assert refused.count() == 1
    assert _live_count_caps(spy) == [trace_delete.LIVE_SPAN_READ_CAP_MS] * 2


@pytest.mark.django_db(transaction=True)
def test_trace_delete_stopped_under_the_row_locks_releases_them(
    public_client, public_project, spy, collector_reads, clickhouse_writes
):
    if connection.vendor != "postgresql":
        pytest.skip("two PostgreSQL connections are required")
    trace = _pg_trace(public_project)
    during = {}
    spy.hook = lambda: during.update(_lock_elsewhere(Trace, trace.pk))
    spy.error = ReadDeadlineExceeded("ClickHouse statement exceeded its execution cap")

    _unavailable(
        _bulk_delete(public_client, public_project, [str(trace.id), str(uuid.uuid4())])
    )

    # The count ran while the request held the trace row; once it answered,
    # the row is free and untouched.
    assert during.get("locked") is False, during
    assert _lock_elsewhere(Trace, trace.pk) == {"locked": True}
    assert _alive(trace)
    assert clickhouse_writes == []
    assert _live_count_caps(spy) == [trace_delete.LIVE_SPAN_READ_CAP_MS]
    assert not _audits(AuditAction.TRACES_DELETED).exists()
    assert _audits(AuditAction.TRACES_DELETE_FAILED).count() == 1


@pytest.mark.django_db(transaction=True)
def test_dataset_read_stopped_under_the_lock_writes_nothing_and_releases_it(
    public_client, public_project, dataset, readers
):
    if connection.vendor != "postgresql":
        pytest.skip("two PostgreSQL connections are required")
    trace_id = str(uuid.uuid4())
    readers.shared.roots = [_root(public_project, trace_id)]
    during = {}
    readers.bulk.hook = lambda: during.update(_lock_elsewhere(Dataset, dataset.pk))
    readers.bulk.error = HttpDatabaseError(
        "Received ClickHouse exception, code: 159, server response: "
        "Code: 159. DB::Exception: Timeout exceeded. (TIMEOUT_EXCEEDED)"
    )

    _unavailable(
        _add_items(public_client, public_project, dataset, {"trace_ids": [trace_id]}),
        DATASET_UNAVAILABLE,
    )

    assert readers.bulk.reads == ["list_by_ids"]
    assert during.get("locked") is False, during
    assert _lock_elsewhere(Dataset, dataset.pk) == {"locked": True}
    assert not Row.no_workspace_objects.filter(dataset_id=dataset.pk).exists()
    assert not DatasetImportReceipt.objects.filter(dataset_id=dataset.pk).exists()
    assert not _audits(AuditAction.DATASET_ITEMS_ADDED_FROM_TRACES).exists()


# ---------------------------------------------------------------------------
# the cap belongs to its one statement or reader
# ---------------------------------------------------------------------------


class _NativeClient:
    """The process's native ClickHouse client: records each statement's settings."""

    server_enforced_readonly = False
    server_profile_locked = False

    def __init__(self):
        self.sent = []
        self.error = None

    def execute_read_with_progress(self, query, params, timeout_ms=None, settings=None):
        self.sent.append((query, dict(settings or {})))
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return [], [], None, 0, 0


@pytest.fixture
def native(monkeypatch, wall):
    client = _NativeClient()
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: client,
    )
    return client


def _plain_read(query):
    return V2AnalyticsQueryService().execute_ch_query(query, {})


def _sent_caps(native):
    # 0 is ClickHouse's "no limit": application reads send it explicitly.
    return {
        query: settings.get("max_execution_time") for query, settings in native.sent
    }


def test_a_capped_read_leaves_later_reads_of_its_thread_uncapped(native, wall):
    def capped_then_plain():
        public_service._execute("SELECT capped", {})
        _plain_read("SELECT plain")
        return _application_read_execution_cap_ms.get()

    # One worker thread, reused by the next task, as a server thread is.
    with ThreadPoolExecutor(max_workers=1) as pool:
        left = pool.submit(capped_then_plain).result(30)
        pool.submit(_plain_read, "SELECT later").result(30)
    _plain_read("SELECT elsewhere")

    assert left is None
    assert _application_read_execution_cap_ms.get() is None
    assert _sent_caps(native) == {
        "SELECT capped": wall / 1000,
        "SELECT plain": 0,
        "SELECT later": 0,
        "SELECT elsewhere": 0,
    }


def test_a_capped_read_the_server_stops_leaves_no_cap_behind(native, wall):
    native.error = ServerException("Timeout exceeded", code=159)

    with pytest.raises(ReadDeadlineExceeded):
        public_service._execute("SELECT capped", {})
    _plain_read("SELECT plain")

    assert _application_read_execution_cap_ms.get() is None
    assert _sent_caps(native) == {"SELECT capped": wall / 1000, "SELECT plain": 0}


def test_a_capped_reader_leaves_later_readers_uncapped(monkeypatch, wall):
    """Each reader builds its own HTTP client (``get_reader`` caches none), and
    only the one built inside ``reader_with_server_cap`` carries the cap."""
    import clickhouse_connect

    from tracer.services.clickhouse import v2

    built = []

    class _HttpClient:
        def close(self):
            pass

    def get_client(**kwargs):
        built.append(dict(kwargs.get("settings") or {}))
        return _HttpClient()

    monkeypatch.setattr(clickhouse_connect, "get_client", get_client)
    monkeypatch.setattr(
        "tfc.telemetry.instrumentation.instrument_clickhouse_client",
        lambda client: client,
    )
    monkeypatch.setattr(
        v2,
        "get_v2_config",
        lambda: {
            "host": "127.0.0.1",
            "http_port": 8123,
            "tcp_port": 9000,
            "user": "default",
            "password": "",
            "database": "default",
            "server_enforced_readonly": False,
        },
    )

    with v2.reader_with_server_cap(wall):
        # Built while a capped reader is still open.
        with v2.get_reader():
            pass
    with v2.get_reader():
        pass
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(lambda: v2.reader_with_server_cap(wall).close()).result(30)
        pool.submit(lambda: v2.get_reader().close()).result(30)

    assert [settings.get("max_execution_time") for settings in built] == [
        wall / 1000,
        0,
        0,
        wall / 1000,
        0,
    ]
    assert _application_read_execution_cap_ms.get() is None

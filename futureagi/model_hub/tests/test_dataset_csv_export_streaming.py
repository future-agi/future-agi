"""Streaming CSV export tests for DownloadDatasetView."""

import csv
import io

import pytest
from asgiref.sync import async_to_sync
from django.core.handlers.asgi import ASGIHandler
from django.db import InterfaceError, OperationalError, connection
from django.test.utils import CaptureQueriesContext
from structlog.testing import capture_logs

from accounts.models.organization_membership import OrganizationMembership
from accounts.stream_access import IncrementalStreamingHttpResponse, recheck_access
from accounts.tests._asgi_stream import asgi_bodies
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import dataset_csv_export
from model_hub.services.dataset_csv_export import (
    export_filename,
    terminate_csv_stream_on_error,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


def _download(client, dataset):
    return client.get(f"/model-hub/develops/{dataset.id}/download_dataset/")


def _read_csv_rows(response):
    content = b"".join(response.streaming_content).decode("utf-8")
    return list(csv.reader(io.StringIO(content)))


def _asgi_messages(response):
    messages = []

    async def send(message):
        messages.append(message)

    async_to_sync(ASGIHandler().send_response)(response, send)
    return messages


def _create_column(dataset, name, *, source=SourceChoices.OTHERS.value):
    return Column.objects.create(
        dataset=dataset,
        name=name,
        data_type=DataTypeChoices.TEXT.value,
        source=source,
    )


def _add_cell(dataset, column, row, value, *, deleted=False):
    return Cell.objects.create(
        dataset=dataset,
        column=column,
        row=row,
        value=value,
        deleted=deleted,
    )


def test_download_dataset_streams_incrementally_with_bounded_queries(
    auth_client, organization, workspace, monkeypatch
):
    monkeypatch.setattr(dataset_csv_export, "DATASET_CSV_EXPORT_CHUNK_SIZE", 2)

    dataset = Dataset.no_workspace_objects.create(
        name="Streaming Export",
        organization=organization,
        workspace=workspace,
    )
    col_prompt = _create_column(dataset, "prompt")
    col_answer = _create_column(dataset, "answer")
    col_notes = _create_column(dataset, "notes")
    dataset.column_order = [str(col_answer.id), str(col_prompt.id)]
    dataset.save()

    row_0 = Row.objects.create(dataset=dataset, order=0)
    row_1a = Row.objects.create(dataset=dataset, order=1)
    row_1b = Row.objects.create(dataset=dataset, order=1)
    row_2 = Row.objects.create(dataset=dataset, order=2)
    row_3 = Row.objects.create(dataset=dataset, order=3)
    deleted_row = Row.objects.create(dataset=dataset, order=4, deleted=True)

    _add_cell(dataset, col_answer, row_0, "ok, yes")
    _add_cell(dataset, col_prompt, row_0, 'say "hi"')
    _add_cell(dataset, col_notes, row_0, "line1\nline2")
    _add_cell(dataset, col_answer, row_1a, "dup-a")
    _add_cell(dataset, col_prompt, row_1a, "café 🚀")
    _add_cell(dataset, col_answer, row_1b, "dup-b")
    _add_cell(dataset, col_prompt, row_1b, None)
    _add_cell(dataset, col_answer, row_2, "kept")
    _add_cell(dataset, col_prompt, row_2, "hidden-cell", deleted=True)
    _add_cell(dataset, col_answer, row_3, "last")
    _add_cell(dataset, col_answer, deleted_row, "deleted-row")

    with CaptureQueriesContext(connection) as initial_queries:
        response = _download(auth_client, dataset)

    assert response.status_code == 200
    assert isinstance(response, IncrementalStreamingHttpResponse)
    assert response["Content-Type"] == "text/csv"
    expected_disposition = 'attachment; filename="Streaming Export.csv"'
    assert response["Content-Disposition"] == expected_disposition

    with CaptureQueriesContext(connection) as stream_queries:
        bodies = asgi_bodies(response, lambda: None)

    assert len(bodies) == 4
    parsed = list(csv.reader(io.StringIO(b"".join(bodies).decode("utf-8"))))

    dup_rows = {
        row_1a.id: ["dup-a", "café 🚀", ""],
        row_1b.id: ["dup-b", "", ""],
    }
    ordered_dups = [dup_rows[rid] for rid in sorted(dup_rows)]
    assert parsed == [
        ["answer", "prompt", "notes"],
        ["ok, yes", 'say "hi"', "line1\nline2"],
        *ordered_dups,
        ["kept", "", ""],
        ["last", "", ""],
    ]

    row_table = Row._meta.db_table
    cell_table = Cell._meta.db_table
    initial_row_queries = [q["sql"] for q in initial_queries if row_table in q["sql"]]
    initial_cell_queries = [q["sql"] for q in initial_queries if cell_table in q["sql"]]
    stream_row_queries = [q["sql"] for q in stream_queries if row_table in q["sql"]]
    stream_cell_queries = [q["sql"] for q in stream_queries if cell_table in q["sql"]]
    assert len(initial_row_queries) == 1
    assert len(initial_cell_queries) == 1
    assert len(stream_row_queries) == 2
    assert len(stream_cell_queries) == 2
    all_row_queries = initial_row_queries + stream_row_queries
    all_cell_queries = initial_cell_queries + stream_cell_queries
    assert all("LIMIT 2" in sql.upper() for sql in all_row_queries)
    assert all("JOIN" not in sql.upper() for sql in all_cell_queries)


def test_download_dataset_excludes_experiment_columns_unless_snapshot(
    auth_client, organization, workspace
):
    build_ds = Dataset.no_workspace_objects.create(
        name="build-ds",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    snap_ds = Dataset.no_workspace_objects.create(
        name="snap-ds",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )

    for ds in (build_ds, snap_ds):
        c_plain = _create_column(ds, "input", source=SourceChoices.OTHERS.value)
        c_exp = _create_column(ds, "exp_out", source=SourceChoices.EXPERIMENT.value)
        c_eval = _create_column(
            ds,
            "exp_eval",
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
        )
        c_tags = _create_column(
            ds,
            "exp_tags",
            source=SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
        )
        ds.column_order = [
            str(c_plain.id),
            str(c_exp.id),
            str(c_eval.id),
            str(c_tags.id),
        ]
        ds.save()
        row = Row.objects.create(dataset=ds, order=0)
        _add_cell(ds, c_plain, row, "hello")
        _add_cell(ds, c_exp, row, "out")
        _add_cell(ds, c_eval, row, "pass")
        _add_cell(ds, c_tags, row, "tag")

    build_resp = _download(auth_client, build_ds)
    snap_resp = _download(auth_client, snap_ds)

    assert build_resp.status_code == 200
    assert snap_resp.status_code == 200
    assert _read_csv_rows(build_resp) == [["input"], ["hello"]]
    assert _read_csv_rows(snap_resp) == [
        ["input", "exp_out", "exp_eval", "exp_tags"],
        ["hello", "out", "pass", "tag"],
    ]


def test_download_dataset_empty_rows_and_empty_columns_parity(
    auth_client, organization, workspace
):
    no_rows_ds = Dataset.no_workspace_objects.create(
        name="header-only",
        organization=organization,
        workspace=workspace,
    )
    c1 = _create_column(no_rows_ds, "prompt")
    c2 = _create_column(no_rows_ds, "answer")
    no_rows_ds.column_order = [str(c1.id), str(c2.id)]
    no_rows_ds.save()

    no_cols_ds = Dataset.no_workspace_objects.create(
        name="no-columns",
        organization=organization,
        workspace=workspace,
    )
    Row.objects.create(dataset=no_cols_ds, order=0)

    no_rows_resp = _download(auth_client, no_rows_ds)
    no_cols_resp = _download(auth_client, no_cols_ds)

    assert no_rows_resp.status_code == 200
    assert b"".join(no_rows_resp.streaming_content) == b"prompt,answer\n"
    assert no_cols_resp.status_code == 200
    assert b"".join(no_cols_resp.streaming_content) == b"\n"


def test_download_dataset_stops_under_asgi_when_membership_revoked(
    auth_client, user, organization, workspace, settings, monkeypatch
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    monkeypatch.setattr(dataset_csv_export, "DATASET_CSV_EXPORT_CHUNK_SIZE", 1)

    dataset = Dataset.no_workspace_objects.create(
        name="revoked-stream",
        organization=organization,
        workspace=workspace,
    )
    col = _create_column(dataset, "prompt")
    for idx in range(3):
        row = Row.objects.create(dataset=dataset, order=idx)
        _add_cell(dataset, col, row, f"secret-row-{idx}")

    def remove_member():
        OrganizationMembership.no_workspace_objects.filter(
            user=user,
            organization=organization,
        ).update(is_active=False)

    response = _download(auth_client, dataset)
    assert response.status_code == 200
    assert asgi_bodies(response, remove_member) == [b"prompt\n"]


def test_download_dataset_sanitizes_control_chars_in_filename(
    auth_client, organization, workspace
):
    dataset = Dataset.no_workspace_objects.create(
        name="report\r\nX-Injected: 1/bad",
        organization=organization,
        workspace=workspace,
    )

    response = _download(auth_client, dataset)
    assert response.status_code == 200
    b"".join(response.streaming_content)

    disposition = response["Content-Disposition"]
    assert "\r" not in disposition
    assert "\n" not in disposition
    assert disposition.startswith("attachment;")
    assert "reportX-Injected: 1_bad.csv" in disposition
    assert export_filename(None) == "dataset.csv"
    assert export_filename(" \r\n\t ") == "dataset.csv"


@pytest.mark.parametrize("error_class", [OperationalError, InterfaceError])
def test_download_dataset_first_batch_db_error_returns_503_json(
    auth_client, organization, workspace, monkeypatch, error_class
):
    dataset = Dataset.no_workspace_objects.create(
        name="first-batch-db-error",
        organization=organization,
        workspace=workspace,
    )
    col = _create_column(dataset, "prompt")
    row = Row.objects.create(dataset=dataset, order=0)
    _add_cell(dataset, col, row, "hello")

    def fail_first_batch(*_args, **_kwargs):
        raise error_class("synthetic lock timeout detail")

    monkeypatch.setattr(dataset_csv_export, "_fetch_csv_batch", fail_first_batch)

    with capture_logs() as logs:
        response = _download(auth_client, dataset)

    assert response.status_code == 503
    assert not isinstance(response, IncrementalStreamingHttpResponse)
    body = response.json()
    assert body["status"] is False
    assert body["type"] == "service_unavailable"
    assert "synthetic lock timeout" not in response.content.decode()
    assert any(entry["event"] == "api_database_unavailable" for entry in logs)


def test_download_dataset_first_batch_unexpected_error_returns_500_json(
    auth_client, organization, workspace, monkeypatch, settings
):
    dataset = Dataset.no_workspace_objects.create(
        name="first-batch-unexpected-error",
        organization=organization,
        workspace=workspace,
    )
    col = _create_column(dataset, "prompt")
    row = Row.objects.create(dataset=dataset, order=0)
    _add_cell(dataset, col, row, "hello")

    def fail_first_batch(*_args, **_kwargs):
        raise RuntimeError("synthetic private batch detail")

    monkeypatch.setattr(dataset_csv_export, "_fetch_csv_batch", fail_first_batch)
    settings.DEBUG = False
    auth_client.raise_request_exception = False

    response = _download(auth_client, dataset)

    assert response.status_code == 500
    assert not isinstance(response, IncrementalStreamingHttpResponse)
    body = response.json()
    assert body["status"] is False
    assert body["type"] == "server_error"
    assert "synthetic private" not in response.content.decode()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("error_class", [OperationalError, InterfaceError])
def test_download_dataset_mid_stream_db_error_closes_asgi_response_cleanly(
    auth_client, organization, workspace, monkeypatch, error_class
):
    monkeypatch.setattr(dataset_csv_export, "DATASET_CSV_EXPORT_CHUNK_SIZE", 1)

    dataset = Dataset.no_workspace_objects.create(
        name="mid-stream-db-error",
        organization=organization,
        workspace=workspace,
    )
    col = _create_column(dataset, "prompt")
    for idx in range(3):
        row = Row.objects.create(dataset=dataset, order=idx)
        _add_cell(dataset, col, row, f"row-{idx}")

    real_fetch = dataset_csv_export._fetch_csv_batch
    batch_calls = 0

    def fail_second_batch(*args, **kwargs):
        nonlocal batch_calls
        batch_calls += 1
        if batch_calls == 2:
            raise error_class("terminating connection due to administrator command")
        return real_fetch(*args, **kwargs)

    close_old_calls = []
    real_close_old = dataset_csv_export.close_old_connections

    def spy_close_old():
        close_old_calls.append(True)
        real_close_old()

    monkeypatch.setattr(dataset_csv_export, "_fetch_csv_batch", fail_second_batch)
    monkeypatch.setattr(dataset_csv_export, "close_old_connections", spy_close_old)

    response = _download(auth_client, dataset)
    assert response.status_code == 200
    assert isinstance(response, IncrementalStreamingHttpResponse)

    with capture_logs() as logs:
        messages = _asgi_messages(response)

    assert messages[0]["type"] == "http.response.start"
    assert messages[0]["status"] == 200
    body_chunks = [
        msg["body"]
        for msg in messages
        if msg["type"] == "http.response.body" and msg.get("body")
    ]
    assert body_chunks == [b"prompt\n", b"row-0\n"]
    assert messages[-1]["type"] == "http.response.body"
    assert not messages[-1].get("more_body", False)
    assert len(close_old_calls) == 1
    assert any(
        entry["event"] == "dataset_csv_export_stream_db_failed"
        and entry["dataset_id"] == str(dataset.id)
        for entry in logs
    )

    monkeypatch.setattr(dataset_csv_export, "_fetch_csv_batch", real_fetch)
    follow_up = _download(auth_client, dataset)
    assert follow_up.status_code == 200
    assert _read_csv_rows(follow_up) == [["prompt"], ["row-0"], ["row-1"], ["row-2"]]


def test_terminate_csv_stream_on_error_closes_source_and_db_outside_atomic(
    monkeypatch, settings
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0

    class TrackingSource:
        def __init__(self, items):
            self._items = iter(items)
            self.closed = False

        def __iter__(self):
            return self

        def __next__(self):
            return next(self._items)

        def close(self):
            self.closed = True

    close_events = []

    class FakeConnection:
        in_atomic_block = False

        def close(self):
            close_events.append("connection.close")

    monkeypatch.setattr(
        dataset_csv_export,
        "close_old_connections",
        lambda: close_events.append("close_old_connections"),
    )
    monkeypatch.setattr(dataset_csv_export, "connection", FakeConnection())

    recheck_calls = 0

    def failing_access_check():
        nonlocal recheck_calls
        recheck_calls += 1
        if recheck_calls >= 3:
            raise OperationalError("connection dropped during membership check")
        return True

    source = TrackingSource([b"prompt\n", b"row-0\n", b"row-1\n"])
    guarded = recheck_access(source, failing_access_check)
    stream = terminate_csv_stream_on_error(guarded, dataset_id="ds-db-err")

    with capture_logs() as db_logs:
        emitted = list(stream)

    assert emitted == [b"prompt\n"]
    assert source.closed is True
    assert close_events == ["close_old_connections", "connection.close"]
    assert any(
        entry["event"] == "dataset_csv_export_stream_db_failed"
        and entry["dataset_id"] == "ds-db-err"
        for entry in db_logs
    )

    class AtomicConnection:
        in_atomic_block = True

        def close(self):
            close_events.append("atomic.connection.close")

    close_events.clear()
    monkeypatch.setattr(dataset_csv_export, "connection", AtomicConnection())
    atomic_source = TrackingSource([b"prompt\n", b"row-0\n", b"row-1\n"])
    atomic_calls = 0

    def failing_atomic_check():
        nonlocal atomic_calls
        atomic_calls += 1
        if atomic_calls >= 3:
            raise OperationalError("connection dropped inside atomic block")
        return True

    atomic_guarded = recheck_access(atomic_source, failing_atomic_check)
    atomic_stream = terminate_csv_stream_on_error(
        atomic_guarded, dataset_id="ds-atomic-err"
    )
    with capture_logs() as atomic_logs:
        emitted_atomic = list(atomic_stream)

    assert emitted_atomic == [b"prompt\n"]
    assert atomic_source.closed is True
    assert close_events == []
    assert any(
        entry["event"] == "dataset_csv_export_stream_db_failed"
        and entry["dataset_id"] == "ds-atomic-err"
        for entry in atomic_logs
    )

    class ExplodingSource(TrackingSource):
        def __next__(self):
            item = super().__next__()
            if item is None:
                raise RuntimeError("unexpected encoder failure")
            return item

    bad_source = ExplodingSource([b"prompt\n", None, b"row-1\n"])
    bad_stream = terminate_csv_stream_on_error(bad_source, dataset_id="ds-rt-err")

    with capture_logs() as rt_logs:
        emitted_bad = list(bad_stream)

    assert emitted_bad == [b"prompt\n"]
    assert bad_source.closed is True
    assert any(
        entry["event"] == "dataset_csv_export_stream_failed"
        and entry["dataset_id"] == "ds-rt-err"
        for entry in rt_logs
    )

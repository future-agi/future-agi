"""Dataset CSV build, download, and cleanup tests."""

import asyncio
import csv
import gc
import io
from collections.abc import Iterator, Sequence
from contextvars import Context, copy_context
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import IO
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from django.db import InterfaceError, OperationalError, connection
from django.http import FileResponse
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from accounts.stream_access import recheck_access
from accounts.tests._asgi_stream import asgi_bodies
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import dataset_csv_export
from model_hub.services.dataset_csv_asgi import DatasetCSVDownloads, current_download
from model_hub.services.dataset_csv_export import (
    export_filename,
    terminate_csv_stream_on_error,
)
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


def _download(client, dataset):
    return client.get(f"/model-hub/develops/{dataset.id}/download_dataset/")


def _sync_chunks(response: FileResponse) -> Iterator[bytes]:
    chunks = response.streaming_content
    assert isinstance(chunks, Iterator)
    return chunks


def _read_csv_rows(response):
    content = b"".join(response.streaming_content).decode("utf-8")
    return list(csv.reader(io.StringIO(content)))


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


def test_download_dataset_builds_before_transfer_with_bounded_queries(
    auth_client: APIClient,
    organization: Organization,
    workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    assert isinstance(response, FileResponse)
    assert response["Content-Type"] == "text/csv"
    expected_disposition = 'attachment; filename="Streaming Export.csv"'
    assert response["Content-Disposition"] == expected_disposition

    with CaptureQueriesContext(connection) as stream_queries:
        bodies = asgi_bodies(response, lambda: None)

    assert sum(map(len, bodies)) == int(response["Content-Length"])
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
    assert len(initial_row_queries) == 3
    assert len(initial_cell_queries) == 3
    assert not stream_row_queries
    assert not stream_cell_queries
    assert all("LIMIT 2" in sql.upper() for sql in initial_row_queries)
    assert all("JOIN" not in sql.upper() for sql in initial_cell_queries)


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
    monkeypatch.setattr(FileResponse, "block_size", len(b"prompt\n"))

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
    assert not isinstance(response, FileResponse)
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
    assert not isinstance(response, FileResponse)
    body = response.json()
    assert body["status"] is False
    assert body["type"] == "server_error"
    assert "synthetic private" not in response.content.decode()


@pytest.fixture
def export_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[IO[bytes]]:
    # Retain the handles so garbage collection cannot hide a missing close.
    files: list[IO[bytes]] = []

    def track_file(*, suffix: str, delete: bool) -> IO[bytes]:
        output = NamedTemporaryFile(dir=tmp_path, suffix=suffix, delete=delete)
        files.append(output)
        return output

    monkeypatch.setattr(dataset_csv_export, "NamedTemporaryFile", track_file)
    return files


def _assert_removed(files: list[IO[bytes]]) -> None:
    (output,) = files
    assert output.closed
    assert not Path(output.name).exists()


@pytest.fixture
def large_dataset(organization: Organization, workspace: Workspace) -> Dataset:
    dataset = Dataset.no_workspace_objects.create(
        name="Complete export",
        organization=organization,
        workspace=workspace,
    )
    column = _create_column(dataset, "prompt")
    rows = Row.objects.bulk_create(
        [Row(dataset=dataset, order=index) for index in range(2500)]
    )
    Cell.objects.bulk_create(
        [
            Cell(dataset=dataset, column=column, row=row, value=f"row-{row.order}")
            for row in rows
        ]
    )
    return dataset


@pytest.mark.parametrize(
    ("error_class", "expected_status", "error_type"),
    [
        (OperationalError, 503, "service_unavailable"),
        (InterfaceError, 503, "service_unavailable"),
        (RuntimeError, 500, "server_error"),
    ],
)
def test_second_page_failure_returns_only_json_and_removes_file(
    auth_client: APIClient,
    large_dataset: Dataset,
    export_files: list[IO[bytes]],
    monkeypatch: pytest.MonkeyPatch,
    error_class: type[Exception],
    expected_status: int,
    error_type: str,
) -> None:
    real_fetch = dataset_csv_export._fetch_csv_batch
    cursors: list[tuple[int, UUID] | None] = []
    bytes_written: list[int] = []

    def fail_second_batch(
        dataset: Dataset,
        column_ids: Sequence[UUID],
        last_cursor: tuple[int, UUID] | None,
        batch_size: int,
    ) -> tuple[bytes | None, tuple[int, UUID] | None, bool]:
        cursors.append(last_cursor)
        if last_cursor is not None:
            bytes_written.append(export_files[0].tell())
            raise error_class("private second page detail")
        return real_fetch(dataset, column_ids, last_cursor, batch_size)

    close_old = Mock()
    monkeypatch.setattr(dataset_csv_export, "_fetch_csv_batch", fail_second_batch)
    monkeypatch.setattr(dataset_csv_export, "close_old_connections", close_old)
    response = _download(auth_client, large_dataset)

    first, second = cursors
    assert first is None
    assert second is not None and second[0] == 999
    first_page = b"prompt\n" + b"".join(f"row-{i}\n".encode() for i in range(1000))
    assert bytes_written == [len(first_page)]
    assert response.status_code == expected_status
    assert not response.streaming
    assert "Content-Disposition" not in response
    assert response["Content-Type"].startswith("application/json")
    assert response.json()["status"] is False
    assert response.json()["type"] == error_type
    assert b"private second page" not in response.content
    assert b"row-0" not in response.content
    close_old.assert_not_called()  # The test runs inside an atomic block.
    _assert_removed(export_files)


@pytest.mark.django_db(transaction=True)
def test_asgi_disconnect_during_fetch_stops_build_and_removes_file(
    user: User,
    large_dataset: Dataset,
    export_files: list[IO[bytes]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Start with the same empty request context as a server task.
    clear_workspace_context()
    from tfc.asgi import application

    token = issue_tokens(user)["access"]
    scope = {
        "type": "http",
        "method": "GET",
        "path": f"/model-hub/develops/{large_dataset.id}/download_dataset/",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"authorization", f"Bearer {token}".encode()),
        ],
    }
    release = Event()
    real_fetch = dataset_csv_export._fetch_csv_batch
    cursors: list[tuple[int, UUID] | None] = []

    async def serve() -> None:
        loop = asyncio.get_running_loop()
        fetching = asyncio.Event()

        def blocked_fetch(
            dataset: Dataset,
            column_ids: Sequence[UUID],
            last_cursor: tuple[int, UUID] | None,
            batch_size: int,
        ) -> tuple[bytes | None, tuple[int, UUID] | None, bool]:
            cursors.append(last_cursor)
            page = real_fetch(dataset, column_ids, last_cursor, batch_size)
            if page[2]:  # Block a page with more rows to fetch.
                loop.call_soon_threadsafe(fetching.set)
                if not release.wait(timeout=10):
                    raise TimeoutError("No disconnect during CSV build")
            return page

        monkeypatch.setattr(dataset_csv_export, "_fetch_csv_batch", blocked_fetch)
        incoming = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if incoming:
                return incoming.pop()
            await fetching.wait()
            (output,) = export_files
            assert not output.closed and Path(output.name).exists()
            # Resume the worker only after the disconnect reaches the wrapper.
            loop.call_soon(release.set)
            return {"type": "http.disconnect"}

        send = AsyncMock()
        await application(scope, receive, send)
        send.assert_not_awaited()
        assert release.is_set()
        assert not gc.isenabled()
        _assert_removed(export_files)
        assert not list(tmp_path.iterdir())

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        asyncio.run(serve())
    finally:
        release.set()
        if was_enabled:
            gc.enable()
    assert cursors == [None]


@pytest.mark.parametrize("late", [False, True])
def test_asgi_cleanup_owns_abandoned_and_late_files(
    export_files: list[IO[bytes]], late: bool
) -> None:
    workers: list[Context] = []

    def open_file() -> None:
        download = current_download.get()
        assert download is not None
        output = dataset_csv_export.NamedTemporaryFile(suffix=".csv", delete=True)
        download.track(output)

    async def abandon(scope, receive, send):
        if late:
            # The worker inherited the request context but has not opened a file.
            workers.append(copy_context())
        else:
            await asyncio.to_thread(open_file)
            assert not export_files[0].closed
        raise asyncio.CancelledError

    async def serve() -> None:
        scope = {"type": "http", "path": "/model-hub/develops/id/download_dataset/"}
        with pytest.raises(asyncio.CancelledError):
            await DatasetCSVDownloads(abandon)(scope, AsyncMock(), AsyncMock())
        assert current_download.get() is None
        if late:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.to_thread(workers[0].run, open_file)
        _assert_removed(export_files)

    asyncio.run(serve())


def _legacy_owner(organization: Organization) -> User:
    owner: User = User.objects.create_user(
        email="csv-owner@example.com",
        name="Legacy owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    assert not OrganizationMembership._base_manager.filter(user=owner).exists()
    assert not WorkspaceMembership._base_manager.filter(user=owner).exists()
    return owner


@pytest.fixture
def owner_dataset(organization: Organization, workspace: Workspace) -> Dataset:
    dataset = Dataset.no_workspace_objects.create(
        name="Owner export", organization=organization, workspace=workspace
    )
    column = _create_column(dataset, "prompt")
    row = Row.objects.create(dataset=dataset, order=0)
    _add_cell(dataset, column, row, "owner row")
    return dataset


@pytest.mark.parametrize("own_organization", [True, False])
@override_settings(STREAM_ACCESS_RECHECK_SECONDS=0)
def test_legacy_owner_can_download_only_from_own_organization(
    auth_client: APIClient,
    organization: Organization,
    owner_dataset: Dataset,
    export_files: list[IO[bytes]],
    own_organization: bool,
) -> None:
    owner_org = organization
    if not own_organization:
        owner_org = Organization.objects.create(name="Other organization")

    # Keep the target workspace bound so both users reach the pre-build check.
    auth_client.force_authenticate(user=_legacy_owner(owner_org))
    response = _download(auth_client, owner_dataset)
    if not own_organization:
        assert response.status_code == 403
        assert not response.streaming
        assert not export_files
        return

    assert response.status_code == 200
    assert isinstance(response, FileResponse)
    assert b"".join(_sync_chunks(response)) == b"prompt\nowner row\n"
    _assert_removed(export_files)


@pytest.mark.parametrize(
    "case",
    ["inactive", "removed", "deleted_org", "deleted_workspace", "member", "admin"],
)
def test_legacy_owner_fallback_refuses_ineligible_accounts(
    auth_client: APIClient,
    organization: Organization,
    workspace: Workspace,
    owner_dataset: Dataset,
    export_files: list[IO[bytes]],
    case: str,
) -> None:
    owner = _legacy_owner(organization)
    auth_client.force_authenticate(user=owner)
    # Leave the authenticated user object unchanged to exercise the fresh check.
    if case == "inactive":
        User.objects.filter(pk=owner.pk).update(is_active=False)
    elif case == "removed":
        OrganizationMembership.objects.create(
            user=owner,
            organization=organization,
            is_active=False,
            removed_at=timezone.now(),
        )
    elif case == "deleted_org":
        OrganizationMembership.objects.create(
            user=owner, organization=organization, deleted=True
        )
    elif case == "deleted_workspace":
        WorkspaceMembership.objects.create(
            user=owner, workspace=workspace, deleted=True
        )
    else:
        role = OrganizationRoles.ADMIN if case == "admin" else OrganizationRoles.MEMBER
        User.objects.filter(pk=owner.pk).update(organization_role=role)

    response = _download(auth_client, owner_dataset)
    assert response.status_code == 403
    assert not response.streaming
    assert not export_files


@pytest.mark.parametrize("deleted_elsewhere", [False, True])
@override_settings(STREAM_ACCESS_RECHECK_SECONDS=0)
def test_signed_in_legacy_owner_without_a_selected_workspace(
    api_client: APIClient,
    organization: Organization,
    owner_dataset: Dataset,
    export_files: list[IO[bytes]],
    deleted_elsewhere: bool,
) -> None:
    owner = _legacy_owner(organization)
    if deleted_elsewhere:
        OrganizationMembership.objects.create(
            user=owner,
            organization=Organization.objects.create(name="Former organization"),
            deleted=True,
        )
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(owner)['access']}")
    response = _download(api_client, owner_dataset)
    assert response.wsgi_request._authenticated_request_scope == (organization, None)
    if deleted_elsewhere:
        # Sign-in accepts this account, but the stream check counts every row.
        assert response.status_code == 403
        assert not response.streaming
        assert not export_files
        return

    assert response.status_code == 200
    assert isinstance(response, FileResponse)
    assert b"".join(_sync_chunks(response)) == b"prompt\nowner row\n"
    _assert_removed(export_files)


def test_all_2500_rows_arrive_and_file_is_removed(
    auth_client: APIClient, large_dataset: Dataset, export_files: list[IO[bytes]]
) -> None:
    expected = b"prompt\n" + b"".join(f"row-{i}\n".encode() for i in range(2500))
    response = _download(auth_client, large_dataset)

    assert response.status_code == 200
    assert isinstance(response, FileResponse)
    assert response["Content-Type"] == "text/csv"
    assert response["Content-Length"] == str(len(expected))
    disposition = 'attachment; filename="Complete export.csv"'
    assert response["Content-Disposition"] == disposition
    (output,) = export_files
    assert Path(output.name).stat().st_size == len(expected)
    assert b"".join(_sync_chunks(response)) == expected
    _assert_removed(export_files)


@pytest.mark.parametrize("read_first_block", [True, False])
def test_closing_unfinished_download_removes_file(
    auth_client: APIClient,
    large_dataset: Dataset,
    export_files: list[IO[bytes]],
    read_first_block: bool,
) -> None:
    response = _download(auth_client, large_dataset)
    assert isinstance(response, FileResponse)
    (output,) = export_files
    chunks = _sync_chunks(response)
    if read_first_block:
        first = next(chunks)
        assert first.startswith(b"prompt\nrow-0\n")
        assert len(first) < int(response["Content-Length"])
    assert Path(output.name).exists()
    response.close()
    _assert_removed(export_files)


def test_csv_byte_limit_rejects_oversize_file_and_allows_exact_fit(
    auth_client: APIClient,
    organization: Organization,
    workspace: Workspace,
    export_files: list[IO[bytes]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dataset = Dataset.no_workspace_objects.create(
        name="Bounded export", organization=organization, workspace=workspace
    )
    column = _create_column(dataset, "prompt")
    row = Row.objects.create(dataset=dataset, order=0)
    _add_cell(dataset, column, row, "\u00e9")
    expected = "prompt\n\u00e9\n".encode()
    limit = "DATASET_CSV_EXPORT_MAX_BYTES"
    monkeypatch.setattr(dataset_csv_export, limit, len(expected) - 1)
    refused = _download(auth_client, dataset)
    assert refused.status_code == 413
    assert not refused.streaming
    assert refused.json()["status"] is False
    assert refused.json()["code"] == "dataset_csv_too_large"
    _assert_removed(export_files)

    export_files.clear()
    monkeypatch.setattr(dataset_csv_export, limit, len(expected))
    accepted = _download(auth_client, dataset)
    assert accepted.status_code == 200
    assert b"".join(accepted.streaming_content) == expected
    _assert_removed(export_files)


def test_response_construction_failure_removes_completed_file(
    auth_client: APIClient,
    organization: Organization,
    workspace: Workspace,
    export_files: list[IO[bytes]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dataset = Dataset.no_workspace_objects.create(
        name="Header error", organization=organization, workspace=workspace
    )
    fail = Mock(side_effect=OSError("private header detail"))
    monkeypatch.setattr(FileResponse, "set_headers", fail)
    response = _download(auth_client, dataset)
    fail.assert_called_once()
    assert response.status_code == 500
    assert response.json()["type"] == "server_error"
    assert b"private header" not in response.content
    _assert_removed(export_files)


@pytest.mark.parametrize("allowed_at_start", [True, False])
def test_access_required_before_build_and_before_serving(
    auth_client: APIClient,
    organization: Organization,
    workspace: Workspace,
    export_files: list[IO[bytes]],
    monkeypatch: pytest.MonkeyPatch,
    allowed_at_start: bool,
) -> None:
    dataset = Dataset.no_workspace_objects.create(
        name="Access check", organization=organization, workspace=workspace
    )
    check = Mock(side_effect=[allowed_at_start, False])
    monkeypatch.setattr(dataset_csv_export, "request_access_is_current", check)
    response = _download(auth_client, dataset)
    assert response.status_code == 403
    assert not response.streaming
    if allowed_at_start:
        _assert_removed(export_files)
    else:
        assert not export_files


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

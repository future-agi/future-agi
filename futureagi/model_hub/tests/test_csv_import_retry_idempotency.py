"""Regression tests for CSV dataset import retry idempotency and failure states."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework import status

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import file_import_state
from model_hub.services.file_import_state import MAX_FILE_IMPORT_AGE
from model_hub.views.datasets.create import file_upload
from model_hub.views.utils.dataset_readiness import dataset_import_refusal
from tfc.temporal.drop_in.marks_failed import MarksFailedTaskWorkflow, marker_activity

pytestmark = pytest.mark.django_db(transaction=True)


class _SimulatedWorkerKill(BaseException):
    """Simulates a hard worker kill (SIGKILL / OOM) bypassing except Exception."""


def _make_local_dataset(
    organization,
    workspace,
    user,
    *,
    name: str,
    processing_status: str = "queued",
    extra_config: dict | None = None,
) -> Dataset:
    config = {
        "dataset_source_local": True,
        "file_processing_status": processing_status,
        "file_processing_queued_at": timezone.now().isoformat(),
        "original_filename": "rows.csv",
        "file_url": "minio://rows.csv",
    }
    if extra_config:
        config.update(extra_config)
    return Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="GenerativeLLM",
        dataset_config=config,
    )


def _seed_partial_attempt(
    dataset: Dataset,
    *,
    row_count: int = 3,
    populated_rows: int = 1,
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """Populate columns, rows, and partial cells left by an interrupted attempt."""
    col_a = Column.objects.create(
        id=uuid.uuid4(),
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        status=StatusType.RUNNING.value,
        dataset=dataset,
    )
    col_b = Column.objects.create(
        id=uuid.uuid4(),
        name="output",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        status=StatusType.RUNNING.value,
        dataset=dataset,
    )
    rows = [
        Row.objects.create(id=uuid.uuid4(), dataset=dataset, order=i)
        for i in range(row_count)
    ]
    cells = []
    for row in rows[:populated_rows]:
        cells.append(
            Cell(
                dataset=dataset,
                column=col_a,
                row=row,
                value=f"stale-in-{row.order}",
                status=CellStatus.PASS.value,
            )
        )
        cells.append(
            Cell(
                dataset=dataset,
                column=col_b,
                row=row,
                value=f"stale-out-{row.order}",
                status=CellStatus.PASS.value,
            )
        )
    if cells:
        Cell.objects.bulk_create(cells)
    dataset.column_order = [str(col_a.id), str(col_b.id)]
    dataset.column_config = {
        str(col_a.id): {"is_visible": True, "is_frozen": None},
        str(col_b.id): {"is_visible": True, "is_frozen": None},
    }
    dataset.save(update_fields=["column_order", "column_config", "updated_at"])
    return [col_a.id, col_b.id], [row.id for row in rows]


def _mock_csv_download(monkeypatch, tmp_path, csv_text: str):
    counter = {"n": 0}

    def _download(file_url, original_filename=None, *, organization_id):
        counter["n"] += 1
        path = tmp_path / f"attempt_{counter['n']}.csv"
        path.write_text(csv_text, encoding="utf-8")
        return str(path)

    monkeypatch.setattr(file_upload, "download_file_from_minio", _download)
    return counter


def _row_values(dataset: Dataset) -> list[tuple[int, str | None, str | None]]:
    cols = {
        c.name: c.id
        for c in Column.no_workspace_objects.filter(dataset=dataset, deleted=False)
    }
    rows = list(
        Row.no_workspace_objects.filter(dataset=dataset, deleted=False).order_by(
            "order"
        )
    )
    cells = {
        (cell.row_id, cell.column_id): cell.value
        for cell in Cell.no_workspace_objects.filter(dataset=dataset, deleted=False)
    }
    return [
        (
            row.order,
            cells.get((row.id, cols["input"])),
            cells.get((row.id, cols["output"])),
        )
        for row in rows
    ]


def test_retry_after_partial_creating_cells_purges_prior_attempt_without_duplicates(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Partial Retry Dataset",
        processing_status="creating_cells",
    )
    stale_col_ids, stale_row_ids = _seed_partial_attempt(
        dataset, row_count=3, populated_rows=1
    )
    _mock_csv_download(
        monkeypatch,
        tmp_path,
        "input,output\nq1,a1\nq2,a2\nq3,a3\n",
    )

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "completed"
    columns = list(Column.all_objects.filter(dataset=dataset))
    rows = list(Row.all_objects.filter(dataset=dataset))
    cells = list(Cell.all_objects.filter(dataset=dataset))
    assert len(columns) == 2
    assert len(rows) == 3
    assert len(cells) == 6
    assert not (set(stale_col_ids) & {col.id for col in columns})
    assert not (set(stale_row_ids) & {row.id for row in rows})
    assert set(dataset.column_order) == {str(col.id) for col in columns}
    assert set(dataset.column_config) == set(dataset.column_order)
    assert _row_values(dataset) == [
        (0, "q1", "a1"),
        (1, "q2", "a2"),
        (2, "q3", "a3"),
    ]


@pytest.mark.parametrize("initial_status", ["processing", "failed"])
def test_retry_after_processing_or_failed_clears_stale_error_and_completes(
    organization, workspace, user, monkeypatch, tmp_path, initial_status
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name=f"Retry From {initial_status}",
        processing_status=initial_status,
        extra_config={
            "file_processing_error": "previous failure",
            "file_processing_failed_at": timezone.now().isoformat(),
        },
    )
    _seed_partial_attempt(dataset, row_count=2, populated_rows=2)
    _mock_csv_download(monkeypatch, tmp_path, "input,output\nhello,world\nfoo,bar\n")

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "completed"
    assert "file_processing_error" not in dataset.dataset_config
    assert "file_processing_failed_at" not in dataset.dataset_config
    assert Column.all_objects.filter(dataset=dataset).count() == 2
    assert Row.all_objects.filter(dataset=dataset).count() == 2
    assert Cell.all_objects.filter(dataset=dataset).count() == 4
    assert _row_values(dataset) == [(0, "hello", "world"), (1, "foo", "bar")]


def test_three_consecutive_mid_import_kills_then_retry_leaves_exact_single_copy(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Triple Crash Retry Dataset",
        processing_status="queued",
    )
    _mock_csv_download(
        monkeypatch,
        tmp_path,
        "input,output\nr0,o0\nr1,o1\nr2,o2\nr3,o3\n",
    )

    real_bulk_create = Cell.objects.bulk_create
    state = {"kills_remaining": 3}

    def _kill_mid_cell_write(objs, *args, **kwargs):
        if state["kills_remaining"] > 0:
            state["kills_remaining"] -= 1
            # Commit a partial cell batch, then simulate a SIGKILL before completion.
            real_bulk_create(list(objs)[:2], *args, **kwargs)
            raise _SimulatedWorkerKill("worker OOM killed")
        return real_bulk_create(objs, *args, **kwargs)

    monkeypatch.setattr(Cell.objects, "bulk_create", _kill_mid_cell_write)

    for _ in range(3):
        with pytest.raises(_SimulatedWorkerKill):
            file_upload.process_dataset_from_file.run_sync(
                str(dataset.id), "minio://rows.csv", "rows.csv"
            )
        dataset.refresh_from_db()
        assert dataset.dataset_config["file_processing_status"] == "creating_cells"
        assert Column.all_objects.filter(dataset=dataset).count() == 2
        assert Row.all_objects.filter(dataset=dataset).count() == 4
        assert Cell.all_objects.filter(dataset=dataset).count() == 2

    # Fourth attempt runs without interruption and must leave an exact single copy.
    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "completed"
    assert Column.all_objects.filter(dataset=dataset).count() == 2
    assert Row.all_objects.filter(dataset=dataset).count() == 4
    assert Cell.all_objects.filter(dataset=dataset).count() == 8
    assert _row_values(dataset) == [
        (0, "r0", "o0"),
        (1, "r1", "o1"),
        (2, "r2", "o2"),
        (3, "r3", "o3"),
    ]


def test_completed_dataset_redelivery_is_idempotent_noop_without_wiping_data(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Already Completed Dataset",
        processing_status="queued",
    )
    downloads = _mock_csv_download(
        monkeypatch, tmp_path, "input,output\nkeep1,val1\nkeep2,val2\n"
    )

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )
    assert downloads["n"] == 1

    original_col_ids = set(
        Column.all_objects.filter(dataset=dataset).values_list("id", flat=True)
    )
    original_row_ids = set(
        Row.all_objects.filter(dataset=dataset).values_list("id", flat=True)
    )
    original_cell_ids = set(
        Cell.all_objects.filter(dataset=dataset).values_list("id", flat=True)
    )

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("Completed import must not re-download or re-import")

    monkeypatch.setattr(file_upload, "download_file_from_minio", _fail_if_called)

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "completed"
    assert (
        set(Column.all_objects.filter(dataset=dataset).values_list("id", flat=True))
        == original_col_ids
    )
    assert (
        set(Row.all_objects.filter(dataset=dataset).values_list("id", flat=True))
        == original_row_ids
    )
    assert (
        set(Cell.all_objects.filter(dataset=dataset).values_list("id", flat=True))
        == original_cell_ids
    )


def test_superseded_attempt_cannot_duplicate_or_overwrite_newer_attempt(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Superseded Attempt Dataset",
        processing_status="queued",
    )
    csv_text = "input,output\nalpha,beta\n"

    def _download_with_takeover(file_url, original_filename=None, *, organization_id):
        # Simulate a newer attempt taking ownership while attempt 1 is downloading.
        stored = Dataset.no_workspace_objects.get(id=dataset.id)
        cfg = dict(stored.dataset_config or {})
        cfg["file_processing_attempt_id"] = "newer-attempt-id"
        stored.dataset_config = cfg
        stored.save(update_fields=["dataset_config", "updated_at"])
        path = tmp_path / "superseded.csv"
        path.write_text(csv_text, encoding="utf-8")
        return str(path)

    monkeypatch.setattr(
        file_upload, "download_file_from_minio", _download_with_takeover
    )

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_attempt_id"] == "newer-attempt-id"
    assert dataset.dataset_config["file_processing_status"] == "processing"
    assert Column.all_objects.filter(dataset=dataset).count() == 0
    assert Row.all_objects.filter(dataset=dataset).count() == 0


def test_superseded_attempt_error_does_not_mark_newer_attempt_failed(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Superseded Error Dataset",
        processing_status="queued",
    )
    _mock_csv_download(monkeypatch, tmp_path, "input,output\na,b\n")

    def _fail_after_newer_attempt_takes_over(*args, **kwargs):
        stored = Dataset.no_workspace_objects.get(id=dataset.id)
        cfg = dict(stored.dataset_config or {})
        cfg["file_processing_attempt_id"] = "active-attempt-2"
        cfg["file_processing_status"] = "processing"
        stored.dataset_config = cfg
        stored.save(update_fields=["dataset_config", "updated_at"])
        raise RuntimeError("stale attempt lost its rows")

    monkeypatch.setattr(
        file_upload, "handle_columns_bulk", _fail_after_newer_attempt_takes_over
    )

    with pytest.raises(RuntimeError, match="stale attempt lost its rows"):
        file_upload.process_dataset_from_file.run_sync(
            str(dataset.id), "minio://rows.csv", "rows.csv"
        )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_attempt_id"] == "active-attempt-2"
    assert dataset.dataset_config["file_processing_status"] == "processing"
    assert "file_processing_error" not in dataset.dataset_config


def test_bulk_cell_write_error_marks_failed_purges_partial_data_and_retries_cleanly(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Bulk Cell Failure Dataset",
        processing_status="queued",
    )
    _mock_csv_download(monkeypatch, tmp_path, "input,output\nx,y\n")
    real_bulk_create = Cell.objects.bulk_create
    fail_once = {"fail": True}

    def _flaky_bulk_create(objs, *args, **kwargs):
        if fail_once["fail"]:
            fail_once["fail"] = False
            raise RuntimeError("transient db error during cell write")
        return real_bulk_create(objs, *args, **kwargs)

    monkeypatch.setattr(Cell.objects, "bulk_create", _flaky_bulk_create)

    with pytest.raises(RuntimeError, match="transient db error"):
        file_upload.process_dataset_from_file.run_sync(
            str(dataset.id), "minio://rows.csv", "rows.csv"
        )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "failed"
    assert "transient db error" in dataset.dataset_config["file_processing_error"]
    assert Column.all_objects.filter(dataset=dataset).count() == 0
    assert Row.all_objects.filter(dataset=dataset).count() == 0
    assert Cell.all_objects.filter(dataset=dataset).count() == 0

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "completed"
    assert Column.all_objects.filter(dataset=dataset).count() == 2
    assert Row.all_objects.filter(dataset=dataset).count() == 1
    assert Cell.all_objects.filter(dataset=dataset).count() == 2


def test_failure_marker_registered_and_transitions_exhausted_import_to_failed(
    auth_client, organization, workspace, user
):
    assert (
        file_upload.process_dataset_from_file._metadata["workflow_class"]
        is MarksFailedTaskWorkflow
    )
    assert file_upload.process_dataset_from_file._metadata["queue"] == "tasks_l"
    assert marker_activity("process_dataset_from_file") is not None

    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Exhausted Import Dataset",
        processing_status="creating_cells",
    )
    _seed_partial_attempt(dataset, row_count=3, populated_rows=1)

    file_upload.mark_dataset_file_import_failed(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "failed"
    assert dataset.dataset_config.get("file_processing_failed_at")
    assert dataset.dataset_config.get("file_processing_error")
    assert Column.all_objects.filter(dataset=dataset).count() == 0
    assert Row.all_objects.filter(dataset=dataset).count() == 0
    assert Cell.all_objects.filter(dataset=dataset).count() == 0

    response = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{dataset.id}/"
    )
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["processing_status"] == "failed"
    assert result["is_processing"] is False
    assert result["is_completed"] is False
    assert result["is_failed"] is True
    assert result["error_message"]

    # Calling the marker on a completed dataset is an idempotent no-op.
    completed = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Completed Protected Dataset",
        processing_status="completed",
    )
    _seed_partial_attempt(completed, row_count=2, populated_rows=2)

    file_upload.mark_dataset_file_import_failed(str(completed.id))

    completed.refresh_from_db()
    assert completed.dataset_config["file_processing_status"] == "completed"
    assert Row.all_objects.filter(dataset=completed).count() == 2


@pytest.mark.parametrize(
    "workflow_status", ["failed", "timed_out", "terminated", "canceled"]
)
def test_progress_view_and_readiness_reconcile_dead_workflow_to_failed(
    auth_client, organization, workspace, user, monkeypatch, workflow_status
):
    wf_id = f"task-process_dataset_from_file-{workflow_status}"
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name=f"Dead Workflow {workflow_status}",
        processing_status="creating_cells",
        extra_config={"file_processing_workflow_id": wf_id},
    )
    _seed_partial_attempt(dataset, row_count=2, populated_rows=1)
    monkeypatch.setattr(
        file_import_state,
        "_describe_import_workflow_status",
        lambda workflow_id: workflow_status,
    )

    response = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{dataset.id}/"
    )
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["processing_status"] == "failed"
    assert result["is_processing"] is False
    assert result["is_failed"] is True
    assert result["error_message"]
    assert Column.all_objects.filter(dataset=dataset).count() == 0
    assert Row.all_objects.filter(dataset=dataset).count() == 0

    blocked_wf_id = f"task-process_dataset_from_file-r-{workflow_status}"
    blocked = _make_local_dataset(
        organization,
        workspace,
        user,
        name=f"Blocked Readiness {workflow_status}",
        processing_status="processing",
        extra_config={"file_processing_workflow_id": blocked_wf_id},
    )
    refusal = dataset_import_refusal(blocked)
    assert refusal is not None
    assert refusal.status_code == status.HTTP_409_CONFLICT
    assert refusal.data["code"] == "dataset_import_failed"
    blocked.refresh_from_db()
    assert blocked.dataset_config["file_processing_status"] == "failed"


def test_progress_view_keeps_running_workflow_active_and_expires_stale_import(
    auth_client, organization, workspace, user, monkeypatch
):
    running_ds = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Live Workflow Dataset",
        processing_status="creating_cells",
        extra_config={
            "file_processing_workflow_id": "task-process_dataset_from_file-live",
        },
    )
    _seed_partial_attempt(running_ds, row_count=2, populated_rows=1)
    monkeypatch.setattr(
        file_import_state,
        "_describe_import_workflow_status",
        lambda workflow_id: "running",
    )

    live_resp = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{running_ds.id}/"
    )
    assert live_resp.status_code == status.HTTP_200_OK
    live_result = live_resp.json()["result"]
    assert live_result["processing_status"] == "creating_cells"
    assert live_result["is_processing"] is True
    assert live_result["is_failed"] is False
    assert Row.all_objects.filter(dataset=running_ds).count() == 2

    # Stale import with no recorded workflow_id expires after MAX_FILE_IMPORT_AGE.
    stale_cutoff = timezone.now() - MAX_FILE_IMPORT_AGE - timedelta(minutes=5)
    stale_ds = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Stale Import Dataset",
        processing_status="creating_cells",
        extra_config={"file_processing_started_at": stale_cutoff.isoformat()},
    )
    _seed_partial_attempt(stale_ds, row_count=2, populated_rows=1)

    stale_resp = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{stale_ds.id}/"
    )
    assert stale_resp.status_code == status.HTTP_200_OK
    stale_result = stale_resp.json()["result"]
    assert stale_result["processing_status"] == "failed"
    assert stale_result["is_processing"] is False
    assert stale_result["is_failed"] is True
    assert Row.all_objects.filter(dataset=stale_ds).count() == 0


def test_upload_records_workflow_id_and_marks_failed_on_dispatch_error(
    auth_client, organization, workspace, monkeypatch
):
    monkeypatch.setattr(
        file_upload,
        "log_and_deduct_cost_for_resource_request",
        lambda *args, **kwargs: SimpleNamespace(status="created", save=lambda: None),
    )
    monkeypatch.setattr(
        file_upload,
        "upload_file_to_minio",
        lambda file_obj, object_key, org_id=None: f"minio://{object_key}",
    )
    monkeypatch.setattr(
        file_upload.process_dataset_from_file,
        "delay",
        lambda *args, **kwargs: SimpleNamespace(
            id="task-process_dataset_from_file-wf123"
        ),
    )

    ok_resp = auth_client.post(
        "/model-hub/develops/create-dataset-from-local-file/",
        {
            "new_dataset_name": "Workflow Tracked Upload",
            "model_type": "GenerativeLLM",
            "file": SimpleUploadedFile(
                "rows.csv", b"input,output\nhi,there\n", content_type="text/csv"
            ),
        },
        format="multipart",
    )
    assert ok_resp.status_code == status.HTTP_200_OK
    created_id = ok_resp.json()["result"]["dataset_id"]
    created = Dataset.no_workspace_objects.get(id=created_id)
    assert (
        created.dataset_config["file_processing_workflow_id"]
        == "task-process_dataset_from_file-wf123"
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("temporal dispatch unavailable")

    monkeypatch.setattr(file_upload.process_dataset_from_file, "delay", _boom)

    err_resp = auth_client.post(
        "/model-hub/develops/create-dataset-from-local-file/",
        {
            "new_dataset_name": "Failed Dispatch Upload",
            "model_type": "GenerativeLLM",
            "file": SimpleUploadedFile(
                "rows.csv", b"input,output\nhi,there\n", content_type="text/csv"
            ),
        },
        format="multipart",
    )
    assert err_resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    failed_ds = Dataset.no_workspace_objects.get(
        name="Failed Dispatch Upload", organization=organization
    )
    assert failed_ds.dataset_config["file_processing_status"] == "failed"
    assert failed_ds.dataset_config.get("file_processing_failed_at")
    assert failed_ds.dataset_config.get("file_processing_error")


def test_delayed_failure_marker_for_old_workflow_does_not_clobber_newer_workflow(
    organization, workspace, user, monkeypatch
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Fenced Failure Marker Dataset",
        processing_status="creating_cells",
        extra_config={
            "file_processing_workflow_id": "task-process_dataset_from_file-wf2",
            "file_processing_attempt_id": "attempt-wf2",
        },
    )
    _seed_partial_attempt(dataset, row_count=3, populated_rows=2)

    # Delayed marker from an older workflow must not purge or fail wf2.
    monkeypatch.setattr(
        file_upload,
        "_current_temporal_workflow_id",
        lambda: "task-process_dataset_from_file-wf1",
    )
    file_upload.mark_dataset_file_import_failed(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "creating_cells"
    assert (
        dataset.dataset_config["file_processing_workflow_id"]
        == "task-process_dataset_from_file-wf2"
    )
    assert Column.all_objects.filter(dataset=dataset).count() == 2
    assert Row.all_objects.filter(dataset=dataset).count() == 3

    # Unfenced marker without a workflow ID must also refuse a tracked workflow.
    monkeypatch.setattr(file_upload, "_current_temporal_workflow_id", lambda: None)
    file_upload.mark_dataset_file_import_failed(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )
    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "creating_cells"
    assert Row.all_objects.filter(dataset=dataset).count() == 3

    # Marker carrying the matching workflow ID transitions the import to failed.
    monkeypatch.setattr(
        file_upload,
        "_current_temporal_workflow_id",
        lambda: "task-process_dataset_from_file-wf2",
    )
    file_upload.mark_dataset_file_import_failed(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )
    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "failed"
    assert Column.all_objects.filter(dataset=dataset).count() == 0
    assert Row.all_objects.filter(dataset=dataset).count() == 0

    # A delayed marker cannot clobber an unset-workflow dataset with an active attempt.
    active_untracked = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Active Attempt Without Workflow ID",
        processing_status="processing",
        extra_config={"file_processing_attempt_id": "live-attempt"},
    )
    _seed_partial_attempt(active_untracked, row_count=2, populated_rows=1)
    monkeypatch.setattr(
        file_upload,
        "_current_temporal_workflow_id",
        lambda: "task-process_dataset_from_file-old",
    )
    file_upload.mark_dataset_file_import_failed(str(active_untracked.id))
    active_untracked.refresh_from_db()
    assert active_untracked.dataset_config["file_processing_status"] == "processing"
    assert Row.all_objects.filter(dataset=active_untracked).count() == 2

    # A queued dataset that died before recording workflow_id or starting an attempt
    # is still marked failed cleanly.
    queued_never_started = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Queued Never Started Dataset",
        processing_status="queued",
    )
    file_upload.mark_dataset_file_import_failed(str(queued_never_started.id))
    queued_never_started.refresh_from_db()
    assert queued_never_started.dataset_config["file_processing_status"] == "failed"


@pytest.mark.parametrize(
    "concurrent_update",
    [
        {"file_processing_workflow_id": "task-process_dataset_from_file-wf-new"},
        {"file_processing_attempt_id": "attempt-new"},
        {"file_processing_started_at": "fresh"},
    ],
    ids=["new_workflow_id", "new_attempt_id", "refreshed_started_at"],
)
def test_racing_stale_reconciliation_does_not_clobber_concurrent_retry(
    organization, workspace, user, monkeypatch, concurrent_update
):
    stale_cutoff = timezone.now() - MAX_FILE_IMPORT_AGE - timedelta(minutes=10)
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name=f"Racing Stale {next(iter(concurrent_update))}",
        processing_status="creating_cells",
        extra_config={
            "file_processing_started_at": stale_cutoff.isoformat(),
            "file_processing_attempt_id": "attempt-old",
        },
    )
    _seed_partial_attempt(dataset, row_count=2, populated_rows=1)

    real_mark_failed = file_import_state.mark_file_import_failed

    def _race_before_lock(*args, **kwargs):
        stored = Dataset.no_workspace_objects.get(id=dataset.id)
        cfg = dict(stored.dataset_config or {})
        for key, value in concurrent_update.items():
            cfg[key] = timezone.now().isoformat() if value == "fresh" else value
        stored.dataset_config = cfg
        stored.save(update_fields=["dataset_config", "updated_at"])
        return real_mark_failed(*args, **kwargs)

    monkeypatch.setattr(file_import_state, "mark_file_import_failed", _race_before_lock)

    refreshed = file_import_state.refresh_file_import_status(dataset)
    assert refreshed["file_processing_status"] == "creating_cells"
    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "creating_cells"
    assert Column.all_objects.filter(dataset=dataset).count() == 2
    assert Row.all_objects.filter(dataset=dataset).count() == 2

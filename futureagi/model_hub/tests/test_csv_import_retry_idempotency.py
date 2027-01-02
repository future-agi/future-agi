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
from model_hub.services.file_import_state import (
    IMPORT_PARTIAL_DATA_ERROR_MESSAGE,
    MAX_FILE_IMPORT_AGE,
)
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


def _import_config(dataset: Dataset) -> dict:
    config = dataset.dataset_config
    assert isinstance(config, dict)
    return config


def _import_data_snapshot(dataset: Dataset) -> tuple:
    dataset.refresh_from_db()
    return (
        dataset.column_order,
        dataset.column_config,
        list(Column.all_objects.filter(dataset=dataset).order_by("id").values()),
        list(Row.all_objects.filter(dataset=dataset).order_by("id").values()),
        list(Cell.all_objects.filter(dataset=dataset).order_by("id").values()),
    )


def _assert_purge_skipped(
    dataset: Dataset, *, expected_attempt_id: str | None = None
) -> None:
    assert file_import_state.purge_incomplete_import_data(
        dataset.id, expected_attempt_id=expected_attempt_id
    ) == {"cells": 0, "rows": 0, "columns": 0}


def _mock_csv_download(monkeypatch, tmp_path, csv_text: str | None):
    counter = {"n": 0}

    def _download(file_url, original_filename=None, *, organization_id):
        counter["n"] += 1
        if csv_text is None:
            raise FileNotFoundError("missing upload")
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


@pytest.mark.parametrize("csv_text", ["input,output\nnew,data\n", None])
@pytest.mark.parametrize(
    ("state", "written"),
    [
        ("creating_cells", False),
        ("queued", True),
        ("processing", True),
        ("retrying", True),
        ("failed", True),
    ],
)
def test_post_write_retry_preserves_table_without_downloading(
    organization, workspace, user, monkeypatch, tmp_path, state, written, csv_text
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Partial Retry Dataset",
        processing_status=state,
        extra_config={
            "file_processing_attempt_id": "interrupted",
            "file_processing_workflow_id": "workflow",
            "file_processing_error": "previous failure",
            "file_processing_failed_at": timezone.now().isoformat(),
            **({"file_processing_rows_written": True} if written else {}),
        },
    )
    _seed_partial_attempt(dataset)
    before = _import_data_snapshot(dataset)
    original = dict(_import_config(dataset))
    downloads = _mock_csv_download(monkeypatch, tmp_path, csv_text)

    # Redelivery after a failure must still recognize older creating_cells jobs.
    for _ in range(2):
        file_upload.process_dataset_from_file(
            str(dataset.id), "minio://rows.csv", "rows.csv"
        )
        assert downloads["n"] == 0
        assert _import_data_snapshot(dataset) == before
        config = _import_config(dataset)
        assert config["file_processing_status"] == "failed"
        assert config["file_processing_attempt_id"] == "interrupted"
        assert config["file_processing_workflow_id"] == "workflow"
        assert config["file_processing_rows_written"] is True
        if state == "failed":
            assert config == original
        else:
            assert config["file_processing_error"] == IMPORT_PARTIAL_DATA_ERROR_MESSAGE
            assert config["file_processing_failed_at"]
        assert dataset_import_refusal(dataset) is None


@pytest.mark.parametrize(
    "initial_status", ["queued", "processing", "retrying", "failed"]
)
def test_empty_retry_clears_stale_error_and_completes(
    organization, workspace, user, monkeypatch, tmp_path, initial_status
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name=f"Retry From {initial_status}",
        processing_status=initial_status,
        extra_config={
            "file_processing_attempt_id": "interrupted",
            "file_processing_error": "previous failure",
            "file_processing_failed_at": timezone.now().isoformat(),
        },
    )
    _mock_csv_download(monkeypatch, tmp_path, "input,output\nhello,world\nfoo,bar\n")

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "completed"
    assert _import_config(dataset)["file_processing_rows_written"] is True
    assert "file_processing_error" not in dataset.dataset_config
    assert "file_processing_failed_at" not in dataset.dataset_config
    assert Column.all_objects.filter(dataset=dataset).count() == 2
    assert Row.all_objects.filter(dataset=dataset).count() == 2
    assert Cell.all_objects.filter(dataset=dataset).count() == 4
    assert _row_values(dataset) == [(0, "hello", "world"), (1, "foo", "bar")]


def test_worker_kill_then_add_rows_and_cell_edit_survive_retries(
    auth_client, organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Interrupted Upload",
        extra_config={"file_processing_workflow_id": "workflow"},
    )
    downloads = _mock_csv_download(
        monkeypatch, tmp_path, "input,output\nr0,o0\nr1,o1\nr2,o2\nr3,o3\n"
    )
    real_bulk_create = Cell.objects.bulk_create

    def _kill_mid_cell_write(objs, *args, **kwargs):
        real_bulk_create(list(objs)[:2], *args, **kwargs)
        raise _SimulatedWorkerKill("worker OOM killed")

    with monkeypatch.context() as worker:
        worker.setattr(Cell.objects, "bulk_create", _kill_mid_cell_write)
        with pytest.raises(_SimulatedWorkerKill):
            file_upload.process_dataset_from_file(
                str(dataset.id), "minio://rows.csv", "rows.csv"
            )

    dataset.refresh_from_db()
    assert _import_config(dataset)["file_processing_status"] == "creating_cells"
    assert _import_config(dataset)["file_processing_rows_written"] is True
    assert Row.all_objects.filter(dataset=dataset).count() == 4
    assert Cell.all_objects.filter(dataset=dataset).count() == 2

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        lambda *args, **kwargs: SimpleNamespace(status="created", save=lambda: None),
    )
    row = {"cells": [{"column_name": "input", "value": "added"}]}
    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_rows/", {"rows": [row]}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert Row.all_objects.filter(dataset=dataset).count() == 5
    assert Cell.objects.filter(dataset=dataset, value="added").exists()
    assert Cell.objects.filter(dataset=dataset, value="r0").update(value="edit") == 1
    before = _import_data_snapshot(dataset)

    for _ in range(3):
        file_upload.process_dataset_from_file(
            str(dataset.id), "minio://rows.csv", "rows.csv"
        )
        assert downloads["n"] == 1
        assert _import_data_snapshot(dataset) == before
        config = _import_config(dataset)
        assert config["file_processing_status"] == "failed"
        assert config["file_processing_error"] == IMPORT_PARTIAL_DATA_ERROR_MESSAGE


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
    assert Cell.all_objects.filter(dataset=dataset).count() == 0


@pytest.mark.parametrize(
    "takeover",
    [
        {"file_processing_status": "creating_cells"},
        {"file_processing_rows_written": True},
        {"file_processing_status": "failed"},
    ],
)
def test_download_cannot_write_after_another_worker_advances_the_import(
    organization, workspace, user, monkeypatch, tmp_path, takeover
):
    dataset = _make_local_dataset(organization, workspace, user, name="Late Download")
    before = _import_data_snapshot(dataset)
    _mock_csv_download(monkeypatch, tmp_path, "input,output\na,b\n")
    download = file_upload.download_file_from_minio

    def advance(*args, **kwargs):
        dataset.refresh_from_db()
        dataset.dataset_config = {**_import_config(dataset), **takeover}
        dataset.save(update_fields=["dataset_config"])
        return download(*args, **kwargs)

    monkeypatch.setattr(file_upload, "download_file_from_minio", advance)
    file_upload.process_dataset_from_file(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )
    assert _import_data_snapshot(dataset) == before
    assert takeover.items() <= _import_config(dataset).items()


@pytest.mark.parametrize("row_count", [1, 501], ids=["before_status", "next_batch"])
@pytest.mark.parametrize("superseded", [True, False], ids=["new_attempt", "failed"])
def test_cell_writer_stops_when_attempt_is_no_longer_active(
    organization, workspace, user, monkeypatch, tmp_path, row_count, superseded
):
    dataset = _make_local_dataset(organization, workspace, user, name="Cell Takeover")
    _mock_csv_download(monkeypatch, tmp_path, "input,output\n" + "x,y\n" * row_count)
    real_bulk_create = Cell.objects.bulk_create

    def take_over_after_batch(objs, *args, **kwargs):
        result = real_bulk_create(objs, *args, **kwargs)
        dataset.refresh_from_db()
        config = _import_config(dataset)
        if superseded:
            config["file_processing_attempt_id"] = "new-owner"
        else:
            config["file_processing_status"] = "failed"
        dataset.save(update_fields=["dataset_config"])
        return result

    monkeypatch.setattr(Cell.objects, "bulk_create", take_over_after_batch)
    file_upload.process_dataset_from_file(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )
    dataset.refresh_from_db()
    config = _import_config(dataset)
    if superseded:
        assert config["file_processing_attempt_id"] == "new-owner"
        assert config["file_processing_status"] == "creating_cells"
    else:
        assert config["file_processing_status"] == "failed"
    assert Cell.all_objects.filter(dataset=dataset).count() == min(1000, 2 * row_count)
    columns = Column.objects.filter(dataset=dataset)
    assert columns.filter(status=StatusType.RUNNING.value).count() == 2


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


def test_bulk_cell_write_error_preserves_partial_data_and_failure_on_retry(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Bulk Cell Failure Dataset",
        processing_status="queued",
    )
    downloads = _mock_csv_download(monkeypatch, tmp_path, "input,output\nx,y\n")
    real_bulk_create = Cell.objects.bulk_create
    fail_once = {"fail": True}

    def _flaky_bulk_create(objs, *args, **kwargs):
        if fail_once["fail"]:
            fail_once["fail"] = False
            real_bulk_create(list(objs)[:1], *args, **kwargs)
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
    config = dict(_import_config(dataset))
    assert config["file_processing_attempt_id"]
    assert config["file_processing_rows_written"] is True
    assert len(dataset.column_order) == 2
    assert set(dataset.column_config or {}) == set(dataset.column_order)
    assert Column.all_objects.filter(dataset=dataset).count() == 2
    assert Row.all_objects.filter(dataset=dataset).count() == 1
    assert Cell.all_objects.filter(dataset=dataset).count() == 1
    before = _import_data_snapshot(dataset)

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    assert downloads["n"] == 1
    assert _import_data_snapshot(dataset) == before
    assert _import_config(dataset) == config
    assert dataset_import_refusal(dataset) is None


def test_failure_marker_registered_and_transitions_exhausted_import_to_failed(
    auth_client, organization, workspace, user, monkeypatch
):
    assert (
        file_upload.process_dataset_from_file._metadata["workflow_class"]
        is MarksFailedTaskWorkflow
    )
    assert file_upload.process_dataset_from_file._metadata["queue"] == "tasks_l"
    assert marker_activity("process_dataset_from_file") is not None

    workflow_id = "task-process_dataset_from_file-exhausted"
    monkeypatch.setattr(
        file_upload, "_current_temporal_workflow_id", lambda: workflow_id
    )
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Exhausted Import Dataset",
        processing_status="creating_cells",
        extra_config={
            "file_processing_attempt_id": "exhausted",
            "file_processing_workflow_id": workflow_id,
        },
    )
    _seed_partial_attempt(dataset, row_count=3, populated_rows=1)
    before = _import_data_snapshot(dataset)

    file_upload.mark_dataset_file_import_failed(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "failed"
    assert dataset.dataset_config.get("file_processing_failed_at")
    assert dataset.dataset_config.get("file_processing_error")
    assert _import_data_snapshot(dataset) == before
    assert _import_config(dataset)["file_processing_rows_written"] is True
    assert dataset_import_refusal(dataset) is None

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
    "attempt_config",
    [
        {},
        {"file_processing_attempt_id": None},
        {"file_processing_attempt_id": ""},
        {"file_processing_attempt_id": "   "},
        {"file_processing_attempt_id": 23},
        {"file_processing_workflow_id": " "},
    ],
    ids=["missing", "null", "empty", "whitespace", "non_string", "blank_workflow"],
)
def test_legacy_import_reads_and_cleanup_preserve_dataset(
    auth_client, organization, workspace, user, attempt_config
):
    started = timezone.now() - timedelta(hours=25)
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Legacy File Dataset",
        processing_status="creating_cells",
        extra_config={
            "file_processing_started_at": started.isoformat(),
            **attempt_config,
        },
    )
    _seed_partial_attempt(dataset, row_count=2, populated_rows=2)
    before = _import_data_snapshot(dataset)
    original_config = dict(_import_config(dataset))

    assert file_import_state.refresh_file_import_status(dataset) == original_config
    response = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{dataset.id}/"
    )
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["processing_status"] == "creating_cells"
    assert result["is_failed"] is False
    assert dataset_import_refusal(dataset) is None
    assert _import_data_snapshot(dataset) == before
    assert dataset.dataset_config == original_config

    _assert_purge_skipped(dataset)
    assert _import_data_snapshot(dataset) == before
    assert file_import_state.mark_file_import_failed(
        dataset.id, error_message="Import stopped"
    )
    assert _import_data_snapshot(dataset) == before
    assert _import_config(dataset)["file_processing_status"] == "failed"
    assert dataset_import_refusal(dataset) is None
    assert _import_data_snapshot(dataset) == before


@pytest.mark.parametrize(
    "state", ["queued", "processing", "creating_cells", "retrying", "failed"]
)
def test_legacy_copy_with_added_rows_remains_usable(
    organization, workspace, user, state
):
    started = timezone.now() - timedelta(hours=25)
    original = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Legacy Original",
        processing_status=state,
        extra_config={"file_processing_started_at": started.isoformat()},
    )
    clone = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Legacy Copy",
        extra_config=dict(_import_config(original)),
    )
    _seed_partial_attempt(clone, row_count=2, populated_rows=2)
    Row.objects.create(id=uuid.uuid4(), dataset=clone, order=2)
    before = _import_data_snapshot(clone)

    assert dataset_import_refusal(clone) is None
    assert _import_data_snapshot(clone) == before
    assert _import_config(clone)["file_processing_status"] == state


@pytest.mark.parametrize(
    "state", ["queued", "processing", "creating_cells", "retrying", "failed"]
)
def test_retry_of_untracked_import_preserves_existing_rows(
    organization, workspace, user, monkeypatch, tmp_path, state
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Untracked Import",
        processing_status=state,
        extra_config={"file_processing_error": "original"},
    )
    _seed_partial_attempt(dataset, row_count=2, populated_rows=2)
    Row.objects.create(id=uuid.uuid4(), dataset=dataset, order=2)
    before = _import_data_snapshot(dataset)
    original_config = dict(_import_config(dataset))
    downloads = _mock_csv_download(monkeypatch, tmp_path, "input,output\na,b\n")

    file_upload.process_dataset_from_file(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    assert downloads["n"] == 0
    assert _import_data_snapshot(dataset) == before
    config = _import_config(dataset)
    assert "file_processing_attempt_id" not in config
    assert "file_processing_workflow_id" not in config
    if state == "failed":
        assert config == original_config
    else:
        assert config["file_processing_error"] == IMPORT_PARTIAL_DATA_ERROR_MESSAGE
        assert config["file_processing_failed_at"]
    assert config["file_processing_status"] == "failed"
    assert dataset_import_refusal(dataset) is None


def test_legacy_retry_preserves_a_soft_deleted_column_without_rows(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(organization, workspace, user, name="Legacy Schema")
    Column.objects.create(
        dataset=dataset,
        name="notes",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        deleted=True,
    )
    before = _import_data_snapshot(dataset)
    downloads = _mock_csv_download(monkeypatch, tmp_path, None)
    file_upload.process_dataset_from_file(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )
    assert downloads["n"] == 0
    assert _import_data_snapshot(dataset) == before
    assert _import_config(dataset)["file_processing_status"] == "failed"
    assert dataset_import_refusal(dataset) is None


def test_first_attempt_of_queued_upload_imports_when_rows_exist(
    organization, workspace, user, monkeypatch, tmp_path
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Queued Import With Row",
        extra_config={"file_processing_workflow_id": "queued-workflow"},
    )
    added = Row.objects.create(id=uuid.uuid4(), dataset=dataset, order=0)
    monkeypatch.setattr(
        file_import_state, "_describe_import_workflow_status", lambda _: "running"
    )
    assert dataset_import_refusal(dataset) is not None
    before = _import_data_snapshot(dataset)
    _assert_purge_skipped(dataset)
    assert _import_data_snapshot(dataset) == before
    _mock_csv_download(monkeypatch, tmp_path, "input,output\na,b\n")

    file_upload.process_dataset_from_file(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert _import_config(dataset)["file_processing_status"] == "completed"
    assert _row_values(dataset) == [(0, None, None), (1, "a", "b")]
    assert Row.all_objects.filter(dataset=dataset, id=added.id).exists()


@pytest.mark.parametrize(
    ("state", "during_download"),
    [
        ("queued", False),
        ("queued", True),
        ("processing", False),
        ("retrying", False),
        ("failed", False),
    ],
)
def test_import_appends_to_customer_data_and_layout(
    organization, workspace, user, monkeypatch, tmp_path, state, during_download
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Customer Data",
        processing_status=state,
        extra_config={"file_processing_workflow_id": "queued-workflow"},
    )
    column = Column(
        dataset=dataset,
        name="notes",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    settings = {"is_visible": False, "is_frozen": True}

    def add_data():
        column.save()
        row = Row.objects.create(dataset=dataset, order=7)
        Cell.objects.create(dataset=dataset, column=column, row=row, value="keep")
        dataset.column_order = [str(column.id)]
        dataset.column_config = {str(column.id): settings}
        dataset.save(update_fields=["column_order", "column_config"])

    if not during_download:
        add_data()
    downloads = _mock_csv_download(monkeypatch, tmp_path, "input,output\na,b\nc,d\n")
    download = file_upload.download_file_from_minio

    def download_with_edits(*args, **kwargs):
        if during_download:
            add_data()
        return download(*args, **kwargs)

    monkeypatch.setattr(file_upload, "download_file_from_minio", download_with_edits)
    file_upload.process_dataset_from_file(
        str(dataset.id), "minio://rows.csv", "rows.csv"
    )

    dataset.refresh_from_db()
    assert downloads["n"] == 1
    assert _import_config(dataset)["file_processing_status"] == "completed"
    assert _row_values(dataset) == [(7, None, None), (8, "a", "b"), (9, "c", "d")]
    assert Cell.objects.get(column=column).value == "keep"
    names = {c.name: str(c.id) for c in Column.objects.filter(dataset=dataset)}
    assert dataset.column_order == [str(column.id), names["input"], names["output"]]
    assert dataset.column_config == {
        str(column.id): settings,
        names["input"]: {"is_visible": True, "is_frozen": None},
        names["output"]: {"is_visible": True, "is_frozen": None},
    }


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "unparseable"])
def test_failed_download_or_parse_preserves_customer_rows_and_layout(
    organization, workspace, user, monkeypatch, tmp_path, missing
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Bad File",
        extra_config={"file_processing_workflow_id": "queued-workflow"},
    )
    _seed_partial_attempt(dataset)
    before = _import_data_snapshot(dataset)
    downloads = _mock_csv_download(monkeypatch, tmp_path, None if missing else "bad")
    monkeypatch.setattr(
        file_upload.FileProcessor, "process_file", lambda **kwargs: (None, "bad CSV")
    )
    error = "missing upload" if missing else "bad CSV"
    with pytest.raises(Exception, match=error):
        file_upload.process_dataset_from_file(
            str(dataset.id), "minio://rows.csv", "rows.csv"
        )
    assert downloads["n"] == 1
    assert _import_data_snapshot(dataset) == before
    config = _import_config(dataset)
    assert config["file_processing_status"] == "failed"
    assert error in config["file_processing_error"]
    assert not config.get("file_processing_rows_written")
    assert dataset_import_refusal(dataset) is None


def test_queued_upload_is_tracked_before_its_first_attempt(
    auth_client, organization, workspace, user, monkeypatch
):
    workflow_status = {"value": "running"}
    monkeypatch.setattr(
        file_import_state,
        "_describe_import_workflow_status",
        lambda _workflow_id: workflow_status["value"],
    )
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Queued Import",
        extra_config={"file_processing_workflow_id": "queued-workflow"},
    )

    refusal = dataset_import_refusal(dataset)
    assert refusal is not None
    assert refusal.status_code == status.HTTP_409_CONFLICT
    assert refusal.data["code"] == "dataset_processing"
    assert refusal["Retry-After"] == "2"

    workflow_status["value"] = "terminated"
    response = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{dataset.id}/"
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["processing_status"] == "failed"
    dataset.refresh_from_db()
    assert dataset_import_refusal(dataset) is None


@pytest.mark.parametrize("purge_data", [True, False])
def test_matching_attempt_cannot_purge_data_or_reset_layout(
    organization, workspace, user, purge_data
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Preserve Import",
        processing_status="creating_cells",
        extra_config={"file_processing_attempt_id": "current"},
    )
    _seed_partial_attempt(dataset)
    before = _import_data_snapshot(dataset)
    _assert_purge_skipped(dataset, expected_attempt_id="current")
    assert _import_data_snapshot(dataset) == before
    assert file_import_state.mark_file_import_failed(
        dataset.id,
        expected_attempt_id="current",
        error_message="Import stopped",
        only_if_active=True,
        purge_data=purge_data,
    )
    assert _import_data_snapshot(dataset) == before
    assert _import_config(dataset)["file_processing_rows_written"] is True
    assert not file_import_state.mark_file_import_failed(
        dataset.id, error_message="Late failure", only_if_active=True
    )
    assert _import_data_snapshot(dataset) == before
    assert _import_config(dataset)["file_processing_error"] == "Import stopped"
    assert dataset_import_refusal(dataset) is None


@pytest.mark.parametrize(
    ("state", "expected_attempt_id"),
    [("completed", "current"), ("creating_cells", "previous")],
)
def test_cleanup_rejects_completed_or_superseded_attempt(
    organization, workspace, user, state, expected_attempt_id
):
    dataset = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Protected Import",
        processing_status=state,
        extra_config={"file_processing_attempt_id": "current"},
    )
    _seed_partial_attempt(dataset)
    before = _import_data_snapshot(dataset)

    _assert_purge_skipped(dataset)
    _assert_purge_skipped(dataset, expected_attempt_id=expected_attempt_id)
    assert not file_import_state.mark_file_import_failed(
        dataset.id,
        error_message="Import stopped",
        expected_attempt_id=expected_attempt_id,
    )
    assert _import_data_snapshot(dataset) == before
    assert _import_config(dataset)["file_processing_status"] == state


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
        extra_config={
            "file_processing_attempt_id": "interrupted",
            "file_processing_workflow_id": wf_id,
        },
    )
    _seed_partial_attempt(dataset, row_count=2, populated_rows=1)
    before = _import_data_snapshot(dataset)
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
    assert _import_data_snapshot(dataset) == before
    assert _import_config(dataset)["file_processing_status"] == "failed"

    assert _import_config(dataset)["file_processing_rows_written"] is True
    assert dataset_import_refusal(dataset) is None

    blocked_wf_id = f"task-process_dataset_from_file-r-{workflow_status}"
    blocked = _make_local_dataset(
        organization,
        workspace,
        user,
        name=f"Blocked Readiness {workflow_status}",
        processing_status="processing",
        extra_config={
            "file_processing_attempt_id": "blocked",
            "file_processing_workflow_id": blocked_wf_id,
        },
    )
    _seed_partial_attempt(blocked)
    blocked_before = _import_data_snapshot(blocked)
    assert dataset_import_refusal(blocked) is None
    assert _import_data_snapshot(blocked) == blocked_before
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
            "file_processing_attempt_id": "live",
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
    refusal = dataset_import_refusal(running_ds)
    assert refusal is not None
    assert refusal.status_code == status.HTTP_409_CONFLICT
    assert refusal.data["code"] == "dataset_processing"
    assert refusal["Retry-After"] == "2"

    # Stale import with no recorded workflow_id expires after MAX_FILE_IMPORT_AGE.
    stale_cutoff = timezone.now() - MAX_FILE_IMPORT_AGE - timedelta(minutes=5)
    stale_ds = _make_local_dataset(
        organization,
        workspace,
        user,
        name="Stale Import Dataset",
        processing_status="creating_cells",
        extra_config={
            "file_processing_attempt_id": "stale",
            "file_processing_started_at": stale_cutoff.isoformat(),
        },
    )
    _seed_partial_attempt(stale_ds, row_count=2, populated_rows=1)
    stale_before = _import_data_snapshot(stale_ds)

    stale_resp = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{stale_ds.id}/"
    )
    assert stale_resp.status_code == status.HTTP_200_OK
    stale_result = stale_resp.json()["result"]
    assert stale_result["processing_status"] == "failed"
    assert stale_result["is_processing"] is False
    assert stale_result["is_failed"] is True
    assert _import_data_snapshot(stale_ds) == stale_before
    assert _import_config(stale_ds)["file_processing_status"] == "failed"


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
    before = _import_data_snapshot(dataset)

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
    assert _import_data_snapshot(dataset) == before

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

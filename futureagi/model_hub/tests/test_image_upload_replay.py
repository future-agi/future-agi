import base64
import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest
from PIL import Image

from model_hub.models.choices import CellStatus
from model_hub.models.dataset_imports import ImportImageSlotClaim
from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.services import import_image_slots
from model_hub.views.datasets.create import file_upload
from model_hub.views.utils import hugginface
from tfc.utils import storage

DATASET_ID = UUID("00000000-0000-0000-0000-0000000000a1")
CELL_ID = UUID("00000000-0000-0000-0000-0000000000a2")
ROW_ID = UUID("00000000-0000-0000-0000-0000000000a3")
OTHER_ROW_ID = UUID("00000000-0000-0000-0000-0000000000a4")
COLUMN_ID = UUID("00000000-0000-0000-0000-0000000000a5")
OTHER_COLUMN_ID = UUID("00000000-0000-0000-0000-0000000000a6")
OTHER_DATASET_ID = UUID("00000000-0000-0000-0000-0000000000a7")
OTHER_CELL_ID = UUID("00000000-0000-0000-0000-0000000000a8")
STAGED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _image(color):
    buffer = BytesIO()
    Image.new("RGB", (1, 1), color).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


@pytest.fixture
def uploads(monkeypatch):
    emitted = []
    storage_client = Mock()
    monkeypatch.setattr(storage, "get_storage_client", lambda: storage_client)
    monkeypatch.setattr(storage, "ensure_bucket", lambda *_: None)
    monkeypatch.setattr(storage, "UPLOAD_BUCKET_NAME", "synthetic-images")
    monkeypatch.setattr(
        storage,
        "get_object_url",
        lambda bucket, key: f"https://{bucket}.s3.amazonaws.com/{key}",
    )
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    def event_ids():
        assert storage_client.put_object.call_count == len(emitted)
        assert all(event.amount > 0 for event in emitted)
        return [event.event_id for event in emitted]

    return event_ids


@pytest.fixture
def staged_cells(monkeypatch):
    monkeypatch.setattr(file_upload, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        "tfc.temporal.drop_in.decorator.close_old_connections", lambda: None
    )
    monkeypatch.setattr(file_upload, "transaction", SimpleNamespace(atomic=nullcontext))
    dataset_query = Mock()
    dataset_query.values_list.return_value.first.return_value = "org-synthetic"
    monkeypatch.setattr(Dataset.objects, "filter", lambda **_: dataset_query)
    monkeypatch.setattr(Column.objects, "filter", Mock())

    persisted = {}
    edit_time = STAGED_AT

    def stage(cell_id, value, data_type, *, revision=None):
        nonlocal edit_time
        # A persisted row edit advances Cell.updated_at; reloading it does not.
        if revision is None:
            edit_time += timedelta(seconds=1)
            revision = edit_time
        persisted[cell_id] = {
            "id": cell_id,
            "column": SimpleNamespace(data_type=data_type),
            "value": value,
            "value_infos": "{}",
            "status": CellStatus.RUNNING.value,
            "updated_at": revision,
        }

    def load_cells(**filters):
        if "id__in" in filters:
            # Reload new instances, not the unsaved objects from the last attempt.
            cells = [
                SimpleNamespace(**persisted[UUID(str(i))]) for i in filters["id__in"]
            ]
            return SimpleNamespace(select_related=lambda _: cells)
        return SimpleNamespace(count=lambda: 0)

    def save_receipts(cells, *_args, **_kwargs):
        for cell in cells:
            persisted[cell.id] = vars(cell).copy()

    def run_without_receipt():
        def fail_receipt(*_args, **_kwargs):
            raise RuntimeError("worker interrupted before saving the cell")

        with monkeypatch.context() as patch:
            patch.setattr(Cell.objects, "bulk_update", fail_receipt)
            with pytest.raises(RuntimeError, match="before saving the cell"):
                file_upload.process_media_batch.run_sync(str(DATASET_ID), [str(CELL_ID)])

    monkeypatch.setattr(Cell.objects, "filter", load_cells)
    monkeypatch.setattr(Cell.objects, "bulk_update", save_receipts)
    return SimpleNamespace(
        stage=stage, persisted=persisted, interrupt=run_without_receipt
    )


@pytest.mark.parametrize("data_type,slot_count", [("image", 1), ("images", 2)])
def test_media_batch_retry_reuses_each_slot_event_until_the_source_changes(
    staged_cells, uploads, data_type, slot_count
):
    image = _image("red")
    staged = image if slot_count == 1 else json.dumps([image, image])
    staged_cells.stage(CELL_ID, staged, data_type)
    revision = staged_cells.persisted[CELL_ID]["updated_at"]

    # The put and emit succeeded, but the activity left the original input in the DB.
    staged_cells.interrupt()
    assert staged_cells.persisted[CELL_ID]["status"] == CellStatus.RUNNING.value
    assert staged_cells.persisted[CELL_ID]["value"] == staged

    file_upload.process_media_batch.run_sync(DATASET_ID, [CELL_ID])
    assert staged_cells.persisted[CELL_ID]["status"] == CellStatus.PASS.value
    first, retry = uploads()[:slot_count], uploads()[slot_count:]
    assert len(set(first)) == slot_count
    assert retry == first

    # A different cell importing identical images is new work.
    staged_cells.stage(OTHER_CELL_ID, staged, data_type)
    file_upload.process_media_batch.run_sync(DATASET_ID, [OTHER_CELL_ID])
    other_ids = uploads()[2 * slot_count :]
    assert len(set(other_ids)) == slot_count
    assert set(first).isdisjoint(other_ids)

    # For multiple images, isolate the slot/source part of the key within one
    # revision; the real worker test covers restaging with a new revision.
    new_image = _image("blue")
    edited = new_image if slot_count == 1 else json.dumps([new_image, image])
    staged_cells.stage(
        CELL_ID, edited, data_type, revision=revision if slot_count > 1 else None
    )
    file_upload.process_media_batch.run_sync(DATASET_ID, [CELL_ID])
    edited_ids = uploads()[3 * slot_count :]
    assert len(edited_ids) == slot_count
    assert edited_ids[0] not in first + other_ids
    assert edited_ids[1:] == first[1:]


def test_restaging_an_earlier_image_starts_a_new_upload(staged_cells, uploads):
    red = _image("red")
    for source in (red, _image("blue"), red):
        staged_cells.stage(CELL_ID, source, "image")
        staged_cells.interrupt()
        staged_cells.interrupt()

    ids = uploads()
    assert len(ids) == 6
    assert ids[::2] == ids[1::2]
    assert len(set(ids)) == 3


def test_import_image_event_is_scoped_to_the_dataset(uploads):
    cell_data = {
        "cell_id": CELL_ID,
        "cell_value": _image("red"),
        "data_type": "image",
        "value_infos": "{}",
        "cell_updated_at": STAGED_AT,
    }
    for dataset_id in (DATASET_ID, OTHER_DATASET_ID):
        result = file_upload.upload_cell_media(cell_data, dataset_id, "org-synthetic")
        assert result["success"]
    ids = uploads()
    assert len(set(ids)) == 2
    assert all(UUID(event_id).version == 5 for event_id in ids)


@pytest.mark.parametrize(
    "dataset_id,cell_id,cell_updated_at",
    [
        (None, CELL_ID, STAGED_AT),
        (DATASET_ID, None, STAGED_AT),
        (DATASET_ID, CELL_ID, None),
    ],
    ids=["missing-dataset", "missing-cell", "missing-revision"],
)
def test_import_image_without_a_complete_identity_still_records_each_upload(
    uploads, dataset_id, cell_id, cell_updated_at
):
    cell_data = {
        "cell_id": cell_id,
        "cell_value": _image("red"),
        "data_type": "image",
        "value_infos": "{}",
        "cell_updated_at": cell_updated_at,
    }
    for _ in range(2):
        result = file_upload.upload_cell_media(cell_data, dataset_id, "org-synthetic")
        assert result["success"]
    ids = uploads()
    assert len(set(ids)) == 2
    assert all(UUID(event_id).version == 4 for event_id in ids)


# Slot claims are written by the import's worker threads on their own
# connections, so the test must see and remove them as committed rows.
@pytest.mark.django_db(transaction=True, available_apps=["model_hub"])
def test_huggingface_image_retry_reuses_the_event_for_the_import_row_and_column(
    monkeypatch, uploads
):
    from tfc.temporal.background_tasks.activities import (
        process_huggingface_dataset_activity,
    )

    monkeypatch.setattr(hugginface, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        "tfc.temporal.drop_in.decorator.close_old_connections", lambda: None
    )
    monkeypatch.setattr(hugginface.gc, "collect", lambda: None)
    monkeypatch.setattr(
        hugginface, "load_hf_dataset_with_retries", lambda *_: [{"image": _image("red")}]
    )
    monkeypatch.setattr(
        Dataset.objects,
        "get",
        lambda *, id: SimpleNamespace(id=id, organization_id="org-synthetic"),
    )
    # The dataset, rows and columns here are stand-ins with no database rows,
    # which the slot claim now refuses; that refusal has its own tests in
    # test_import_image_slot_targets.py. Hold the stand-in targets as present
    # with an unknown tenant, so this test still checks the event identity.
    monkeypatch.setattr(import_image_slots, "_hold_target", lambda *_: None)

    def get_column(*, id):
        return SimpleNamespace(id=id, name="image", data_type="image")

    complete_columns = Mock(
        side_effect=[RuntimeError("interrupted at column completion"), *([None] * 4)]
    )

    def get_columns(*, id__in):
        columns = MagicMock(update=complete_columns)
        columns.__iter__.return_value = [get_column(id=id) for id in id__in]
        return columns

    monkeypatch.setattr(Column.objects, "get", get_column)
    monkeypatch.setattr(Column.objects, "filter", get_columns)
    cell_create = Mock()
    monkeypatch.setattr(Cell.objects, "create", cell_create)
    first_visible_write = 0

    def written_cells(**filters):
        written = [
            call.kwargs
            for call in cell_create.call_args_list[first_visible_write:]
            if call.kwargs["dataset"].id == filters["dataset_id"]
        ]
        return SimpleNamespace(
            values_list=lambda *_: [
                (cell["row_id"], cell["column"].id)
                for cell in written
                if cell["row_id"] in filters["row_id__in"]
                and cell["column"].id in filters["column_id__in"]
            ],
            exists=lambda: any(
                cell["row_id"] == filters["row_id"]
                and cell["column"].id == filters["column_id"]
                and cell["status"] == filters["status"]
                for cell in written
            ),
        )

    monkeypatch.setattr(Cell.no_workspace_objects, "filter", written_cells)

    def run_import(dataset_id=DATASET_ID, row_id=ROW_ID, column_id=COLUMN_ID):
        process_huggingface_dataset_activity.run_sync(
            str(dataset_id),
            "fixture/images",
            "default",
            "train",
            "org-synthetic",
            1,
            [str(column_id)],
            {"0": str(row_id)},
        )

    # Model a retry with no durable receipt for a prior put and emit, as a
    # worker from before slot claims leaves it. The committed-cell and
    # claimed-slot cases are covered by the worker redrive regression tests.
    with pytest.raises(RuntimeError, match="interrupted at column completion"):
        run_import()
    assert len(uploads()) == 1
    first_visible_write = 1
    ImportImageSlotClaim.objects.all().delete()

    run_import()
    run_import(row_id=OTHER_ROW_ID)
    run_import(column_id=OTHER_COLUMN_ID)
    run_import(dataset_id=OTHER_DATASET_ID)

    assert cell_create.call_count == complete_columns.call_count == 5
    first, retry, *new = uploads()
    assert first == retry
    assert len({first, *new}) == 4

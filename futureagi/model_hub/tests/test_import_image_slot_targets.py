"""An image slot claim is only taken for a dataset, row and column that exist."""

import pytest
from django.apps import apps

from model_hub.models.choices import DataTypeChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Column, Dataset, Row
from model_hub.services import import_image_slots

pytestmark = [
    pytest.mark.django_db(transaction=True, available_apps=["model_hub"]),
]


@pytest.fixture
def slot(organization, workspace):
    dataset = Dataset.objects.create(
        name="Synthetic image import", organization=organization, workspace=workspace
    )
    column = Column.objects.create(
        dataset=dataset,
        name="image",
        data_type=DataTypeChoices.IMAGE.value,
        source=SourceChoices.OTHERS.value,
        status=StatusType.RUNNING.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    return dataset, row, column


def _claims():
    return apps.get_model("model_hub", "ImportImageSlotClaim").objects


def _refused(call):
    """Whether the call was refused as SlotTargetMissing."""
    missing = getattr(import_image_slots, "SlotTargetMissing", None)
    try:
        call()
    except Exception as error:
        if missing is None or not isinstance(error, missing):
            raise
        return True
    return False


def _acquire(dataset_id, row_id, column_id):
    return import_image_slots.acquire(
        dataset_id,
        row_id,
        column_id,
        0,
        event_id="00000000-0000-4000-8000-000000000001",
        object_prefix=f"images/{dataset_id}/00000000-0000-5000-8000-000000000002/",
        lease=import_image_slots.DEFAULT_LEASE,
    )


@pytest.mark.parametrize("deleted", ["row", "column", "dataset"])
def test_acquire_refuses_a_slot_whose_target_was_deleted(slot, deleted):
    dataset, row, column = slot
    ids = (dataset.id, row.id, column.id)
    {"row": Row, "column": Column, "dataset": Dataset}[deleted].all_objects.filter(
        pk={"row": row, "column": column, "dataset": dataset}[deleted].pk
    ).delete()

    assert _refused(lambda: _acquire(*ids)), (
        f"acquire took a slot of a deleted {deleted}"
    )
    assert not _claims().filter(dataset_id=dataset.id).exists()


def test_acquire_refuses_a_row_from_another_dataset(slot, organization, workspace):
    dataset, row, column = slot
    other = Dataset.objects.create(
        name="Synthetic other", organization=organization, workspace=workspace
    )
    assert _refused(lambda: _acquire(other.id, row.id, column.id))
    assert not _claims().exists()


def test_acquire_takes_a_slot_whose_target_exists(slot):
    dataset, row, column = slot
    claim = _acquire(dataset.id, row.id, column.id)
    assert claim is not None and claim.token is not None
    assert _claims().filter(pk=claim.pk).exists()


def test_settling_a_deleted_row_writes_nothing(slot):
    dataset, row, column = slot
    Row.all_objects.filter(pk=row.pk).delete()
    written = import_image_slots.settle_unwritten(
        dataset.id,
        row.id,
        column.id,
        0,
        event_id="00000000-0000-4000-8000-000000000003",
        object_prefix=f"images/{dataset.id}/00000000-0000-5000-8000-000000000004/",
        write_cell=lambda claim: pytest.fail("a cell was written for a deleted row"),
    )
    assert written is False
    assert not _claims().exists()

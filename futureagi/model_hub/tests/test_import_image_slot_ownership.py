"""A copied image stays readable whatever happens to the slot it came from.

Duplicate rows, duplicate dataset and merge give each copy its own object and
claim; any other cell that still references a slot's object keeps it through
the sweep and the post_delete purge; the adoption command moves cells that
already share a slot's object onto their own copy.
"""

import uuid
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from minio import Minio
from rest_framework import status

from accounts.models import Organization
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_imports import ImportImageSlotClaim
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import import_image_slots
from model_hub.tests.test_image_upload_worker_redrive import (
    _db_value,
    _import,
    _objects_under,
    _slot_claim,
    _stored_bytes,
)
from model_hub.tests.test_image_upload_worker_redrive import (
    image_events as image_events,
)
from model_hub.tests.test_image_upload_worker_redrive import (
    image_objects as image_objects,
)
from model_hub.tests.test_image_upload_worker_redrive import (
    import_slot as import_slot,
)
from model_hub.tests.test_image_upload_worker_redrive import (
    one_split_image as one_split_image,
)
from model_hub.views.utils import hugginface
from tfc.utils import storage, storage_client

pytestmark = [
    pytest.mark.requires_ee,
    # Real commits, so the post_delete purge runs after the delete commits.
    # The API views also need the user, tenant and workspace apps.
    pytest.mark.django_db(
        transaction=True,
        available_apps=[
            "django.contrib.auth",
            "django.contrib.contenttypes",
            "accounts",
            "model_hub",
        ],
    ),
]


def _db_now():
    return _db_value("SELECT clock_timestamp()")


def _key(url):
    return storage_client.extract_object_key(url, storage.UPLOAD_BUCKET_NAME)


@pytest.fixture
def source_image(
    monkeypatch, import_slot, image_objects, image_events, one_split_image
):
    """A dataset whose one image cell holds a committed import slot object."""
    monkeypatch.setattr(hugginface, "_IMAGE_SLOT_LEASE", timedelta(seconds=1))
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    )

    def create():
        slot = import_slot(DataTypeChoices.IMAGE.value)
        dataset, row, column = slot
        _import(slot)
        claim = _slot_claim(slot)
        assert claim is not None and claim.cell_id is not None and claim.stored_key
        dataset.refresh_from_db()
        dataset.column_order = [str(column.id)]
        dataset.column_config = {str(column.id): {"is_visible": True}}
        dataset.save()
        cell = Cell.objects.get(dataset=dataset, row=row, column=column)
        assert _key(cell.value) == claim.stored_key
        return slot, claim, cell, _stored_bytes(cell.value)

    return create


def _empty_dataset(organization, workspace, name):
    dataset = Dataset.objects.create(
        name=name, organization=organization, workspace=workspace
    )
    return dataset


def _image_dataset(organization, workspace, name):
    dataset = _empty_dataset(organization, workspace, name)
    column = Column.objects.create(
        dataset=dataset,
        name="image",
        data_type=DataTypeChoices.IMAGE.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(column.id)]
    dataset.save()
    return dataset, column


def _copy_by_duplicate_rows(auth_client, slot, organization, workspace):
    dataset, row, column = slot
    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/duplicate-rows/",
        {"row_ids": [str(row.id)], "num_copies": 1},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return Cell.objects.exclude(row=row).get(dataset=dataset, column=column)


def _copy_by_duplicate_dataset(auth_client, slot, organization, workspace):
    dataset, _row, _column = slot
    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/duplicate/",
        {"name": "Synthetic duplicate", "row_ids": [], "selected_all_rows": True},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    copied = response.json()["result"]["new_dataset_id"]
    return Cell.objects.get(dataset_id=copied)


def _copy_by_merge(auth_client, slot, organization, workspace):
    dataset, row, _column = slot
    target = _empty_dataset(organization, workspace, "Synthetic merge target")
    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/merge/",
        {"target_dataset_id": str(target.id), "row_ids": [str(row.id)]},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return Cell.objects.exclude(value="").get(dataset=target)


COPY_PATHS = {
    "duplicate-rows": _copy_by_duplicate_rows,
    "duplicate-dataset": _copy_by_duplicate_dataset,
    "merge": _copy_by_merge,
}


def _source_of(path, slot):
    """What the user deletes after copying: the row for a row duplicate,
    otherwise the whole source dataset."""
    dataset, row, _column = slot
    return row if path == "duplicate-rows" else dataset


def _remove(source, how):
    if how == "sweep":
        # Soft-deleted beyond the 90-day horizon, then the hourly sweep.
        now = _db_now() + timedelta(days=2)
        type(source).all_objects.filter(pk=source.pk).update(
            deleted=True, deleted_at=now - timedelta(days=91)
        )
        import_image_slots.sweep_orphaned_slots(now=now)
    else:
        # A physical delete: the post_delete purge runs after commit.
        type(source).all_objects.filter(pk=source.pk).delete()
        assert not type(source).all_objects.filter(pk=source.pk).exists()


def _assert_owns_its_object(copy, source_claim):
    claim = ImportImageSlotClaim.objects.get(
        dataset_id=copy.dataset_id, row_id=copy.row_id, column_id=copy.column_id
    )
    target = Dataset.all_objects.get(pk=copy.dataset_id)
    assert claim.organization_id == target.organization_id
    assert claim.cell_id == copy.id
    assert claim.stored_key and claim.stored_key != source_claim.stored_key
    assert claim.stored_key.startswith(f"images/{copy.dataset_id}/")
    assert _key(copy.value) == claim.stored_key
    assert claim.amount is None and claim.published_at is None


@pytest.mark.parametrize("how", ["sweep", "hard-delete"])
@pytest.mark.parametrize("path", sorted(COPY_PATHS))
def test_a_copy_keeps_its_image_after_its_source_is_removed(
    source_image, auth_client, organization, workspace, path, how
):
    slot, claim, _cell, original = source_image()
    copy = COPY_PATHS[path](auth_client, slot, organization, workspace)

    _remove(_source_of(path, slot), how)

    copy.refresh_from_db()
    assert _stored_bytes(copy.value) == original
    _assert_owns_its_object(copy, claim)
    # The source's own object is gone with its slot.
    assert _objects_under(claim.object_prefix) == []


@pytest.mark.parametrize("how", ["sweep", "hard-delete"])
@pytest.mark.parametrize("made_by", ["raw-value", "clone"])
def test_a_cell_sharing_a_slot_object_keeps_it_after_the_source_is_removed(
    source_image, auth_client, organization, workspace, made_by, how
):
    slot, claim, cell, original = source_image()
    dataset = slot[0]
    if made_by == "raw-value":
        # The way every pre-fix copy, and every copy path other than the
        # three that copy objects, references the source's key.
        target, column = _image_dataset(organization, workspace, "Synthetic holder")
        row = Row.objects.create(dataset=target, order=0)
        holder = Cell.objects.create(
            dataset=target, row=row, column=column, value=cell.value
        )
    else:
        response = auth_client.post(
            f"/model-hub/develops/clone-dataset/{dataset.id}/",
            {"new_dataset_name": "Synthetic clone"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        holder = Cell.objects.get(dataset_id=response.json()["result"]["dataset_id"])
    assert holder.value == cell.value

    _remove(dataset, how)

    holder.refresh_from_db()
    assert _stored_bytes(holder.value) == original
    assert _objects_under(claim.object_prefix) == [claim.stored_key]


def test_a_referenced_slot_is_kept_by_the_sweep_without_failing_it(
    source_image, organization, workspace
):
    slot, claim, cell, _original = source_image()
    target, column = _image_dataset(organization, workspace, "Synthetic holder")
    Cell.objects.create(
        dataset=target,
        row=Row.objects.create(dataset=target, order=0),
        column=column,
        value=cell.value,
    )
    now = _db_now() + timedelta(days=2)
    Dataset.all_objects.filter(pk=slot[0].pk).update(
        deleted=True, deleted_at=now - timedelta(days=91)
    )

    totals = import_image_slots.sweep_orphaned_slots(now=now)

    assert totals["kept"] == {"referenced": 1}
    assert not set(totals["kept"]) & import_image_slots.SWEEP_FAILURES
    assert ImportImageSlotClaim.objects.filter(pk=claim.pk).exists()
    assert _objects_under(claim.object_prefix) == [claim.stored_key]


def test_a_reference_from_another_tenant_does_not_keep_the_object(
    source_image, workspace
):
    slot, claim, cell, _original = source_image()
    other = Organization.objects.create(name="Synthetic other tenant")
    try:
        foreign = Dataset.objects.create(name="Synthetic foreign", organization=other)
        column = Column.objects.create(
            dataset=foreign,
            name="image",
            data_type=DataTypeChoices.IMAGE.value,
            source=SourceChoices.OTHERS.value,
        )
        Cell.objects.create(
            dataset=foreign,
            row=Row.objects.create(dataset=foreign, order=0),
            column=column,
            value=cell.value,
        )

        Dataset.all_objects.filter(pk=slot[0].pk).delete()

        assert _objects_under(claim.object_prefix) == []
    finally:
        Dataset.all_objects.filter(organization=other).delete()
        other.delete()


def test_adoption_moves_a_shared_reference_onto_its_own_object(
    source_image, organization, workspace
):
    slot, claim, cell, original = source_image()
    target, column = _image_dataset(organization, workspace, "Synthetic holder")
    holder = Cell.objects.create(
        dataset=target,
        row=Row.objects.create(dataset=target, order=0),
        column=column,
        value=cell.value,
    )

    call_command("adopt_shared_image_slot_objects")

    holder.refresh_from_db()
    assert holder.value != cell.value
    _assert_owns_its_object(holder, claim)
    assert _stored_bytes(holder.value) == original
    # The source keeps its own object and its own cell.
    cell.refresh_from_db()
    assert _stored_bytes(cell.value) == original

    adopted = (holder.value, ImportImageSlotClaim.objects.count())
    call_command("adopt_shared_image_slot_objects")
    holder.refresh_from_db()
    assert (holder.value, ImportImageSlotClaim.objects.count()) == adopted

    Dataset.all_objects.filter(pk=slot[0].pk).delete()
    assert _objects_under(claim.object_prefix) == []
    assert _stored_bytes(holder.value) == original


def test_adoption_dry_run_changes_nothing(source_image, organization, workspace):
    slot, claim, cell, _original = source_image()
    target, column = _image_dataset(organization, workspace, "Synthetic holder")
    holder = Cell.objects.create(
        dataset=target,
        row=Row.objects.create(dataset=target, order=0),
        column=column,
        value=cell.value,
    )
    claims = ImportImageSlotClaim.objects.count()

    call_command("adopt_shared_image_slot_objects", "--dry-run")

    holder.refresh_from_db()
    assert holder.value == cell.value
    assert ImportImageSlotClaim.objects.count() == claims
    assert _objects_under(f"images/{target.id}/") == []


@pytest.mark.parametrize("path", sorted(COPY_PATHS))
def test_a_failed_object_copy_leaves_no_copy_behind(
    source_image, auth_client, organization, workspace, monkeypatch, path
):
    slot, _claim, _cell, _original = source_image()
    dataset = slot[0]
    target = None
    if path == "merge":
        target = _empty_dataset(organization, workspace, "Synthetic merge target")

    def refuse(self, *args, **kwargs):
        raise RuntimeError("synthetic copy refusal")

    monkeypatch.setattr(Minio, "copy_object", refuse)
    before = (
        Dataset.objects.count(),
        Row.all_objects.count(),
        Cell.all_objects.count(),
        ImportImageSlotClaim.objects.count(),
        len(_objects_under("images/")),
    )

    if path == "duplicate-rows":
        response = auth_client.post(
            f"/model-hub/datasets/{dataset.id}/duplicate-rows/",
            {"row_ids": [str(slot[1].id)], "num_copies": 1},
            format="json",
        )
    elif path == "duplicate-dataset":
        response = auth_client.post(
            f"/model-hub/datasets/{dataset.id}/duplicate/",
            {"name": "Synthetic refused", "row_ids": [], "selected_all_rows": True},
            format="json",
        )
    else:
        response = auth_client.post(
            f"/model-hub/datasets/{dataset.id}/merge/",
            {"target_dataset_id": str(target.id), "row_ids": [str(slot[1].id)]},
            format="json",
        )

    assert response.status_code >= 400, response.content
    assert (
        Dataset.objects.count(),
        Row.all_objects.count(),
        Cell.all_objects.count(),
        ImportImageSlotClaim.objects.count(),
        len(_objects_under("images/")),
    ) == before


def test_a_copy_of_a_value_without_a_slot_object_is_left_as_it_was(
    auth_client, organization, workspace, monkeypatch
):
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    )
    dataset, column = _image_dataset(organization, workspace, "Synthetic plain")
    row = Row.objects.create(dataset=dataset, order=0)
    foreign_key = f"images/{uuid.uuid4()}/{uuid.uuid4()}/{uuid.uuid4()}"
    value = f"https://example.invalid/bucket/{foreign_key}"
    Cell.objects.create(dataset=dataset, row=row, column=column, value=value)

    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/duplicate-rows/",
        {"row_ids": [str(row.id)], "num_copies": 1},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    copy = Cell.objects.exclude(row=row).get(dataset=dataset, column=column)
    assert copy.value == value
    assert not ImportImageSlotClaim.objects.exists()


def test_adoption_stopped_by_its_batch_limit_resumes_from_its_cursor(
    source_image, organization, workspace
):
    holders = []
    for name in ("Synthetic holder one", "Synthetic holder two"):
        _slot, _claim, cell, _original = source_image()
        target, column = _image_dataset(organization, workspace, name)
        holders.append(
            Cell.objects.create(
                dataset=target,
                row=Row.objects.create(dataset=target, order=0),
                column=column,
                value=cell.value,
            )
        )
    shared = {holder.pk: holder.value for holder in holders}

    out = StringIO()
    call_command(
        "adopt_shared_image_slot_objects",
        "--batch-size",
        "1",
        "--max-batches",
        "1",
        stdout=out,
    )
    cursor = out.getvalue().splitlines()[-1].removeprefix("next: ")
    assert cursor != "none"
    moved = [h.pk for h in holders if Cell.objects.get(pk=h.pk).value != shared[h.pk]]
    assert len(moved) == 1

    out = StringIO()
    call_command(
        "adopt_shared_image_slot_objects",
        "--batch-size",
        "1",
        "--after",
        cursor,
        stdout=out,
    )
    assert out.getvalue().splitlines()[-1] == "next: none"
    for holder in holders:
        holder.refresh_from_db()
        assert holder.value != shared[holder.pk]
        assert _stored_bytes(holder.value)

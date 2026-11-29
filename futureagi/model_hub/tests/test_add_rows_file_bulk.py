"""File imports persist the entire grid synchronously, in bounded batches."""

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = pytest.mark.django_db


@pytest.fixture
def dataset(user, workspace, monkeypatch):
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request", None
    )
    dataset = Dataset.objects.create(
        name="File import",
        user=user,
        workspace=workspace,
        organization=user.organization,
        column_order=[],
        column_config={},
    )
    for name, source in [
        ("missing", SourceChoices.OTHERS),
        ("experiment", SourceChoices.EXPERIMENT),
    ]:
        Column.objects.create(
            dataset=dataset,
            name=name,
            data_type=DataTypeChoices.TEXT.value,
            source=source.value,
        )
    Row.objects.create(dataset=dataset, order=2)
    Row.objects.create(dataset=dataset, order=6, deleted=True)
    return dataset


def upload(client, dataset):
    content = "value\n" + "\n".join(f" item-{i} " for i in range(64))
    return client.post(
        "/model-hub/develops/add_rows_from_file/",
        {
            "dataset_id": str(dataset.pk),
            "file": SimpleUploadedFile("data.csv", content.encode()),
        },
        format="multipart",
    )


def test_import_uses_batched_inserts(
    auth_client, dataset, django_assert_max_num_queries
):
    # Includes API middleware, schema inference, one new column and its backfill.
    # 64 rows x 2 columns must not cause 192 separate INSERTs (or FK checks).
    with django_assert_max_num_queries(60):
        response = upload(auth_client, dataset)
    assert response.status_code == 200, response.data
    assert response.data["result"] == "64 Row(s) added successfully"
    dataset.refresh_from_db()
    column = Column.objects.get(dataset=dataset, name="value")
    assert dataset.column_order == [str(column.pk)]
    assert dataset.column_config[str(column.pk)]["is_visible"] is True
    values = (
        Cell.objects.filter(dataset=dataset, column=column)
        .order_by("row__order")
        .values_list("row__order", "value")
    )
    assert list(values) == [(2, ""), *((7 + i, f"item-{i}") for i in range(64))]
    assert (
        Cell.objects.filter(
            dataset=dataset, column__name="missing", value="None"
        ).count()
        == 64
    )
    assert not Cell.objects.filter(dataset=dataset, column__name="experiment").exists()


def test_media_values_are_final_when_import_returns(auth_client, dataset, monkeypatch):
    Column.objects.create(
        dataset=dataset,
        name="picture",
        data_type=DataTypeChoices.IMAGE.value,
        source=SourceChoices.OTHERS.value,
    )
    validated = []

    def validate(value, kind):
        validated.append((value, kind))
        if value == "invalid":
            raise ValueError("Invalid test image")

    monkeypatch.setattr("model_hub.views.develop_dataset.validate_file_url", validate)
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.upload_image_to_s3",
        lambda *args: "stored-image",
    )
    response = auth_client.post(
        "/model-hub/develops/add_rows_from_file/",
        {
            "dataset_id": str(dataset.pk),
            "file": SimpleUploadedFile("media.csv", b"picture\nvalid\ninvalid\n"),
        },
        format="multipart",
    )
    assert response.status_code == 200
    assert validated == [("valid", "image"), ("invalid", "image")]
    assert list(
        Cell.objects.filter(dataset=dataset, column__name="picture")
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == ["stored-image", None]


def test_failed_import_rolls_back_new_column_backfill_and_rows(
    auth_client, dataset, monkeypatch
):
    original = Cell.objects.bulk_create

    def reject_imported_cells(objects, **kwargs):
        if any(cell.value == "item-1" for cell in objects):
            raise DatabaseError("simulated write failure")
        return original(objects, **kwargs)

    monkeypatch.setattr(Cell.objects, "bulk_create", reject_imported_cells)
    response = upload(auth_client, dataset)
    assert response.status_code == 500
    dataset.refresh_from_db()
    assert dataset.column_order == []
    assert dataset.column_config == {}
    assert not Column.objects.filter(dataset=dataset, name="value").exists()
    assert Row.objects.filter(dataset=dataset).count() == 1
    assert not Cell.objects.filter(dataset=dataset).exists()

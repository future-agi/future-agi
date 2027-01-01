"""File imports persist the entire grid synchronously, in bounded batches."""

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection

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


def test_empty_file_returns_clean_user_facing_error(auth_client, dataset):
    response = auth_client.post(
        "/model-hub/develops/add_rows_from_file/",
        {
            "dataset_id": str(dataset.pk),
            "file": SimpleUploadedFile("empty.csv", b""),
        },
        format="multipart",
    )

    assert response.status_code == 400
    assert response.data["message"] == "The submitted file is empty."
    assert "file:" not in response.data["message"]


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
    # A column the file lacks is blank, not the text "None".
    assert (
        Cell.objects.filter(dataset=dataset, column__name="missing", value="").count()
        == 64
    )
    assert not Cell.objects.filter(dataset=dataset, column__name="experiment").exists()


def test_a_key_that_a_json_record_lacks_is_blank(auth_client, dataset):
    lines = [
        '{"title": "Refund", "steps": 2}',
        '{"title": null, "steps": 0}',
        '{"category": "billing"}',
    ]
    response = auth_client.post(
        "/model-hub/develops/add_rows_from_file/",
        {
            "dataset_id": str(dataset.pk),
            "file": SimpleUploadedFile("tasks.jsonl", "\n".join(lines).encode()),
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    added = Row.objects.filter(dataset=dataset).order_by("order")[1:]
    cells = {
        (row_id, name): value
        for row_id, name, value in Cell.objects.filter(
            dataset=dataset, row__in=added
        ).values_list("row_id", "column__name", "value")
    }
    values = {
        name: [cells[row.pk, name] for row in added]
        for name in ("title", "category", "steps", "missing")
    }
    assert values["title"] == ["Refund", "", ""]
    assert values["category"] == ["", "", "billing"]
    assert [value and float(value) for value in values["steps"]] == [2, 0, ""]
    assert values["missing"] == ["", "", ""]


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


@pytest.mark.django_db(transaction=True)
def test_import_prepares_newly_retyped_media_outside_write_transaction(
    auth_client, dataset, monkeypatch
):
    Column.objects.create(
        dataset=dataset,
        name="picture",
        data_type=DataTypeChoices.IMAGE.value,
        source=SourceChoices.OTHERS.value,
    )
    uploads = []

    def store(value, bucket, key):
        if not uploads:
            # Simulate a concurrent schema change after the first pending list
            # was read. The next pass must discover this formerly text column.
            Column.objects.filter(dataset=dataset, name="missing").update(
                data_type=DataTypeChoices.AUDIO.value
            )
        kind = key.split("/", 1)[0]
        uploads.append((kind, value, connection.in_atomic_block))
        return f"stored-{kind}-{value}"

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.validate_file_url", lambda *_: None
    )
    monkeypatch.setattr("model_hub.views.develop_dataset.upload_image_to_s3", store)
    monkeypatch.setattr("model_hub.views.develop_dataset.upload_audio_to_s3", store)
    response = auth_client.post(
        "/model-hub/develops/add_rows_from_file/",
        {
            "dataset_id": str(dataset.pk),
            "file": SimpleUploadedFile("media.csv", b"picture,missing\ni1,a1\ni2,a2\n"),
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    assert uploads == [
        ("images", "i1", False),
        ("images", "i2", False),
        ("audio", "a1", False),
        ("audio", "a2", False),
    ]
    assert list(
        Cell.objects.filter(dataset=dataset)
        .order_by("row__order", "column__name")
        .values_list("column__name", "value")
    ) == [
        ("missing", "stored-audio-a1"),
        ("picture", "stored-images-i1"),
        ("missing", "stored-audio-a2"),
        ("picture", "stored-images-i2"),
    ]


def test_failed_import_rolls_back_new_column_backfill_and_rows(auth_client, dataset):
    def reject_imported_cells(execute, sql, params, many, context):
        has_target = bool(params) and (
            "item-1" in params
            or any(
                isinstance(param, (list, tuple)) and "item-1" in param
                for param in params
            )
        )
        if sql.startswith('INSERT INTO "model_hub_cell"') and has_target:
            raise DatabaseError("simulated write failure")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(reject_imported_cells):
        response = upload(auth_client, dataset)
    assert response.status_code == 500
    dataset.refresh_from_db()
    assert dataset.column_order == []
    assert dataset.column_config == {}
    assert not Column.objects.filter(dataset=dataset, name="value").exists()
    assert Row.objects.filter(dataset=dataset).count() == 1
    assert not Cell.objects.filter(dataset=dataset).exists()

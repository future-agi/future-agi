"""Failed image, audio and document uploads during file import or add-row
report per-cell failures instead of saving empty cells and reporting success.
"""

import json
import uuid
from unittest.mock import Mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.services.dataset_cell_media import UPLOAD_BUCKET_NAME
from model_hub.tests.network_isolation import no_external_lookups  # noqa: F401
from model_hub.tests.test_dataset_schema import _client, snapshot
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant
from model_hub.views import develop_dataset as views
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils import storage as storage_module
from tfc.utils.ssrf_guard import HOSTED_HTTPS_REQUIRED_MESSAGE, HttpsRequired

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("no_external_lookups"),
]

INTERNAL_SENTINEL = "internal-storage-token-9f3a2c"


def _add_rows_url(dataset):
    return f"/model-hub/develops/{dataset.id}/add_rows/"


FILE_IMPORT_URL = "/model-hub/develops/add_rows_from_file/"


def _upload_csv(client, dataset, csv_text, name="rows.csv"):
    return client.post(
        FILE_IMPORT_URL,
        {
            "dataset_id": str(dataset.id),
            "file": SimpleUploadedFile(
                name, csv_text.encode("utf-8"), content_type="text/csv"
            ),
        },
        format="multipart",
    )


def _assert_not_success(response):
    assert response.status_code == 400, response.content
    body = response.json()
    assert body["status"] is False
    for key in ("result", "message", "detail", "error"):
        assert "success" not in str(body.get(key, "")).lower()
    assert INTERNAL_SENTINEL not in response.content.decode()
    return body


@pytest.fixture
def media_dataset(db, monkeypatch, urlconf_loaded_without_workspace_context):
    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", None)
    monkeypatch.setattr(views, "validate_file_url", lambda url, kind: None)
    try:
        tenant = _tenant("media-upload-fail")
        dataset = tenant["dataset"]
        question = tenant["column"]
        photo = Column.no_workspace_objects.create(
            dataset=dataset,
            name="photo",
            data_type=DataTypeChoices.IMAGE.value,
            source=SourceChoices.OTHERS.value,
        )
        clip = Column.no_workspace_objects.create(
            dataset=dataset,
            name="clip",
            data_type=DataTypeChoices.AUDIO.value,
            source=SourceChoices.OTHERS.value,
        )
        brief = Column.no_workspace_objects.create(
            dataset=dataset,
            name="brief",
            data_type=DataTypeChoices.DOCUMENT.value,
            source=SourceChoices.OTHERS.value,
        )
        for index, row in enumerate(tenant["rows"]):
            Cell.no_workspace_objects.create(
                dataset=dataset,
                row=row,
                column=photo,
                value=f"https://saved.example/old-{index}.png",
            )
            Cell.no_workspace_objects.create(
                dataset=dataset,
                row=row,
                column=clip,
                value=f"https://saved.example/old-{index}.mp3",
            )
            Cell.no_workspace_objects.create(
                dataset=dataset,
                row=row,
                column=brief,
                value=f"https://saved.example/old-{index}.pdf",
            )
        columns = {
            "question": question,
            "photo": photo,
            "clip": clip,
            "brief": brief,
        }
        dataset.column_order = [str(col.id) for col in columns.values()]
        dataset.column_config = {
            str(col.id): {"is_visible": True, "is_frozen": None}
            for col in columns.values()
        }
        dataset.save(update_fields=["column_order", "column_config"])
        yield tenant, _client(tenant), columns
    finally:
        clear_workspace_context()


@pytest.mark.parametrize(
    ("column_name", "media_kind", "helper_name", "sample_url"),
    [
        ("photo", "image", "upload_image_to_s3", "https://media.example/a.png"),
        ("clip", "audio", "upload_audio_to_s3", "https://media.example/a.mp3"),
        ("brief", "document", "upload_document_to_s3", "https://media.example/a.pdf"),
    ],
    ids=["image", "audio", "document"],
)
def test_file_import_media_upload_error_reports_cell_failure_without_empty_cell(
    media_dataset, monkeypatch, column_name, media_kind, helper_name, sample_url
):
    tenant, client, _columns = media_dataset
    dataset = tenant["dataset"]
    before = snapshot(tenant)
    before_order = list(dataset.column_order)

    failing_upload = Mock(side_effect=RuntimeError(f"storage failed: {INTERNAL_SENTINEL}"))
    monkeypatch.setattr(views, helper_name, failing_upload)

    response = _upload_csv(
        client,
        dataset,
        f"question,{column_name},extra_note\nhello,{sample_url},keep\n",
    )

    body = _assert_not_success(response)
    failing_upload.assert_called_once()
    assert body["details"] == {
        f"Row 1, {column_name}": [f"Failed to upload {media_kind}."]
    }
    assert f"Row 1, {column_name}" in body["result"]
    assert snapshot(tenant) == before
    dataset.refresh_from_db()
    assert dataset.column_order == before_order


def test_file_import_reports_every_failing_cell_and_discards_earlier_uploads(
    media_dataset, monkeypatch
):
    tenant, client, _columns = media_dataset
    dataset = tenant["dataset"]
    before = snapshot(tenant)

    stored_keys = []
    fake_storage = Mock()
    monkeypatch.setattr(storage_module, "get_storage_client", lambda: fake_storage)

    def image_upload(value, bucket, key):
        if "bad" in value:
            raise ValueError(f"broken image {INTERNAL_SENTINEL}")
        stored_keys.append(key)
        return f"https://store.example/{UPLOAD_BUCKET_NAME}/{key}"

    monkeypatch.setattr(views, "upload_image_to_s3", image_upload)
    monkeypatch.setattr(
        views,
        "upload_audio_to_s3",
        Mock(side_effect=RuntimeError(f"broken audio {INTERNAL_SENTINEL}")),
    )

    response = _upload_csv(
        client,
        dataset,
        (
            "question,photo,clip\n"
            "row-1,https://media.example/good.png,\n"
            "row-2,https://media.example/bad.png,\n"
            "row-3,,https://media.example/bad.mp3\n"
        ),
    )

    body = _assert_not_success(response)
    assert body["details"] == {
        "Row 2, photo": ["Failed to upload image."],
        "Row 3, clip": ["Failed to upload audio."],
    }
    assert "Row 2, photo" in body["result"]
    assert "Row 3, clip" in body["result"]
    assert len(stored_keys) == 1
    fake_storage.remove_object.assert_called_once_with(
        UPLOAD_BUCKET_NAME, stored_keys[0]
    )
    assert snapshot(tenant) == before


def test_file_import_surfaces_https_transport_refusal_for_cell(
    media_dataset, monkeypatch
):
    tenant, client, _columns = media_dataset
    dataset = tenant["dataset"]
    before = snapshot(tenant)

    def refuse_http(url, kind):
        raise HttpsRequired(HOSTED_HTTPS_REQUIRED_MESSAGE)

    monkeypatch.setattr(views, "validate_file_url", refuse_http)
    upload = Mock(side_effect=AssertionError("must not upload refused URL"))
    monkeypatch.setattr(views, "upload_image_to_s3", upload)

    response = _upload_csv(
        client,
        dataset,
        "question,photo\nhello,http://media.example/a.png\n",
    )

    body = _assert_not_success(response)
    upload.assert_not_called()
    assert body["details"] == {"Row 1, photo": [HOSTED_HTTPS_REQUIRED_MESSAGE]}
    assert snapshot(tenant) == before


def test_file_import_persists_uploaded_media_and_allows_blank_cells(
    media_dataset, monkeypatch
):
    tenant, client, columns = media_dataset
    dataset = tenant["dataset"]
    old_row_ids = [row.id for row in tenant["rows"]]

    image_mock = Mock(return_value="https://store.example/images/imported.png")
    audio_mock = Mock(return_value="https://store.example/audio/imported.mp3")
    doc_mock = Mock(return_value="https://store.example/documents/imported.pdf")
    monkeypatch.setattr(views, "upload_image_to_s3", image_mock)
    monkeypatch.setattr(views, "upload_audio_to_s3", audio_mock)
    monkeypatch.setattr(views, "upload_document_to_s3", doc_mock)

    response = _upload_csv(
        client,
        dataset,
        (
            "question,photo,clip,brief\n"
            "filled,https://media.example/a.png,https://media.example/a.mp3,https://media.example/a.pdf\n"
            "blank,,,\n"
        ),
    )

    assert response.status_code == 200, response.content
    assert response.json()["status"] is True
    image_mock.assert_called_once()
    audio_mock.assert_called_once()
    doc_mock.assert_called_once()

    new_rows = list(
        Row.no_workspace_objects.filter(dataset=dataset)
        .exclude(id__in=old_row_ids)
        .order_by("order")
    )
    assert len(new_rows) == 2

    filled_cells = {
        cell.column_id: cell
        for cell in Cell.no_workspace_objects.filter(dataset=dataset, row=new_rows[0])
    }
    assert filled_cells[columns["photo"].id].value == "https://store.example/images/imported.png"
    assert filled_cells[columns["clip"].id].value == "https://store.example/audio/imported.mp3"
    assert filled_cells[columns["brief"].id].value == "https://store.example/documents/imported.pdf"
    assert json.loads(filled_cells[columns["brief"].id].value_infos) == {
        "document_name": "https://media.example/a.pdf",
        "document_url": "https://store.example/documents/imported.pdf",
    }

    blank_cells = {
        cell.column_id: cell.value
        for cell in Cell.no_workspace_objects.filter(dataset=dataset, row=new_rows[1])
    }
    assert blank_cells[columns["photo"].id] == ""
    assert blank_cells[columns["clip"].id] == ""
    assert blank_cells[columns["brief"].id] == ""


@pytest.mark.parametrize(
    ("column_name", "media_kind", "helper_name", "sample_url"),
    [
        ("photo", "image", "upload_image_to_s3", "https://media.example/a.png"),
        ("clip", "audio", "upload_audio_to_s3_duration", "https://media.example/a.mp3"),
        ("brief", "document", "upload_document_to_s3", "https://media.example/a.pdf"),
    ],
    ids=["image", "audio", "document"],
)
def test_add_rows_media_upload_error_reports_cell_failure_without_empty_cell(
    media_dataset, monkeypatch, column_name, media_kind, helper_name, sample_url
):
    tenant, client, _columns = media_dataset
    dataset = tenant["dataset"]
    before = snapshot(tenant)

    failing_upload = Mock(side_effect=RuntimeError(f"upload broke: {INTERNAL_SENTINEL}"))
    monkeypatch.setattr(views, helper_name, failing_upload)

    response = client.post(
        _add_rows_url(dataset),
        {
            "rows": [
                {
                    "cells": [
                        {"column_name": "question", "value": "hello"},
                        {"column_name": column_name, "value": sample_url},
                    ]
                }
            ]
        },
        format="json",
    )

    body = _assert_not_success(response)
    failing_upload.assert_called_once()
    assert body["details"] == {
        f"Row 1, {column_name}": [f"Failed to upload {media_kind}."]
    }
    assert f"Row 1, {column_name}" in body["result"]
    assert snapshot(tenant) == before


def test_add_rows_reports_every_failing_cell_and_discards_earlier_uploads(
    media_dataset, monkeypatch
):
    tenant, client, _columns = media_dataset
    dataset = tenant["dataset"]
    before = snapshot(tenant)

    stored_keys = []
    fake_storage = Mock()
    monkeypatch.setattr(storage_module, "get_storage_client", lambda: fake_storage)

    def image_upload(value, *, bucket_name=None, object_key=None):
        stored_keys.append(object_key)
        return f"https://store.example/{UPLOAD_BUCKET_NAME}/{object_key}"

    monkeypatch.setattr(views, "upload_image_to_s3", image_upload)
    monkeypatch.setattr(
        views,
        "upload_audio_to_s3_duration",
        Mock(side_effect=ValueError(f"audio failed {INTERNAL_SENTINEL}")),
    )
    monkeypatch.setattr(
        views,
        "upload_document_to_s3",
        Mock(side_effect=RuntimeError(f"doc failed {INTERNAL_SENTINEL}")),
    )

    response = client.post(
        _add_rows_url(dataset),
        {
            "rows": [
                {
                    "cells": [
                        {"column_name": "question", "value": "row-1"},
                        {"column_name": "photo", "value": "https://media.example/ok.png"},
                        {"column_name": "clip", "value": "https://media.example/bad.mp3"},
                    ]
                },
                {
                    "cells": [
                        {"column_name": "question", "value": "row-2"},
                        {"column_name": "brief", "value": "https://media.example/bad.pdf"},
                    ]
                },
            ]
        },
        format="json",
    )

    body = _assert_not_success(response)
    assert body["details"] == {
        "Row 1, clip": ["Failed to upload audio."],
        "Row 2, brief": ["Failed to upload document."],
    }
    assert "Row 1, clip" in body["result"]
    assert "Row 2, brief" in body["result"]
    assert len(stored_keys) == 1
    fake_storage.remove_object.assert_called_once_with(
        UPLOAD_BUCKET_NAME, stored_keys[0]
    )
    assert snapshot(tenant) == before


def test_add_rows_upsert_media_upload_error_preserves_existing_cell(
    media_dataset, monkeypatch
):
    tenant, client, columns = media_dataset
    dataset = tenant["dataset"]
    existing_row = tenant["rows"][0]
    fresh_row_id = uuid.uuid4()
    before = snapshot(tenant)

    monkeypatch.setattr(
        views,
        "upload_image_to_s3",
        Mock(side_effect=ValueError(f"upsert image failed {INTERNAL_SENTINEL}")),
    )

    response = client.post(
        _add_rows_url(dataset),
        {
            "mode": "upsert",
            "rows": [
                {
                    "id": str(existing_row.id),
                    "cells": [
                        {"column_name": "photo", "value": "https://media.example/bad.png"}
                    ],
                },
                {
                    "id": str(fresh_row_id),
                    "cells": [
                        {"column_name": "question", "value": "new row"},
                    ],
                },
            ],
        },
        format="json",
    )

    body = _assert_not_success(response)
    assert body["details"] == {"Row 1, photo": ["Failed to upload image."]}
    assert not Row.no_workspace_objects.filter(id=fresh_row_id).exists()
    existing_photo = Cell.no_workspace_objects.get(
        dataset=dataset, row=existing_row, column=columns["photo"]
    )
    assert existing_photo.value == "https://saved.example/old-0.png"
    assert snapshot(tenant) == before


def test_add_rows_surfaces_https_transport_refusal_for_cell(
    media_dataset, monkeypatch
):
    tenant, client, _columns = media_dataset
    dataset = tenant["dataset"]
    before = snapshot(tenant)

    def refuse_http(*args, **kwargs):
        try:
            raise HttpsRequired(HOSTED_HTTPS_REQUIRED_MESSAGE)
        except HttpsRequired as exc:
            raise ValueError(f"ERROR_DOCUMENT_UPLOAD: {exc}") from exc

    monkeypatch.setattr(views, "upload_document_to_s3", refuse_http)

    response = client.post(
        _add_rows_url(dataset),
        {
            "rows": [
                {
                    "cells": [
                        {"column_name": "brief", "value": "http://media.example/a.pdf"}
                    ]
                }
            ]
        },
        format="json",
    )

    body = _assert_not_success(response)
    assert body["details"] == {"Row 1, brief": [HOSTED_HTTPS_REQUIRED_MESSAGE]}
    assert snapshot(tenant) == before


def test_add_rows_persists_uploaded_media_and_allows_blank_cells(
    media_dataset, monkeypatch
):
    tenant, client, columns = media_dataset
    dataset = tenant["dataset"]
    old_row_ids = [row.id for row in tenant["rows"]]

    image_mock = Mock(return_value="https://store.example/images/added.png")
    audio_mock = Mock(return_value=("https://store.example/audio/added.mp3", 4.5))
    doc_mock = Mock(return_value="https://store.example/documents/added.pdf")
    monkeypatch.setattr(views, "upload_image_to_s3", image_mock)
    monkeypatch.setattr(views, "upload_audio_to_s3_duration", audio_mock)
    monkeypatch.setattr(views, "upload_document_to_s3", doc_mock)

    response = client.post(
        _add_rows_url(dataset),
        {
            "rows": [
                {
                    "cells": [
                        {"column_name": "question", "value": "filled"},
                        {"column_name": "photo", "value": "https://media.example/a.png"},
                        {"column_name": "clip", "value": "https://media.example/a.mp3"},
                        {"column_name": "brief", "value": "https://media.example/a.pdf"},
                    ]
                },
                {
                    "cells": [
                        {"column_name": "question", "value": "blank"},
                        {"column_name": "photo", "value": ""},
                        {"column_name": "clip", "value": None},
                    ]
                },
            ]
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    assert response.json()["status"] is True
    image_mock.assert_called_once()
    audio_mock.assert_called_once()
    doc_mock.assert_called_once()

    new_rows = list(
        Row.no_workspace_objects.filter(dataset=dataset)
        .exclude(id__in=old_row_ids)
        .order_by("order")
    )
    assert len(new_rows) == 2

    filled_cells = {
        cell.column_id: cell
        for cell in Cell.no_workspace_objects.filter(dataset=dataset, row=new_rows[0])
    }
    assert filled_cells[columns["photo"].id].value == "https://store.example/images/added.png"
    assert filled_cells[columns["clip"].id].value == "https://store.example/audio/added.mp3"
    assert filled_cells[columns["clip"].id].column_metadata == {
        "audio_duration_seconds": 4.5
    }
    assert filled_cells[columns["brief"].id].value == "https://store.example/documents/added.pdf"
    assert json.loads(filled_cells[columns["brief"].id].value_infos) == {
        "document_name": "https://media.example/a.pdf"
    }

    blank_cells = {
        cell.column_id: cell.value
        for cell in Cell.no_workspace_objects.filter(dataset=dataset, row=new_rows[1])
    }
    assert blank_cells[columns["photo"].id] == ""
    assert blank_cells[columns["clip"].id] is None
    assert blank_cells[columns["brief"].id] == ""

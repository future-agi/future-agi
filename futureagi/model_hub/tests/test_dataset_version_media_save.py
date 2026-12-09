"""Save version stores an uploaded document, image or audio like a classic edit."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import base64
import io
import json
import struct
import wave

import pytest
from PIL import Image

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.tests.test_dataset_version_api import version_api_dataset  # noqa: F401
from model_hub.tests.test_dataset_version_save import _save, _url

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def _data_url(mime, payload, name=None):
    header = f"data:{mime}" + (f";name={name}" if name else "")
    return f"{header};base64,{base64.b64encode(payload).decode()}"


def _png():
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(buffer, format="PNG")
    return buffer.getvalue()


def _wav():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(struct.pack("<h", 0) * 8000)
    return buffer.getvalue()


PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


class FakeStorage:
    def __init__(self):
        self.objects = {}

    def put_object(
        self, bucket_name, object_name, data, length, content_type=None, **_
    ):
        self.objects[object_name] = data.read()

    def remove_object(self, bucket_name, object_name, **_):
        self.objects.pop(object_name, None)


@pytest.fixture
def storage(monkeypatch):
    from model_hub.services import dataset_cell_media as media
    from model_hub.views import develop_dataset as views
    from tfc.utils import storage as storage_module

    fake = FakeStorage()
    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", None)
    monkeypatch.setattr(storage_module, "get_storage_client", lambda: fake)
    monkeypatch.setattr(storage_module, "ensure_bucket", lambda *a, **k: None)

    def upload_audio(value, bucket_name=None, object_key=None, **_):
        # The real decoder needs ffmpeg; keep the storage write and the URL.
        payload = base64.b64decode(value.split(",", 1)[1])
        fake.objects[object_key] = payload
        return storage_module.get_object_url(bucket_name, object_key), 1.0

    monkeypatch.setattr(media, "upload_audio_to_s3_duration", upload_audio)
    return fake


@pytest.fixture
def media_dataset(auth_client, version_api_dataset, storage):
    dataset = version_api_dataset
    columns = {
        name: Column.objects.create(
            dataset=dataset, name=name, data_type=kind, source="OTHERS"
        )
        for name, kind in [
            ("Note", "text"),
            ("Doc", "document"),
            ("Pic", "image"),
            ("Clip", "audio"),
        ]
    }
    dataset.column_order = [str(c.id) for c in columns.values()]
    dataset.save(update_fields=["column_order"])
    baseline = auth_client.post(_url(dataset), {"items": []}, format="json")
    assert baseline.status_code == 201
    first = _save(
        auth_client,
        dataset,
        baseline.json()["result"]["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "r",
                "cells_by_column_id": {str(columns["Note"].id): "old"},
            }
        ],
    )
    row = Row.objects.get(dataset=dataset, id=first["row_id_map"]["r"])
    return dataset, columns, row, first["version"]


def _edits(columns, row):
    media = {
        "Doc": _data_url("application/pdf", PDF, "brief.pdf"),
        "Pic": _data_url("image/png", _png()),
        "Clip": _data_url("audio/wav", _wav()),
    }
    ops = [
        {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(columns[name].id),
            "value": value,
        }
        for name, value in media.items()
    ]
    ops.append(
        {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(columns["Note"].id),
            "value": "new",
        }
    )
    return ops, media


def _infos(cell):
    value = cell.value_infos
    return json.loads(value) if isinstance(value, str) else (value or {})


def test_saved_media_is_stored_not_kept_as_a_data_url(
    auth_client, media_dataset, storage
):
    dataset, columns, row, version = media_dataset
    ops, staged = _edits(columns, row)
    result = _save(auth_client, dataset, version["id"], operations=ops)

    cells = {name: Cell.objects.get(row=row, column=columns[name]) for name in columns}
    for name in staged:
        assert not cells[name].value.startswith("data:"), name
        assert cells[name].value.startswith("http"), name
    assert _infos(cells["Doc"])["document_url"] == cells["Doc"].value
    assert _infos(cells["Doc"])["document_name"] == "brief.pdf"
    assert _infos(cells["Clip"])["audio_url"] == cells["Clip"].value
    assert len(storage.objects) == 3
    doc_key = next(k for k in storage.objects if cells["Doc"].value.endswith(k))
    assert storage.objects[doc_key] == PDF

    assert cells["Note"].value == "new"
    assert _infos(cells["Note"]) in ({}, [])

    version = DatasetVersion.objects.get(pk=result["version"]["id"])
    values = version.items.get().input["values"]
    assert values[str(columns["Doc"].id)] == cells["Doc"].value
    assert values[str(columns["Note"].id)] == "new"


def test_a_refused_file_fails_the_whole_save(auth_client, media_dataset, storage):
    dataset, columns, row, version = media_dataset
    ops, _ = _edits(columns, row)
    ops[0]["value"] = _data_url("application/x-msdownload", b"MZ", "bad.exe")
    response = auth_client.post(
        _url(dataset),
        {"base_version_id": version["id"], "operations": ops},
        format="json",
    )
    assert response.status_code == 400
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    assert Cell.objects.get(row=row, column=columns["Note"]).value == "old"
    assert not Cell.objects.filter(row=row, column=columns["Pic"]).exists()


def _save_body(dataset, version, ops):
    return {"base_version_id": version["id"], "operations": ops}


def test_uploads_are_removed_when_a_later_write_fails(
    auth_client, media_dataset, storage, monkeypatch
):
    from django.db import DatabaseError

    from model_hub.services import dataset_version_save as service

    dataset, columns, row, version = media_dataset
    ops, _ = _edits(columns, row)

    def broken(*args, **kwargs):
        raise DatabaseError("write failed")

    monkeypatch.setattr(service, "create_dataset_version", broken)
    with pytest.raises(DatabaseError):
        auth_client.post(
            _url(dataset), _save_body(dataset, version, ops), format="json"
        )

    assert storage.objects == {}
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    assert Cell.objects.get(row=row, column=columns["Note"]).value == "old"


def test_uploads_are_removed_when_the_save_is_refused_after_staging(
    auth_client, media_dataset, storage, monkeypatch
):
    from model_hub.services import dataset_version_save as service

    dataset, columns, row, version = media_dataset
    ops, _ = _edits(columns, row)

    def refused(*args, **kwargs):
        raise service.SaveError("later refusal", 409)

    monkeypatch.setattr(service, "create_dataset_version", refused)
    response = auth_client.post(
        _url(dataset), _save_body(dataset, version, ops), format="json"
    )
    assert response.status_code == 409
    assert storage.objects == {}


def test_a_refused_file_leaves_no_earlier_upload_behind(
    auth_client, media_dataset, storage
):
    dataset, columns, row, version = media_dataset
    ops, _ = _edits(columns, row)
    # The document is stored first; the refused image after it must undo it.
    ops[1]["value"] = _data_url("application/x-msdownload", b"MZ", "bad.exe")
    response = auth_client.post(
        _url(dataset), _save_body(dataset, version, ops), format="json"
    )
    assert response.status_code == 400
    assert storage.objects == {}


def test_cleanup_failure_is_silent_and_never_leaks_the_object_key(
    auth_client, media_dataset, storage, monkeypatch
):
    from model_hub.services import dataset_version_save as service

    dataset, columns, row, version = media_dataset
    ops, _ = _edits(columns, row)

    def removal_fails(bucket_name, object_name, **_):
        raise RuntimeError(f"cannot remove {object_name}")

    def refused(*args, **kwargs):
        raise service.SaveError("later refusal", 409)

    monkeypatch.setattr(storage, "remove_object", removal_fails)
    monkeypatch.setattr(service, "create_dataset_version", refused)
    response = auth_client.post(
        _url(dataset), _save_body(dataset, version, ops), format="json"
    )
    assert response.status_code == 409
    body = json.dumps(response.json())
    assert "later refusal" in body
    assert all(key not in body for key in storage.objects)
    assert "documents/" not in body and "images/" not in body and "audio/" not in body


@pytest.fixture
def gallery_dataset(auth_client, version_api_dataset, storage):
    dataset = version_api_dataset
    columns = {
        name: Column.objects.create(
            dataset=dataset, name=name, data_type=kind, source="OTHERS"
        )
        for name, kind in [("Note", "text"), ("Gallery", "images")]
    }
    dataset.column_order = [str(c.id) for c in columns.values()]
    dataset.save(update_fields=["column_order"])
    baseline = auth_client.post(_url(dataset), {"items": []}, format="json")
    assert baseline.status_code == 201
    first = _save(
        auth_client,
        dataset,
        baseline.json()["result"]["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "r",
                "cells_by_column_id": {str(columns["Note"].id): "old"},
            }
        ],
    )
    row = Row.objects.get(dataset=dataset, id=first["row_id_map"]["r"])
    return dataset, columns, row, first["version"]


def _seed_object(storage, key):
    from tfc.utils import storage as storage_module

    storage.objects[key] = b"committed"
    return storage_module.get_object_url(storage_module.UPLOAD_BUCKET_NAME, key)


def _failing_gallery_save(
    auth_client, gallery_dataset, storage, monkeypatch, existing, foreign
):
    from model_hub.services import dataset_version_save as service

    dataset, columns, row, version = gallery_dataset
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=columns["Gallery"],
        value=json.dumps([existing]),
    )
    gallery = [existing, foreign, _data_url("image/png", _png())]
    ops = [
        {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(columns["Gallery"].id),
            "value": json.dumps(gallery),
        },
        {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(columns["Note"].id),
            "value": "new",
        },
    ]

    def refused(*args, **kwargs):
        raise service.SaveError("later refusal", 409)

    monkeypatch.setattr(service, "create_dataset_version", refused)
    return auth_client.post(
        _url(dataset), _save_body(dataset, version, ops), format="json"
    )


def test_failed_save_keeps_the_cells_existing_stored_image(
    auth_client, gallery_dataset, storage, monkeypatch
):
    dataset = gallery_dataset[0]
    existing = _seed_object(storage, f"images/{dataset.id}/already-committed")
    foreign = _seed_object(storage, "images/other-dataset/other-tenant-object")
    response = _failing_gallery_save(
        auth_client, gallery_dataset, storage, monkeypatch, existing, foreign
    )
    assert response.status_code == 409
    assert f"images/{dataset.id}/already-committed" in storage.objects


def test_failed_save_keeps_another_datasets_stored_image(
    auth_client, gallery_dataset, storage, monkeypatch
):
    dataset = gallery_dataset[0]
    existing = _seed_object(storage, f"images/{dataset.id}/already-committed")
    foreign = _seed_object(storage, "images/other-dataset/other-tenant-object")
    response = _failing_gallery_save(
        auth_client, gallery_dataset, storage, monkeypatch, existing, foreign
    )
    assert response.status_code == 409
    assert "images/other-dataset/other-tenant-object" in storage.objects


def test_failed_save_still_removes_the_image_it_uploaded(
    auth_client, gallery_dataset, storage, monkeypatch
):
    dataset = gallery_dataset[0]
    existing = _seed_object(storage, f"images/{dataset.id}/already-committed")
    foreign = _seed_object(storage, "images/other-dataset/other-tenant-object")
    response = _failing_gallery_save(
        auth_client, gallery_dataset, storage, monkeypatch, existing, foreign
    )
    assert response.status_code == 409
    assert sorted(storage.objects) == sorted(
        [
            f"images/{dataset.id}/already-committed",
            "images/other-dataset/other-tenant-object",
        ]
    )


def test_refused_image_in_a_gallery_keeps_pass_through_objects(
    auth_client, gallery_dataset, storage
):
    dataset, columns, row, version = gallery_dataset
    existing = _seed_object(storage, f"images/{dataset.id}/already-committed")
    foreign = _seed_object(storage, "images/other-dataset/other-tenant-object")
    gallery = [
        existing,
        foreign,
        _data_url("image/png", _png()),
        "data:image/png;base64,AAAA",
    ]
    ops = [
        {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(columns["Gallery"].id),
            "value": json.dumps(gallery),
        }
    ]
    response = auth_client.post(
        _url(dataset), _save_body(dataset, version, ops), format="json"
    )
    assert response.status_code == 400
    assert sorted(storage.objects) == sorted(
        [
            f"images/{dataset.id}/already-committed",
            "images/other-dataset/other-tenant-object",
        ]
    )

"""A file that is not an image is refused when saved into an image cell.

The Edit image dialog sends the chosen file as a ``data:`` URL; the real view
method and the real image uploader run, and only the ORM boundary and the
storage client are mocked. The server answers 400 with a plain message,
uploads nothing and leaves the saved cell as it was.
"""

import base64
import copy
import inspect
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from model_hub.views import develop_dataset as views
from tfc.utils import storage

SAVED_URL = "https://saved.example/old.png"
NOT_AN_IMAGE = b"These are plain notes, not a picture."
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"/>'


def data_url(mime, content):
    return f"data:{mime};base64,{base64.b64encode(content).decode()}"


def png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def image_cell(monkeypatch):
    original = {
        "value": SAVED_URL,
        "value_infos": json.dumps({}),
        "status": views.CellStatus.PASS.value,
    }
    cell = SimpleNamespace(
        **original,
        id="cell",
        column_metadata={},
        column=SimpleNamespace(data_type="image", source="others"),
    )
    persisted = copy.deepcopy(original)

    def save():
        persisted.update({key: getattr(cell, key) for key in original})

    cell.save = Mock(side_effect=save)
    query = Mock()
    query.filter.return_value.select_related.return_value.first.return_value = cell
    monkeypatch.setattr(views.Cell, "objects", query)
    monkeypatch.setattr(views, "_request_row_queryset", Mock())
    # The real uploader, with only the storage client behind it mocked.
    monkeypatch.setattr(views, "upload_image_to_s3", storage.upload_image_to_s3)
    client = Mock()
    monkeypatch.setattr(storage, "get_storage_client", Mock(return_value=client))
    monkeypatch.setattr(storage, "ensure_bucket", Mock())
    monkeypatch.setattr(
        storage,
        "get_object_url",
        lambda bucket, key: f"https://store.example/{bucket}/{key}",
    )
    monkeypatch.setattr(
        storage,
        "download_image_from_url",
        Mock(side_effect=AssertionError("a data: URL must not be fetched")),
    )

    def write(value, files=None):
        payload = {"row_id": "row", "column_id": "column", "new_value": value}
        request = SimpleNamespace(
            validated_data=payload, data=payload, FILES=files or {}
        )
        return inspect.unwrap(views.UpdateCellValueView.post)(
            views.UpdateCellValueView(), request, dataset_id="dataset"
        )

    return SimpleNamespace(
        cell=cell, original=original, persisted=persisted, client=client, write=write
    )


def assert_refused(response, image_cell):
    assert response.status_code == 400
    assert "Invalid image value" in str(response.data)
    assert image_cell.persisted == image_cell.original
    assert {
        key: getattr(image_cell.cell, key) for key in image_cell.original
    } == image_cell.original
    image_cell.cell.save.assert_not_called()
    image_cell.client.put_object.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [
        data_url("image/png", NOT_AN_IMAGE),
        data_url("text/plain", NOT_AN_IMAGE),
        data_url("image/svg+xml", SVG),
    ],
    ids=["text-named-png", "text", "svg"],
)
def test_non_image_data_url_is_refused_and_cell_kept(image_cell, value):
    assert_refused(image_cell.write(value), image_cell)


def test_non_image_file_upload_is_refused_and_cell_kept(image_cell):
    upload = SimpleUploadedFile("x.png", NOT_AN_IMAGE, content_type="image/png")
    response = image_cell.write(upload, files={"new_value": upload})
    assert_refused(response, image_cell)


def test_real_png_is_stored(image_cell):
    response = image_cell.write(data_url("image/png", png_bytes()))
    assert response.status_code == 200
    image_cell.client.put_object.assert_called_once()
    assert image_cell.persisted["value"].startswith("https://store.example/")
    assert image_cell.persisted["value"] != SAVED_URL
    image_cell.cell.save.assert_called_once()

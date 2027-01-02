"""Failed media edits must leave the last saved cell and its column intact."""

import json
from unittest.mock import patch

import pytest

from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views import develop_dataset

FIRST = "https://files.test/first.png"
SECOND = "https://files.test/second.png"
BROKEN = "https://files.test/missing.png"
OLD = {
    "image": FIRST,
    "images": json.dumps([FIRST, SECOND]),
    "audio": "https://files.test/old.wav",
    "document": "https://files.test/old.pdf",
}
LINK_ERROR = "Unable to process link. Status Code: 404"
AUDIO_ERROR = "Failed to download audio. Status Code: 404"
UPLOAD = {
    "image": "upload_image_to_s3",
    "images": "upload_image_to_s3",
    "audio": "upload_audio_to_s3_duration",
    "document": "upload_document_to_s3",
}


@pytest.fixture
def row(organization, workspace):
    dataset = Dataset.objects.create(
        name="Media edits", organization=organization, workspace=workspace
    )
    return Row.objects.create(dataset=dataset, order=1)


def _cell(row, kind, *, empty=False):
    column = Column.objects.create(
        dataset=row.dataset,
        name=kind,
        data_type=kind,
        source=SourceChoices.OTHERS.value,
        status=StatusType.RUNNING.value,
    )
    metadata: dict[str, str | float] = {"label": "original"}
    if kind == "audio" and not empty:
        metadata["audio_duration_seconds"] = 7.5
    return Cell.objects.create(
        dataset=row.dataset,
        row=row,
        column=column,
        value=None if empty else OLD[kind],
        value_infos=json.dumps({"caption": "original"}),
        column_metadata=metadata,
        status=CellStatus.PASS.value if empty else CellStatus.RUNNING.value,
    )


def _state(cell):
    cell.refresh_from_db()
    cell.column.refresh_from_db()
    return (
        cell.value,
        cell.status,
        cell.value_infos,
        cell.column_metadata,
        cell.updated_at,
        cell.column.status,
        cell.column.updated_at,
    )


def _edit(client, cell, value):
    return client.post(
        f"/model-hub/develops/{cell.dataset_id}/update_cell_value/",
        {
            "row_id": str(cell.row_id),
            "column_id": str(cell.column_id),
            "new_value": value,
        },
        format="json",
    )


@pytest.mark.parametrize("empty", [False, True], ids=["replace", "first-upload"])
@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("image", BROKEN),
        ("images", json.dumps([FIRST, SECOND, BROKEN])),
        ("audio", "https://files.test/missing.wav"),
        ("document", "https://files.test/missing.pdf"),
    ],
)
def test_failed_upload_preserves_cell_and_column(auth_client, row, kind, value, empty):
    cell = _cell(row, kind, empty=empty)
    before = _state(cell)
    uploads = [FIRST, SECOND] if kind == "images" else []
    error = AUDIO_ERROR if kind == "audio" else LINK_ERROR
    with patch.object(
        develop_dataset, UPLOAD[kind], side_effect=[*uploads, ValueError(error)]
    ) as upload:
        response = _edit(auth_client, cell, value)

    assert response.status_code == 400
    assert (
        response.data["message"]
        == {
            "image": "Invalid image value",
            "images": "Invalid images value",
            "audio": AUDIO_ERROR,
            "document": LINK_ERROR,
        }[kind]
    )
    assert [call.args[0] for call in upload.call_args_list] == (
        [FIRST, SECOND, BROKEN] if kind == "images" else [value]
    )
    assert _state(cell) == before
    if empty:
        assert cell.value is None
        assert cell.status == CellStatus.PASS.value


@pytest.mark.parametrize(
    ("kind", "value", "results", "expected"),
    [
        ("image", "https://files.test/new.png", [SECOND], SECOND),
        ("images", [SECOND, FIRST], [SECOND, FIRST], json.dumps([SECOND, FIRST])),
        ("audio", "https://files.test/new.wav", [("stored.wav", 2.5)], "stored.wav"),
        ("document", "https://files.test/new.pdf", ["stored.pdf"], "stored.pdf"),
    ],
)
def test_successful_replacement(auth_client, row, kind, value, results, expected):
    cell = _cell(row, kind)
    with patch.object(develop_dataset, UPLOAD[kind], side_effect=results):
        response = _edit(auth_client, cell, value)

    assert response.status_code == 200
    cell.refresh_from_db()
    assert cell.value == expected
    assert cell.status == CellStatus.PASS.value
    if kind == "audio":
        assert cell.column_metadata == {
            "label": "original",
            "audio_duration_seconds": 2.5,
        }
        assert json.loads(cell.value_infos)["audio_url"] == expected
    if kind == "document":
        assert json.loads(cell.value_infos)["document_url"] == expected


@pytest.mark.parametrize(
    ("kind", "value"),
    [("image", {"path": "missing.png"}), ("document", "missing/folder/report.pdf")],
)
def test_failed_conversion_is_not_a_clear(auth_client, row, kind, value):
    cell = _cell(row, kind)
    before = _state(cell)
    with patch.object(develop_dataset, UPLOAD[kind]) as upload:
        response = _edit(auth_client, cell, value)

    assert response.status_code == 400
    upload.assert_not_called()
    assert _state(cell) == before


def test_invalid_duration_after_upload_preserves_audio(auth_client, row):
    cell = _cell(row, "audio")
    before = _state(cell)
    with patch.object(
        develop_dataset, "upload_audio_to_s3_duration", return_value=("new.wav", "bad")
    ):
        response = _edit(auth_client, cell, "https://files.test/new.wav")

    assert response.status_code == 400
    assert _state(cell) == before


@pytest.mark.parametrize("kind", list(UPLOAD))
def test_explicit_clear_still_succeeds(auth_client, row, kind):
    cell = _cell(row, kind)
    with patch.object(develop_dataset, UPLOAD[kind]) as upload:
        response = _edit(auth_client, cell, None)

    upload.assert_not_called()
    assert response.status_code == 200
    cell.refresh_from_db()
    assert cell.value is None
    assert cell.status == CellStatus.PASS.value
    assert cell.column_metadata == {"label": "original"}


def test_failed_edit_leaves_other_edits_in_the_batch_alone(auth_client, row):
    # The grid sends a separate request for each cell in a batch.
    image = _cell(row, "image")
    audio = _cell(row, "audio")
    document = _cell(row, "document")
    previous_audio = _state(audio)
    previous_document = _state(document)

    with patch.object(develop_dataset, "upload_image_to_s3", return_value=SECOND):
        assert _edit(auth_client, image, SECOND).status_code == 200
    saved_image = _state(image)
    assert image.value == SECOND

    with patch.object(
        develop_dataset, "upload_audio_to_s3_duration", side_effect=ValueError("Gone")
    ):
        response = _edit(auth_client, audio, "https://files.test/missing.wav")

    assert response.status_code == 400
    assert _state(image) == saved_image
    assert _state(audio) == previous_audio
    assert _state(document) == previous_document

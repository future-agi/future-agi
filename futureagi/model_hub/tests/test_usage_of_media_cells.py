"""Who uploads a cell's media says under which id its bytes are billed.

A task gives each file an id that its second try gives again. The uploads
themselves are replaced: these tests look at the id they get.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from evaluations.tests.activity_usage_support import Ids, in_activity
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = pytest.mark.requires_ee

TYPES = DataTypeChoices


class Uploads:
    """Stands in for the uploads of a module and notes the ids they get."""

    def __init__(self):
        self.ids: list[str | None] = []

    def file(self, *args, usage_event_id=None, **kwargs):
        self.ids.append(usage_event_id)
        return f"https://storage.test/{len(self.ids)}"

    def audio(self, *args, **kwargs):
        return self.file(*args, **kwargs), 1.25

    def in_place_of(self, module):
        return patch.multiple(
            module,
            upload_image_to_s3=self.file,
            upload_document_to_s3=self.file,
            upload_audio_to_s3_duration=self.audio,
        )

    def by_run(self, work) -> tuple[Ids, int]:
        """The ids by how ``work`` ran, and how many files it uploads."""
        runs = []
        for how in (
            {},
            {"attempt": 2},
            {"activity_id": "activity-2"},
            {"run": "run-2"},
            None,
        ):
            self.ids.clear()
            work() if how is None else in_activity(work, **how)
            runs.append(set(self.ids))
            files = len(self.ids)
        return Ids(*runs), files


@pytest.fixture
def uploads():
    return Uploads()


@pytest.fixture
def media(db, organization, workspace):
    """Two rows with an image, a sound, a document and a cell of two images."""
    dataset = Dataset.objects.create(
        name="Media", organization=organization, workspace=workspace
    )
    rows = [Row.objects.create(dataset=dataset, order=order) for order in range(2)]
    values = {
        TYPES.IMAGE: "https://files.test/image.png",
        TYPES.AUDIO: "https://files.test/sound.wav",
        TYPES.DOCUMENT: "https://files.test/document.pdf",
        TYPES.IMAGES: '["https://files.test/1.png", "https://files.test/2.png"]',
    }
    cells = {}
    for data_type, value in values.items():
        column = Column.objects.create(
            name=data_type.value,
            data_type=data_type.value,
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            dataset=dataset,
        )
        cells[data_type] = [
            Cell.objects.create(
                dataset=dataset,
                column=column,
                row=row,
                value=value,
                status=CellStatus.RUNNING.value,
            )
            for row in rows
        ]
    return SimpleNamespace(dataset=dataset, rows=rows, cells=cells, values=values)


def _assert_an_id_per_file(ids: Ids, files: int, expected: int):
    assert files == expected
    assert ids.first_try == ids.second_try
    every = ids.first_try | ids.scheduled_once_more | ids.new_run
    assert None not in every and len(every) == 3 * expected
    assert ids.outside == {None}


def test_the_media_of_an_imported_file(media, uploads):
    from model_hub.views.datasets.create import file_upload

    cells = [cell for of_type in media.cells.values() for cell in of_type]

    def work():
        for cell in cells:  # a second try finds them as the first one did
            Cell.objects.filter(id=cell.id).update(
                value=cell.value, status=CellStatus.RUNNING.value
            )
        file_upload.process_media_batch._original_func(
            str(media.dataset.id), [str(cell.id) for cell in cells]
        )

    with (
        uploads.in_place_of(file_upload),
        patch.object(file_upload, "close_old_connections"),
    ):
        ids, files = uploads.by_run(work)
    # An image, a sound, a document and two images for each of the two rows.
    _assert_an_id_per_file(ids, files, 10)


def test_an_import_from_hugging_face(uploads):
    from model_hub.views.utils import hugginface as hf

    dataset = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())
    columns = [
        SimpleNamespace(id=uuid.uuid4(), name=t.value, data_type=t.value)
        for t in (TYPES.TEXT, TYPES.IMAGE, TYPES.AUDIO, TYPES.DOCUMENT)
    ]
    found = MagicMock()
    found.__iter__.side_effect = lambda: iter(columns)
    rows = {index: str(uuid.uuid4()) for index in range(3)}
    items = [{column.name: f"{column.name} {i}" for column in columns} for i in rows]

    def work():
        hf.process_huggingface_dataset(
            dataset_id=dataset.id,
            huggingface_dataset_name="org/demo",
            huggingface_dataset_config="default",
            huggingface_dataset_split="train",
            organization_id=dataset.organization_id,
            num_rows=3,
            column_order=[column.id for column in columns],
            rows=rows,
        )

    with (
        uploads.in_place_of(hf),
        patch.object(hf, "load_hf_dataset_with_retries", return_value=items),
        patch.object(hf, "close_old_connections"),
        patch.object(hf, "_stored_huggingface_cells", return_value={}),
        patch.object(hf, "_cells_stored_as_errors", return_value=[]),
        patch.object(
            hf, "_coerce_huggingface_document_for_upload", return_value=("x", "x.pdf")
        ),
        patch.object(hf.Dataset.objects, "get", return_value=dataset),
        patch.object(hf.Column.objects, "filter", return_value=found),
        patch.object(hf.Cell.objects, "bulk_create"),
    ):
        ids, files = uploads.by_run(work)
    _assert_an_id_per_file(ids, files, 9)


def test_a_column_that_becomes_audio(media, uploads):
    from model_hub.views import develop_dataset as views

    (first, *_), text = media.cells[TYPES.AUDIO], TYPES.TEXT.value

    def work():
        Column.objects.filter(id=first.column_id).update(data_type=text)
        Cell.objects.filter(column_id=first.column_id).update(value=first.value)
        views.perform_conversion._original_func(str(first.column_id), TYPES.AUDIO.value)

    with uploads.in_place_of(views), patch.object(views, "validate_file_url"):
        ids, files = uploads.by_run(work)
    _assert_an_id_per_file(ids, files, 2)


def test_a_new_row_says_nothing_about_its_upload(media, uploads):
    """A client can send the request again by itself, so its upload is billed as
    before: nobody knows that it is the same one."""
    from model_hub.views import develop_dataset as views

    column = media.cells[TYPES.AUDIO][0].column
    row = {"cells": [{"column_name": column.name, "value": "data:audio/wav;base64,AA"}]}
    with uploads.in_place_of(views):
        views.AddDataRowsView._prepare_row_cells(
            media.dataset, str(media.dataset.id), [column], row
        )
    assert uploads.ids == [None]

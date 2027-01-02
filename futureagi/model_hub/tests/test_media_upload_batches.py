"""Media upload coordinator batching while batch workers update cells."""

from unittest.mock import patch

import pytest

from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.datasets.create import file_upload

pytestmark = pytest.mark.django_db(transaction=True)


def test_every_running_cell_is_dispatched_when_workers_finish_early(
    organization, workspace, user
):
    dataset = Dataset.objects.create(
        name="Media Batch Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="GenerativeLLM",
    )
    column = Column.objects.create(
        name="image",
        data_type=DataTypeChoices.IMAGE.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    rows = Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(100)])
    cells = Cell.objects.bulk_create(
        [
            Cell(
                dataset=dataset,
                column=column,
                row=row,
                value="https://example.com/image.png",
                status=CellStatus.RUNNING.value,
            )
            for row in rows
        ]
    )
    dispatched = []

    def finish_batch_immediately(dataset_id, cell_ids):
        dispatched.extend(str(cell_id) for cell_id in cell_ids)
        Cell.objects.filter(id__in=cell_ids).update(status=CellStatus.PASS.value)

    with patch.object(
        file_upload.process_media_batch, "delay", side_effect=finish_batch_immediately
    ):
        file_upload.process_media_uploads.run_sync(str(dataset.id))

    assert sorted(dispatched) == sorted(str(cell.id) for cell in cells)

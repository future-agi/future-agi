"""Every row a span export writes gets a number of its own, also where its
chunks are written side by side or rows were removed since."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from model_hub.models.develop_dataset import Column, Dataset, Row
from tracer.tasks.dataset import _write_span_rows_and_cells
from tracer.tests.test_dataset_topic_columns import _Reader, _span


def _dataset(project):
    dataset = Dataset.no_workspace_objects.create(
        name="Cases",
        organization=project.organization,
        workspace=project.workspace,
    )
    column = Column.no_workspace_objects.create(
        dataset=dataset, name="model", data_type="text", source="OTHERS"
    )
    mapping = [
        {"column_id": str(column.id), "column_name": "model", "span_field": "model"}
    ]
    return dataset, mapping


def _write(project, dataset, mapping, count, **options):
    reader = _Reader([_span() for _ in range(count)])
    with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
        _write_span_rows_and_cells(
            list(reader.spans),
            dataset.id,
            mapping,
            project_id=str(project.id),
            org_id=str(project.organization_id),
            **options,
        )


def _numbers(dataset):
    rows = Row.no_workspace_objects.filter(dataset=dataset, deleted=False)
    return sorted(rows.values_list("order", flat=True))


@pytest.mark.django_db
def test_chunks_written_side_by_side_share_no_number(observe_project):
    dataset, mapping = _dataset(observe_project)

    # The second chunk is written after the first read its spans and before it
    # wrote its rows, as two workers do.
    _write(
        observe_project,
        dataset,
        mapping,
        3,
        before_write=lambda: _write(observe_project, dataset, mapping, 2),
    )

    assert _numbers(dataset) == [0, 1, 2, 3, 4]


@pytest.mark.django_db
def test_rows_added_after_one_was_removed_share_no_number(observe_project):
    dataset, mapping = _dataset(observe_project)
    _write(observe_project, dataset, mapping, 3)
    Row.no_workspace_objects.filter(dataset=dataset, order=0).update(deleted=True)

    _write(observe_project, dataset, mapping, 2)

    assert _numbers(dataset) == [1, 2, 3, 4]

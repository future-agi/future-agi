"""Tests that copied scenario rows preserve metadata and source-row provenance."""

from __future__ import annotations

import uuid

import pytest

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.temporal.simulate.activities import _copy_rows_and_cells


@pytest.mark.django_db
def test_copy_rows_and_cells_preserves_metadata_and_records_source_row_provenance(
    user, workspace
):
    source_dataset = Dataset.no_workspace_objects.create(
        name="Source Dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    target_dataset = Dataset.no_workspace_objects.create(
        name="Copy of Source Dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    src_col = Column.objects.create(
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=source_dataset,
    )
    dst_col = Column.objects.create(
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=target_dataset,
    )

    row_with_meta = Row.objects.create(
        dataset=source_dataset,
        order=0,
        metadata={"trace_id": "trace-abc", "session_id": "sess-123"},
    )
    row_without_meta = Row.objects.create(
        dataset=source_dataset,
        order=1,
        metadata=None,
    )
    Cell.objects.create(
        id=uuid.uuid4(),
        row=row_with_meta,
        column=src_col,
        dataset=source_dataset,
        value="hello",
    )
    Cell.objects.create(
        id=uuid.uuid4(),
        row=row_without_meta,
        column=src_col,
        dataset=source_dataset,
        value="world",
    )

    new_row_ids = _copy_rows_and_cells(
        source_dataset,
        target_dataset,
        {str(src_col.id): str(dst_col.id)},
    )

    assert len(new_row_ids) == 2
    copied_rows = list(
        Row.objects.filter(dataset=target_dataset, deleted=False).order_by("order")
    )
    assert len(copied_rows) == 2

    assert copied_rows[0].metadata == {
        "trace_id": "trace-abc",
        "session_id": "sess-123",
        "source_dataset_id": str(source_dataset.id),
        "source_row_id": str(row_with_meta.id),
    }
    assert copied_rows[1].metadata == {
        "source_dataset_id": str(source_dataset.id),
        "source_row_id": str(row_without_meta.id),
    }

    # Source row metadata must not be mutated in place.
    row_with_meta.refresh_from_db()
    assert row_with_meta.metadata == {
        "trace_id": "trace-abc",
        "session_id": "sess-123",
    }

    copied_values = list(
        Cell.objects.filter(dataset=target_dataset, deleted=False)
        .order_by("row__order")
        .values_list("value", flat=True)
    )
    assert copied_values == ["hello", "world"]

"""Unit tests for hoisted ORM lookups and bulk_create in HuggingFace dataset import."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from model_hub.views.utils import hugginface as hf


def test_process_huggingface_dataset_hoists_lookups_and_bulk_creates_cells() -> None:
    dataset_id = uuid.uuid4()
    org_id = uuid.uuid4()
    col_a = SimpleNamespace(
        id=uuid.uuid4(),
        name="prompt",
        data_type=hf.DataTypeChoices.TEXT.value,
    )
    col_b = SimpleNamespace(
        id=uuid.uuid4(),
        name="answer",
        data_type=hf.DataTypeChoices.TEXT.value,
    )
    dataset = SimpleNamespace(id=dataset_id, organization_id=org_id)
    column_order = [col_a.id, col_b.id]
    rows = {i: uuid.uuid4() for i in range(4)}
    raw_items = [{" prompt ": f" q{i} ", "answer ": f" a{i} "} for i in range(5)]

    col_qs = MagicMock()
    col_qs.__iter__.return_value = iter([col_a, col_b])
    col_qs.update = MagicMock()

    with (
        patch.object(hf, "load_hf_dataset_with_retries", return_value=raw_items),
        patch.object(hf.Dataset.objects, "get", return_value=dataset) as ds_get,
        patch.object(hf.Column.objects, "filter", return_value=col_qs) as col_filter,
        patch.object(hf.Column.objects, "get") as col_get,
        patch.object(hf.Cell.objects, "create") as cell_create,
        patch.object(hf.Cell.objects, "bulk_create") as cell_bulk_create,
    ):
        hf.process_huggingface_dataset(
            dataset_id=dataset_id,
            huggingface_dataset_name="org/demo",
            huggingface_dataset_config="default",
            huggingface_dataset_split="train",
            organization_id=org_id,
            num_rows=4,
            column_order=column_order,
            rows=rows,
        )

    assert ds_get.call_count == 1
    assert col_get.call_count == 0
    assert col_filter.call_count == 2
    assert cell_create.call_count == 0
    assert cell_bulk_create.call_count == 1
    created_cells = cell_bulk_create.call_args.args[0]
    assert len(created_cells) == 8
    assert (
        cell_bulk_create.call_args.kwargs.get("batch_size")
        == hf.HUGGINGFACE_CELL_BULK_BATCH_SIZE
    )
    values = {(c.column_id, c.value) for c in created_cells}
    assert (col_a.id, "q0") in values
    assert (col_b.id, "a3") in values
    assert (col_a.id, "q4") not in values


def test_process_huggingface_dataset_error_fallback_bulk_creates_error_cells() -> None:
    dataset_id = uuid.uuid4()
    org_id = uuid.uuid4()
    col_a = SimpleNamespace(
        id=uuid.uuid4(),
        name="prompt",
        data_type=hf.DataTypeChoices.TEXT.value,
    )
    column_order = [col_a.id]
    rows = {"0": uuid.uuid4(), "1": uuid.uuid4()}

    col_qs = MagicMock()
    col_qs.__iter__.return_value = iter([col_a])
    col_qs.update = MagicMock()

    with (
        patch.object(
            hf,
            "load_hf_dataset_with_retries",
            side_effect=RuntimeError("hub timeout"),
        ),
        patch.object(hf.Column.objects, "filter", return_value=col_qs) as col_filter,
        patch.object(hf.Cell.objects, "create") as cell_create,
        patch.object(hf.Cell.objects, "bulk_create") as cell_bulk_create,
    ):
        hf.process_huggingface_dataset(
            dataset_id=dataset_id,
            huggingface_dataset_name="org/demo",
            huggingface_dataset_config="default",
            huggingface_dataset_split="train",
            organization_id=org_id,
            num_rows=2,
            column_order=column_order,
            rows=rows,
        )

    assert cell_create.call_count == 0
    assert cell_bulk_create.call_count == 1
    error_cells = cell_bulk_create.call_args.args[0]
    assert len(error_cells) == 2
    assert all(c.status == hf.CellStatus.ERROR.value for c in error_cells)
    assert col_filter.call_count == 2


def test_process_huggingface_dataset_flushes_in_bounded_row_chunks() -> None:
    dataset_id = uuid.uuid4()
    org_id = uuid.uuid4()
    dataset = SimpleNamespace(id=dataset_id, organization_id=org_id)
    col_a = SimpleNamespace(
        id=uuid.uuid4(),
        name="prompt",
        data_type=hf.DataTypeChoices.TEXT.value,
    )
    col_b = SimpleNamespace(
        id=uuid.uuid4(),
        name="answer",
        data_type=hf.DataTypeChoices.TEXT.value,
    )
    column_order = [col_a.id, col_b.id]
    rows = {str(i): uuid.uuid4() for i in range(5)}
    raw_items = [{"prompt": f"q{i}", "answer": f"a{i}"} for i in range(5)]

    col_qs = MagicMock()
    col_qs.__iter__.return_value = iter([col_a, col_b])
    col_qs.update = MagicMock()

    chunk_sizes: list[int] = []

    def _record_bulk_create(cells, *, batch_size=None):
        chunk_sizes.append(len(cells))
        return cells

    with (
        patch.object(hf, "HUGGINGFACE_ROW_CHUNK_SIZE", 2),
        patch.object(hf, "load_hf_dataset_with_retries", return_value=raw_items),
        patch.object(hf, "close_old_connections") as close_conns,
        patch.object(hf.Dataset.objects, "get", return_value=dataset),
        patch.object(hf.Column.objects, "filter", return_value=col_qs),
        patch.object(hf.Cell.objects, "bulk_create", side_effect=_record_bulk_create),
    ):
        hf.process_huggingface_dataset(
            dataset_id=dataset_id,
            huggingface_dataset_name="org/demo",
            huggingface_dataset_config="default",
            huggingface_dataset_split="train",
            organization_id=org_id,
            num_rows=5,
            column_order=column_order,
            rows=rows,
        )

    assert chunk_sizes == [4, 4, 2]
    assert close_conns.call_count >= 10


def test_process_huggingface_dataset_single_bad_cell_survives_chunk_fallback() -> None:
    dataset_id = uuid.uuid4()
    org_id = uuid.uuid4()
    dataset = SimpleNamespace(id=dataset_id, organization_id=org_id)
    col_a = SimpleNamespace(
        id=uuid.uuid4(),
        name="prompt",
        data_type=hf.DataTypeChoices.TEXT.value,
    )
    column_order = [col_a.id]
    rows = {str(i): uuid.uuid4() for i in range(3)}
    raw_items = [{"prompt": "good-0"}, {"prompt": "bad-1"}, {"prompt": "good-2"}]

    col_qs = MagicMock()
    col_qs.__iter__.return_value = iter([col_a])
    col_qs.update = MagicMock()

    persisted: list[str] = []

    def _create_one(**kwargs):
        if kwargs["value"] == "bad-1":
            raise ValueError("invalid cell payload")
        persisted.append(kwargs["value"])
        return SimpleNamespace(**kwargs)

    with (
        patch.object(hf, "load_hf_dataset_with_retries", return_value=raw_items),
        patch.object(hf, "close_old_connections"),
        patch.object(hf.Dataset.objects, "get", return_value=dataset),
        patch.object(hf.Column.objects, "filter", return_value=col_qs),
        patch.object(
            hf.Cell.objects,
            "bulk_create",
            side_effect=RuntimeError("chunk constraint failure"),
        ) as cell_bulk_create,
        patch.object(hf.Cell.objects, "create", side_effect=_create_one) as cell_create,
    ):
        hf.process_huggingface_dataset(
            dataset_id=dataset_id,
            huggingface_dataset_name="org/demo",
            huggingface_dataset_config="default",
            huggingface_dataset_split="train",
            organization_id=org_id,
            num_rows=3,
            column_order=column_order,
            rows=rows,
        )

    assert cell_bulk_create.call_count == 1
    assert cell_create.call_count == 3
    assert persisted == ["good-0", "good-2"]


def test_process_huggingface_dataset_mid_stream_error_flushes_pending_and_marks_unreached_rows() -> (
    None
):
    dataset_id = uuid.uuid4()
    org_id = uuid.uuid4()
    dataset = SimpleNamespace(id=dataset_id, organization_id=org_id)
    col_a = SimpleNamespace(
        id=uuid.uuid4(),
        name="prompt",
        data_type=hf.DataTypeChoices.TEXT.value,
    )
    column_order = [col_a.id]
    rows = {str(i): uuid.uuid4() for i in range(5)}

    def _failing_stream():
        yield {"prompt": "row-0"}
        yield {"prompt": "row-1"}
        yield {"prompt": "row-2"}
        raise RuntimeError("mid-stream hub disconnect")

    col_qs = MagicMock()
    col_qs.__iter__.return_value = iter([col_a])
    col_qs.update = MagicMock()

    flushed_batches: list[list[Any]] = []

    def _record_bulk_create(cells, *, batch_size=None):
        flushed_batches.append(list(cells))
        return cells

    with (
        patch.object(hf, "HUGGINGFACE_ROW_CHUNK_SIZE", 2),
        patch.object(
            hf, "load_hf_dataset_with_retries", return_value=_failing_stream()
        ),
        patch.object(hf, "close_old_connections"),
        patch.object(hf.Dataset.objects, "get", return_value=dataset),
        patch.object(hf.Column.objects, "filter", return_value=col_qs),
        patch.object(hf.Cell.objects, "bulk_create", side_effect=_record_bulk_create),
    ):
        hf.process_huggingface_dataset(
            dataset_id=dataset_id,
            huggingface_dataset_name="org/demo",
            huggingface_dataset_config="default",
            huggingface_dataset_split="train",
            organization_id=org_id,
            num_rows=5,
            column_order=column_order,
            rows=rows,
        )

    # Batch 1: rows 0-1; Batch 2: pending row 2 flushed on stream error; Batch 3: ERROR cells for unreached rows 3-4.
    assert [len(batch) for batch in flushed_batches] == [2, 1, 2]
    all_cells = [cell for batch in flushed_batches for cell in batch]
    by_row = {cell.row_id: cell for cell in all_cells}
    assert len(by_row) == 5
    for idx in (0, 1, 2):
        cell = by_row[rows[str(idx)]]
        assert cell.status == hf.CellStatus.PASS.value
        assert cell.value == f"row-{idx}"
    for idx in (3, 4):
        cell = by_row[rows[str(idx)]]
        assert cell.status == hf.CellStatus.ERROR.value
    col_qs.update.assert_called_once_with(status=hf.StatusType.PARTIAL_COMPLETED.value)

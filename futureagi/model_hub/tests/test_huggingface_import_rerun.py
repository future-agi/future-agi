"""An import from Hugging Face that runs again ends with the cells of one run."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.utils import hugginface as hf
from tfc.temporal.background_tasks.activities import (
    process_huggingface_dataset_activity,
)

pytestmark = pytest.mark.django_db

ROWS = 6
PASS, ERROR = CellStatus.PASS.value, CellStatus.ERROR.value


class _Killed(BaseException):
    """The worker is gone: nothing after it runs, no error cell is written."""


def _items(until=ROWS, then=None):
    for i in range(until):
        yield {"prompt": f"q{i}", "answer": f"a{i}"}
    if then is not None:
        raise then


@pytest.fixture
def imported(organization, workspace):
    """A dataset as the import request leaves it: columns and empty rows."""
    dataset = Dataset.objects.create(
        name="Imported", organization=organization, workspace=workspace
    )
    columns = [
        Column.objects.create(
            name=name,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            dataset=dataset,
        )
        for name in ("prompt", "answer")
    ]
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(ROWS)]

    def run(items):
        load = {"side_effect": items} if isinstance(items, Exception) else {}
        with (
            patch.object(hf, "HUGGINGFACE_ROW_CHUNK_SIZE", 2),
            patch.object(hf, "close_old_connections"),
            patch.object(
                hf, "load_hf_dataset_with_retries", **(load or {"return_value": items})
            ),
        ):
            process_huggingface_dataset_activity._original_func(
                str(dataset.id),
                "org/demo",
                "default",
                "train",
                str(organization.id),
                ROWS,
                [str(column.id) for column in columns],
                {str(i): str(row.id) for i, row in enumerate(rows)},
            )

    def cells():
        """Every stored cell as (row order, column name, value, status)."""
        return sorted(
            Cell.objects.filter(dataset=dataset).values_list(
                "row__order", "column__name", "value", "status"
            )
        )

    def column_status():
        return set(
            Column.objects.filter(dataset=dataset).values_list("status", flat=True)
        )

    return SimpleNamespace(
        dataset=dataset,
        columns=columns,
        rows=rows,
        run=run,
        cells=cells,
        column_status=column_status,
    )


ONE_RUN = sorted(
    (i, name, f"{name[0].replace('p', 'q')}{i}", PASS)
    for i in range(ROWS)
    for name in ("prompt", "answer")
)


def test_a_second_run_adds_no_cell(imported):
    imported.run(_items())
    ids = set(Cell.objects.values_list("id", flat=True))
    assert imported.cells() == ONE_RUN

    imported.run(_items())

    assert imported.cells() == ONE_RUN
    assert set(Cell.objects.values_list("id", flat=True)) == ids
    assert imported.column_status() == {StatusType.COMPLETED.value}


@pytest.mark.parametrize("stored_rows", [1, 2, 3, 5])
def test_a_run_after_a_cut_in_the_middle_fills_the_rest(imported, stored_rows):
    with pytest.raises(_Killed):
        imported.run(_items(stored_rows, then=_Killed()))
    # Only whole chunks of two rows were stored.
    assert len(imported.cells()) == stored_rows // 2 * 2 * 2

    imported.run(_items())

    assert imported.cells() == ONE_RUN
    assert imported.column_status() == {StatusType.COMPLETED.value}


def test_failed_runs_leave_one_error_cell_each_and_a_good_run_replaces_them(imported):
    for _ in range(2):
        imported.run(RuntimeError("hub down"))
        assert [cell[2:] for cell in imported.cells()] == [("", ERROR)] * 2 * ROWS
        assert imported.column_status() == {StatusType.FAILED.value}

    imported.run(_items())

    assert imported.cells() == ONE_RUN
    assert not any(
        json.loads(infos)
        for infos in Cell.objects.values_list("value_infos", flat=True)
    )
    assert imported.column_status() == {StatusType.COMPLETED.value}


def test_a_broken_stream_is_completed_by_the_next_run(imported):
    imported.run(_items(3, then=RuntimeError("stream reset")))
    assert [cell[3] for cell in imported.cells()] == [PASS] * 6 + [ERROR] * 6
    assert imported.column_status() == {StatusType.PARTIAL_COMPLETED.value}

    imported.run(_items(1, then=RuntimeError("stream reset")))
    assert [cell[3] for cell in imported.cells()] == [PASS] * 6 + [ERROR] * 6
    assert imported.column_status() == {StatusType.PARTIAL_COMPLETED.value}

    imported.run(_items())
    assert imported.cells() == ONE_RUN
    assert imported.column_status() == {StatusType.COMPLETED.value}


@pytest.mark.parametrize(
    "second", [RuntimeError("hub down"), (3, RuntimeError("stream reset"))]
)
def test_a_failed_second_run_keeps_what_the_first_one_stored(imported, second):
    imported.run(_items())

    imported.run(_items(*second) if isinstance(second, tuple) else second)

    assert imported.cells() == ONE_RUN
    assert imported.column_status() == {StatusType.COMPLETED.value}


def test_a_cell_changed_between_two_runs_is_not_written_over(imported):
    imported.run(_items())
    cell = Cell.objects.get(row=imported.rows[0], column=imported.columns[0])
    Cell.objects.filter(id=cell.id).update(value="edited")
    Cell.objects.get(row=imported.rows[1], column=imported.columns[0]).delete()

    imported.run(_items())

    assert Cell.objects.get(id=cell.id).value == "edited"
    assert Cell.objects.filter(dataset=imported.dataset).count() == 2 * ROWS - 1


def test_cells_stored_under_another_id_count_as_stored(imported):
    """An import that began before a cell had a fixed id is not doubled."""
    for i, row in enumerate(imported.rows[:2]):
        Cell.objects.create(
            id=uuid.uuid4(),
            dataset=imported.dataset,
            row=row,
            column=imported.columns[0],
            value=f"q{i}" if i else "",
            status=PASS if i else ERROR,
        )

    imported.run(_items())

    assert imported.cells() == ONE_RUN


def test_a_cell_another_run_stores_meanwhile_is_not_doubled(imported):
    """Two runs at once: neither saw the other's cells before it wrote."""
    imported.run(_items())
    with patch.object(hf, "_stored_huggingface_cells", return_value={}):
        imported.run(_items())
    assert imported.cells() == ONE_RUN


@pytest.mark.parametrize("fails_before_row", [1, 3])
def test_a_run_that_fails_meanwhile_leaves_no_error_cell(imported, fails_before_row):
    """The failing run stores error cells for rows the good one is reading."""

    def items():
        for i, item in enumerate(_items()):
            if i == fails_before_row:
                imported.run(RuntimeError("hub down"))
            yield item

    imported.run(items())

    assert imported.cells() == ONE_RUN
    assert imported.column_status() == {StatusType.COMPLETED.value}


def test_only_the_failed_file_is_uploaded_again(imported):
    Column.objects.filter(id=imported.columns[0].id).update(
        data_type=DataTypeChoices.IMAGE.value
    )
    uploaded = []

    def upload(value, *args, **kwargs):
        uploaded.append(value)
        if value == "q4" and uploaded.count("q4") == 1:
            raise ValueError("not an image")
        return f"https://storage.test/{value}"

    with patch.object(hf, "upload_image_to_s3", side_effect=upload):
        imported.run(_items())
        assert [cell[0] for cell in imported.cells() if cell[3] == ERROR] == [4]
        imported.run(_items())

    assert sorted(uploaded) == ["q0", "q1", "q2", "q3", "q4", "q4", "q5"]
    assert {cell[3] for cell in imported.cells()} == {PASS}
    assert (4, "prompt", "https://storage.test/q4", PASS) in imported.cells()

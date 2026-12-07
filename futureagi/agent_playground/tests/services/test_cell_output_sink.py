"""Tests for CellOutputSink: targets must belong to the run's organization."""

import uuid
from typing import Any

import pytest

from accounts.models import Organization
from agent_playground.models import GraphExecution
from agent_playground.models.choices import GraphExecutionStatus
from agent_playground.services.engine.branching import BRANCH_NOT_TAKEN_REASON
from agent_playground.services.engine.output_sink import OutputSinkContext
from agent_playground.services.engine.output_sinks.cell_sink import CellOutputSink
from model_hub.models.choices import CellStatus
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.temporal.agent_playground.activities import _mark_node_skipped_sync

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _context(
    dataset_id: Any,
    column_id: Any,
    row_id: Any,
    graph_execution_id: uuid.UUID | None = None,
    metadata: dict[str, Any] | None = None,
) -> OutputSinkContext:
    return OutputSinkContext(
        node_id=str(uuid.uuid4()),
        node_name="Node",
        template_name="llm_prompt",
        inputs={},
        outputs={"response": "hi"},
        status="SUCCESS",
        config={
            "dataset_id": str(dataset_id) if dataset_id else None,
            "column_id": str(column_id),
            "row_id": str(row_id),
        },
        metadata=metadata or {},
        graph_execution_id=graph_execution_id,
    )


def _cell_count(column: Column, row: Row) -> int:
    return Cell.all_objects.filter(column_id=column.id, row_id=row.id).count()


@pytest.fixture
def same_org_target(dataset, dataset_columns) -> tuple[Dataset, Column, Row]:
    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    return dataset, dataset_columns[0], row


@pytest.fixture
def other_org_target() -> tuple[Dataset, Column, Row, Cell]:
    other_org = Organization.objects.create(name="Other Org")
    other_dataset = Dataset.no_workspace_objects.create(
        name="Other Dataset",
        organization=other_org,
        source="graph",
        model_type="GenerativeLLM",
    )
    column = Column.no_workspace_objects.create(
        name="output",
        data_type="text",
        dataset=other_dataset,
        source="run_prompt",
    )
    row = Row.no_workspace_objects.create(dataset=other_dataset, order=1)
    cell = Cell.no_workspace_objects.create(
        dataset=other_dataset, column=column, row=row, value="original"
    )
    return other_dataset, column, row, cell


def test_store_writes_cell_for_same_org_target(graph_execution, same_org_target):
    dataset, column, row = same_org_target

    CellOutputSink().store(_context(dataset.id, column.id, row.id, graph_execution.id))

    cell = Cell.no_workspace_objects.get(column=column, row=row, dataset=dataset)
    assert cell.value == "hi"
    assert cell.status == "pass"


def test_store_rejects_dataset_from_other_org(graph_execution, other_org_target):
    other_dataset, column, row, cell = other_org_target
    before = _cell_count(column, row)

    with pytest.raises(ValueError):
        CellOutputSink().store(
            _context(other_dataset.id, column.id, row.id, graph_execution.id)
        )

    assert _cell_count(column, row) == before
    cell.refresh_from_db()
    assert cell.value == "original"


@pytest.mark.parametrize("other_org_field", ["column", "row"])
def test_store_rejects_column_or_row_from_other_org(
    graph_execution, same_org_target, other_org_target, other_org_field
):
    dataset, column, row = same_org_target
    _, other_column, other_row, _ = other_org_target
    if other_org_field == "column":
        column = other_column
    else:
        row = other_row
    before = _cell_count(column, row)

    with pytest.raises(ValueError):
        CellOutputSink().store(
            _context(dataset.id, column.id, row.id, graph_execution.id)
        )

    assert _cell_count(column, row) == before


def test_store_rejects_null_dataset_id(graph_execution, same_org_target):
    _, column, row = same_org_target

    with pytest.raises(ValueError):
        CellOutputSink().store(_context(None, column.id, row.id, graph_execution.id))

    assert not Cell.all_objects.filter(
        column=column, row=row, dataset__isnull=True
    ).exists()


def test_store_rejects_without_graph_execution_id(graph_execution, same_org_target):
    dataset, column, row = same_org_target
    # The run id is read from the typed context field, not from metadata.
    metadata = {"graph_execution_id": str(graph_execution.id)}

    with pytest.raises(ValueError):
        CellOutputSink().store(_context(dataset.id, column.id, row.id, None, metadata))

    assert _cell_count(column, row) == 0


def test_store_rejects_when_run_graph_has_no_org(
    active_template_graph_version, same_org_target
):
    dataset, column, row = same_org_target
    template_execution = GraphExecution.no_workspace_objects.create(
        graph_version=active_template_graph_version,
        status=GraphExecutionStatus.RUNNING,
    )

    with pytest.raises(ValueError):
        CellOutputSink().store(
            _context(dataset.id, column.id, row.id, template_execution.id)
        )

    assert _cell_count(column, row) == 0


# The activity closes old DB connections, so it needs a real transaction.
@pytest.mark.django_db(transaction=True)
def test_branch_skip_completes_running_cell(
    graph_execution, node_in_active_version, same_org_target
):
    dataset, column, row = same_org_target
    Cell.no_workspace_objects.create(
        dataset=dataset,
        column=column,
        row=row,
        value="",
        status=CellStatus.RUNNING.value,
    )

    _mark_node_skipped_sync(
        str(graph_execution.id),
        str(node_in_active_version.id),
        BRANCH_NOT_TAKEN_REASON,
        output_sink_configs=[
            {
                "name": "cell",
                "config": {
                    "dataset_id": str(dataset.id),
                    "column_id": str(column.id),
                    "row_id": str(row.id),
                },
            }
        ],
    )

    cell = Cell.no_workspace_objects.get(column=column, row=row, dataset=dataset)
    assert cell.status == CellStatus.ERROR.value
    assert cell.value == BRANCH_NOT_TAKEN_REASON
    assert BRANCH_NOT_TAKEN_REASON in cell.value_infos

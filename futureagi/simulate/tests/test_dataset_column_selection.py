import uuid
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status

from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import AgentDefinition, Scenarios
from simulate.models.simulator_agent import SimulatorAgent
from simulate.serializers.requests.scenarios import ScenarioCreateRequestSerializer
from tfc.temporal.simulate.activities import (
    _copy_rows_and_cells,
    _copy_source_dataset,
)


@pytest.fixture
def dataset_with_columns(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        id=uuid.uuid4(),
        name="Source Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    col_a = Column.objects.create(
        id=uuid.uuid4(),
        name="customer_query",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    col_b = Column.objects.create(
        id=uuid.uuid4(),
        name="expected_intent",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    col_eval = Column.objects.create(
        id=uuid.uuid4(),
        name="eval_score",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        dataset=dataset,
    )
    dataset.column_order = [str(col_a.id), str(col_b.id), str(col_eval.id)]
    dataset.column_config = {
        str(col_a.id): {"name": "customer_query"},
        str(col_b.id): {"name": "expected_intent"},
        str(col_eval.id): {"name": "eval_score"},
    }
    dataset.save()

    rows = []
    for idx in range(10):
        row = Row.objects.create(
            id=uuid.uuid4(),
            dataset=dataset,
            order=idx,
            deleted=False,
        )
        rows.append(row)
        Cell.objects.create(
            id=uuid.uuid4(),
            row=row,
            column=col_a,
            value=f"query-{idx}",
            dataset=dataset,
        )
        Cell.objects.create(
            id=uuid.uuid4(),
            row=row,
            column=col_b,
            value=f"intent-{idx}",
            dataset=dataset,
        )
        Cell.objects.create(
            id=uuid.uuid4(),
            row=row,
            column=col_eval,
            value="0.9",
            dataset=dataset,
        )

    return dataset, col_a, col_b, col_eval


@pytest.mark.django_db
class TestDatasetColumnSelection:
    def test_copy_source_dataset_imports_only_selected_columns(
        self, organization, workspace, user, dataset_with_columns
    ):
        source_dataset, col_a, col_b, _col_eval = dataset_with_columns
        agent_def = AgentDefinition.objects.create(
            agent_name="Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+1",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        sim_agent = SimulatorAgent.objects.create(
            name="Sim",
            prompt="Prompt",
            organization=organization,
            workspace=workspace,
        )
        scenario = Scenarios.objects.create(
            name="Selected Columns Scenario",
            source="src",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            source_type="agent_definition",
            organization=organization,
            workspace=workspace,
            simulator_agent=sim_agent,
            agent_definition=agent_def,
        )

        new_dataset, column_id_mapping, new_columns, existing_names = (
            _copy_source_dataset(
                source_dataset,
                scenario,
                user,
                "chat",
                selected_column_ids=[str(col_a.id)],
            )
        )
        Column.objects.bulk_create(new_columns)
        _copy_rows_and_cells(source_dataset, new_dataset, column_id_mapping)

        assert existing_names == {"customer_query"}
        assert list(column_id_mapping.keys()) == [str(col_a.id)]
        copied_col_names = list(
            Column.objects.filter(dataset=new_dataset, deleted=False).values_list(
                "name", flat=True
            )
        )
        assert copied_col_names == ["customer_query"]
        copied_cells = Cell.objects.filter(dataset=new_dataset, deleted=False)
        assert copied_cells.count() == 10
        assert all(c.value.startswith("query-") for c in copied_cells)
        assert str(col_b.id) not in column_id_mapping

    def test_copy_source_dataset_defaults_to_all_eligible_columns(
        self, organization, workspace, user, dataset_with_columns
    ):
        source_dataset, col_a, col_b, col_eval = dataset_with_columns
        agent_def = AgentDefinition.objects.create(
            agent_name="Agent All",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+1",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        sim_agent = SimulatorAgent.objects.create(
            name="Sim All",
            prompt="Prompt",
            organization=organization,
            workspace=workspace,
        )
        scenario = Scenarios.objects.create(
            name="All Columns Scenario",
            source="src",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            source_type="agent_definition",
            organization=organization,
            workspace=workspace,
            simulator_agent=sim_agent,
            agent_definition=agent_def,
        )

        _new_dataset, column_id_mapping, _new_columns, existing_names = (
            _copy_source_dataset(source_dataset, scenario, user, "chat")
        )

        assert existing_names == {"customer_query", "expected_intent"}
        assert set(column_id_mapping.keys()) == {str(col_a.id), str(col_b.id)}
        assert str(col_eval.id) not in column_id_mapping

    def test_serializer_validates_selected_column_ids(
        self, organization, workspace, user, dataset_with_columns
    ):
        source_dataset, col_a, _col_b, col_eval = dataset_with_columns
        agent_def = AgentDefinition.objects.create(
            agent_name="Agent Val",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+1",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )

        class _Req:
            pass

        req = _Req()
        req.user = user
        req.organization = organization
        req.workspace = workspace

        base_payload = {
            "name": "Scenario",
            "kind": "dataset",
            "dataset_id": str(source_dataset.id),
            "agent_definition_id": str(agent_def.id),
        }

        # Valid subset
        ok_ser = ScenarioCreateRequestSerializer(
            data={**base_payload, "selected_column_ids": [str(col_a.id)]},
            context={"request": req},
        )
        assert ok_ser.is_valid(), ok_ser.errors
        assert ok_ser.validated_data["selected_column_ids"] == [str(col_a.id)]

        # Explicit empty list rejected
        empty_ser = ScenarioCreateRequestSerializer(
            data={**base_payload, "selected_column_ids": []},
            context={"request": req},
        )
        assert not empty_ser.is_valid()
        assert "selected_column_ids" in empty_ser.errors

        # Foreign/unknown or excluded evaluation column rejected
        bad_ser = ScenarioCreateRequestSerializer(
            data={**base_payload, "selected_column_ids": [str(col_eval.id)]},
            context={"request": req},
        )
        assert not bad_ser.is_valid()
        assert "selected_column_ids" in bad_ser.errors

        unknown_ser = ScenarioCreateRequestSerializer(
            data={**base_payload, "selected_column_ids": [str(uuid.uuid4())]},
            context={"request": req},
        )
        assert not unknown_ser.is_valid()
        assert "selected_column_ids" in unknown_ser.errors

    @patch("simulate.views.scenarios.start_create_dataset_scenario_workflow_sync")
    def test_create_scenario_endpoint_forwards_selected_column_ids(
        self,
        mock_workflow,
        signed_in_client,
        organization,
        workspace,
        dataset_with_columns,
    ):
        source_dataset, col_a, _col_b, _col_eval = dataset_with_columns
        agent_def = AgentDefinition.objects.create(
            agent_name="Agent Endpoint",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+1",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        payload = {
            "name": "Filtered Dataset Scenario",
            "description": "Import only selected column",
            "dataset_id": str(source_dataset.id),
            "selected_column_ids": [str(col_a.id)],
            "kind": "dataset",
            "agent_definition_id": str(agent_def.id),
        }

        response = signed_in_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        mock_workflow.assert_called_once()
        call_kwargs = mock_workflow.call_args.kwargs
        assert call_kwargs["validated_data"]["selected_column_ids"] == [str(col_a.id)]

    def test_untouched_default_create_copies_run_prompt_column(
        self, organization, workspace, user, dataset_with_columns
    ):
        source_dataset, col_a, col_b, col_eval = dataset_with_columns
        col_prompt = Column.objects.create(
            id=uuid.uuid4(),
            name="prompt_output",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
            dataset=source_dataset,
        )
        for row in Row.objects.filter(dataset=source_dataset, deleted=False):
            Cell.objects.create(
                id=uuid.uuid4(),
                row=row,
                column=col_prompt,
                value=f"prompt-{row.order}",
                dataset=source_dataset,
            )

        agent_def = AgentDefinition.objects.create(
            agent_name="Agent Default RunPrompt",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+1",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        sim_agent = SimulatorAgent.objects.create(
            name="Sim Default RunPrompt",
            prompt="Prompt",
            organization=organization,
            workspace=workspace,
        )
        scenario = Scenarios.objects.create(
            name="Untouched Default Scenario",
            source="src",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            source_type="agent_definition",
            organization=organization,
            workspace=workspace,
            simulator_agent=sim_agent,
            agent_definition=agent_def,
        )

        # Untouched default omits selected_column_ids -> copies OTHERS + run_prompt
        new_dataset, column_id_mapping, new_columns, existing_names = (
            _copy_source_dataset(
                source_dataset,
                scenario,
                user,
                "chat",
                selected_column_ids=None,
            )
        )
        Column.objects.bulk_create(new_columns)
        _copy_rows_and_cells(source_dataset, new_dataset, column_id_mapping)

        assert existing_names == {"customer_query", "expected_intent", "prompt_output"}
        assert str(col_prompt.id) in column_id_mapping
        assert str(col_a.id) in column_id_mapping
        assert str(col_b.id) in column_id_mapping
        assert str(col_eval.id) not in column_id_mapping

    def _copy_first_column(self, dataset_with_columns):
        source, col_a, _col_b, _col_eval = dataset_with_columns
        copy = Dataset.no_workspace_objects.create(
            name="Scenario copy",
            organization=source.organization,
            workspace=source.workspace,
            user=source.user,
        )
        column = Column.objects.create(
            name=col_a.name,
            data_type=col_a.data_type,
            source=col_a.source,
            dataset=copy,
        )
        ids = _copy_rows_and_cells(source, copy, {str(col_a.id): str(column.id)})
        cells = {cell.row_id: cell for cell in Cell.objects.filter(dataset=copy)}
        assert Row.objects.filter(dataset=copy).count() == len(ids) == len(cells)
        return [cells[row_id] for row_id in ids]

    def test_copy_leaves_archived_rows_out_and_keeps_a_failed_cell_failed(
        self, dataset_with_columns
    ):
        source, col_a, _col_b, _col_eval = dataset_with_columns
        rows = list(Row.objects.filter(dataset=source).order_by("order"))
        Row.objects.filter(id=rows[0].id).update(metadata={"status": "archived"})
        cells = Cell.objects.filter(dataset=source, column=col_a)
        cells.filter(row=rows[1]).update(
            value="RateLimitError", status=CellStatus.ERROR.value
        )
        # Nothing finishes a running cell in the copy.
        cells.filter(row=rows[2]).update(status=CellStatus.RUNNING.value)

        copied = self._copy_first_column(dataset_with_columns)

        assert [(cell.value, cell.status) for cell in copied] == [
            ("RateLimitError", CellStatus.ERROR.value),
            *((f"query-{n}", CellStatus.PASS.value) for n in range(2, 10)),
        ]

    def test_copy_reads_a_large_dataset_once_and_in_batches(self, dataset_with_columns):
        source, col_a, _col_b, _col_eval = dataset_with_columns
        # Rows of an import may share an order.
        rows = Row.objects.bulk_create(
            [Row(dataset=source, order=10) for _ in range(1000)]
        )
        Cell.objects.bulk_create(
            [
                Cell(dataset=source, row=row, column=col_a, value=str(row.id))
                for row in rows
            ]
        )

        with CaptureQueriesContext(connection) as queries:
            copied = self._copy_first_column(dataset_with_columns)

        assert [cell.value for cell in copied] == [
            *(f"query-{n}" for n in range(10)),
            *(str(row_id) for row_id in sorted(row.id for row in rows)),
        ]
        sql = [query["sql"] for query in queries]
        # The SQL log writes an id without its dashes.
        assert len([text for text in sql if source.id.hex in text]) == 1
        assert not [text for text in sql if "OFFSET" in text]
        # Not a query for each cell.
        assert len(sql) < 60

    def test_get_column_detail_for_scenario_returns_all_eligible_with_source(
        self, signed_in_client, dataset_with_columns
    ):
        source_dataset, col_a, col_b, col_eval = dataset_with_columns
        col_prompt = Column.objects.create(
            id=uuid.uuid4(),
            name="prompt_output",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
            dataset=source_dataset,
        )
        col_eval_reason = Column.objects.create(
            id=uuid.uuid4(),
            name="eval_reason",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            dataset=source_dataset,
        )

        url = reverse(
            "get-dataset-column-details",
            kwargs={"dataset_id": source_dataset.id},
        )
        response = signed_in_client.get(f"{url}?for_scenario=true")
        assert response.status_code == status.HTTP_200_OK

        columns = response.data["result"]["columns"]
        by_id = {col["id"]: col for col in columns}
        assert str(col_a.id) in by_id
        assert str(col_b.id) in by_id
        assert str(col_prompt.id) in by_id
        assert by_id[str(col_prompt.id)]["source"] == SourceChoices.RUN_PROMPT.value
        assert by_id[str(col_a.id)]["source"] == SourceChoices.OTHERS.value
        assert str(col_eval.id) not in by_id
        assert str(col_eval_reason.id) not in by_id

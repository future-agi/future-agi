"""
API tests for Scenarios endpoints in the simulate app.

Tests cover:
- ScenariosListView: GET /simulate/scenarios/
- CreateScenarioView: POST /simulate/scenarios/create/
- ScenarioDetailView: GET /simulate/scenarios/<uuid>/
- EditScenarioView: PUT /simulate/scenarios/<uuid>/edit/
- DeleteScenarioView: DELETE /simulate/scenarios/<uuid>/delete/
- EditScenarioPromptsView: PUT /simulate/scenarios/<uuid>/prompts/
- AddScenarioRowsView: POST /simulate/scenarios/<uuid>/add-rows/
- AddScenarioColumnsView: POST /simulate/scenarios/<uuid>/add-columns/
"""

import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import AgentDefinition, Scenarios
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario
from simulate.models.scenario_graph import ScenarioGraph
from simulate.models.simulator_agent import SimulatorAgent

# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def allow_ee_feature_checks():
    """Scenario API tests exercise validation/workflow behavior, not plan gates."""
    with patch("tfc.ee_gating.check_ee_feature", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _allow_ee_feature_checks_for_scenario_api(allow_ee_feature_checks):
    yield


def _register_environment_scenario(scenario, organization, workspace):
    """Point a live RL environment registration at the scenario."""
    job = HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        request_digest="sha256:" + "0" * 64,
        schema_version="1",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )
    HostedHarnessScenario.objects.create(
        job=job, scenario_key="env-scenario", scenario=scenario
    )
    return job


@pytest.fixture
def agent_definition(db, organization, workspace):
    """Create a test agent definition."""
    return AgentDefinition.objects.create(
        agent_name="Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Test agent for simulation",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    """Create a test simulator agent."""
    return SimulatorAgent.objects.create(
        name="Test Simulator Agent",
        prompt="You are a test simulator agent.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def dataset(db, organization, user, workspace):
    """Create a test dataset (no rows). Use ``dataset_min_rows`` when the test
    exercises the scenario-create Import Dataset path (which enforces a row
    floor)."""
    return Dataset.no_workspace_objects.create(
        name="Test Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )


@pytest.fixture
def dataset_min_rows(db, dataset):
    """Dataset seeded with the scenario-create minimum number of rows
    (``no_of_rows.min_value``) for tests that exercise the Import Dataset path.
    """
    Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(10)])
    return dataset


@pytest.fixture
def dataset_with_rows(db, dataset):
    """Create a dataset with columns and rows."""
    # Create columns
    col1 = Column.objects.create(
        dataset=dataset,
        name="input",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    col2 = Column.objects.create(
        dataset=dataset,
        name="output",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )

    # Update dataset column order
    dataset.column_order = [str(col1.id), str(col2.id)]
    dataset.save()

    # Create rows
    row1 = Row.objects.create(dataset=dataset, order=0)
    row2 = Row.objects.create(dataset=dataset, order=1)

    # Create cells
    Cell.objects.create(dataset=dataset, column=col1, row=row1, value="input1")
    Cell.objects.create(dataset=dataset, column=col2, row=row1, value="output1")
    Cell.objects.create(dataset=dataset, column=col1, row=row2, value="input2")
    Cell.objects.create(dataset=dataset, column=col2, row=row2, value="output2")

    return dataset


@pytest.fixture
def scenario(db, organization, workspace, agent_definition, simulator_agent, dataset):
    """Create a test scenario."""
    return Scenarios.objects.create(
        name="Test Scenario",
        description="A test scenario for API testing",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def scenario_without_dataset(
    db, organization, workspace, agent_definition, simulator_agent
):
    """Create a test scenario without a dataset."""
    return Scenarios.objects.create(
        name="Test Scenario No Dataset",
        description="A test scenario without dataset",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def outbound_voice_agent_definition(db, organization, workspace):
    """Create a test agent definition for outbound voice."""
    return AgentDefinition.objects.create(
        agent_name="Outbound Voice Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567891",
        inbound=False,
        description="Outbound voice agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def text_agent_definition(db, organization, workspace):
    """Create a test agent definition for text/chat."""
    return AgentDefinition.objects.create(
        agent_name="Text Chat Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567892",
        inbound=False,
        description="Text chat agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def prompt_template(db, organization, workspace):
    """Create a test prompt template."""
    return PromptTemplate.objects.create(
        name="Test Prompt Template",
        description="A test prompt template",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def prompt_version(db, prompt_template):
    """Create a test prompt version."""
    return PromptVersion.objects.create(
        original_template=prompt_template,
        template_version="v1",
        is_default=True,
        commit_message="Initial version",
    )


@pytest.fixture
def scenario_outbound_voice(
    db,
    organization,
    workspace,
    outbound_voice_agent_definition,
    simulator_agent,
    dataset,
):
    """Create a scenario with outbound voice agent."""
    return Scenarios.objects.create(
        name="Outbound Voice Scenario",
        description="A scenario with outbound voice agent",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=outbound_voice_agent_definition,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def scenario_text_chat(
    db, organization, workspace, text_agent_definition, simulator_agent, dataset
):
    """Create a scenario with text/chat agent."""
    return Scenarios.objects.create(
        name="Text Chat Scenario",
        description="A scenario with text chat agent",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=text_agent_definition,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def scenario_prompt(
    db, organization, workspace, prompt_template, prompt_version, dataset
):
    """Create a prompt-based scenario (no agent_definition)."""
    return Scenarios.objects.create(
        name="Prompt Scenario",
        description="A prompt-based scenario",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        source_type=Scenarios.SourceTypes.PROMPT,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        prompt_template=prompt_template,
        prompt_version=prompt_version,
        status=StatusType.COMPLETED.value,
    )


def assert_unknown_field_error(response, field_name):
    """Assert the shared management API envelope rejects an undeclared field."""
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    data = response.json()
    assert data["status"] is False
    assert data["details"][field_name] == ["Unknown field."]


# ============================================================================
# ScenariosListView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestScenariosListView:
    """Tests for GET /simulate/scenarios/"""

    def test_list_scenarios_success(self, auth_client, scenario):
        """Test listing scenarios returns paginated results."""
        response = auth_client.get("/simulate/scenarios/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "results" in data
        assert "count" in data
        assert data["count"] >= 1
        assert any(s["id"] == str(scenario.id) for s in data["results"])

    def test_list_scenarios_unauthenticated(self, api_client):
        """Test listing scenarios without authentication returns 401/403."""
        response = api_client.get("/simulate/scenarios/")

        # API may return 401 or 403 depending on auth mechanism
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_list_scenarios_with_search(self, auth_client, scenario):
        """Test listing scenarios with search filter."""
        response = auth_client.get("/simulate/scenarios/", {"search": "Test Scenario"})

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] >= 1
        assert any(s["name"] == "Test Scenario" for s in data["results"])

    def test_list_scenarios_with_search_no_results(self, auth_client, scenario):
        """Test listing scenarios with search that returns no results."""
        response = auth_client.get(
            "/simulate/scenarios/", {"search": "NonExistentScenario12345"}
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 0
        assert len(data["results"]) == 0

    def test_list_scenarios_rejects_unknown_query_param(self, auth_client, scenario):
        """Runtime query validation should reject undeclared scenario filters."""
        response = auth_client.get("/simulate/scenarios/", {"legacyFilter": "voice"})

        assert_unknown_field_error(response, "legacyFilter")

    def test_list_scenarios_rejects_invalid_agent_definition_id(
        self, auth_client, scenario
    ):
        """Invalid UUID filters should return a typed 400 instead of falling through."""
        response = auth_client.get(
            "/simulate/scenarios/", {"agent_definition_id": "not-a-uuid"}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "agent_definition_id" in response.json()["details"]

    def test_list_scenarios_excludes_deleted(self, auth_client, scenario):
        """Test that deleted scenarios are not returned."""
        # Mark scenario as deleted
        scenario.deleted = True
        scenario.save()

        response = auth_client.get("/simulate/scenarios/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert not any(s["id"] == str(scenario.id) for s in data["results"])

    def test_list_scenarios_filter_by_agent_definition(
        self, auth_client, scenario, agent_definition
    ):
        """Test listing scenarios filtered by agent_definition_id."""
        response = auth_client.get(
            "/simulate/scenarios/",
            {"agent_definition_id": str(agent_definition.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] >= 1

    @pytest.mark.django_db
    def test_list_filters_agent_types_before_pagination(
        self, auth_client, scenario, scenario_text_chat, scenario_prompt
    ):
        text, prompt = scenario_text_chat, scenario_prompt
        older = min((text, prompt), key=lambda item: item.created_at)
        for params, expected, count in [
            ({}, [scenario, text, prompt], 3),
            ({"agent_type": "voice"}, [scenario], 1),
            ({"agent_type": "text"}, [text, prompt], 2),
            ({"agent_type": "text", "limit": 1, "page": 2}, [older], 2),
            ({"agent_type": "text", "search": "chat"}, [text], 1),
        ]:
            response = auth_client.get("/simulate/scenarios/", params)
            assert response.status_code == status.HTTP_200_OK, response.content
            body = response.json()
            assert body["count"] == count
            assert {row["id"] for row in body["results"]} == {
                str(item.id) for item in expected
            }

    def test_list_scenarios_agent_type_inbound_voice(self, auth_client, scenario):
        """Test that inbound voice agent scenario returns agent_type 'inbound'."""
        response = auth_client.get("/simulate/scenarios/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = next(s for s in data["results"] if s["id"] == str(scenario.id))
        assert result["agent_type"] == "inbound"

    def test_list_scenarios_agent_type_outbound_voice(
        self, auth_client, scenario_outbound_voice
    ):
        """Test that outbound voice agent scenario returns agent_type 'outbound'."""
        response = auth_client.get("/simulate/scenarios/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = next(
            s for s in data["results"] if s["id"] == str(scenario_outbound_voice.id)
        )
        assert result["agent_type"] == "outbound"

    def test_list_scenarios_agent_type_chat(self, auth_client, scenario_text_chat):
        """Test that text agent scenario returns agent_type 'chat'."""
        response = auth_client.get("/simulate/scenarios/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = next(
            s for s in data["results"] if s["id"] == str(scenario_text_chat.id)
        )
        assert result["agent_type"] == "chat"

    def test_list_scenarios_agent_type_prompt(self, auth_client, scenario_prompt):
        """Test that prompt-based scenario returns agent_type 'prompt'."""
        response = auth_client.get("/simulate/scenarios/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = next(s for s in data["results"] if s["id"] == str(scenario_prompt.id))
        assert result["agent_type"] == "prompt"

    def test_list_scenarios_pagination(
        self,
        auth_client,
        organization,
        workspace,
        agent_definition,
        simulator_agent,
        dataset,
    ):
        """Test that pagination works correctly."""
        # Create multiple scenarios
        for i in range(15):
            Scenarios.objects.create(
                name=f"Scenario {i}",
                description=f"Description {i}",
                source="Test source",
                scenario_type=Scenarios.ScenarioTypes.DATASET,
                organization=organization,
                workspace=workspace,
                agent_definition=agent_definition,
                simulator_agent=simulator_agent,
                status=StatusType.COMPLETED.value,
            )

        response = auth_client.get("/simulate/scenarios/", {"limit": 10})

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["results"]) == 10
        assert data["count"] >= 15


# ============================================================================
# ScenarioDetailView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestScenarioDetailView:
    """Tests for GET /simulate/scenarios/<uuid>/"""

    def test_get_scenario_detail_success(self, auth_client, scenario):
        """Test getting scenario details."""
        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["id"] == str(scenario.id)
        assert data["name"] == scenario.name
        assert data["description"] == scenario.description
        assert data["scenario_type"] == scenario.scenario_type
        assert "graph" in data
        assert "prompts" in data
        assert "dataset_rows" in data

    def test_get_scenario_detail_dataset_column_config_shape_and_null(
        self, auth_client, scenario, user
    ):
        # 1. Test null branch when scenario has no dataset
        scenario.dataset = None
        scenario.save()
        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")
        assert response.status_code == 200
        assert response.json()["dataset_column_config"] is None

        # 2. Test response shape when dataset exists
        dataset = Dataset.no_workspace_objects.create(
            name="test",
            organization=scenario.organization,
            workspace=scenario.workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        col1 = Column.objects.create(
            name="Age",
            data_type="integer",
            dataset=dataset,
            source=SourceChoices.OTHERS.value,
        )
        dataset.column_order = [str(col1.id)]
        dataset.save()
        scenario.dataset = dataset
        scenario.save()

        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")
        assert response.status_code == 200
        config = response.json()["dataset_column_config"]
        assert isinstance(config, dict)
        assert str(col1.id) in config
        assert config[str(col1.id)] == {"name": "Age", "type": "integer"}

    @pytest.mark.parametrize("scenario_status", ["Failed", "Processing"])
    def test_opening_a_failed_scenario_ends_what_an_earlier_version_left_loading(
        self, auth_client, scenario, user, scenario_status
    ):
        """Generation used to leave its columns and cells running when it failed."""
        dataset = Dataset.no_workspace_objects.create(
            name="Copy of hand-big",
            organization=scenario.organization,
            workspace=scenario.workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        row, added_row = Row.objects.bulk_create(
            Row(dataset=dataset, order=order) for order in range(2)
        )

        def column(name, source=SourceChoices.OTHERS.value):
            return Column.objects.create(
                name=name,
                data_type="text",
                dataset=dataset,
                source=source,
                status=StatusType.RUNNING.value,
            )

        def running(column, row, value):
            return Cell.objects.create(
                dataset=dataset,
                column=column,
                row=row,
                value=value,
                status=CellStatus.RUNNING.value,
            )

        # Generation writes "", a row added later starts as None.
        left, being_filled = column("persona"), column("situation")
        prompt = column("summary", SourceChoices.RUN_PROMPT.value)
        left_cells = [running(left, row, ""), running(being_filled, row, "")]
        live_cells = [running(being_filled, added_row, None), running(prompt, row, "")]
        scenario.dataset = dataset
        scenario.status = scenario_status
        scenario.save()

        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")

        assert response.status_code == 200, response.content
        failed = scenario_status == StatusType.FAILED.value
        for cell in left_cells:
            cell.refresh_from_db()
            assert cell.status == ("error" if failed else "running")
        for cell in live_cells:
            cell.refresh_from_db()
            assert cell.status == "running"
        for one, expected in (
            (left, "Failed" if failed else "Running"),
            (being_filled, "Running"),
            (prompt, "Running"),
        ):
            one.refresh_from_db()
            assert one.status == expected

    def test_get_scenario_detail_dataset_column_ordering(
        self, auth_client, scenario, user
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="test",
            organization=scenario.organization,
            workspace=scenario.workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        col1 = Column.objects.create(
            name="Col1",
            data_type="text",
            dataset=dataset,
            source=SourceChoices.OTHERS.value,
        )
        col2 = Column.objects.create(
            name="Col2",
            data_type="text",
            dataset=dataset,
            source=SourceChoices.OTHERS.value,
        )

        # Declare in reverse order of creation
        dataset.column_order = [str(col2.id), str(col1.id)]
        dataset.save()
        scenario.dataset = dataset
        scenario.save()

        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")
        assert response.status_code == 200
        config = response.json()["dataset_column_config"]

        # dicts preserve insertion order in Python 3.7+
        keys = list(config.keys())
        assert keys == [str(col2.id), str(col1.id)]

    def test_get_scenario_detail_dataset_column_isolation(
        self, auth_client, scenario, user
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="test",
            organization=scenario.organization,
            workspace=scenario.workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        col1 = Column.objects.create(
            name="Valid",
            data_type="text",
            dataset=dataset,
            source=SourceChoices.OTHERS.value,
        )

        # Create a foreign column in another dataset
        other_dataset = Dataset.no_workspace_objects.create(
            name="other",
            organization=scenario.organization,
            workspace=scenario.workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        col_foreign = Column.objects.create(
            name="Foreign",
            data_type="text",
            dataset=other_dataset,
            source=SourceChoices.OTHERS.value,
        )

        # Pollute column_order with foreign column ID
        dataset.column_order = [str(col1.id), str(col_foreign.id)]
        dataset.save()
        scenario.dataset = dataset
        scenario.save()

        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")
        assert response.status_code == 200
        config = response.json()["dataset_column_config"]

        # Should only contain col1, foreign column should be isolated out
        assert str(col1.id) in config
        assert str(col_foreign.id) not in config

    def test_get_scenario_detail_unauthenticated(self, api_client, scenario):
        """Test getting scenario without authentication returns 401/403."""
        response = api_client.get(f"/simulate/scenarios/{scenario.id}/")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_get_scenario_detail_not_found(self, auth_client):
        """Test getting non-existent scenario returns 404."""
        fake_id = uuid.uuid4()
        response = auth_client.get(f"/simulate/scenarios/{fake_id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_scenario_detail_deleted_returns_404(self, auth_client, scenario):
        """Test that deleted scenario returns 404."""
        scenario.deleted = True
        scenario.save()

        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_scenario_detail_other_organization(self, auth_client, scenario, db):
        """Test that user cannot access scenario from other organization."""
        from accounts.models.organization import Organization

        other_org = Organization.objects.create(name="Other Org")
        scenario.organization = other_org
        scenario.save()

        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_scenario_detail_with_dataset_rows(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test scenario detail includes dataset row count."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        response = auth_client.get(f"/simulate/scenarios/{scenario.id}/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["dataset_rows"] == 2


# ============================================================================
# CreateScenarioView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestCreateScenarioView:
    """Tests for POST /simulate/scenarios/create/"""

    @patch("simulate.views.scenarios.start_create_dataset_scenario_workflow_sync")
    def test_create_scenario_dataset_success(
        self, mock_workflow, auth_client, agent_definition, dataset_min_rows
    ):
        """Test creating a dataset scenario successfully."""
        payload = {
            "name": "New Dataset Scenario",
            "description": "A new scenario from dataset",
            "dataset_id": str(dataset_min_rows.id),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        data = response.json()
        assert data["status"] == "processing"
        assert "scenario" in data
        assert data["scenario"]["name"] == "New Dataset Scenario"
        mock_workflow.assert_called_once()

        # An archived row is not copied, so it does not count for the minimum.
        Row.objects.filter(dataset=dataset_min_rows, order=0).update(
            metadata={"status": "archived"}
        )
        response = auth_client.post(
            "/simulate/scenarios/create/", {**payload, "name": "Next"}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "found 9" in str(response.json())
        mock_workflow.assert_called_once()

    @patch("simulate.views.scenarios.start_create_script_scenario_workflow_sync")
    def test_create_scenario_script_success(
        self, mock_workflow, auth_client, agent_definition
    ):
        """Test creating a script scenario successfully."""
        payload = {
            "name": "New Script Scenario",
            "description": "A new scenario from script",
            "kind": "script",
            "script_url": "https://example.com/script.txt",
            "agent_definition_id": str(agent_definition.id),
            "no_of_rows": 10,
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        data = response.json()
        assert data["status"] == "processing"
        mock_workflow.assert_called_once()

    @patch("simulate.views.scenarios.start_create_graph_scenario_workflow_sync")
    def test_create_scenario_graph_success(
        self, mock_workflow, auth_client, agent_definition
    ):
        """Test creating a graph scenario with generate_graph=True."""
        payload = {
            "name": "New Graph Scenario",
            "description": "A new scenario from graph",
            "kind": "graph",
            "generate_graph": True,
            "agent_definition_id": str(agent_definition.id),
            "no_of_rows": 15,
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        data = response.json()
        assert data["status"] == "processing"
        mock_workflow.assert_called_once()

    @patch("simulate.views.scenarios.start_create_graph_scenario_workflow_sync")
    def test_create_scenario_graph_with_data(
        self, mock_workflow, auth_client, agent_definition
    ):
        """Test creating a graph scenario with provided graph data."""
        payload = {
            "name": "New Graph Scenario",
            "kind": "graph",
            "graph": {"nodes": [], "edges": []},
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        mock_workflow.assert_called_once()

    def test_create_scenario_unauthenticated(
        self, api_client, agent_definition, dataset
    ):
        """Test creating scenario without authentication returns 401/403."""
        payload = {
            "name": "New Scenario",
            "dataset_id": str(dataset.id),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
        }

        response = api_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_create_scenario_missing_name(self, auth_client, agent_definition, dataset):
        """Test creating scenario without name returns 400."""
        payload = {
            "dataset_id": str(dataset.id),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_scenario_empty_name(self, auth_client, agent_definition, dataset):
        """Test creating scenario with empty name returns 400."""
        payload = {
            "name": "   ",
            "dataset_id": str(dataset.id),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_scenario_invalid_kind(self, auth_client, agent_definition):
        """Test creating scenario with invalid kind returns 400."""
        payload = {
            "name": "New Scenario",
            "kind": "invalid_kind",
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_scenario_dataset_missing_dataset_id(
        self, auth_client, agent_definition
    ):
        """Test creating dataset scenario without dataset_id returns 400."""
        payload = {
            "name": "New Scenario",
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_scenario_missing_agent_definition_id(self, auth_client, dataset):
        """Agent-definition source scenarios must fail validation before temp row creation."""
        payload = {
            "name": "New Scenario",
            "dataset_id": str(dataset.id),
            "kind": "dataset",
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "agent_definition_id" in response.json()["details"]

    def test_create_scenario_other_workspace_agent_definition_returns_400(
        self, auth_client, organization, dataset, user
    ):
        """Scenario creation must not resolve agent definitions outside the active workspace."""
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        other_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Other Workspace Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Not visible from the active workspace",
            organization=organization,
            workspace=other_workspace,
            languages=["en"],
        )
        payload = {
            "name": "Cross Workspace Scenario",
            "dataset_id": str(dataset.id),
            "kind": "dataset",
            "agent_definition_id": str(other_agent.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "agent_definition_id" in response.json()["details"]

    def test_create_scenario_script_missing_script_url(
        self, auth_client, agent_definition
    ):
        """Test creating script scenario without script_url returns 400."""
        payload = {
            "name": "New Scenario",
            "kind": "script",
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_scenario_graph_missing_requirements(
        self, auth_client, agent_definition
    ):
        """Test creating graph scenario without generate_graph or graph data returns 400."""
        payload = {
            "name": "New Scenario",
            "kind": "graph",
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_scenario_nonexistent_dataset(self, auth_client, agent_definition):
        """Test creating scenario with non-existent dataset returns 400."""
        payload = {
            "name": "New Scenario",
            "dataset_id": str(uuid.uuid4()),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("simulate.views.scenarios.start_create_dataset_scenario_workflow_sync")
    def test_create_scenario_with_custom_columns(
        self, mock_workflow, auth_client, agent_definition, dataset_min_rows
    ):
        """Test creating scenario with custom columns."""
        payload = {
            "name": "New Scenario with Custom Cols",
            "dataset_id": str(dataset_min_rows.id),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
            "custom_columns": [
                {
                    "name": "custom_col1",
                    "data_type": "text",
                    "description": "A custom column",
                }
            ],
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED

    def test_create_scenario_custom_columns_invalid_data_type(
        self, auth_client, agent_definition, dataset
    ):
        """Test creating scenario with invalid custom column data type returns 400."""
        payload = {
            "name": "New Scenario",
            "dataset_id": str(dataset.id),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
            "custom_columns": [
                {
                    "name": "custom_col1",
                    "data_type": "invalid_type",
                    "description": "A custom column",
                }
            ],
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_scenario_custom_columns_missing_description(
        self, auth_client, agent_definition, dataset
    ):
        """Test creating scenario with custom column missing description returns 400."""
        payload = {
            "name": "New Scenario",
            "dataset_id": str(dataset.id),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
            "custom_columns": [
                {
                    "name": "custom_col1",
                    "data_type": "text",
                }
            ],
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_scenario_duplicate_custom_column_names(
        self, auth_client, agent_definition, dataset
    ):
        """Test creating script/graph scenario with duplicate custom column names returns 400."""
        payload = {
            "name": "New Scenario",
            "kind": "script",
            "script_url": "https://example.com/script.txt",
            "agent_definition_id": str(agent_definition.id),
            "custom_columns": [
                {"name": "col1", "data_type": "text", "description": "First column"},
                {
                    "name": "col1",
                    "data_type": "text",
                    "description": "Duplicate column",
                },
            ],
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("simulate.views.scenarios.start_create_dataset_scenario_workflow_sync")
    def test_create_scenario_rejects_unknown_body_field(
        self, mock_workflow, auth_client, agent_definition, dataset
    ):
        """Runtime body validation should reject undeclared create fields."""
        payload = {
            "name": "New Dataset Scenario",
            "description": "A new scenario from dataset",
            "dataset_id": str(dataset.id),
            "kind": "dataset",
            "agent_definition_id": str(agent_definition.id),
            "legacy_extra": "ignore me",
        }

        response = auth_client.post(
            "/simulate/scenarios/create/", payload, format="json"
        )

        assert_unknown_field_error(response, "legacy_extra")
        mock_workflow.assert_not_called()


# ============================================================================
# EditScenarioView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestEditScenarioView:
    """Tests for PUT /simulate/scenarios/<uuid>/edit/"""

    def test_edit_scenario_name_success(self, auth_client, scenario):
        """Test editing scenario name."""
        payload = {"name": "Updated Scenario Name"}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["scenario"]["name"] == "Updated Scenario Name"

        # Verify in database
        scenario.refresh_from_db()
        assert scenario.name == "Updated Scenario Name"

    def test_edit_scenario_description_success(self, auth_client, scenario):
        """Test editing scenario description."""
        payload = {"description": "Updated description"}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        scenario.refresh_from_db()
        assert scenario.description == "Updated description"

    def test_edit_scenario_description_to_blank(self, auth_client, scenario):
        """Blank descriptions are valid updates and should not be ignored."""
        scenario.description = "Description to clear"
        scenario.save()
        payload = {"description": ""}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        scenario.refresh_from_db()
        assert scenario.description == ""

    def test_edit_scenario_prompt_to_blank(self, auth_client, scenario):
        """Blank prompts are valid edit payloads when the scenario has a simulator agent."""
        scenario.simulator_agent.prompt = "Prompt to clear"
        scenario.simulator_agent.save()
        payload = {"prompt": ""}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        scenario.simulator_agent.refresh_from_db()
        assert scenario.simulator_agent.prompt == ""

    def test_edit_scenario_graph_success(self, auth_client, scenario):
        """Graph edits should create/update ScenarioGraph without invalid model fields."""
        payload = {"graph": {"nodes": [], "edges": []}}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        graph = ScenarioGraph.objects.get(scenario=scenario, deleted=False)
        assert graph.graph_config["graph_data"] == {"nodes": [], "edges": []}

    def test_edit_scenario_prompt_without_simulator_agent_returns_400(
        self, auth_client, scenario_prompt
    ):
        """Prompt edits should fail closed for scenarios without a simulator agent."""
        payload = {"prompt": "Updated prompt"}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario_prompt.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "associated simulator agent" in response.json()["result"]

    def test_edit_scenario_name_and_description(self, auth_client, scenario):
        """Test editing both name and description."""
        payload = {
            "name": "New Name",
            "description": "New Description",
        }

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        scenario.refresh_from_db()
        assert scenario.name == "New Name"
        assert scenario.description == "New Description"

    def test_edit_scenario_unauthenticated(self, api_client, scenario):
        """Test editing scenario without authentication returns 401/403."""
        payload = {"name": "Updated Name"}

        response = api_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_edit_scenario_not_found(self, auth_client):
        """Test editing non-existent scenario returns 404."""
        fake_id = uuid.uuid4()
        payload = {"name": "Updated Name"}

        response = auth_client.put(
            f"/simulate/scenarios/{fake_id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_edit_scenario_empty_name(self, auth_client, scenario):
        """Test editing scenario with empty name returns 400."""
        payload = {"name": "   "}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_edit_scenario_deleted_returns_404(self, auth_client, scenario):
        """Test editing deleted scenario returns 404."""
        scenario.deleted = True
        scenario.save()

        payload = {"name": "Updated Name"}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_edit_scenario_other_organization(self, auth_client, scenario, db):
        """Test that user cannot edit scenario from other organization."""
        from accounts.models.organization import Organization

        other_org = Organization.objects.create(name="Other Org")
        scenario.organization = other_org
        scenario.save()

        payload = {"name": "Updated Name"}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_edit_scenario_rejects_unknown_body_field(self, auth_client, scenario):
        """Runtime body validation should reject undeclared edit fields."""
        payload = {"name": "Updated Name", "legacy_extra": "ignore me"}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/", payload, format="json"
        )

        assert_unknown_field_error(response, "legacy_extra")


# ============================================================================
# DeleteScenarioView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestDeleteScenarioView:
    """Tests for DELETE /simulate/scenarios/<uuid>/delete/"""

    def test_delete_scenario_success(self, auth_client, scenario):
        """Test soft deleting a scenario."""
        response = auth_client.delete(f"/simulate/scenarios/{scenario.id}/delete/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["message"] == "Scenario deleted successfully"

        # Verify soft delete in database
        scenario.refresh_from_db()
        assert scenario.deleted is True
        assert scenario.deleted_at is not None

    def test_delete_scenario_soft_deletes_graphs(self, auth_client, scenario):
        """Deleting a scenario should also hide its active graph rows."""
        graph = ScenarioGraph.objects.create(
            scenario=scenario,
            name="Scenario Graph",
            description="Graph to delete with scenario",
            organization=scenario.organization,
            graph_config={"graph_data": {"nodes": []}},
        )

        response = auth_client.delete(f"/simulate/scenarios/{scenario.id}/delete/")

        assert response.status_code == status.HTTP_200_OK
        graph.refresh_from_db()
        assert graph.deleted is True
        assert graph.deleted_at is not None

    def test_delete_scenario_unauthenticated(self, api_client, scenario):
        """Test deleting scenario without authentication returns 401/403."""
        response = api_client.delete(f"/simulate/scenarios/{scenario.id}/delete/")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_delete_scenario_not_found(self, auth_client):
        """Test deleting non-existent scenario returns 404."""
        fake_id = uuid.uuid4()

        response = auth_client.delete(f"/simulate/scenarios/{fake_id}/delete/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_scenario_already_deleted(self, auth_client, scenario):
        """Test deleting already deleted scenario returns 404."""
        scenario.deleted = True
        scenario.save()

        response = auth_client.delete(f"/simulate/scenarios/{scenario.id}/delete/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_scenario_other_organization(self, auth_client, scenario, db):
        """Test that user cannot delete scenario from other organization."""
        from accounts.models.organization import Organization

        other_org = Organization.objects.create(name="Other Org")
        scenario.organization = other_org
        scenario.save()

        response = auth_client.delete(f"/simulate/scenarios/{scenario.id}/delete/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_environment_owned_scenario_refused(
        self, auth_client, scenario, organization, workspace
    ):
        """A scenario a live environment registration points at is kept."""
        _register_environment_scenario(scenario, organization, workspace)

        response = auth_client.delete(f"/simulate/scenarios/{scenario.id}/delete/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        scenario.refresh_from_db()
        assert scenario.deleted is False

    def test_delete_scenario_of_deleted_environment_allowed(
        self, auth_client, scenario, organization, workspace
    ):
        """Leftover scenarios of a deleted environment can still be deleted."""
        job = _register_environment_scenario(scenario, organization, workspace)
        job.deleted = True
        job.save()

        response = auth_client.delete(f"/simulate/scenarios/{scenario.id}/delete/")

        assert response.status_code == status.HTTP_200_OK
        scenario.refresh_from_db()
        assert scenario.deleted is True


@pytest.mark.integration
@pytest.mark.api
class TestEnvironmentOwnedScenarioEdit:
    """Tests for PUT /simulate/scenarios/<uuid>/edit/ on environment scenarios"""

    def test_edit_environment_owned_scenario_refused(
        self, auth_client, scenario, organization, workspace
    ):
        original_name = scenario.name
        _register_environment_scenario(scenario, organization, workspace)

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/edit/",
            {"name": "Renamed"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        scenario.refresh_from_db()
        assert scenario.name == original_name


# ============================================================================
# EditScenarioPromptsView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestEditScenarioPromptsView:
    """Tests for PUT /simulate/scenarios/<uuid>/prompts/"""

    def test_edit_prompts_success(self, auth_client, scenario):
        """Test editing scenario prompts."""
        payload = {"prompts": "You are an updated test agent prompt."}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/prompts/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["prompts"] == "You are an updated test agent prompt."

    def test_edit_prompts_unauthenticated(self, api_client, scenario):
        """Test editing prompts without authentication returns 401/403."""
        payload = {"prompts": "Updated prompt"}

        response = api_client.put(
            f"/simulate/scenarios/{scenario.id}/prompts/", payload, format="json"
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_edit_prompts_not_found(self, auth_client):
        """Test editing prompts for non-existent scenario returns 404."""
        fake_id = uuid.uuid4()
        payload = {"prompts": "Updated prompt"}

        response = auth_client.put(
            f"/simulate/scenarios/{fake_id}/prompts/", payload, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_edit_prompts_missing_field(self, auth_client, scenario):
        """Test editing prompts without prompts field returns 400."""
        payload = {}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/prompts/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_edit_prompts_without_simulator_agent_returns_400(
        self, auth_client, scenario_prompt
    ):
        """Prompt route should not 500 when a scenario has no simulator agent."""
        payload = {"prompts": "Updated prompt"}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario_prompt.id}/prompts/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "associated simulator agent" in response.json()["result"]

    def test_edit_prompts_rejects_unknown_body_field(self, auth_client, scenario):
        """Runtime body validation should reject undeclared prompt fields."""
        payload = {"prompts": "Updated prompt", "legacy_extra": "ignore me"}

        response = auth_client.put(
            f"/simulate/scenarios/{scenario.id}/prompts/", payload, format="json"
        )

        assert_unknown_field_error(response, "legacy_extra")


# ============================================================================
# AddScenarioRowsView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestAddScenarioRowsView:
    """Tests for POST /simulate/scenarios/<uuid>/add-rows/"""

    @patch("simulate.views.scenarios.start_add_scenario_rows_workflow_sync")
    def test_add_rows_success(
        self, mock_workflow, auth_client, scenario, dataset_with_rows
    ):
        """Test adding rows to a scenario."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {"num_rows": 10, "description": "Additional test rows"}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-rows/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        data = response.json()
        assert data["num_rows"] == 10
        mock_workflow.assert_called_once()

    @patch("simulate.views.scenarios.start_add_scenario_rows_workflow_sync")
    def test_add_rows_after_a_single_row_uses_no_number_twice(
        self, mock_workflow, auth_client, scenario, dataset_with_rows
    ):
        """The only row has the number 0, which is not "no rows"."""
        Row.objects.filter(dataset=dataset_with_rows, order=1).delete()
        scenario.dataset = dataset_with_rows
        scenario.save()

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-rows/",
            {"num_rows": 10},
            format="json",
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        orders = Row.objects.filter(dataset=dataset_with_rows, deleted=False)
        assert sorted(orders.values_list("order", flat=True)) == list(range(11))

    def test_add_rows_unauthenticated(self, api_client, scenario):
        """Test adding rows without authentication returns 401/403."""
        payload = {"num_rows": 10}

        response = api_client.post(
            f"/simulate/scenarios/{scenario.id}/add-rows/", payload, format="json"
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_add_rows_scenario_not_found(self, auth_client):
        """Test adding rows to non-existent scenario returns 404."""
        fake_id = uuid.uuid4()
        payload = {"num_rows": 10}

        response = auth_client.post(
            f"/simulate/scenarios/{fake_id}/add-rows/", payload, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_add_rows_no_dataset(self, auth_client, scenario_without_dataset):
        """Test adding rows to scenario without dataset returns 400."""
        payload = {"num_rows": 10}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario_without_dataset.id}/add-rows/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "does not have an associated dataset" in response.json()["result"]

    def test_add_rows_invalid_num_rows_zero(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test adding 0 rows returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {"num_rows": 0}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-rows/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_rows_invalid_num_rows_exceeds_max(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test adding more than 20000 rows returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {"num_rows": 20001}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-rows/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_rows_missing_num_rows(self, auth_client, scenario, dataset_with_rows):
        """Test adding rows without num_rows field returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-rows/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("simulate.views.scenarios.start_add_scenario_rows_workflow_sync")
    def test_add_rows_rejects_unknown_body_field(
        self, mock_workflow, auth_client, scenario, dataset_with_rows
    ):
        """Runtime body validation should reject undeclared add-row fields."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {
            "num_rows": 10,
            "description": "Additional test rows",
            "legacy_extra": "ignore me",
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-rows/", payload, format="json"
        )

        assert_unknown_field_error(response, "legacy_extra")
        mock_workflow.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestAddScenarioRowsDispatchFailure:
    """The view creates the new rows' cells as running before it starts the workflow.
    If the start fails, nothing else would ever end them."""

    @patch(
        "simulate.views.scenarios.start_add_scenario_rows_workflow_sync",
        side_effect=RuntimeError("temporal down"),
    )
    def test_a_failed_start_ends_the_new_cells_and_restores_the_columns(
        self, mock_workflow, auth_client, scenario, dataset_with_rows
    ):
        scenario.dataset = dataset_with_rows
        scenario.save()
        columns_before = dict(
            Column.objects.filter(dataset=dataset_with_rows).values_list("id", "status")
        )
        old_cells = dict(
            Cell.objects.filter(dataset=dataset_with_rows).values_list("id", "status")
        )

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-rows/",
            {"num_rows": 10, "description": "more"},
            format="json",
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        mock_workflow.assert_called_once()
        new_cells = Cell.objects.filter(dataset=dataset_with_rows).exclude(
            id__in=old_cells
        )
        assert new_cells.count() == 10 * 2
        assert set(new_cells.values_list("status", flat=True)) == {
            CellStatus.ERROR.value
        }
        # The rows that were already there are untouched
        assert (
            dict(Cell.objects.filter(id__in=old_cells).values_list("id", "status"))
            == old_cells
        )
        # The existing columns are not left running for a workflow that never started
        assert (
            dict(
                Column.objects.filter(dataset=dataset_with_rows).values_list(
                    "id", "status"
                )
            )
            == columns_before
        )
        assert StatusType.RUNNING.value not in set(columns_before.values())

    def test_a_cell_the_workflow_already_filled_keeps_its_value(
        self, auth_client, scenario, dataset_with_rows
    ):
        """If the start call fails after the workflow began, a cell it filled stays filled."""
        scenario.dataset = dataset_with_rows
        scenario.save()
        old_cells = set(
            Cell.objects.filter(dataset=dataset_with_rows).values_list("id", flat=True)
        )

        def start_then_fail(**kwargs):
            filled = Cell.objects.filter(row_id__in=kwargs["row_ids"]).first()
            filled.value = "generated"
            filled.status = CellStatus.PASS.value
            filled.save()
            raise RuntimeError("lost the reply")

        with patch(
            "simulate.views.scenarios.start_add_scenario_rows_workflow_sync",
            side_effect=start_then_fail,
        ):
            response = auth_client.post(
                f"/simulate/scenarios/{scenario.id}/add-rows/",
                {"num_rows": 10, "description": "more"},
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        new_cells = Cell.objects.filter(dataset=dataset_with_rows, value="generated")
        assert new_cells.count() == 1
        assert new_cells.get().status == CellStatus.PASS.value
        # The other new cells (10 rows x 2 columns, minus the filled one) ended
        still_open = Cell.objects.filter(dataset=dataset_with_rows).exclude(
            id__in=old_cells | {new_cells.get().id}
        )
        assert still_open.count() == 10 * 2 - 1
        assert set(still_open.values_list("status", flat=True)) == {
            CellStatus.ERROR.value
        }

    def test_a_workflow_that_finished_meanwhile_keeps_the_columns_it_completed(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Another add-rows was running; it finishes while this start is still waiting."""
        scenario.dataset = dataset_with_rows
        scenario.save()
        columns = Column.objects.filter(dataset=dataset_with_rows)
        columns.update(status=StatusType.RUNNING.value)

        def other_workflow_finishes_then_start_fails(**kwargs):
            columns.update(status=StatusType.COMPLETED.value)
            raise RuntimeError("temporal down")

        with patch(
            "simulate.views.scenarios.start_add_scenario_rows_workflow_sync",
            side_effect=other_workflow_finishes_then_start_fails,
        ):
            response = auth_client.post(
                f"/simulate/scenarios/{scenario.id}/add-rows/",
                {"num_rows": 10, "description": "more"},
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert set(columns.values_list("status", flat=True)) == {
            StatusType.COMPLETED.value
        }

    def test_a_column_that_failed_meanwhile_stays_failed(
        self, auth_client, scenario, dataset_with_rows
    ):
        """The columns were Completed; another workflow fails them while this start waits."""
        scenario.dataset = dataset_with_rows
        scenario.save()
        columns = Column.objects.filter(dataset=dataset_with_rows)
        columns.update(status=StatusType.COMPLETED.value)

        def other_workflow_fails_then_start_fails(**kwargs):
            columns.update(status=StatusType.FAILED.value)
            raise RuntimeError("temporal down")

        with patch(
            "simulate.views.scenarios.start_add_scenario_rows_workflow_sync",
            side_effect=other_workflow_fails_then_start_fails,
        ):
            response = auth_client.post(
                f"/simulate/scenarios/{scenario.id}/add-rows/",
                {"num_rows": 10, "description": "more"},
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert set(columns.values_list("status", flat=True)) == {
            StatusType.FAILED.value
        }

    @pytest.mark.parametrize(
        "earlier",
        [
            (StatusType.COMPLETED.value, StatusType.FAILED.value),
            (StatusType.RUNNING.value, StatusType.FAILED.value),
        ],
    )
    def test_each_column_gets_back_its_own_earlier_status(
        self, auth_client, scenario, dataset_with_rows, earlier
    ):
        """Columns with different statuses are not flattened to one; Running stays Running."""
        scenario.dataset = dataset_with_rows
        scenario.save()
        first, second = Column.objects.filter(dataset=dataset_with_rows).order_by("id")[
            :2
        ]
        Column.objects.filter(id=first.id).update(status=earlier[0])
        Column.objects.filter(id=second.id).update(status=earlier[1])

        with patch(
            "simulate.views.scenarios.start_add_scenario_rows_workflow_sync",
            side_effect=RuntimeError("temporal down"),
        ):
            response = auth_client.post(
                f"/simulate/scenarios/{scenario.id}/add-rows/",
                {"num_rows": 10, "description": "more"},
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert dict(
            Column.objects.filter(id__in=[first.id, second.id]).values_list(
                "id", "status"
            )
        ) == {first.id: earlier[0], second.id: earlier[1]}

    def test_a_cleanup_database_error_does_not_replace_the_start_error(
        self, auth_client, scenario, dataset_with_rows, caplog
    ):
        scenario.dataset = dataset_with_rows
        scenario.save()
        columns_before = dict(
            Column.objects.filter(dataset=dataset_with_rows).values_list("id", "status")
        )

        with (
            patch(
                "simulate.views.scenarios.start_add_scenario_rows_workflow_sync",
                side_effect=RuntimeError("temporal down"),
            ),
            patch(
                "simulate.views.scenarios._end_cells_after_failed_start",
                side_effect=OperationalError("stale connection"),
            ),
            caplog.at_level("ERROR", logger="simulate.views.scenarios"),
        ):
            response = auth_client.post(
                f"/simulate/scenarios/{scenario.id}/add-rows/",
                {"num_rows": 10, "description": "more"},
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        body = response.content.decode()
        assert "temporal down" in body
        assert "stale connection" not in body
        # The next cleanup step still ran
        assert (
            dict(
                Column.objects.filter(dataset=dataset_with_rows).values_list(
                    "id", "status"
                )
            )
            == columns_before
        )
        assert any(
            "Cleanup after a failed workflow start failed" in r.getMessage()
            for r in caplog.records
        )

    def test_a_failed_start_leaves_an_earlier_add_rows_still_running(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Only the failed request's own rows end: an add-rows already in flight is not touched."""
        scenario.dataset = dataset_with_rows
        scenario.save()
        old_cells = set(
            Cell.objects.filter(dataset=dataset_with_rows).values_list("id", flat=True)
        )
        url = f"/simulate/scenarios/{scenario.id}/add-rows/"
        body = {"num_rows": 10, "description": "more"}

        with patch(
            "simulate.views.scenarios.start_add_scenario_rows_workflow_sync",
            side_effect=[MagicMock(), RuntimeError("temporal down")],
        ):
            first = auth_client.post(url, body, format="json")
            in_flight = set(
                Cell.objects.filter(dataset=dataset_with_rows)
                .exclude(id__in=old_cells)
                .values_list("id", flat=True)
            )
            second = auth_client.post(url, body, format="json")

        assert first.status_code == status.HTTP_202_ACCEPTED
        assert second.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert len(in_flight) == 10 * 2
        # The first request's cells are still waiting for its workflow
        assert set(
            Cell.objects.filter(id__in=in_flight).values_list("status", flat=True)
        ) == {CellStatus.RUNNING.value}
        # The second request's own cells ended
        second_cells = Cell.objects.filter(dataset=dataset_with_rows).exclude(
            id__in=old_cells | in_flight
        )
        assert second_cells.count() == 10 * 2
        assert set(second_cells.values_list("status", flat=True)) == {
            CellStatus.ERROR.value
        }


# ============================================================================
# AddScenarioColumnsView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestAddScenarioColumnsView:
    """Tests for POST /simulate/scenarios/<uuid>/add-columns/"""

    @patch("simulate.views.scenarios.start_add_columns_workflow_sync")
    def test_add_columns_success(
        self, mock_workflow, auth_client, scenario, dataset_with_rows
    ):
        """Test adding columns to a scenario."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {
            "columns": [
                {
                    "name": "new_column",
                    "data_type": "text",
                    "description": "A new column",
                }
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        data = response.json()
        assert "new_column" in data["columns"]
        mock_workflow.assert_called_once()

    @patch("simulate.views.scenarios.start_add_columns_workflow_sync")
    def test_add_multiple_columns_success(
        self, mock_workflow, auth_client, scenario, dataset_with_rows
    ):
        """Test adding multiple columns at once."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {
            "columns": [
                {"name": "col1", "data_type": "text", "description": "Column 1"},
                {"name": "col2", "data_type": "text", "description": "Column 2"},
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        data = response.json()
        assert "col1" in data["columns"]
        assert "col2" in data["columns"]

    def test_add_columns_unauthenticated(self, api_client, scenario):
        """Test adding columns without authentication returns 401/403."""
        payload = {
            "columns": [
                {"name": "col1", "data_type": "text", "description": "Column 1"}
            ]
        }

        response = api_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_add_columns_scenario_not_found(self, auth_client):
        """Test adding columns to non-existent scenario returns 404."""
        fake_id = uuid.uuid4()
        payload = {
            "columns": [
                {"name": "col1", "data_type": "text", "description": "Column 1"}
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{fake_id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_add_columns_no_dataset(self, auth_client, scenario_without_dataset):
        """Test adding columns to scenario without dataset returns 400."""
        payload = {
            "columns": [
                {"name": "col1", "data_type": "text", "description": "Column 1"}
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario_without_dataset.id}/add-columns/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_columns_empty_list(self, auth_client, scenario, dataset_with_rows):
        """Test adding empty columns list returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {"columns": []}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_columns_missing_name(self, auth_client, scenario, dataset_with_rows):
        """Test adding column without name returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {"columns": [{"data_type": "text", "description": "Missing name"}]}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_columns_missing_data_type(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test adding column without data_type returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {"columns": [{"name": "col1", "description": "Missing data type"}]}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_columns_missing_description(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test adding column without description returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {"columns": [{"name": "col1", "data_type": "text"}]}

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_columns_invalid_data_type(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test adding column with invalid data_type returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {
            "columns": [
                {
                    "name": "col1",
                    "data_type": "invalid_type",
                    "description": "Invalid type",
                }
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_columns_rejects_unknown_body_field(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test add-columns rejects request fields outside the contract."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {
            "columns": [
                {"name": "col1", "data_type": "text", "description": "Column 1"}
            ],
            "legacy_extra": True,
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_add_columns_rejects_unknown_column_field(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test add-columns rejects nested column fields outside the contract."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {
            "columns": [
                {
                    "name": "col1",
                    "data_type": "text",
                    "description": "Column 1",
                    "legacy_extra": True,
                }
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "legacy_extra" in str(response.json()["details"]["columns"])
        assert "Unknown field." in str(response.json()["details"]["columns"])

    def test_add_columns_duplicate_names_in_request(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test adding columns with duplicate names in same request returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {
            "columns": [
                {"name": "same_name", "data_type": "text", "description": "First"},
                {"name": "same_name", "data_type": "text", "description": "Second"},
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_columns_existing_column_name(
        self, auth_client, scenario, dataset_with_rows
    ):
        """Test adding column with name that already exists returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        # "input" column already exists in dataset_with_rows
        payload = {
            "columns": [
                {"name": "input", "data_type": "text", "description": "Duplicate"}
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Check for error message in response (may be under 'error' or 'detail')
        data = response.json()
        error_msg = data.get("error") or data.get("detail") or str(data)
        assert "already exists" in error_msg.lower() or "input" in str(data).lower()

    def test_add_columns_exceeds_max(self, auth_client, scenario, dataset_with_rows):
        """Test adding more than 10 columns at once returns 400."""
        scenario.dataset = dataset_with_rows
        scenario.save()

        payload = {
            "columns": [
                {"name": f"col{i}", "data_type": "text", "description": f"Col {i}"}
                for i in range(11)
            ]
        }

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestAddScenarioColumnsDispatchFailure:
    """Same as above for new columns: their cells are created as running first."""

    @patch(
        "simulate.views.scenarios.start_add_columns_workflow_sync",
        side_effect=RuntimeError("temporal down"),
    )
    def test_a_failed_start_ends_the_new_cells_and_fails_the_new_columns(
        self, mock_workflow, auth_client, scenario, dataset_with_rows
    ):
        scenario.dataset = dataset_with_rows
        scenario.save()
        old_cells = dict(
            Cell.objects.filter(dataset=dataset_with_rows).values_list("id", "status")
        )
        old_columns = set(
            Column.objects.filter(dataset=dataset_with_rows).values_list(
                "id", flat=True
            )
        )

        response = auth_client.post(
            f"/simulate/scenarios/{scenario.id}/add-columns/",
            {
                "columns": [
                    {"name": "tone", "data_type": "text", "description": "t"},
                    {"name": "locale", "data_type": "text", "description": "l"},
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        mock_workflow.assert_called_once()
        new_columns = Column.objects.filter(dataset=dataset_with_rows).exclude(
            id__in=old_columns
        )
        assert new_columns.count() == 2
        assert set(new_columns.values_list("status", flat=True)) == {
            StatusType.FAILED.value
        }
        new_cells = Cell.objects.filter(column__in=new_columns)
        assert new_cells.count() == 2 * 2
        assert set(new_cells.values_list("status", flat=True)) == {
            CellStatus.ERROR.value
        }
        assert (
            dict(Cell.objects.filter(id__in=old_cells).values_list("id", "status"))
            == old_cells
        )

    def test_a_workflow_that_finished_meanwhile_keeps_the_columns_it_completed(
        self, auth_client, scenario, dataset_with_rows
    ):
        """If the start reply is lost after the workflow finished, Completed is not undone."""
        scenario.dataset = dataset_with_rows
        scenario.save()
        old_columns = set(
            Column.objects.filter(dataset=dataset_with_rows).values_list(
                "id", flat=True
            )
        )

        def workflow_finishes_then_reply_is_lost(**kwargs):
            Column.objects.filter(dataset=dataset_with_rows).exclude(
                id__in=old_columns
            ).update(status=StatusType.COMPLETED.value)
            raise RuntimeError("lost the reply")

        with patch(
            "simulate.views.scenarios.start_add_columns_workflow_sync",
            side_effect=workflow_finishes_then_reply_is_lost,
        ):
            response = auth_client.post(
                f"/simulate/scenarios/{scenario.id}/add-columns/",
                {
                    "columns": [
                        {"name": "tone", "data_type": "text", "description": "t"}
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        new_columns = Column.objects.filter(dataset=dataset_with_rows).exclude(
            id__in=old_columns
        )
        assert set(new_columns.values_list("status", flat=True)) == {
            StatusType.COMPLETED.value
        }

    def test_a_cleanup_database_error_does_not_replace_the_start_error(
        self, auth_client, scenario, dataset_with_rows, caplog
    ):
        scenario.dataset = dataset_with_rows
        scenario.save()
        old_columns = set(
            Column.objects.filter(dataset=dataset_with_rows).values_list(
                "id", flat=True
            )
        )

        with (
            patch(
                "simulate.views.scenarios.start_add_columns_workflow_sync",
                side_effect=RuntimeError("temporal down"),
            ),
            patch(
                "simulate.views.scenarios._end_cells_after_failed_start",
                side_effect=OperationalError("stale connection"),
            ),
            caplog.at_level("ERROR", logger="simulate.views.scenarios"),
        ):
            response = auth_client.post(
                f"/simulate/scenarios/{scenario.id}/add-columns/",
                {
                    "columns": [
                        {"name": "tone", "data_type": "text", "description": "t"}
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        body = response.content.decode()
        assert "temporal down" in body
        assert "stale connection" not in body
        # The next cleanup step still ran
        new_columns = Column.objects.filter(dataset=dataset_with_rows).exclude(
            id__in=old_columns
        )
        assert set(new_columns.values_list("status", flat=True)) == {
            StatusType.FAILED.value
        }
        assert any(
            "Cleanup after a failed workflow start failed" in r.getMessage()
            for r in caplog.records
        )


# ============================================================================
# GetMultiDatasetsColumnConfigs Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestGetMultiDatasetsColumnConfigs:
    """Tests for GET /simulate/scenarios/get-columns/"""

    def test_get_columns_success(self, auth_client, scenario):
        """Test getting column configs for multiple scenarios."""
        import json

        response = auth_client.get(
            "/simulate/scenarios/get-columns/",
            {"scenarios": json.dumps([str(scenario.id)])},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "column_configs" in data

    def test_get_columns_unauthenticated(self, api_client, scenario):
        """Test getting columns without authentication returns 401/403."""
        import json

        response = api_client.get(
            "/simulate/scenarios/get-columns/",
            {"scenarios": json.dumps([str(scenario.id)])},
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_get_columns_empty_list(self, auth_client):
        """Test getting columns with empty list."""
        import json

        response = auth_client.get(
            "/simulate/scenarios/get-columns/",
            {"scenarios": json.dumps([])},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["column_configs"] == []

    def test_get_columns_rejects_unknown_query_param(self, auth_client):
        """Runtime query validation should reject undeclared multi-dataset filters."""
        import json

        response = auth_client.get(
            "/simulate/scenarios/get-columns/",
            {"scenarios": json.dumps([]), "legacyFilter": "1"},
        )

        assert_unknown_field_error(response, "legacyFilter")

    def _column_config_ids(self, client, *scenarios):
        import json

        response = client.get(
            "/simulate/scenarios/get-columns/",
            {"scenarios": json.dumps([str(item.id) for item in scenarios])},
        )
        assert response.status_code == status.HTTP_200_OK
        return {item["id"] for item in response.json()["column_configs"]}

    def test_get_columns_returns_own_scenario(self, auth_client, scenario):
        assert self._column_config_ids(auth_client, scenario) == {str(scenario.id)}

    def test_get_columns_excludes_other_organization(self, auth_client, scenario, db):
        from accounts.models.organization import Organization

        other_org = Organization.objects.create(name="Other Org")
        # The workspace stays the caller's, so only the organization filter
        # can exclude the row.
        Scenarios.no_workspace_objects.filter(id=scenario.id).update(
            organization=other_org
        )
        scenario.refresh_from_db()
        assert scenario.workspace_id is not None

        assert self._column_config_ids(auth_client, scenario) == set()

    def test_get_columns_mixed_ids_keep_only_own(
        self, auth_client, scenario, workspace, db
    ):
        from accounts.models.organization import Organization

        other_org = Organization.objects.create(name="Other Org")
        # Same workspace id as the caller, so only the organization filter
        # can exclude this row.
        foreign = Scenarios.no_workspace_objects.create(
            name="Foreign Scenario",
            description="Belongs to another organization",
            source="Foreign source",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=other_org,
            workspace=workspace,
            status=StatusType.COMPLETED.value,
        )

        assert self._column_config_ids(auth_client, scenario, foreign) == {
            str(scenario.id)
        }

    def test_get_columns_excludes_other_workspace(
        self, auth_client, scenario, organization, user
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Columns Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        Scenarios.no_workspace_objects.filter(id=scenario.id).update(
            workspace=other_workspace
        )

        assert self._column_config_ids(auth_client, scenario) == set()


# ============================================================================
# Cross-workspace 404 scope for Scenarios write endpoints
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestScenariosWriteActionWorkspaceScope:
    """Foreign-workspace Scenarios must be invisible to write endpoints."""

    @pytest.fixture
    def hidden_scenario(self, db, organization, user):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Scenario Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Hidden Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+1999999999",
            inbound=True,
            description="Hidden agent",
            organization=organization,
            workspace=other_workspace,
            languages=["en"],
        )
        other_simulator = SimulatorAgent.no_workspace_objects.create(
            name="Hidden Simulator",
            prompt="Hidden simulator prompt.",
            voice_provider="elevenlabs",
            voice_name="marissa",
            model="gpt-4",
            organization=organization,
            workspace=other_workspace,
        )
        other_dataset = Dataset.no_workspace_objects.create(
            name="Hidden Dataset",
            organization=organization,
            workspace=other_workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        hidden_col = Column.objects.create(
            dataset=other_dataset,
            name="hidden_col",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        other_dataset.column_order = [str(hidden_col.id)]
        other_dataset.save()
        Row.objects.create(dataset=other_dataset, order=0)
        return Scenarios.no_workspace_objects.create(
            name="Hidden Scenario",
            description="Not visible from the active workspace",
            source="Hidden source",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=other_workspace,
            dataset=other_dataset,
            agent_definition=other_agent,
            simulator_agent=other_simulator,
            status=StatusType.COMPLETED.value,
        )

    def test_edit_foreign_scenario_returns_404(self, auth_client, hidden_scenario):
        response = auth_client.put(
            f"/simulate/scenarios/{hidden_scenario.id}/edit/",
            {"name": "leaked"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_scenario.refresh_from_db()
        assert hidden_scenario.name == "Hidden Scenario"

    def test_delete_foreign_scenario_returns_404(self, auth_client, hidden_scenario):
        response = auth_client.delete(
            f"/simulate/scenarios/{hidden_scenario.id}/delete/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_scenario.refresh_from_db()
        assert hidden_scenario.deleted is False
        assert hidden_scenario.deleted_at is None

    def test_edit_prompts_foreign_scenario_returns_404(
        self, auth_client, hidden_scenario
    ):
        response = auth_client.put(
            f"/simulate/scenarios/{hidden_scenario.id}/prompts/",
            {"prompts": "leaked prompt"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_scenario.simulator_agent.refresh_from_db()
        assert hidden_scenario.simulator_agent.prompt == "Hidden simulator prompt."

    @patch("simulate.views.scenarios.start_add_scenario_rows_workflow_sync")
    def test_add_rows_foreign_scenario_returns_404(
        self, mock_workflow, auth_client, hidden_scenario
    ):
        rows_before = Row.objects.filter(
            dataset=hidden_scenario.dataset, deleted=False
        ).count()

        response = auth_client.post(
            f"/simulate/scenarios/{hidden_scenario.id}/add-rows/",
            {"num_rows": 10, "description": "should not run"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        rows_after = Row.objects.filter(
            dataset=hidden_scenario.dataset, deleted=False
        ).count()
        assert rows_after == rows_before
        mock_workflow.assert_not_called()

    @patch("simulate.views.scenarios.start_add_columns_workflow_sync")
    def test_add_columns_foreign_scenario_returns_404(
        self, mock_workflow, auth_client, hidden_scenario
    ):
        cols_before = Column.objects.filter(
            dataset=hidden_scenario.dataset, deleted=False
        ).count()

        response = auth_client.post(
            f"/simulate/scenarios/{hidden_scenario.id}/add-columns/",
            {
                "columns": [
                    {
                        "name": "leaked_col",
                        "data_type": "text",
                        "description": "should not run",
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        cols_after = Column.objects.filter(
            dataset=hidden_scenario.dataset, deleted=False
        ).count()
        assert cols_after == cols_before
        mock_workflow.assert_not_called()


def test_get_columns_route_uses_dedicated_view_with_multi_dataset_query_serializer():
    from django.urls import resolve

    from simulate.serializers.requests.scenarios import (
        ScenarioFilterSerializer,
        ScenarioMultiDatasetFilterSerializer,
    )
    from simulate.views.scenarios import (
        ScenarioMultiDatasetColumnsView,
        ScenariosListView,
    )

    list_match = resolve("/simulate/scenarios/")
    columns_match = resolve("/simulate/scenarios/get-columns/")

    assert list_match.func.view_class is ScenariosListView
    assert columns_match.func.view_class is ScenarioMultiDatasetColumnsView

    list_schema = getattr(ScenariosListView.get, "_swagger_auto_schema", {})
    columns_schema = getattr(
        ScenarioMultiDatasetColumnsView.get, "_swagger_auto_schema", {}
    )
    assert list_schema.get("query_serializer") is ScenarioFilterSerializer
    assert (
        columns_schema.get("query_serializer") is ScenarioMultiDatasetFilterSerializer
    )

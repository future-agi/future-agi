from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset, Row
from simulate.models import AgentDefinition, Persona, Scenarios, SimulatorAgent
from simulate.services.scenario_failure import scenario_failure_reason


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestPersonaDuplicateNameValidation:
    @pytest.mark.parametrize(
        "url_template",
        [
            "/simulate/api/personas/{id}/duplicate/",
            "/simulate/api/personas/duplicate/{id}/",
        ],
    )
    def test_duplicate_rejects_whitespace_name(
        self, auth_client, organization, workspace, url_template
    ):
        source = Persona.objects.create(
            name="Source Persona",
            description="desc",
            persona_type=Persona.PersonaType.WORKSPACE,
            organization=organization,
            workspace=workspace,
        )
        before = Persona.no_workspace_objects.count()

        response = auth_client.post(
            url_template.format(id=source.id),
            {"name": "   "},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert Persona.no_workspace_objects.count() == before

    @pytest.mark.parametrize(
        "url_template",
        [
            "/simulate/api/personas/{id}/duplicate/",
            "/simulate/api/personas/duplicate/{id}/",
        ],
    )
    def test_duplicate_rejects_system_persona_name_collision_case_insensitive(
        self, auth_client, organization, workspace, url_template
    ):
        Persona.no_workspace_objects.bulk_create(
            [
                Persona(
                    name="System Reserved",
                    description="sys",
                    persona_type=Persona.PersonaType.SYSTEM,
                )
            ]
        )
        source = Persona.objects.create(
            name="Source Persona",
            description="desc",
            persona_type=Persona.PersonaType.WORKSPACE,
            organization=organization,
            workspace=workspace,
        )
        before = Persona.no_workspace_objects.count()

        response = auth_client.post(
            url_template.format(id=source.id),
            {"name": "  system reserved  "},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "system persona" in response.json()["message"].lower()
        assert Persona.no_workspace_objects.count() == before

    @pytest.mark.parametrize(
        "url_template",
        [
            "/simulate/api/personas/{id}/duplicate/",
            "/simulate/api/personas/duplicate/{id}/",
        ],
    )
    def test_duplicate_rejects_workspace_persona_name_collision_case_insensitive(
        self, auth_client, organization, workspace, url_template
    ):
        source = Persona.objects.create(
            name="Existing Workspace Persona",
            description="desc",
            persona_type=Persona.PersonaType.WORKSPACE,
            organization=organization,
            workspace=workspace,
        )
        before = Persona.no_workspace_objects.count()

        response = auth_client.post(
            url_template.format(id=source.id),
            {"name": "existing workspace persona"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists" in response.json()["message"].lower()
        assert Persona.no_workspace_objects.count() == before

    def test_duplicate_strips_valid_name(self, auth_client, organization, workspace):
        source = Persona.objects.create(
            name="Source Persona",
            description="desc",
            persona_type=Persona.PersonaType.WORKSPACE,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.post(
            f"/simulate/api/personas/duplicate/{source.id}/",
            {"name": "  Trimmed Copy  "},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["result"]["name"] == "Trimmed Copy"


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestScenarioCreateNameValidation:
    def _seeded_dataset(self, organization, workspace, name):
        dataset = Dataset.objects.create(
            name=name, organization=organization, workspace=workspace
        )
        Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(10)])
        return dataset

    def _agent_definition(self, organization, workspace):
        return AgentDefinition.objects.create(
            agent_name="Test Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="desc",
            organization=organization,
            workspace=workspace,
        )

    def test_create_rejects_whitespace_name(self, auth_client, organization, workspace):
        agent = self._agent_definition(organization, workspace)
        dataset = self._seeded_dataset(organization, workspace, "Seed DS 0")
        with patch("tfc.ee_gating.check_ee_feature"):
            response = auth_client.post(
                "/simulate/scenarios/create/",
                {
                    "name": "   ",
                    "description": "Test scenario",
                    "kind": "dataset",
                    "dataset_id": str(dataset.id),
                    "agent_definition_id": str(agent.id),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_rejects_duplicate_name_in_same_workspace_before_workflow(
        self, auth_client, organization, workspace
    ):
        agent = self._agent_definition(organization, workspace)
        dataset = self._seeded_dataset(organization, workspace, "Seed DS")
        Scenarios.objects.create(
            name="Billing Checkout",
            description="existing",
            source="existing",
            organization=organization,
            workspace=workspace,
            deleted=False,
        )
        before_scenarios = Scenarios.no_workspace_objects.count()
        before_sim_agents = SimulatorAgent.no_workspace_objects.count()

        with (
            patch("tfc.ee_gating.check_ee_feature"),
            patch(
                "simulate.views.scenarios.start_create_dataset_scenario_workflow_sync"
            ) as mock_wf,
        ):
            response = auth_client.post(
                "/simulate/scenarios/create/",
                {
                    "name": "  billing checkout  ",
                    "description": "duplicate attempt",
                    "kind": "dataset",
                    "dataset_id": str(dataset.id),
                    "agent_definition_id": str(agent.id),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists" in response.json()["message"].lower()
        assert mock_wf.call_count == 0
        assert Scenarios.no_workspace_objects.count() == before_scenarios
        assert SimulatorAgent.no_workspace_objects.count() == before_sim_agents

    def test_create_allows_name_of_soft_deleted_or_other_workspace_scenario(
        self, auth_client, organization, workspace
    ):
        agent = self._agent_definition(organization, workspace)
        dataset = self._seeded_dataset(organization, workspace, "Seed DS 2")
        other_ws = Workspace.objects.create(
            name="Other Workspace", organization=organization
        )
        Scenarios.objects.create(
            name="Reusable Name",
            description="deleted",
            source="deleted",
            organization=organization,
            workspace=workspace,
            deleted=True,
        )
        Scenarios.no_workspace_objects.create(
            name="Reusable Name",
            description="other ws",
            source="other ws",
            organization=organization,
            workspace=other_ws,
            deleted=False,
        )

        with (
            patch("tfc.ee_gating.check_ee_feature"),
            patch(
                "simulate.views.scenarios.start_create_dataset_scenario_workflow_sync"
            ) as mock_wf,
        ):
            response = auth_client.post(
                "/simulate/scenarios/create/",
                {
                    "name": "Reusable Name",
                    "description": "fresh scenario",
                    "kind": "dataset",
                    "dataset_id": str(dataset.id),
                    "agent_definition_id": str(agent.id),
                },
                format="json",
            )

        assert response.status_code in {
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
            status.HTTP_202_ACCEPTED,
        }
        assert mock_wf.call_count == 1

    @pytest.mark.parametrize(
        ("earlier", "answer"),
        [
            (StatusType.FAILED, status.HTTP_202_ACCEPTED),
            (StatusType.PROCESSING, status.HTTP_400_BAD_REQUEST),
        ],
    )
    def test_only_a_failed_scenario_frees_its_name(
        self, auth_client, organization, workspace, earlier, answer
    ):
        agent = self._agent_definition(organization, workspace)
        dataset = self._seeded_dataset(organization, workspace, "Seed DS 3")
        Scenarios.objects.create(
            name="Second Try",
            source="earlier",
            status=earlier.value,
            organization=organization,
            workspace=workspace,
        )

        with (
            patch("tfc.ee_gating.check_ee_feature"),
            patch(
                "simulate.views.scenarios.start_create_dataset_scenario_workflow_sync"
            ) as mock_wf,
        ):
            response = self._create(auth_client, "second try", dataset, agent)

        assert response.status_code == answer, response.content
        assert mock_wf.call_count == (1 if earlier is StatusType.FAILED else 0)

    def test_a_scenario_whose_generation_never_started_can_be_created_again(
        self, auth_client, organization, workspace
    ):
        agent = self._agent_definition(organization, workspace)
        dataset = self._seeded_dataset(organization, workspace, "Seed DS 4")

        with (
            patch("tfc.ee_gating.check_ee_feature"),
            patch(
                "simulate.views.scenarios.start_create_dataset_scenario_workflow_sync",
                side_effect=[RuntimeError("temporal down"), None],
            ),
        ):
            first = self._create(auth_client, "Second Try", dataset, agent)
            left_behind = Scenarios.no_workspace_objects.get(name="Second Try")
            second = self._create(auth_client, "Second Try", dataset, agent)

        assert first.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert left_behind.status == StatusType.FAILED.value
        assert scenario_failure_reason(left_behind)
        assert second.status_code == status.HTTP_202_ACCEPTED, second.content

    def _create(self, client, name, dataset, agent):
        return client.post(
            "/simulate/scenarios/create/",
            {
                "name": name,
                "description": "Test scenario",
                "kind": "dataset",
                "dataset_id": str(dataset.id),
                "agent_definition_id": str(agent.id),
            },
            format="json",
        )

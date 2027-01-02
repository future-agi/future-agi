"""Run reads keep relations whose rows predate workspaces.

Rows created before workspaces have no workspace. The managers let the
organization's default workspace read them, so a run in the default workspace
keeps its legacy agent, agent version, prompt version and scenario, and a run
with no workspace keeps the ones in the default workspace. Any other workspace
and any other organization still reads nothing.
"""

import pytest
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.models.agent_version import AgentVersion
from simulate.models.scenario_graph import ScenarioGraph
from simulate.services.branch_deviation_analyzer import BranchDeviationAnalyzer
from simulate.utils.owned_relations import (
    owned_call_scenario_map,
    owned_scenario_graphs,
    workspace_admits,
    workspace_rule_q,
)


def _clear_workspace(model, row):
    model.no_workspace_objects.filter(pk=row.pk).update(workspace=None)
    row.refresh_from_db()
    return row


def _move(model, row, workspace):
    model.no_workspace_objects.filter(pk=row.pk).update(workspace=workspace)
    row.refresh_from_db()
    return row


@pytest.fixture
def other_workspace(db, organization, user):
    return Workspace.no_workspace_objects.create(
        name="Legacy relations other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def other_organization(db):
    return Organization.objects.create(name="Legacy relations other org")


@pytest.fixture
def legacy_agent(db, organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Legacy agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    return _clear_workspace(AgentDefinition, agent)


@pytest.fixture
def legacy_prompt_version(db, organization, workspace):
    template = PromptTemplate.objects.create(
        name="Legacy prompt template",
        organization=organization,
        workspace=workspace,
    )
    _clear_workspace(PromptTemplate, template)
    return PromptVersion.objects.create(
        original_template=template, template_version="v1"
    )


def _scenario(organization, workspace, name):
    return Scenarios.objects.create(
        name=name,
        source="seed",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
        organization=organization,
        workspace=workspace,
    )


def _run(organization, workspace, **fields):
    return RunTest.objects.create(
        name="Run over legacy relations",
        organization=organization,
        workspace=workspace,
        **fields,
    )


def _call(run_test, scenario):
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
    )
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )


def _summary_card(auth_client, run_test):
    response = auth_client.get("/simulate/run-tests/?page=1&limit=50&summary=true")
    assert response.status_code == status.HTTP_200_OK, response.content
    return next(
        item for item in response.json()["results"] if item["id"] == str(run_test.id)
    )


@pytest.mark.django_db
class TestWorkspaceRule:
    def test_default_and_missing_workspaces_read_each_other(
        self, organization, workspace, other_workspace
    ):
        def admits(reader, target):
            return workspace_admits(
                reader, target, organization_id=organization.pk, cache={}
            )

        assert admits(workspace.pk, workspace.pk)
        assert admits(workspace.pk, None)
        assert admits(None, workspace.pk)
        assert admits(None, None)
        assert not admits(workspace.pk, other_workspace.pk)
        assert not admits(None, other_workspace.pk)
        assert not admits(other_workspace.pk, None)
        assert not admits(other_workspace.pk, workspace.pk)

    def test_another_organization_has_its_own_default(
        self, workspace, other_organization
    ):
        assert not workspace_admits(
            None, workspace.pk, organization_id=other_organization.pk, cache={}
        )

    def test_queryset_rule_matches_the_in_memory_rule(
        self, organization, workspace, other_workspace
    ):
        in_default = _scenario(organization, workspace, "In default")
        in_other = _scenario(organization, other_workspace, "In other")
        legacy = _clear_workspace(
            Scenarios, _scenario(organization, workspace, "Legacy")
        )
        ids = {in_default.pk, in_other.pk, legacy.pk}

        def read(workspace_id):
            return set(
                Scenarios.no_workspace_objects.filter(
                    workspace_rule_q(
                        "workspace_id", workspace_id, organization_id=organization.pk
                    ),
                    pk__in=ids,
                ).values_list("pk", flat=True)
            )

        assert read(workspace.pk) == {in_default.pk, legacy.pk}
        assert read(None) == {in_default.pk, legacy.pk}
        assert read(other_workspace.pk) == {in_other.pk}


@pytest.mark.integration
@pytest.mark.api
class TestRunReadsKeepLegacyRelations:
    def test_summary_card_keeps_an_agent_without_workspace(
        self, auth_client, organization, workspace, legacy_agent
    ):
        run_test = _run(
            organization,
            workspace,
            agent_definition=legacy_agent,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        card = _summary_card(auth_client, run_test)

        assert card["agent_definition_detail"]["id"] == str(legacy_agent.id)

    def test_summary_card_still_hides_an_agent_of_another_workspace(
        self, auth_client, organization, workspace, legacy_agent, other_workspace
    ):
        _move(AgentDefinition, legacy_agent, other_workspace)
        run_test = _run(
            organization,
            workspace,
            agent_definition=legacy_agent,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        card = _summary_card(auth_client, run_test)

        assert card["agent_definition_detail"] is None

    def test_summary_card_still_hides_an_agent_of_another_organization(
        self, auth_client, organization, workspace, other_organization
    ):
        foreign = AgentDefinition.no_workspace_objects.create(
            agent_name="Foreign agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=other_organization,
            workspace=None,
            languages=["en"],
        )
        _clear_workspace(AgentDefinition, foreign)
        run_test = _run(
            organization,
            workspace,
            agent_definition=foreign,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        card = _summary_card(auth_client, run_test)

        assert card["agent_definition_detail"] is None

    def test_detail_keeps_the_latest_version_of_a_legacy_agent(
        self, auth_client, organization, workspace, legacy_agent
    ):
        _move(AgentDefinition, legacy_agent, workspace)
        version = legacy_agent.create_version(
            description="Answer the line.", commit_message="v1", status="active"
        )
        _clear_workspace(AgentVersion, version)
        _clear_workspace(AgentDefinition, legacy_agent)
        run_test = _run(
            organization,
            workspace,
            agent_definition=legacy_agent,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        response = auth_client.get(f"/simulate/run-tests/{run_test.id}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["agent_version"]["id"] == str(version.id)

    def test_detail_keeps_a_prompt_version_of_a_legacy_template(
        self, auth_client, organization, workspace, legacy_prompt_version
    ):
        run_test = _run(
            organization,
            workspace,
            source_type=RunTest.SourceTypes.PROMPT,
            prompt_template=legacy_prompt_version.original_template,
            prompt_version=legacy_prompt_version,
        )

        response = auth_client.get(f"/simulate/run-tests/{run_test.id}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["prompt_version_detail"]["id"] == str(legacy_prompt_version.id)
        assert body["prompt_version"] == str(legacy_prompt_version.id)

    def test_detail_of_a_run_without_workspace_keeps_a_default_prompt_version(
        self, auth_client, organization, workspace, legacy_prompt_version
    ):
        template = _move(
            PromptTemplate, legacy_prompt_version.original_template, workspace
        )
        run_test = _clear_workspace(
            RunTest,
            _run(
                organization,
                workspace,
                source_type=RunTest.SourceTypes.PROMPT,
                prompt_template=template,
                prompt_version=legacy_prompt_version,
            ),
        )

        response = auth_client.get(f"/simulate/run-tests/{run_test.id}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["prompt_version_detail"]["id"] == str(legacy_prompt_version.id)

    def test_detail_still_hides_a_prompt_version_of_another_workspace(
        self,
        auth_client,
        organization,
        workspace,
        legacy_prompt_version,
        other_workspace,
    ):
        _move(PromptTemplate, legacy_prompt_version.original_template, other_workspace)
        run_test = _run(
            organization,
            workspace,
            source_type=RunTest.SourceTypes.PROMPT,
            prompt_template=legacy_prompt_version.original_template,
            prompt_version=legacy_prompt_version,
        )

        response = auth_client.get(f"/simulate/run-tests/{run_test.id}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["prompt_version_detail"] is None
        assert body["prompt_version"] is None


@pytest.mark.django_db
class TestCallScenarioOfLegacyRows:
    def test_a_default_workspace_run_keeps_a_scenario_without_workspace(
        self, organization, workspace, other_workspace
    ):
        legacy = _clear_workspace(
            Scenarios, _scenario(organization, workspace, "Legacy scenario")
        )
        call = _call(_run(organization, workspace), legacy)
        expected = {str(call.pk): {"id": str(legacy.pk), "name": legacy.name}}

        assert owned_call_scenario_map([call.pk]) == expected
        assert (
            owned_call_scenario_map(
                [call.pk], caller_tenant=(organization.pk, workspace.pk)
            )
            == expected
        )
        assert (
            owned_call_scenario_map(
                [call.pk], caller_tenant=(organization.pk, other_workspace.pk)
            )
            == {}
        )

    def test_a_run_without_workspace_keeps_a_default_workspace_scenario(
        self, organization, workspace, other_workspace
    ):
        in_default = _scenario(organization, workspace, "Default scenario")
        in_other = _scenario(organization, other_workspace, "Other scenario")
        legacy_run = _clear_workspace(RunTest, _run(organization, workspace))
        kept = _call(legacy_run, in_default)
        hidden = _call(legacy_run, in_other)

        assert owned_call_scenario_map([kept.pk, hidden.pk]) == {
            str(kept.pk): {"id": str(in_default.pk), "name": in_default.name}
        }

    def test_a_scenario_of_another_workspace_stays_hidden(
        self, organization, workspace, other_workspace
    ):
        foreign = _scenario(organization, other_workspace, "Other workspace")
        call = _call(_run(organization, workspace), foreign)

        assert owned_call_scenario_map([call.pk]) == {}
        assert (
            owned_call_scenario_map(
                [call.pk], caller_tenant=(organization.pk, workspace.pk)
            )
            == {}
        )

    def test_the_default_workspace_reads_the_graph_of_a_legacy_scenario(
        self, organization, workspace, other_workspace
    ):
        legacy = _clear_workspace(
            Scenarios, _scenario(organization, workspace, "Legacy graph scenario")
        )
        graph = ScenarioGraph.objects.create(
            name="Legacy graph", scenario=legacy, organization=organization
        )

        def read(workspace_id):
            return list(
                owned_scenario_graphs(
                    organization_id=organization.pk, workspace_id=workspace_id
                )
                .filter(scenario_id=legacy.pk)
                .values_list("pk", flat=True)
            )

        assert read(workspace.pk) == [graph.pk]
        assert read(None) == [graph.pk]
        assert read(other_workspace.pk) == []

    def test_path_analysis_reads_the_graph_across_the_default_workspace(
        self, organization, workspace, other_workspace, other_organization
    ):
        def graph_of(scenario):
            return ScenarioGraph.objects.create(
                name=scenario.name, scenario=scenario, organization=organization
            )

        def read(run_test, scenario):
            return BranchDeviationAnalyzer()._get_scenario_graph(
                _call(run_test, scenario)
            )

        in_default = _scenario(organization, workspace, "Default path scenario")
        in_other = _scenario(organization, other_workspace, "Other path scenario")
        legacy = _clear_workspace(
            Scenarios, _scenario(organization, workspace, "Legacy path scenario")
        )
        default_graph, other_graph, legacy_graph = map(
            graph_of, (in_default, in_other, legacy)
        )
        default_run = _run(organization, workspace)
        other_run = _run(organization, other_workspace)
        legacy_run = _clear_workspace(RunTest, _run(organization, workspace))
        foreign_run = _run(organization, workspace)
        RunTest.no_workspace_objects.filter(pk=foreign_run.pk).update(
            organization=other_organization, workspace=None
        )
        foreign_run.refresh_from_db()

        assert read(default_run, in_default) == default_graph
        assert read(default_run, legacy) == legacy_graph
        assert read(legacy_run, in_default) == default_graph
        assert read(legacy_run, legacy) == legacy_graph
        assert read(other_run, in_other) == other_graph
        assert read(other_run, legacy) is None
        assert read(other_run, in_default) is None
        assert read(default_run, in_other) is None
        assert read(legacy_run, in_other) is None
        assert read(foreign_run, legacy) is None

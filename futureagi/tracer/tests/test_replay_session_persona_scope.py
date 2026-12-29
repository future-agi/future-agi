"""Replay generate-scenario only accepts personas the caller may use."""

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, Persona
from simulate.models.scenarios import Scenarios
from simulate.models.simulator_agent import SimulatorAgent
from tracer.models.replay_session import ReplaySession, ReplaySessionStep

REPLAY_SESSION_PATH = "/tracer/replay-session/"


@pytest.fixture(autouse=True)
def _allow_synthetic_data(monkeypatch):
    monkeypatch.setattr(
        "tracer.views.replay_session.check_ee_feature",
        lambda *_args, **_kwargs: None,
    )


def _persona(persona_type, organization=None, workspace=None):
    if persona_type == Persona.PersonaType.SYSTEM:
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            get_current_organization,
            get_current_workspace,
            set_workspace_context,
        )

        saved_workspace = get_current_workspace()
        saved_organization = get_current_organization()
        clear_workspace_context()
        try:
            return Persona.no_workspace_objects.create(
                persona_type=persona_type,
                organization=None,
                workspace=None,
                name="Replay Persona",
                description="Synthetic persona",
            )
        finally:
            set_workspace_context(
                workspace=saved_workspace, organization=saved_organization
            )
    return Persona.no_workspace_objects.create(
        persona_type=persona_type,
        organization=organization,
        workspace=workspace,
        name="Replay Persona",
        description="Synthetic persona",
    )


@pytest.fixture
def replay_setup(observe_project, trace_session, workspace, monkeypatch):
    replay_session = ReplaySession.no_workspace_objects.create(
        project=observe_project,
        replay_type="session",
        ids=[str(trace_session.id)],
        select_all=False,
        current_step=ReplaySessionStep.INIT,
    )
    agent = AgentDefinition.objects.create(
        agent_name="Replay Agent",
        description="Replay agent description",
        agent_type="text",
        inbound=True,
        organization=observe_project.organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator_agent = SimulatorAgent.objects.create(
        name="Replay Simulator",
        prompt="Replay prompt",
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
        organization=observe_project.organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Replay Scenario",
        description="Replay scenario description",
        source="Session Replay",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=observe_project.organization,
        workspace=workspace,
        status=StatusType.PROCESSING.value,
        agent_definition=agent,
        simulator_agent=simulator_agent,
        metadata={"project_id": str(observe_project.id), "created_from": "test"},
    )
    workflow_calls = []
    prefix = "tracer.views.replay_session."
    monkeypatch.setattr(prefix + "get_transcripts", lambda **kwargs: {})
    monkeypatch.setattr(
        prefix + "get_or_create_agent_definition", lambda **kwargs: agent
    )
    monkeypatch.setattr(prefix + "create_scenario", lambda **kwargs: scenario)
    monkeypatch.setattr(
        prefix + "start_create_graph_scenario_workflow_sync",
        lambda validated_data, scenario_id: (
            workflow_calls.append(validated_data) or "workflow-test"
        ),
    )
    return replay_session, workflow_calls


def _post(auth_client, replay_session, personas):
    return auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data={
            "agent_name": "Replay Agent",
            "scenario_name": "Replay Scenario",
            "no_of_rows": 3,
            "generate_graph": False,
            "personas": [str(p) for p in personas],
        },
        format="json",
    )


@pytest.mark.django_db
def test_another_organizations_persona_is_refused(auth_client, replay_setup):
    replay_session, workflow_calls = replay_setup
    other = Organization.objects.create(name="Replay Second Org")
    foreign = _persona(Persona.PersonaType.WORKSPACE, other)

    response = _post(auth_client, replay_session, [foreign.id])

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert str(foreign.id) not in response.content.decode()
    assert workflow_calls == []
    replay_session.refresh_from_db()
    assert replay_session.current_step == ReplaySessionStep.INIT


@pytest.mark.django_db
def test_one_foreign_id_refuses_the_whole_list(
    auth_client, replay_setup, organization, workspace
):
    replay_session, workflow_calls = replay_setup
    other = Organization.objects.create(name="Replay Second Org")
    own = _persona(Persona.PersonaType.WORKSPACE, organization, workspace)
    foreign = _persona(Persona.PersonaType.WORKSPACE, other)

    response = _post(auth_client, replay_session, [own.id, foreign.id])

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert workflow_calls == []


@pytest.mark.django_db
def test_built_in_and_own_personas_proceed(
    auth_client, replay_setup, organization, workspace
):
    replay_session, workflow_calls = replay_setup
    own = _persona(Persona.PersonaType.WORKSPACE, organization, workspace)
    built_in = _persona(Persona.PersonaType.SYSTEM)

    response = _post(auth_client, replay_session, [own.id, built_in.id])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(workflow_calls) == 1
    assert workflow_calls[0]["personas"] == [str(own.id), str(built_in.id)]

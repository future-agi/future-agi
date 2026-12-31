import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from simulate.models.agent_version import AgentVersion
from simulate.models.scenarios import Scenarios
from simulate.models.simulator_agent import SimulatorAgent
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project
from tracer.models.replay_session import ReplaySession, ReplaySessionStep
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.tests.test_replay_session_utils import (
    _VAPI_RAW_LOG,
    _ch_conversation_span,
)


REPLAY_SESSION_PATH = "/tracer/replay-session/"


@pytest.fixture(autouse=True)
def _allow_synthetic_data(monkeypatch):
    monkeypatch.setattr(
        "tracer.views.replay_session.check_ee_feature",
        lambda *_args, **_kwargs: None,
    )


def result(response):
    return response.json().get("result", response.json())


@pytest.mark.django_db
def test_replay_session_create_list_retrieve_and_eval_configs(
    auth_client,
    observe_project,
    trace_session,
    organization,
    workspace,
):
    eval_template = EvalTemplate.no_workspace_objects.create(
        name=f"replay_eval_{uuid.uuid4().hex[:8]}",
        description="Replay Eval",
        organization=organization,
        workspace=workspace,
        eval_tags=["replay"],
        config={
            "models": ["gpt-4o", "gpt-4o-mini"],
            "required_keys": ["input"],
            "optional_keys": ["output"],
        },
    )
    eval_config = CustomEvalConfig.no_workspace_objects.create(
        name="Replay Config",
        project=observe_project,
        eval_template=eval_template,
        config={"params": {"threshold": 0.75}},
        mapping={"input": "input"},
        error_localizer=True,
    )

    create_response = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            "project_id": str(observe_project.id),
            "replay_type": "session",
            "ids": [str(trace_session.id)],
            "select_all": False,
        },
        format="json",
    )

    assert create_response.status_code == status.HTTP_201_CREATED
    created = result(create_response)
    assert created["project"] == str(observe_project.id)
    assert created["replay_type"] == "session"
    assert created["ids"] == [str(trace_session.id)]
    assert created["select_all"] is False
    assert created["selected_count"] == 1
    assert created["current_step"] == ReplaySessionStep.INIT
    assert created["exists"] is False
    assert created["suggestions"]["agent_type"] == "text"
    assert created["suggestions"]["agent_editable"] is True

    list_response = auth_client.get(
        REPLAY_SESSION_PATH,
        data={"project_id": str(observe_project.id), "page": 1, "limit": 5},
    )
    assert list_response.status_code == status.HTTP_200_OK
    assert any(row["id"] == created["id"] for row in list_response.json()["results"])

    detail_response = auth_client.get(f"{REPLAY_SESSION_PATH}{created['id']}/")
    assert detail_response.status_code == status.HTTP_200_OK
    detail = result(detail_response)
    assert detail["id"] == created["id"]
    assert detail["project"] == str(observe_project.id)
    assert detail["agent_definition"] is None
    assert detail["scenario"] is None

    configs_response = auth_client.get(
        f"{REPLAY_SESSION_PATH}eval-configs/",
        data={"project_id": str(observe_project.id)},
    )
    assert configs_response.status_code == status.HTTP_200_OK
    configs_payload = result(configs_response)
    config_rows = configs_payload["eval_configs"]
    assert [row["id"] for row in config_rows] == [str(eval_config.id)]
    assert config_rows[0]["name"] == "Replay Config"
    assert config_rows[0]["eval_template"]["required_keys"] == ["input"]
    assert config_rows[0]["available_models"] == ["gpt-4o", "gpt-4o-mini"]
    assert set(configs_payload["common_models"]) == {"gpt-4o", "gpt-4o-mini"}


@pytest.mark.django_db
def test_eval_configs_leave_out_an_eval_whose_template_is_deleted(
    auth_client, observe_project, organization, workspace
):
    configs = {}
    for name, models in (("live", ["gpt-4o"]), ("stale", ["gpt-4o-mini"])):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"replay_eval_{name}_{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            config={"models": models, "required_keys": ["input"]},
        )
        configs[name] = CustomEvalConfig.no_workspace_objects.create(
            name=f"Replay {name}",
            project=observe_project,
            eval_template=template,
            config={},
            mapping={"input": "input"},
        )
    # Deleting templates in bulk leaves the project's evals in place.
    EvalTemplate._base_manager.filter(id=configs["stale"].eval_template_id).update(
        deleted=True
    )

    response = auth_client.get(
        f"{REPLAY_SESSION_PATH}eval-configs/",
        data={"project_id": str(observe_project.id)},
    )

    assert response.status_code == status.HTTP_200_OK
    payload = result(response)
    assert [row["id"] for row in payload["eval_configs"]] == [str(configs["live"].id)]
    assert payload["common_models"] == ["gpt-4o"]


@pytest.mark.django_db
@pytest.mark.parametrize("customer", ["+15550100001", ["+15550100001"], 7])
def test_replay_session_create_reads_a_voice_customer_that_is_not_an_object(
    auth_client, observe_project, session_trace, monkeypatch, customer
):
    # With no phoneNumber on the call, the contact number comes from customer,
    # which has none when it is not an object.
    raw_log = {**_VAPI_RAW_LOG, "phoneNumber": None, "customer": customer}
    span = _ch_conversation_span(json.dumps(raw_log))
    reader = MagicMock()
    reader.__enter__ = lambda s: s
    reader.scalar_metrics_by_trace_ids.return_value = [span]
    reader.list_by_trace.return_value = [span]
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            "project_id": str(observe_project.id),
            "replay_type": "trace",
            "ids": [str(session_trace.id)],
            "select_all": False,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    suggestions = result(response)["suggestions"]
    assert suggestions["original_voice_config"]["contact_number"] == ""


@pytest.mark.django_db
def test_voice_config_is_read_from_a_consolidated_sessions_aliased_trace(
    auth_client, observe_project, workspace, monkeypatch
):
    # The picked session's voice call was ingested under another id of its
    # remap group, so the PG trace sits under that id only. Create's
    # suggestions and generate's voice config both read it.
    picked = TraceSession.objects.create(project=observe_project, name="picked")
    alias = TraceSession.objects.create(project=observe_project, name="alias")
    aliased_trace = Trace.objects.create(
        project=observe_project, session=alias, name="call"
    )
    span = _ch_conversation_span(json.dumps(_VAPI_RAW_LOG))
    reader = MagicMock()
    reader.__enter__ = lambda s: s
    reader.resolve_ids.return_value = (
        {str(picked.id): [str(picked.id)]},
        {str(picked.id): str(picked.id), str(alias.id): str(picked.id)},
    )
    reader.scalar_metrics_by_trace_ids.return_value = [span]
    reader.list_by_trace.side_effect = lambda trace_id, **_k: (
        [span] if trace_id == str(aliased_trace.id) else []
    )
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)

    create = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            "project_id": str(observe_project.id),
            "replay_type": "session",
            "ids": [str(picked.id)],
            "select_all": False,
        },
        format="json",
    )

    assert create.status_code == status.HTTP_201_CREATED, create.content
    suggestions = result(create)["suggestions"]
    assert suggestions["agent_type"] == "voice"
    assert suggestions["original_voice_config"]["assistant_id"] == "asst-1"

    agent = _linked_agent(observe_project, workspace, owner=None)
    _stub_generation(monkeypatch, agent)
    voice_configs: list = []

    def record_agent(**kwargs):
        voice_configs.append(kwargs["original_voice_config"])
        return agent

    monkeypatch.setattr(
        "tracer.views.replay_session.get_or_create_agent_definition", record_agent
    )

    generate = auth_client.post(
        f"{REPLAY_SESSION_PATH}{result(create)['id']}/generate-scenario/",
        data={**RENAMED, "agent_type": "voice"},
        format="json",
    )

    assert generate.status_code == status.HTTP_200_OK, generate.content
    assert len(voice_configs) == 1
    assert voice_configs[0]["assistant_id"] == "asst-1"
    assert voice_configs[0]["agent_type"] == "voice"
    # One remap read per request.
    assert reader.resolve_ids.call_count == 2


@pytest.mark.django_db
def test_replay_session_generate_scenario_links_agent_and_scenario(
    auth_client,
    observe_project,
    trace_session,
    workspace,
    monkeypatch,
):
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
    AgentVersion.objects.create(
        agent_definition=agent,
        organization=observe_project.organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        description="Replay version",
        commit_message="initial",
        status=AgentVersion.StatusChoices.ACTIVE,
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

    monkeypatch.setattr(
        "tracer.views.replay_session.get_transcripts",
        lambda **kwargs: {
            str(trace_session.id): {
                "replay_type": "session",
                "transcript": '[{"input":"hello","output":"hi"}]',
            }
        },
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.get_or_create_agent_definition",
        lambda **kwargs: agent,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.create_scenario",
        lambda **kwargs: scenario,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        lambda validated_data, scenario_id: (
            workflow_calls.append(
                {"validated_data": validated_data, "scenario_id": scenario_id}
            )
            or "workflow-test"
        ),
    )

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data={
            "agent_name": "Replay Agent",
            "agent_description": "Replay agent description",
            "scenario_name": "Replay Scenario",
            "agent_type": "text",
            "no_of_rows": 3,
            "custom_columns": [{"name": "intent", "type": "text"}],
            "generate_graph": False,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    payload = result(response)
    assert payload["id"] == str(replay_session.id)
    assert payload["current_step"] == ReplaySessionStep.GENERATING
    assert payload["agent_definition_id"] == str(agent.id)
    assert payload["agent_definition_latest_version_id"] == str(agent.latest_version.id)
    assert payload["scenario_id"] == str(scenario.id)
    replay_session.refresh_from_db()
    assert replay_session.agent_definition_id == agent.id
    assert replay_session.scenario_id == scenario.id
    assert replay_session.current_step == ReplaySessionStep.GENERATING
    assert workflow_calls == [
        {
            "scenario_id": str(scenario.id),
            "validated_data": {
                "agent_definition_id": str(agent.id),
                "no_of_rows": 3,
                "generate_graph": False,
                "graph": None,
                "personas": [],
                "custom_columns": [{"name": "intent", "type": "text"}],
                "transcripts": {
                    str(trace_session.id): {
                        "replay_type": "session",
                        "transcript": '[{"input":"hello","output":"hi"}]',
                    }
                },
            },
        }
    ]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("no_of_rows", "expected_status"),
    [
        (1001, status.HTTP_200_OK),
        (20000, status.HTTP_200_OK),
        (20001, status.HTTP_400_BAD_REQUEST),
    ],
)
def test_replay_session_generate_scenario_enforces_shared_row_cap(
    auth_client,
    observe_project,
    trace_session,
    workspace,
    monkeypatch,
    no_of_rows,
    expected_status,
):
    replay_session = ReplaySession.no_workspace_objects.create(
        project=observe_project,
        replay_type="session",
        ids=[str(trace_session.id)],
        select_all=False,
        current_step=ReplaySessionStep.INIT,
    )
    agent = AgentDefinition.objects.create(
        agent_name="Cap Agent",
        description="Cap agent",
        agent_type="text",
        inbound=True,
        organization=observe_project.organization,
        workspace=workspace,
        languages=["en"],
    )
    AgentVersion.objects.create(
        agent_definition=agent,
        organization=observe_project.organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        description="Cap version",
        commit_message="initial",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    simulator_agent = SimulatorAgent.objects.create(
        name="Cap Simulator",
        prompt="Cap prompt",
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
        organization=observe_project.organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Cap Scenario",
        description="Cap scenario",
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
    monkeypatch.setattr(
        "tracer.views.replay_session.get_transcripts",
        lambda **kwargs: {
            str(trace_session.id): {
                "replay_type": "session",
                "transcript": '[{"input":"hello","output":"hi"}]',
            }
        },
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.get_or_create_agent_definition",
        lambda **kwargs: agent,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.create_scenario",
        lambda **kwargs: scenario,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        lambda validated_data, scenario_id: (
            workflow_calls.append(
                {"validated_data": validated_data, "scenario_id": scenario_id}
            )
            or "workflow-cap"
        ),
    )

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data={
            "agent_name": "Cap Agent",
            "scenario_name": "Cap Scenario",
            "agent_type": "text",
            "no_of_rows": no_of_rows,
            "generate_graph": False,
        },
        format="json",
    )

    assert response.status_code == expected_status
    if expected_status == status.HTTP_200_OK:
        assert len(workflow_calls) == 1
        assert workflow_calls[0]["validated_data"]["no_of_rows"] == no_of_rows
    else:
        assert "no_of_rows" in str(response.json())
        assert workflow_calls == []


@pytest.mark.django_db
def test_replay_session_generate_scenario_requires_synthetic_data_feature(
    auth_client,
    observe_project,
    trace_session,
    monkeypatch,
):
    from tfc.ee_gating import EEFeature, FeatureUnavailable

    replay_session = ReplaySession.no_workspace_objects.create(
        project=observe_project,
        replay_type="session",
        ids=[str(trace_session.id)],
        select_all=False,
        current_step=ReplaySessionStep.INIT,
    )
    workflow_calls = []

    def deny_synthetic_data(feature, *, org_id=None, **_kwargs):
        assert feature == EEFeature.SYNTHETIC_DATA
        assert org_id == str(observe_project.organization_id)
        raise FeatureUnavailable(feature)

    monkeypatch.setattr(
        "tracer.views.replay_session.check_ee_feature", deny_synthetic_data
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        lambda validated_data, scenario_id: workflow_calls.append(scenario_id),
    )

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data={
            "agent_name": "Gated Agent",
            "scenario_name": "Gated Scenario",
            "agent_type": "text",
            "no_of_rows": 1001,
            "generate_graph": False,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert workflow_calls == []


@pytest.mark.django_db
def test_replay_session_routes_hide_out_of_scope_projects_and_sessions(
    auth_client,
    organization,
    user,
    workspace,
):
    other_workspace = Workspace.no_workspace_objects.create(
        name="Replay Other Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_workspace_project = Project.no_workspace_objects.create(
        name="Replay Other Workspace Project",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_workspace_replay = ReplaySession.no_workspace_objects.create(
        project=other_workspace_project,
        replay_type="session",
        ids=[str(uuid.uuid4())],
        select_all=False,
        current_step=ReplaySessionStep.INIT,
    )

    other_organization = Organization.objects.create(name="Replay Other Org")
    other_user = User.objects.create_user(
        email="replay-other@example.com",
        password="testpassword123",
        name="Replay Other User",
        organization=other_organization,
        organization_role=OrganizationRoles.OWNER,
    )
    other_org_workspace = Workspace.no_workspace_objects.create(
        name="Replay Other Org Workspace",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    other_org_project = Project.no_workspace_objects.create(
        name="Replay Other Org Project",
        organization=other_organization,
        workspace=other_org_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_org_replay = ReplaySession.no_workspace_objects.create(
        project=other_org_project,
        replay_type="trace",
        ids=[str(uuid.uuid4())],
        select_all=False,
        current_step=ReplaySessionStep.INIT,
    )

    for project, replay_session in (
        (other_workspace_project, other_workspace_replay),
        (other_org_project, other_org_replay),
    ):
        create_response = auth_client.post(
            REPLAY_SESSION_PATH,
            data={
                "project_id": str(project.id),
                "replay_type": "session",
                "ids": [str(uuid.uuid4())],
                "select_all": False,
            },
            format="json",
        )
        assert create_response.status_code == status.HTTP_400_BAD_REQUEST

        list_response = auth_client.get(
            REPLAY_SESSION_PATH,
            data={"project_id": str(project.id)},
        )
        assert list_response.status_code == status.HTTP_200_OK
        assert list_response.json()["results"] == []

        detail_response = auth_client.get(f"{REPLAY_SESSION_PATH}{replay_session.id}/")
        assert detail_response.status_code == status.HTTP_404_NOT_FOUND

        eval_configs_response = auth_client.get(
            f"{REPLAY_SESSION_PATH}eval-configs/",
            data={"project_id": str(project.id)},
        )
        assert eval_configs_response.status_code == status.HTTP_404_NOT_FOUND


MANAGED = "An environment manages this agent; change it from there"
# A new name and description, so generating would write the linked agent.
RENAMED = {
    "agent_name": "Renamed from replay",
    "agent_description": "Rewritten from replay",
    "scenario_name": "Replay Scenario",
    "agent_type": "text",
    "generate_graph": False,
}


def _linked_agent(project, workspace, owner, *, with_provider=True, production=False):
    """An agent linked to the project; ``owner`` is who made it.

    ``with_provider`` links it through a live Observe provider on the project,
    ``production`` through ``production_project``.
    """
    provider = (
        ObservabilityProvider.objects.create(
            project=project,
            provider=ProviderChoices.OTHERS,
            organization=project.organization,
            workspace=workspace,
        )
        if with_provider
        else None
    )
    agent = AgentDefinition.objects.create(
        agent_name="Code Agent",
        description="Agent description",
        production_project=project if production else None,
        agent_type="text",
        inbound=True,
        organization=project.organization,
        workspace=workspace,
        languages=["en"],
        observability_provider=provider,
    )
    version = agent.create_version("Initial", "First version", status="active")
    if owner is not None:
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=agent.organization,
            workspace=agent.workspace,
            hash="sha256:" + "e" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
            agent_payload={"definition_owner": owner},
        )
    return agent


def _init_replay_session(project, trace_session):
    return ReplaySession.no_workspace_objects.create(
        project=project,
        replay_type="session",
        ids=[str(trace_session.id)],
        select_all=False,
        current_step=ReplaySessionStep.INIT,
    )


def _stub_generation(monkeypatch, agent):
    """Stub the transcript read, the scenario and the workflow; returns their calls."""
    simulator_agent = SimulatorAgent.objects.create(
        name="Replay Simulator",
        prompt="Replay prompt",
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
        organization=agent.organization,
        workspace=agent.workspace,
    )
    scenario = Scenarios.objects.create(
        name="Replay Scenario",
        description="Replay scenario description",
        source="Session Replay",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=agent.organization,
        workspace=agent.workspace,
        status=StatusType.PROCESSING.value,
        agent_definition=agent,
        simulator_agent=simulator_agent,
        metadata={"created_from": "test"},
    )
    calls = []
    monkeypatch.setattr(
        "tracer.views.replay_session.get_transcripts", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.create_scenario",
        lambda **kwargs: calls.append("scenario") or scenario,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        lambda **kwargs: calls.append("workflow") or "workflow-test",
    )
    return calls


def _stored(agent):
    """The agent's row and its versions."""
    versions = AgentVersion.no_workspace_objects.filter(agent_definition=agent)
    return (
        AgentDefinition.no_workspace_objects.filter(pk=agent.pk).values().get(),
        list(versions.order_by("version_number").values()),
    )


@pytest.mark.django_db
def test_generate_scenario_refuses_an_agent_an_environment_made(
    auth_client, observe_project, trace_session, workspace, monkeypatch
):
    agent = _linked_agent(observe_project, workspace, owner="environment")
    replay_session = _init_replay_session(observe_project, trace_session)
    calls = _stub_generation(monkeypatch, agent)
    before = _stored(agent)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", MANAGED)
    assert _stored(agent) == before
    assert calls == []
    replay_session.refresh_from_db()
    assert replay_session.current_step == ReplaySessionStep.INIT
    assert replay_session.agent_definition_id is None
    assert replay_session.scenario_id is None


@pytest.mark.django_db
def test_generate_scenario_refuses_an_agent_an_environment_made_with_its_own_values(
    auth_client, observe_project, trace_session, workspace, monkeypatch
):
    # Nothing would change, and it is still refused: the refusal does not wait for
    # a change.
    agent = _linked_agent(observe_project, workspace, owner="environment")
    replay_session = _init_replay_session(observe_project, trace_session)
    calls = _stub_generation(monkeypatch, agent)
    before = _stored(agent)
    unchanged = {
        **RENAMED,
        "agent_name": agent.agent_name,
        "agent_description": agent.description,
        "agent_type": agent.agent_type,
    }

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=unchanged,
        format="json",
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", MANAGED)
    assert _stored(agent) == before
    assert calls == []
    replay_session.refresh_from_db()
    assert replay_session.current_step == ReplaySessionStep.INIT
    assert replay_session.agent_definition_id is None
    assert replay_session.scenario_id is None


@pytest.mark.django_db
@pytest.mark.parametrize("owner", [None, "connected"])
def test_generate_scenario_still_updates_an_agent_no_environment_made(
    auth_client, observe_project, trace_session, workspace, monkeypatch, owner
):
    agent = _linked_agent(observe_project, workspace, owner=owner)
    replay_session = _init_replay_session(observe_project, trace_session)
    calls = _stub_generation(monkeypatch, agent)
    _, versions_before = _stored(agent)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    row, versions = _stored(agent)
    assert row["agent_name"] == RENAMED["agent_name"]
    assert row["description"] == RENAMED["agent_description"]
    assert len(versions) == len(versions_before) + 1
    assert versions[-1]["status"] == AgentVersion.StatusChoices.ACTIVE
    assert versions[-1]["commit_message"] == "Updated from replay session"
    assert calls == ["scenario", "workflow"]
    replay_session.refresh_from_db()
    assert replay_session.agent_definition_id == agent.id


def _stray_replay_agent(project, workspace):
    """An agent an earlier replay on the project created and attached."""
    stray = AgentDefinition.objects.create(
        agent_name="Stray replay agent",
        description="Stray",
        agent_type="text",
        inbound=True,
        organization=project.organization,
        workspace=workspace,
        languages=["en"],
    )
    stray.create_version("Initial", "First version", status="active")
    ReplaySession.no_workspace_objects.create(
        project=project,
        replay_type="session",
        ids=[],
        select_all=False,
        current_step=ReplaySessionStep.GENERATING,
        agent_definition=stray,
    )
    return stray


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("owner", "with_provider", "production", "editable"),
    [
        (None, False, True, False),
        (None, True, False, True),
        (None, True, True, True),
        ("environment", True, False, False),
        ("environment", True, True, False),
    ],
    ids=[
        "production-only",
        "provider-only",
        "hosted-production",
        "environment-provider-only",
        "environment-hosted-production",
    ],
)
def test_replay_session_recognises_linked_agent(
    auth_client,
    observe_project,
    trace_session,
    workspace,
    owner,
    with_provider,
    production,
    editable,
):
    # An agent an environment manages is never editable here: generate-scenario
    # refuses it with 409 managed_by_environment.
    agent = _linked_agent(
        observe_project,
        workspace,
        owner=owner,
        with_provider=with_provider,
        production=production,
    )

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            "project_id": str(observe_project.id),
            "replay_type": "session",
            "ids": [str(trace_session.id)],
            "select_all": False,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    created = result(response)
    assert created["exists"] is True
    assert created["agent_definition_id"] == str(agent.id)
    assert created["suggestions"]["agent_name"] == agent.agent_name
    assert created["suggestions"]["agent_editable"] is editable


@pytest.mark.django_db
def test_replay_create_then_generate_keeps_production_linked_agent(
    auth_client, observe_project, trace_session, workspace, monkeypatch
):
    agent = _linked_agent(
        observe_project, workspace, owner=None, with_provider=False, production=True
    )
    calls = _stub_generation(monkeypatch, agent)
    before = _stored(agent)
    agents_before = AgentDefinition.no_workspace_objects.filter(
        organization=observe_project.organization
    ).count()

    created = result(
        auth_client.post(
            REPLAY_SESSION_PATH,
            data={
                "project_id": str(observe_project.id),
                "replay_type": "session",
                "ids": [str(trace_session.id)],
                "select_all": False,
            },
            format="json",
        )
    )
    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{created['id']}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert result(response)["agent_definition_id"] == str(agent.id)
    assert _stored(agent) == before
    assert (
        AgentDefinition.no_workspace_objects.filter(
            organization=observe_project.organization
        ).count()
        == agents_before
    )
    assert calls == ["scenario", "workflow"]


@pytest.mark.django_db
@pytest.mark.parametrize("owner", [None, "connected", "environment"])
def test_generate_scenario_reuses_production_linked_agent_unchanged(
    auth_client, observe_project, trace_session, workspace, monkeypatch, owner
):
    agent = _linked_agent(
        observe_project, workspace, owner=owner, with_provider=False, production=True
    )
    replay_session = _init_replay_session(observe_project, trace_session)
    calls = _stub_generation(monkeypatch, agent)
    before = _stored(agent)
    agents_before = AgentDefinition.no_workspace_objects.filter(
        organization=observe_project.organization
    ).count()

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _stored(agent) == before
    assert (
        AgentDefinition.no_workspace_objects.filter(
            organization=observe_project.organization
        ).count()
        == agents_before
    )
    assert calls == ["scenario", "workflow"]
    replay_session.refresh_from_db()
    assert replay_session.agent_definition_id == agent.id


@pytest.mark.django_db
@pytest.mark.parametrize("owner", [None, "connected", "environment"])
def test_generate_scenario_production_link_beats_stray_replay_agent(
    auth_client, observe_project, trace_session, workspace, monkeypatch, owner
):
    agent = _linked_agent(observe_project, workspace, owner=owner, production=True)
    stray = _stray_replay_agent(observe_project, workspace)
    replay_session = _init_replay_session(observe_project, trace_session)
    calls = _stub_generation(monkeypatch, agent)
    before, stray_before = _stored(agent), _stored(stray)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _stored(agent) == before
    assert _stored(stray) == stray_before
    assert calls == ["scenario", "workflow"]
    replay_session.refresh_from_db()
    assert replay_session.agent_definition_id == agent.id


@pytest.mark.django_db
@pytest.mark.parametrize("owner", [None, "connected", "environment"])
def test_generate_scenario_hosted_production_link_keeps_update_rules(
    auth_client, observe_project, trace_session, workspace, monkeypatch, owner
):
    # A hosted agent with a live provider on the project was already resolved
    # before production links counted; adding the production link keeps its rules.
    agent = _linked_agent(observe_project, workspace, owner=owner, production=True)
    replay_session = _init_replay_session(observe_project, trace_session)
    _stub_generation(monkeypatch, agent)
    _, versions_before = _stored(agent)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    row, versions = _stored(agent)
    if owner == "environment":
        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        assert response.json()["code"] == "managed_by_environment"
        assert len(versions) == len(versions_before)
    else:
        assert response.status_code == status.HTTP_200_OK, response.content
        assert row["agent_name"] == RENAMED["agent_name"]
        assert len(versions) == len(versions_before) + 1


def _create_replay(auth_client, project, ids, replay_type="session"):
    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            "project_id": str(project.id),
            "replay_type": replay_type,
            "ids": ids,
            "select_all": False,
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    return result(response)


@pytest.mark.django_db
@pytest.mark.parametrize("production", [False, True], ids=["provider-only", "hosted"])
@pytest.mark.parametrize("owner", [None, "connected", "environment"])
def test_replay_create_then_generate_keeps_linked_agent_that_displaces_stray(
    auth_client,
    observe_project,
    trace_session,
    workspace,
    monkeypatch,
    owner,
    production,
):
    # Create attaches the linked agent to the new session; generate-scenario must
    # still reuse it unchanged, as create told the client.
    stray = _stray_replay_agent(observe_project, workspace)
    agent = _linked_agent(
        observe_project, workspace, owner=owner, production=production
    )
    calls = _stub_generation(monkeypatch, agent)
    before, stray_before = _stored(agent), _stored(stray)

    created = _create_replay(auth_client, observe_project, [str(trace_session.id)])
    assert created["agent_definition_id"] == str(agent.id)
    assert created["suggestions"]["agent_editable"] is False

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{created['id']}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert result(response)["agent_definition_id"] == str(agent.id)
    assert _stored(agent) == before
    assert _stored(stray) == stray_before
    assert calls == ["scenario", "workflow"]

    again = _create_replay(auth_client, observe_project, [str(trace_session.id)])
    assert again["suggestions"]["agent_editable"] is False


@pytest.mark.django_db
def test_voice_replay_does_not_copy_a_disabled_provider_agent(
    auth_client, observe_project, session_trace, workspace, monkeypatch
):
    # A disabled provider does not link its agent, so replay makes a new one and
    # carries neither its description nor its API key.
    provider = ObservabilityProvider.objects.create(
        project=observe_project,
        provider=ProviderChoices.VAPI,
        organization=observe_project.organization,
        workspace=workspace,
        enabled=False,
    )
    disabled = AgentDefinition.objects.create(
        agent_name="Disabled provider agent",
        description="Disabled provider description",
        agent_type="voice",
        provider="vapi",
        api_key="disabled-provider-test-value",
        inbound=True,
        organization=observe_project.organization,
        workspace=workspace,
        languages=["en"],
        observability_provider=provider,
    )
    span = _ch_conversation_span(json.dumps(_VAPI_RAW_LOG))
    reader = MagicMock()
    reader.__enter__ = lambda s: s
    reader.scalar_metrics_by_trace_ids.return_value = [span]
    reader.list_by_trace.return_value = [span]
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    _stub_generation(monkeypatch, disabled)

    created = _create_replay(
        auth_client, observe_project, [str(session_trace.id)], replay_type="trace"
    )
    assert created["exists"] is False
    assert created["suggestions"]["agent_type"] == "voice"
    assert created["suggestions"]["agent_description"] == ""

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{created['id']}/generate-scenario/",
        data={**RENAMED, "agent_type": "voice", "agent_description": ""},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    new_agent = AgentDefinition.objects.get(pk=result(response)["agent_definition_id"])
    assert new_agent.pk != disabled.pk
    assert not new_agent.api_key
    assert new_agent.description == ""


@pytest.mark.django_db
def test_generate_scenario_passes_no_of_rows_limit_to_get_transcripts(
    auth_client, observe_project, trace_session, workspace, monkeypatch
):
    agent = _linked_agent(observe_project, workspace, owner=None)
    replay_session = _init_replay_session(observe_project, trace_session)
    _stub_generation(monkeypatch, agent)
    recorded: dict = {}

    def record_get_transcripts(**kwargs):
        recorded.update(kwargs)
        return None

    monkeypatch.setattr(
        "tracer.views.replay_session.get_transcripts", record_get_transcripts
    )

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data={**RENAMED, "no_of_rows": 10},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert recorded["limit"] == 10


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("trace_ids_read", "expected"),
    [
        ({"return_value": {}}, status.HTTP_400_BAD_REQUEST),
        (
            {"side_effect": ConnectionError("unreachable")},
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ),
    ],
    ids=["no-transcript", "failed-read"],
)
def test_generate_scenario_needs_a_transcript_of_the_picked_sessions(
    auth_client,
    observe_project,
    trace_session,
    workspace,
    monkeypatch,
    trace_ids_read,
    expected,
):
    from tracer.utils.replay_session import get_transcripts

    agent = _linked_agent(observe_project, workspace, owner=None)
    replay_session = _init_replay_session(observe_project, trace_session)
    calls = _stub_generation(monkeypatch, agent)
    # Real transcript read over a ClickHouse that holds no span of the pick.
    monkeypatch.setattr("tracer.views.replay_session.get_transcripts", get_transcripts)
    picked = str(trace_session.id)
    reader = MagicMock()
    reader.__enter__ = lambda s: s
    reader.__exit__ = MagicMock(return_value=False)
    reader.resolve_ids.return_value = ({picked: [picked]}, {picked: picked})
    reader.session_trace_ids_map.configure_mock(**trace_ids_read)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == expected, response.content
    refused = "No transcripts were found" in response.content.decode()
    assert refused is (expected == status.HTTP_400_BAD_REQUEST)
    assert calls == []
    replay_session.refresh_from_db()
    assert replay_session.current_step == ReplaySessionStep.INIT
    assert replay_session.scenario_id is None


@pytest.mark.django_db
def test_generate_scenario_takes_a_trace_select_all_without_transcripts(
    auth_client, observe_project, workspace, monkeypatch
):
    # The ids of a select-all are the rows left out, so none of them is missing.
    from tracer.utils.replay_session import get_transcripts

    agent = _linked_agent(observe_project, workspace, owner=None)
    replay_session = ReplaySession.no_workspace_objects.create(
        project=observe_project,
        replay_type="trace",
        ids=[str(uuid.uuid4())],
        select_all=True,
        current_step=ReplaySessionStep.INIT,
    )
    calls = _stub_generation(monkeypatch, agent)
    monkeypatch.setattr("tracer.views.replay_session.get_transcripts", get_transcripts)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert calls == ["scenario", "workflow"]


@pytest.mark.django_db
def test_generate_scenario_refuses_a_legacy_session_select_all_row(
    auth_client, observe_project, trace_session, workspace, monkeypatch
):
    agent = _linked_agent(observe_project, workspace, owner=None)
    replay_session = ReplaySession.no_workspace_objects.create(
        project=observe_project,
        replay_type="session",
        ids=[str(trace_session.id)],
        select_all=True,
        current_step=ReplaySessionStep.INIT,
    )
    calls = _stub_generation(monkeypatch, agent)

    def never(**_kwargs):
        raise AssertionError("get_transcripts must not run")

    monkeypatch.setattr("tracer.views.replay_session.get_transcripts", never)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "This page is out of date." in response.content.decode()
    assert calls == []
    replay_session.refresh_from_db()
    assert replay_session.current_step == ReplaySessionStep.INIT
    assert replay_session.scenario_id is None


@pytest.mark.django_db
def test_generate_scenario_marks_scenario_failed_on_confirmed_absent_workflow_and_retry(
    auth_client, observe_project, trace_session, workspace, monkeypatch
):
    from tfc.temporal.eval_tasks.client import WF_ABSENT

    agent = _linked_agent(observe_project, workspace, owner=None)
    replay_session = _init_replay_session(observe_project, trace_session)
    monkeypatch.setattr(
        "tracer.views.replay_session.get_transcripts", lambda **kwargs: None
    )

    def fail_start(**_kwargs):
        raise RuntimeError("Blob data size exceeds limit")

    async def describe_absent(_wf_id):
        return WF_ABSENT

    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        fail_start,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.describe_insight_run_async",
        describe_absent,
    )

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    replay_session.refresh_from_db()
    failed_scenario_id = replay_session.scenario_id
    assert failed_scenario_id is not None
    assert replay_session.current_step == ReplaySessionStep.INIT
    failed_scenario = Scenarios.objects.get(id=failed_scenario_id)
    assert failed_scenario.status == StatusType.FAILED.value
    assert failed_scenario.metadata.get("failure_reason")

    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        lambda **_kwargs: "workflow-retry",
    )
    retry = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert retry.status_code == status.HTTP_200_OK, retry.content
    replay_session.refresh_from_db()
    assert replay_session.scenario_id != failed_scenario_id
    assert (
        Scenarios.objects.filter(
            agent_definition=agent, status=StatusType.PROCESSING.value
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_generate_scenario_keeps_processing_when_workflow_is_progressing(
    auth_client, observe_project, trace_session, workspace, monkeypatch
):
    from tfc.temporal.eval_tasks.client import WF_PROGRESSING

    _linked_agent(observe_project, workspace, owner=None)
    replay_session = _init_replay_session(observe_project, trace_session)
    monkeypatch.setattr(
        "tracer.views.replay_session.get_transcripts", lambda **kwargs: None
    )

    def fail_start(**_kwargs):
        raise RuntimeError("transient start timeout")

    async def describe_running(_wf_id):
        return WF_PROGRESSING

    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        fail_start,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.describe_insight_run_async",
        describe_running,
    )

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    replay_session.refresh_from_db()
    assert replay_session.current_step == ReplaySessionStep.GENERATING
    scenario = Scenarios.objects.get(id=replay_session.scenario_id)
    assert scenario.status == StatusType.PROCESSING.value


@pytest.mark.django_db
@pytest.mark.parametrize("describe_exc_kind", ["rpc_deadline", "timeout"])
def test_generate_scenario_keeps_processing_when_describe_raises(
    auth_client,
    observe_project,
    trace_session,
    workspace,
    monkeypatch,
    describe_exc_kind,
):
    from unittest.mock import MagicMock

    from temporalio.service import RPCError, RPCStatusCode

    _linked_agent(observe_project, workspace, owner=None)
    replay_session = _init_replay_session(observe_project, trace_session)
    monkeypatch.setattr(
        "tracer.views.replay_session.get_transcripts", lambda **kwargs: None
    )

    def fail_start(**_kwargs):
        raise RuntimeError("start failed")

    async def describe_raises(_wf_id):
        if describe_exc_kind == "rpc_deadline":
            raise RPCError("deadline", RPCStatusCode.DEADLINE_EXCEEDED, b"")
        raise TimeoutError("bridge timed out")

    log_mock = MagicMock()
    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        fail_start,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.describe_insight_run_async",
        describe_raises,
    )
    monkeypatch.setattr("tracer.views.replay_session.logger.exception", log_mock)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    replay_session.refresh_from_db()
    assert replay_session.current_step == ReplaySessionStep.GENERATING
    scenario = Scenarios.objects.get(id=replay_session.scenario_id)
    assert scenario.status == StatusType.PROCESSING.value
    assert any(
        call.args and call.args[0] == "Could not mark replay scenario failed"
        for call in log_mock.call_args_list
    )


@pytest.mark.django_db
def test_generate_scenario_logs_original_error_when_fail_cleanup_raises_db_error(
    auth_client, observe_project, trace_session, workspace, monkeypatch
):
    from unittest.mock import MagicMock

    from django.db import DatabaseError

    from tfc.temporal.eval_tasks.client import WF_ABSENT

    _linked_agent(observe_project, workspace, owner=None)
    replay_session = _init_replay_session(observe_project, trace_session)
    monkeypatch.setattr(
        "tracer.views.replay_session.get_transcripts", lambda **kwargs: None
    )

    def fail_start(**_kwargs):
        raise RuntimeError("original start failure")

    async def describe_absent(_wf_id):
        return WF_ABSENT

    def fail_cleanup(_scenario, _error):
        raise DatabaseError("db unavailable")

    log_mock = MagicMock()
    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        fail_start,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.describe_insight_run_async",
        describe_absent,
    )
    monkeypatch.setattr(
        "tracer.views.replay_session.fail_replay_scenario", fail_cleanup
    )
    monkeypatch.setattr("tracer.views.replay_session.logger.exception", log_mock)

    response = auth_client.post(
        f"{REPLAY_SESSION_PATH}{replay_session.id}/generate-scenario/",
        data=RENAMED,
        format="json",
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert any(
        call.args
        and call.args[0] == "Error generating scenario"
        and "original start failure" in str(call.kwargs.get("error", ""))
        for call in log_mock.call_args_list
    )


# --- Select-all replays the grid's filtered set minus the rows left out ---

RESOLVER_PATH = "model_hub.services.bulk_selection.resolve_filtered_session_ids"


def _last_week_filter() -> list[dict]:
    now = datetime.now(UTC)
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [
                    (now - timedelta(days=7)).isoformat(),
                    now.isoformat(),
                ],
            },
        }
    ]


def _session_with_trace(project, name):
    session = TraceSession.objects.create(project=project, name=name)
    Trace.objects.create(
        project=project,
        session=session,
        name=f"{name} trace",
        input={"prompt": name},
        output={"response": name},
    )
    return session


def _resolver_returning(monkeypatch, ids, *, truncated=False, calls=None):
    from model_hub.services.bulk_selection import ResolveResult

    def fake(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return ResolveResult(ids=ids, total_matching=len(ids), truncated=truncated)

    monkeypatch.setattr(RESOLVER_PATH, fake)


def _select_all_body(project, ids, filters=None):
    body = {
        "project_id": str(project.id),
        "replay_type": "session",
        "select_all": True,
        "ids": [str(i) for i in ids],
    }
    if filters is not None:
        body["filters"] = filters
    return body


@pytest.mark.django_db
def test_select_all_replays_only_the_filtered_sessions_minus_exclusions(
    auth_client, observe_project, workspace, user, monkeypatch
):
    from tracer.utils.replay_session import MAX_REPLAY_SELECT_ALL_SESSIONS

    excluded = _session_with_trace(observe_project, "S1")
    kept_a = _session_with_trace(observe_project, "S2")
    kept_b = _session_with_trace(observe_project, "S3")
    _session_with_trace(observe_project, "S4")  # outside the filter
    filters = _last_week_filter()
    calls: list[dict] = []
    _resolver_returning(monkeypatch, [kept_a.id, kept_b.id], calls=calls)
    # Both read ClickHouse; the test keeps to PG traces.
    monkeypatch.setattr(
        "tracer.utils.replay_session._is_voice_trace_query", lambda _q: False
    )
    for owner in ("tracer.utils.replay_session", "tracer.views.replay_session"):
        monkeypatch.setattr(f"{owner}._session_alias_map", lambda *_a, **_k: {})
    monkeypatch.setattr(
        "tracer.utils.replay_session._get_transcripts_from_session_query",
        lambda q, aliases=None: {
            str(sid): [{"input": "hi", "output": "hello"}]
            for sid in q.values_list("session_id", flat=True)
        },
    )

    create = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, [excluded.id], filters),
        format="json",
    )

    assert create.status_code == status.HTTP_201_CREATED, create.content
    assert len(calls) == 1
    call = calls[0]
    # The validated filter list as sent (the field may only canonicalise it).
    assert [f["column_id"] for f in call["filters"]] == ["created_at"]
    assert call["filters"][0]["filter_config"]["filter_op"] == "between"
    assert call["exclude_ids"] == [str(excluded.id)]
    assert call["workspace"] is None
    assert call["cap"] == MAX_REPLAY_SELECT_ALL_SESSIONS
    assert call["user"] == user
    created = result(create)
    expected_ids = [str(kept_a.id), str(kept_b.id)]
    assert created["ids"] == expected_ids
    assert created["select_all"] is False
    assert created["selected_count"] == 2
    row = ReplaySession.no_workspace_objects.get(id=created["id"])
    assert row.ids == expected_ids
    assert row.select_all is False

    agent = _linked_agent(observe_project, workspace, owner=None)
    _stub_generation(monkeypatch, agent)
    # Real transcript read over the stored ids.
    from tracer.utils.replay_session import get_transcripts

    monkeypatch.setattr("tracer.views.replay_session.get_transcripts", get_transcripts)
    workflow_data: list[dict] = []
    monkeypatch.setattr(
        "tracer.views.replay_session.start_create_graph_scenario_workflow_sync",
        lambda **kwargs: (
            workflow_data.append(kwargs["validated_data"]) or "workflow-test"
        ),
    )

    generate = auth_client.post(
        f"{REPLAY_SESSION_PATH}{created['id']}/generate-scenario/",
        data={**RENAMED, "no_of_rows": 20},
        format="json",
    )

    assert generate.status_code == status.HTTP_200_OK, generate.content
    assert result(generate)["selected_count"] == 2
    assert set(workflow_data[0]["transcripts"]) == set(expected_ids)


@pytest.mark.django_db
def test_select_all_over_the_cap_is_refused(auth_client, observe_project, monkeypatch):
    from tracer.utils.replay_session import MAX_REPLAY_SELECT_ALL_SESSIONS

    _resolver_returning(monkeypatch, [uuid.uuid4()], truncated=True)

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, [], _last_week_filter()),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert f"{MAX_REPLAY_SELECT_ALL_SESSIONS:,} sessions" in response.content.decode()
    assert not ReplaySession.no_workspace_objects.filter(
        project=observe_project
    ).exists()


@pytest.mark.django_db
def test_select_all_matching_nothing_is_refused(
    auth_client, observe_project, monkeypatch
):
    _resolver_returning(monkeypatch, [])

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, [], _last_week_filter()),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "No sessions match this selection." in response.content.decode()
    assert not ReplaySession.no_workspace_objects.filter(
        project=observe_project
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    ["read_incomplete", "ambiguous_identity", "deadline"],
)
def test_select_all_that_cannot_be_read_completely_is_refused(
    auth_client, observe_project, monkeypatch, error
):
    from model_hub.services.bulk_selection import (
        BulkSelectionAmbiguousIdentity,
        BulkSelectionReadIncomplete,
    )

    exc = {
        "read_incomplete": BulkSelectionReadIncomplete("read_incomplete"),
        "ambiguous_identity": BulkSelectionAmbiguousIdentity("ambiguous"),
        "deadline": ReadDeadlineExceeded("deadline"),
    }[error]

    def boom(**_kwargs):
        raise exc

    monkeypatch.setattr(RESOLVER_PATH, boom)

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, [], _last_week_filter()),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "could not be read completely" in response.content.decode()
    assert not ReplaySession.no_workspace_objects.filter(
        project=observe_project
    ).exists()


@pytest.mark.django_db
def test_select_all_takes_a_session_numeric_membership_filter(
    auth_client, observe_project, monkeypatch
):
    # The sessions grid accepts numeric in/not_in on session aggregates.
    session = _session_with_trace(observe_project, "S1")
    calls: list[dict] = []
    _resolver_returning(monkeypatch, [session.id], calls=calls)
    monkeypatch.setattr(
        "tracer.utils.replay_session._is_voice_trace_query", lambda _q: False
    )
    filters = _last_week_filter() + [
        {
            "column_id": "total_cost",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "number",
                "filter_op": "in",
                "filter_value": [0.5, 1],
            },
        }
    ]

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, [], filters),
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert [f["column_id"] for f in calls[0]["filters"]] == [
        "created_at",
        "total_cost",
    ]
    assert calls[0]["filters"][1]["filter_config"]["filter_op"] == "in"


@pytest.mark.django_db
def test_select_all_resolver_value_error_is_refused_with_its_message(
    auth_client, observe_project, monkeypatch
):
    def refuse(**_kwargs):
        raise ValueError("This filter needs a signed-in user.")

    monkeypatch.setattr(RESOLVER_PATH, refuse)

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, [], _last_week_filter()),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "This filter needs a signed-in user." in response.content.decode()
    assert not ReplaySession.no_workspace_objects.filter(
        project=observe_project
    ).exists()


@pytest.mark.django_db
def test_filters_on_a_trace_select_all_are_refused(
    auth_client, observe_project, monkeypatch
):
    def never(**_kwargs):
        raise AssertionError("resolver must not run")

    monkeypatch.setattr(RESOLVER_PATH, never)

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            **_select_all_body(observe_project, [], []),
            "replay_type": "trace",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not ReplaySession.no_workspace_objects.filter(
        project=observe_project
    ).exists()


@pytest.mark.django_db
def test_filters_without_select_all_are_refused(
    auth_client, observe_project, trace_session
):
    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            "project_id": str(observe_project.id),
            "replay_type": "session",
            "ids": [str(trace_session.id)],
            "select_all": False,
            "filters": [],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_session_select_all_without_filters_asks_for_a_reload(
    auth_client, observe_project, monkeypatch
):
    def never(**_kwargs):
        raise AssertionError("resolver must not run")

    monkeypatch.setattr(RESOLVER_PATH, never)

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, []),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "This page is out of date." in response.content.decode()
    assert not ReplaySession.no_workspace_objects.filter(
        project=observe_project
    ).exists()


@pytest.mark.django_db
def test_select_all_with_an_empty_filter_list_is_accepted(
    auth_client, observe_project, monkeypatch
):
    session = _session_with_trace(observe_project, "S1")
    calls: list[dict] = []
    _resolver_returning(monkeypatch, [session.id], calls=calls)
    monkeypatch.setattr(
        "tracer.utils.replay_session._is_voice_trace_query", lambda _q: False
    )

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, [], []),
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert calls[0]["filters"] == []
    assert result(response)["selected_count"] == 1


@pytest.mark.django_db
def test_select_all_with_a_time_bound_passes_filters_unchanged(
    auth_client, observe_project, monkeypatch
):
    session = _session_with_trace(observe_project, "S1")
    calls: list[dict] = []
    _resolver_returning(monkeypatch, [session.id], calls=calls)
    monkeypatch.setattr(
        "tracer.utils.replay_session._is_voice_trace_query", lambda _q: False
    )

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data=_select_all_body(observe_project, [], _last_week_filter()),
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    sent = calls[0]["filters"]
    assert [f["column_id"] for f in sent] == ["created_at"]
    assert len(sent) == 1


@pytest.mark.django_db
def test_explicit_pick_does_not_resolve_and_counts_the_picks(
    auth_client, observe_project, monkeypatch
):
    def never(**_kwargs):
        raise AssertionError("resolver must not run")

    monkeypatch.setattr(RESOLVER_PATH, never)
    picks = [uuid.uuid4(), uuid.uuid4()]

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            "project_id": str(observe_project.id),
            "replay_type": "session",
            "ids": [str(i) for i in picks],
            "select_all": False,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert result(response)["selected_count"] == len(picks)


@pytest.mark.django_db
def test_create_response_matches_its_declared_schema(auth_client, observe_project):
    from tracer.serializers.replay_session import (
        CreateReplaySessionResponseSerializer,
        ReplaySessionSuggestionsSerializer,
    )

    response = auth_client.post(
        REPLAY_SESSION_PATH,
        data={
            "project_id": str(observe_project.id),
            "replay_type": "session",
            "ids": [str(uuid.uuid4())],
            "select_all": False,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    payload = result(response)
    assert set(payload) == set(CreateReplaySessionResponseSerializer().fields)
    assert set(payload["suggestions"]) <= set(
        ReplaySessionSuggestionsSerializer().fields
    )

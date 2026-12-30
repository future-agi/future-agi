"""Scenario creation only uses same-organization versions of the chosen agent."""

import json
import sys
import uuid
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from accounts.models import Organization
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, AgentVersion, Scenarios, SimulatorAgent
from simulate.serializers.requests.scenarios import ScenarioCreateRequestSerializer
from simulate.views.scenarios import CreateScenarioView
from tfc.temporal.simulate import activities

FIELD = "agent_definition_version_id"
REFUSED = "Agent version not found or not accessible."
OTHER_SNAPSHOT = "synthetic-snapshot-of-another-agent"
OUT_OF_SCOPE = [
    "other_organization",
    "other_agent",
    "other_organization_same_agent",
    "deleted",
    "unknown",
]
GRAPH = {"nodes": [{"id": "start"}, {"id": "end"}], "edges": []}


def _agent(organization, workspace=None):
    return AgentDefinition.objects.create(
        agent_name="Scope Agent",
        description="Synthetic agent",
        agent_type="text",
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


def _version(agent, *, organization=None, number=1, text=OTHER_SNAPSHOT, **extra):
    return AgentVersion.objects.create(
        agent_definition=agent,
        organization=organization or agent.organization,
        workspace=agent.workspace,
        version_number=number,
        description="Synthetic version",
        configuration_snapshot={"description": text},
        **extra,
    )


@pytest.fixture
def scope(organization, workspace, user):
    """The caller's agent and version, and version ids outside that scope."""
    other = Organization.objects.create(name="Second organization")
    agent = _agent(organization, workspace)
    other_agent = _agent(other)
    versions = {
        "other_organization": _version(other_agent),
        "other_agent": _version(_agent(organization, workspace)),
        "other_organization_same_agent": _version(agent, organization=other, number=2),
        "deleted": _version(agent, number=3, deleted=True),
    }
    ids = {name: version.id for name, version in versions.items()}
    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        user=user,
        agent=agent,
        other_agent=other_agent,
        version=_version(agent, text="own snapshot"),
        ids={**ids, "unknown": uuid.uuid4()},
    )


def _payload(agent, **extra):
    return {
        "name": "Version scope scenario",
        "kind": "graph",
        "graph": GRAPH,
        "agent_definition_id": str(agent.id),
        **extra,
    }


def _serializer(scope, data):
    request = SimpleNamespace(
        organization=scope.organization, workspace=scope.workspace, user=scope.user
    )
    return ScenarioCreateRequestSerializer(data=data, context={"request": request})


# ---------------------------------------------------------------------------
# Request serializer
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("case", OUT_OF_SCOPE)
def test_serializer_refuses_a_version_outside_the_scope(scope, case):
    version_id = str(scope.ids[case])

    serializer = _serializer(scope, _payload(scope.agent, **{FIELD: version_id}))

    assert not serializer.is_valid()
    assert list(serializer.errors) == [FIELD]
    assert version_id not in str(serializer.errors)


@pytest.mark.django_db
def test_serializer_refuses_a_version_without_an_agent(scope):
    data = _payload(
        scope.agent,
        source_type="prompt",
        **{FIELD: str(scope.version.id)},
    )
    del data["agent_definition_id"]

    serializer = _serializer(scope, data)

    assert not serializer.is_valid()
    assert list(serializer.errors) == [FIELD]


@pytest.mark.django_db
def test_serializer_accepts_a_version_of_the_chosen_agent(scope):
    data = _payload(scope.agent, **{FIELD: str(scope.version.id)})

    serializer = _serializer(scope, data)

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data[FIELD] == scope.version.id


@pytest.mark.django_db
@pytest.mark.parametrize("extra", [{}, {FIELD: None}], ids=["omitted", "null"])
def test_serializer_accepts_no_version(scope, extra):
    serializer = _serializer(scope, _payload(scope.agent, **extra))

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data.get(FIELD) is None


# ---------------------------------------------------------------------------
# Create API
# ---------------------------------------------------------------------------


@pytest.fixture
def post_scenario(auth_client):
    """Post to the create API; return the response and the workflow starter."""

    def post(payload):
        starter = f"start_create_{payload['kind']}_scenario_workflow_sync"
        with (
            patch("tfc.ee_gating.check_ee_feature", return_value=None),
            patch(f"simulate.views.scenarios.{starter}") as start,
        ):
            response = auth_client.post(
                "/simulate/scenarios/create/", payload, format="json"
            )
        return response, start

    return post


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["graph", "script"])
@pytest.mark.parametrize("case", OUT_OF_SCOPE)
def test_api_refuses_a_version_outside_the_scope(scope, post_scenario, case, kind):
    version_id = str(scope.ids[case])
    payload = _payload(scope.agent, **{FIELD: version_id, "kind": kind})
    if kind == "script":
        del payload["graph"]
        payload["script_url"] = "https://example.com/script.txt"

    response, start = post_scenario(payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.content.decode()
    assert version_id not in body
    assert OTHER_SNAPSHOT not in body
    start.assert_not_called()
    assert not Scenarios.no_workspace_objects.filter(name=payload["name"]).exists()
    assert not SimulatorAgent.no_workspace_objects.filter(
        name=payload["name"],
    ).exists()


@pytest.mark.integration
def test_api_starts_the_workflow_with_a_version_of_the_chosen_agent(
    scope, post_scenario
):
    payload = _payload(scope.agent, **{FIELD: str(scope.version.id)})

    response, start = post_scenario(payload)

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    start.assert_called_once()
    sent = start.call_args.kwargs["validated_data"]
    assert sent[FIELD] == scope.version.id
    scenario = Scenarios.no_workspace_objects.get(name=payload["name"])
    assert scenario.metadata[FIELD] == str(scope.version.id)


@pytest.mark.integration
@pytest.mark.parametrize("extra", [{}, {FIELD: None}], ids=["omitted", "null"])
def test_api_starts_the_workflow_without_a_version(scope, post_scenario, extra):
    payload = _payload(scope.agent, **extra)

    response, start = post_scenario(payload)

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    start.assert_called_once()
    scenario = Scenarios.no_workspace_objects.get(name=payload["name"])
    assert FIELD not in scenario.metadata


@pytest.mark.django_db
def test_view_stops_when_the_version_is_outside_the_scope(scope):
    request = SimpleNamespace(
        organization=scope.organization, workspace=scope.workspace, user=scope.user
    )
    data = {
        "name": "Version scope scenario",
        "agent_definition_id": scope.agent.id,
        FIELD: scope.ids["other_organization"],
    }

    with pytest.raises(Exception, match="Failed to create simulator agent"):
        CreateScenarioView()._create_simulator_agent(request, data)

    assert not SimulatorAgent.no_workspace_objects.filter(name=data["name"]).exists()


# ---------------------------------------------------------------------------
# Temporal activities
# ---------------------------------------------------------------------------


@pytest.fixture
def generator(monkeypatch):
    """Stand in for the enterprise agents, whether or not ee/ is present."""
    graph_generator = MagicMock()
    enhanced_agent = MagicMock()
    enhanced_agent.return_value = SimpleNamespace(
        serialize_agent_definition=lambda: {}, mode="text"
    )
    package = "ee.agenthub.scenario_graph"
    for name, attributes in {
        f"{package}.graph_generator": {"ConversationGraphGenerator": graph_generator},
        f"{package}.enhanced_scenarios_agent": {
            "EnhancedScenariosAgent": enhanced_agent
        },
        f"{package}.prompt": {"USER_INTENT_PROMPT": "{transcript}"},
    }.items():
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(
        activities,
        "check_synthetic_data_usage",
        lambda *args: SimpleNamespace(allowed=True),
    )
    # Keep the connection that holds this test's transaction.
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    return graph_generator


def _scenario(scope, metadata=None, agent=None):
    return Scenarios.objects.create(
        name="Version scope scenario",
        source="Processing...",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=scope.organization,
        workspace=scope.workspace,
        agent_definition=agent or scope.agent,
        status=StatusType.PROCESSING.value,
        metadata=metadata or {},
    )


def _assert_refused(result, scenario, generator):
    assert result["status"] == "FAILED"
    assert result["error"] == REFUSED
    assert OTHER_SNAPSHOT not in json.dumps(result)
    generator.assert_not_called()
    scenario.refresh_from_db()
    assert scenario.status == StatusType.FAILED.value


@pytest.mark.django_db
@pytest.mark.parametrize("case", OUT_OF_SCOPE)
def test_graph_setup_refuses_a_version_outside_the_scope(scope, generator, case):
    scenario = _scenario(scope)
    data = _payload(scope.agent, generate_graph=True, **{FIELD: str(scope.ids[case])})

    result = activities._setup_graph_scenario_sync(str(scenario.id), data)

    _assert_refused(result, scenario, generator)


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["other_organization", "other_agent"])
def test_graph_setup_refuses_an_agent_that_is_not_the_scenarios(
    scope,
    generator,
    case,
):
    """Input that names a matching agent and version still has to fit the scenario."""
    scenario = _scenario(scope)
    version = AgentVersion.no_workspace_objects.get(id=scope.ids[case])
    data = _payload(
        version.agent_definition, generate_graph=True, **{FIELD: str(version.id)}
    )

    result = activities._setup_graph_scenario_sync(str(scenario.id), data)

    _assert_refused(result, scenario, generator)


@pytest.mark.django_db
def test_another_organizations_agent_and_version_are_refused_without_a_scenario_agent(
    scope,
):
    scenario = SimpleNamespace(
        metadata={},
        agent_definition_id=None,
        organization_id=scope.organization.id,
    )
    data = {
        "agent_definition_id": str(scope.other_agent.id),
        FIELD: str(scope.ids["other_organization"]),
    }

    with pytest.raises(ValueError, match=REFUSED):
        activities._scoped_agent_version(scenario, data)


@pytest.mark.django_db
@pytest.mark.parametrize("as_text", [False, True], ids=["object", "json-text"])
@pytest.mark.parametrize("kind", ["dataset", "script", "graph", "setup"])
def test_activities_refuse_a_stored_version_outside_the_scope(
    scope, generator, kind, as_text
):
    metadata = {FIELD: str(scope.ids["other_organization"])}
    scenario = _scenario(scope, json.dumps(metadata) if as_text else metadata)
    scenario_id = str(scenario.id)
    data = _payload(scope.agent, generate_graph=True)

    if kind == "dataset":
        data["dataset_id"] = str(uuid.uuid4())
        result = activities._create_dataset_scenario_sync(
            str(scope.user.id), scenario_id, data
        )
    elif kind == "script":
        result = activities._create_script_scenario_sync(scenario_id, data)
    elif kind == "graph":
        result = activities._create_graph_scenario_sync(scenario_id, data)
    else:
        result = activities._setup_graph_scenario_sync(scenario_id, data)

    _assert_refused(result, scenario, generator)


@pytest.mark.django_db
def test_graph_setup_loads_the_version_of_the_chosen_agent(scope, generator):
    version_id = str(scope.version.id)
    scenario = _scenario(scope, {FIELD: version_id})

    result = activities._setup_graph_scenario_sync(
        str(scenario.id), _payload(scope.agent, **{FIELD: version_id})
    )

    assert result["status"] == "COMPLETED", result
    assert result["configuration_snapshot"] == {"description": "own snapshot"}


@pytest.mark.django_db
@pytest.mark.parametrize("extra", [{}, {FIELD: None}], ids=["omitted", "null"])
def test_graph_setup_without_a_version_has_no_snapshot(scope, generator, extra):
    scenario = _scenario(scope)

    result = activities._setup_graph_scenario_sync(
        str(scenario.id), _payload(scope.agent, **extra)
    )

    assert result["status"] == "COMPLETED", result
    assert result["configuration_snapshot"] is None

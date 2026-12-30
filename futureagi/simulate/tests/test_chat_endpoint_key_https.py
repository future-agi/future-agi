"""A stored chat endpoint key is only ever sent over https or wss.

For an http:// endpoint with a stored key, no key goes out and the user sees why:
the hosted run fails with the message as its error_reason, and an adaptation is
refused with it.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings

from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    RunTest,
    Scenarios,
    SimulatorAgent,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.alk_simulate_ingestion import create_alk_sim_test_execution
from simulate.services.harness_releases import connected_agent_connection
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_runner import (
    HostedRunnerBuildError,
    _chat_target_credentials,
    build_start_runner_job,
)

pytestmark = pytest.mark.django_db

HTTPS_MESSAGE = "This endpoint must use https or wss to receive a stored key."
HTTP_URL = "http://chat.example.test/v1/chat/completions"
HTTPS_URL = "https://chat.example.test/v1/chat/completions"
WS_URL = "ws://chat.example.test/chat"
WSS_URL = "wss://chat.example.test/chat"
SAVED_KEY = "saved-endpoint-key"


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="ALK Simulator",
        prompt="You are a customer.",
        voice_provider="livekit",
        voice_name="alk-simulator",
        model="gpt-4o",
        initial_message="Hi!",
        organization=organization,
        workspace=workspace,
    )


def _chat_run(organization, workspace, simulator_agent, url, *, key=SAVED_KEY):
    agent = AgentDefinition.objects.create(
        agent_name="Chat endpoint agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="others",
        contact_number="",
        inbound=True,
        description="Chat agent under test for the hosted runner",
        organization=organization,
        workspace=workspace,
        languages=["en"],
        websocket_url=url,
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    row = ProviderCredentials.objects.create(
        agent_version=version, provider_type="vapi", api_key=key
    )
    scenario = Scenarios.objects.create(
        name="Chat Scenario",
        description="A late delivery.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name="Chat Run",
        description="Chat run for the hosted runner",
        agent_definition=agent,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = create_alk_sim_test_execution(run_test)
    return SimpleNamespace(
        agent=agent, row=row, scenario=scenario, run_test=run_test, execution=execution
    )


def _build(run):
    with override_settings(
        ALK_RUNNER_DEFAULT_CHAT_TARGET="my_module:reply",
        ALK_RUNNER_API_URL="http://localhost:8000",
    ):
        return build_start_runner_job(
            test_execution_id=str(run.execution.id),
            run_test_id=str(run.run_test.id),
            scenario_ids=[str(run.scenario.id)],
            mode="chat",
        )


# ---------------------------------------------------------------------------
# Hosted runner
# ---------------------------------------------------------------------------


def test_an_http_endpoint_gets_no_stored_key_and_the_run_says_why(
    organization, workspace, simulator_agent
):
    run = _chat_run(organization, workspace, simulator_agent, HTTP_URL)

    credentials = _chat_target_credentials(run.agent)

    assert credentials is not None
    assert credentials.api_key == ""
    with pytest.raises(HostedRunnerBuildError) as refused:
        _build(run)
    assert getattr(refused.value, "public_message", None) == HTTPS_MESSAGE
    assert SAVED_KEY not in str(refused.value)
    run.execution.refresh_from_db()
    assert run.execution.error_reason == HTTPS_MESSAGE


def test_an_https_endpoint_gets_its_stored_key(
    organization, workspace, simulator_agent
):
    # Control: an https endpoint gets its stored key.
    run = _chat_run(organization, workspace, simulator_agent, HTTPS_URL)

    job = _build(run)

    target = job["spec"]["target"]
    assert target["adapter"] == "http"
    assert target["config"]["url"] == HTTPS_URL
    assert target["secret_refs"]["api_key"]["credential_id"] == str(run.row.id)
    run.execution.refresh_from_db()
    assert not run.execution.error_reason


def test_an_http_endpoint_without_a_stored_key_still_runs(
    organization, workspace, simulator_agent
):
    # Control: an http endpoint with no key has nothing to protect.
    run = _chat_run(organization, workspace, simulator_agent, HTTP_URL, key="")

    job = _build(run)

    target = job["spec"]["target"]
    assert target["adapter"] == "http"
    assert target["config"]["url"] == HTTP_URL
    assert target["secret_refs"] == {}
    run.execution.refresh_from_db()
    assert not run.execution.error_reason


# ---------------------------------------------------------------------------
# Adaptation connection (connected_agent_connection)
# ---------------------------------------------------------------------------


def _connected_text_version(url):
    definition = SimpleNamespace(
        provider="others",
        agent_type="text",
        websocket_url=url,
        model="gpt-4o-mini",
        description="Helpful banking assistant",
        assistant_id="",
    )
    return SimpleNamespace(id="ver-1", agent_definition=definition)


def _connect(url, *, transport="http"):
    pinned = SimpleNamespace(
        agent_payload={
            "connector": "http",
            "config": {"url": url, "transport": transport},
        }
    )
    with (
        patch(
            "simulate.services.harness_agent_versions._version_values",
            return_value={"ALK_RUNNER_TARGET_API_KEY": SAVED_KEY},
        ),
        patch(
            "simulate.services.harness_agent_versions._own_provider_row",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.HarnessAgentVersionRuntime"
        ) as runtimes,
    ):
        runtimes.no_workspace_objects.filter.return_value.only.return_value.first.return_value = (
            None if transport == "http" else pinned
        )
        return connected_agent_connection(
            SimpleNamespace(id="org-1"), _connected_text_version(url)
        )


def test_an_adaptation_to_an_http_endpoint_is_refused_without_its_key():
    with pytest.raises(HostedHarnessError) as refused:
        _connect(HTTP_URL)

    assert refused.value.code == "chat_endpoint_https_required"
    assert refused.value.message == HTTPS_MESSAGE
    assert refused.value.status_code == 409
    assert SAVED_KEY not in str(refused.value)


def test_an_adaptation_to_an_https_endpoint_gets_its_stored_key():
    # Control: an https endpoint gets its stored key.
    agent, secrets = _connect(HTTPS_URL)

    assert agent["config"]["url"] == HTTPS_URL
    assert secrets == {"API_KEY": SAVED_KEY}


def test_an_adaptation_to_a_wss_endpoint_gets_its_stored_key():
    agent, secrets = _connect(WSS_URL, transport="websocket")

    assert agent["config"]["url"] == WSS_URL
    assert secrets == {"API_KEY": SAVED_KEY}


def test_an_adaptation_to_a_ws_endpoint_is_refused_without_its_key():
    with pytest.raises(HostedHarnessError) as refused:
        _connect(WS_URL, transport="websocket")

    assert refused.value.code == "chat_endpoint_https_required"
    assert refused.value.message == HTTPS_MESSAGE
    assert SAVED_KEY not in str(refused.value)

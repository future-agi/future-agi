from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from simulate.models import AgentDefinition
from simulate.services.hosted_harness import (
    HostedHarnessError,
    _connected_agent_type,
    _connector_modality,
)


def _job(connector: object, *, stage_outputs: list | None = None) -> SimpleNamespace:
    payload = {"agent": {"connector": connector}} if connector is not None else {}
    return SimpleNamespace(
        id=uuid4(),
        payload=payload,
        stage_outputs=stage_outputs or [],
    )


def _definition(agent_type: str, *, provider: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        agent_type=agent_type,
        provider=provider,
    )


@pytest.mark.parametrize(
    ("connector", "expected"),
    [
        ("vapi", "voice"),
        ("retell", "voice"),
        ("livekit", "voice"),
        ("phone", "voice"),
        ("VAPI", "voice"),
        ("mcp_client", "text"),
        ("retell_chat", "text"),
        ("http", "text"),
        ("chat_endpoint", "text"),
        ("cua_endpoint", "text"),
        ("auto", None),
        ("hosted_agent", None),
        ("", None),
        (None, None),
    ],
)
def test_connector_modality_maps_explicit_connectors(connector, expected):
    assert _connector_modality(_job(connector)) == expected


@pytest.mark.parametrize("connector", ["vapi", "retell"])
def test_code_agent_with_voice_connector_runs_voice_without_mutating_type(connector):
    Types = AgentDefinition.AgentTypeChoices
    job = _job(connector)
    definition = _definition(Types.TEXT, provider="")

    with patch(
        "simulate.services.harness_agent_versions.align_repo_agent_type",
        return_value=False,
    ):
        _connected_agent_type(job, definition, "voice")

    assert definition.agent_type == Types.TEXT


@pytest.mark.parametrize("connector", ["mcp_client", "retell_chat", "http"])
def test_code_agent_with_text_connector_runs_text_after_voice(connector):
    Types = AgentDefinition.AgentTypeChoices
    job = _job(connector)
    definition = _definition(Types.VOICE, provider="")

    with patch(
        "simulate.services.harness_agent_versions.align_repo_agent_type",
        return_value=False,
    ):
        _connected_agent_type(job, definition, "text")

    assert definition.agent_type == Types.VOICE


def test_code_agent_with_auto_connector_still_refuses_mismatched_modality():
    Types = AgentDefinition.AgentTypeChoices
    job = _job("auto")
    definition = _definition(Types.TEXT, provider="")

    with (
        patch(
            "simulate.services.harness_agent_versions.align_repo_agent_type",
            return_value=False,
        ),
        pytest.raises(HostedHarnessError) as refused,
    ):
        _connected_agent_type(job, definition, "voice")

    assert refused.value.code == "scenario_provision_failed"


@pytest.mark.parametrize(
    ("agent_type", "connector", "modality"),
    [
        (AgentDefinition.AgentTypeChoices.VOICE, "vapi", "text"),
        (AgentDefinition.AgentTypeChoices.TEXT, "mcp_client", "voice"),
    ],
)
def test_code_agent_refuses_modality_contradicting_explicit_connector(
    agent_type, connector, modality
):
    job = _job(connector)
    definition = _definition(agent_type, provider="")

    with (
        patch(
            "simulate.services.harness_agent_versions.align_repo_agent_type",
            return_value=False,
        ),
        pytest.raises(HostedHarnessError) as refused,
    ):
        _connected_agent_type(job, definition, modality)

    assert refused.value.code == "scenario_provision_failed"


def test_provider_agent_still_refuses_mismatched_modality():
    Types = AgentDefinition.AgentTypeChoices
    job = _job("mcp_client")
    definition = _definition(Types.VOICE, provider="vapi")

    with (
        patch(
            "simulate.services.harness_agent_versions.align_repo_agent_type",
            return_value=False,
        ),
        pytest.raises(HostedHarnessError) as refused,
    ):
        _connected_agent_type(job, definition, "text")

    assert refused.value.code == "scenario_provision_failed"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("agent_type", "connector", "modality"),
    [
        (AgentDefinition.AgentTypeChoices.TEXT, "vapi", "voice"),
        (AgentDefinition.AgentTypeChoices.TEXT, "retell", "voice"),
        (AgentDefinition.AgentTypeChoices.VOICE, "mcp_client", "text"),
        (AgentDefinition.AgentTypeChoices.VOICE, "http", "text"),
    ],
)
def test_provision_scenarios_allows_connected_code_agent_with_explicit_connector(
    user, workspace, agent_type, connector, modality
):
    from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob, RunTest
    from simulate.services.hosted_harness import (
        create_hosted_job,
        provision_scenarios,
        register_attempt,
    )
    from simulate.tests.test_harness_provider import _v1_payload

    definition = AgentDefinition.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        agent_name=f"Connected {connector} code agent",
        agent_type=agent_type,
        provider="",
    )
    version = definition.create_version(
        description="Connected code agent",
        commit_message="initial version",
        status="active",
        version_number=1,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_definition=definition,
        agent_version=version,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        agent_payload={"definition_owner": "connected"},
    )
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key=f"conn-mod-{connector}-{modality}",
        workspace=workspace,
    )
    updated_payload = {
        **(environment.payload or {}),
        "agent": {
            **((environment.payload or {}).get("agent") or {}),
            "connector": connector,
        },
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        agent_version=version,
        payload=updated_payload,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt

    result = provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": f"Suite {connector}",
            "modality": modality,
            "agent_prompt": "Help the caller.",
            "personas": [
                {
                    "scenario_key": "case_1",
                    "name": "Case 1",
                    "role": "customer",
                    "situation": "Ask for help",
                    "outcome": "Resolved",
                    "persona": {"name": "Case 1"},
                }
            ],
        },
    )

    assert result["run_test_id"]
    run_test = RunTest.no_workspace_objects.get(id=result["run_test_id"])
    assert run_test.agent_definition_id == definition.id
    definition.refresh_from_db()
    assert definition.agent_type == agent_type


@pytest.mark.django_db
def test_provision_scenarios_still_refuses_auto_connector_with_explanation(
    user, workspace
):
    from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
    from simulate.services.hosted_harness import (
        create_hosted_job,
        provision_scenarios,
        register_attempt,
    )
    from simulate.tests.test_harness_provider import _v1_payload

    definition = AgentDefinition.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        agent_name="Connected auto code agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="",
    )
    version = definition.create_version(
        description="Connected auto code agent",
        commit_message="initial version",
        status="active",
        version_number=1,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_definition=definition,
        agent_version=version,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        agent_payload={"definition_owner": "connected"},
    )
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key="conn-mod-auto-refuse",
        workspace=workspace,
    )
    updated_payload = {
        **(environment.payload or {}),
        "agent": {
            **((environment.payload or {}).get("agent") or {}),
            "connector": "auto",
        },
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        agent_version=version,
        payload=updated_payload,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt

    with pytest.raises(HostedHarnessError) as refused:
        provision_scenarios(
            attempt,
            {
                "operation": "provision",
                "name": "Suite auto",
                "modality": "voice",
                "agent_prompt": "Help the caller.",
                "personas": [
                    {
                        "scenario_key": "case_1",
                        "name": "Case 1",
                        "role": "customer",
                        "situation": "Ask for help",
                        "outcome": "Resolved",
                        "persona": {"name": "Case 1"},
                    }
                ],
            },
        )

    assert refused.value.code == "scenario_provision_failed"
    assert "chat agent" in refused.value.message

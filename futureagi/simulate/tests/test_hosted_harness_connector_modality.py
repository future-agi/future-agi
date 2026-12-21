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

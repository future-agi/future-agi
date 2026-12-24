"""Tests for connector-derived call modality in ALK ingestion and harness releases."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import CallExecution
from simulate.services.alk_simulate_ingestion import _call_type_for_execution
from simulate.services.harness_releases import MCP_CLIENT, _check_modality


def _mock_job_query(payload):
    qs = MagicMock()
    qs.values_list.return_value = qs
    qs.first.return_value = payload
    return qs


def test_call_type_uses_voice_connector_even_when_agent_definition_is_text():
    job_id = str(uuid.uuid4())
    org_id = uuid.uuid4()
    test_execution = SimpleNamespace(
        execution_metadata={"harness_job_id": job_id},
        run_test=SimpleNamespace(organization_id=org_id),
    )
    agent_definition = SimpleNamespace(agent_type="text")

    with patch(
        "simulate.models.HostedHarnessJob._base_manager.filter",
        return_value=_mock_job_query({"agent": {"connector": "vapi"}}),
    ) as mock_filter:
        result = _call_type_for_execution(test_execution, agent_definition)

    assert result == CallExecution.SimulationCallType.VOICE
    mock_filter.assert_called_once_with(id=job_id, organization_id=org_id)


def test_call_type_uses_mcp_client_connector_even_when_agent_definition_is_voice():
    job_id = str(uuid.uuid4())
    org_id = uuid.uuid4()
    test_execution = SimpleNamespace(
        execution_metadata={"harness_job_id": job_id},
        run_test=SimpleNamespace(organization_id=org_id),
    )
    agent_definition = SimpleNamespace(agent_type="voice")

    with patch(
        "simulate.models.HostedHarnessJob._base_manager.filter",
        return_value=_mock_job_query({"agent": {"connector": "mcp_client"}}),
    ):
        result = _call_type_for_execution(test_execution, agent_definition)

    assert result == CallExecution.SimulationCallType.TEXT


def test_call_type_falls_back_to_agent_definition_when_no_job_or_unknown_connector():
    test_execution = SimpleNamespace(
        execution_metadata={},
        run_test=SimpleNamespace(organization_id=uuid.uuid4()),
    )
    agent_definition = SimpleNamespace(agent_type="text")
    assert _call_type_for_execution(test_execution, agent_definition) == "text"

    with_missing_job = SimpleNamespace(
        execution_metadata={"harness_job_id": str(uuid.uuid4())},
        run_test=SimpleNamespace(organization_id=uuid.uuid4()),
    )
    with patch(
        "simulate.models.HostedHarnessJob._base_manager.filter",
        return_value=_mock_job_query(None),
    ):
        assert _call_type_for_execution(with_missing_job, agent_definition) == "text"


def test_check_modality_allows_mcp_client_for_voice_agent_and_rejects_mismatch():
    voice_version = SimpleNamespace(
        agent_definition=SimpleNamespace(agent_type="voice")
    )
    text_version = SimpleNamespace(agent_definition=SimpleNamespace(agent_type="text"))

    _check_modality(voice_version, MCP_CLIENT)
    _check_modality(text_version, MCP_CLIENT)

    with pytest.raises(Exception, match="needs a voice agent version"):
        _check_modality(text_version, "vapi")

    with pytest.raises(Exception, match="needs a text agent version"):
        _check_modality(voice_version, "retell_chat")


def test_call_type_covers_livekit_phone_and_cua_endpoint_connectors():
    for connector, expected in (
        ("livekit", CallExecution.SimulationCallType.VOICE),
        ("phone", CallExecution.SimulationCallType.VOICE),
        ("cua_endpoint", CallExecution.SimulationCallType.TEXT),
    ):
        job_id = str(uuid.uuid4())
        org_id = uuid.uuid4()
        test_execution = SimpleNamespace(
            execution_metadata={"harness_job_id": job_id},
            run_test=SimpleNamespace(organization_id=org_id),
        )
        other_type = (
            "text" if expected == CallExecution.SimulationCallType.VOICE else "voice"
        )
        agent_definition = SimpleNamespace(agent_type=other_type)

        with patch(
            "simulate.models.HostedHarnessJob._base_manager.filter",
            return_value=_mock_job_query({"agent": {"connector": connector}}),
        ):
            result = _call_type_for_execution(test_execution, agent_definition)

        assert result == expected

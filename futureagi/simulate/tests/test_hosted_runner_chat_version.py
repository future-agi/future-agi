"""Unit tests for hosted runner chat target agent-version resolution."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from simulate.models import AgentDefinition, AgentVersion, TestExecution
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.hosted_runner import (
    _build_target,
    _chat_target_credentials,
    build_start_runner_job,
)


def _make_cred(api_key: str, *, provider: str = "others"):
    return SimpleNamespace(
        id=uuid4(),
        provider=provider,
        provider_type=provider,
        get_api_key=lambda: api_key,
    )


def test_chat_target_uses_active_version_over_higher_numbered_keyless_draft():
    active_cred = _make_cred("sk-active-endpoint-key")
    active_version = SimpleNamespace(
        id=uuid4(),
        version_number=1,
        credentials=active_cred,
        configuration_snapshot={
            "provider": "others",
            "agent_type": "text",
            "websocket_url": "https://active.example.com/chat",
        },
    )
    higher_draft = SimpleNamespace(
        id=uuid4(),
        version_number=2,
        credentials=None,
        configuration_snapshot={
            "provider": "others",
            "agent_type": "text",
            "websocket_url": "https://moved-draft.example.com/chat",
        },
    )
    agent_definition = SimpleNamespace(
        provider="others",
        agent_type="text",
        websocket_url="https://moved-draft.example.com/chat",
        active_version=active_version,
        latest_version=higher_draft,
        credentials_legacy=None,
    )

    creds = _chat_target_credentials(agent_definition)

    assert creds is not None
    assert creds.id == active_cred.id
    assert creds.api_key == "sk-active-endpoint-key"
    assert creds.server_url == "https://active.example.com/chat"

    target = _build_target(agent_definition, run_id="run-1")
    assert target["adapter"] == "http"
    assert target["config"]["url"] == "https://active.example.com/chat"
    assert target["secret_refs"]["api_key"]["manager"] == "provider_credentials"
    assert target["secret_refs"]["api_key"]["credential_id"] == str(active_cred.id)
    assert target["secret_refs"]["api_key"]["purpose"] == "api_key"


def test_chat_target_falls_back_to_latest_version_when_active_version_is_none():
    latest_cred = _make_cred("sk-latest-key")
    latest_version = SimpleNamespace(
        id=uuid4(),
        version_number=1,
        credentials=latest_cred,
        configuration_snapshot={
            "provider": "others",
            "agent_type": "text",
            "websocket_url": "https://latest.example.com/chat",
        },
    )
    agent_definition = SimpleNamespace(
        provider="others",
        agent_type="text",
        websocket_url="https://latest.example.com/chat",
        active_version=None,
        latest_version=latest_version,
        credentials_legacy=None,
    )

    creds = _chat_target_credentials(agent_definition)

    assert creds is not None
    assert creds.id == latest_cred.id
    assert creds.api_key == "sk-latest-key"


def test_chat_target_does_not_pair_older_version_cred_with_newer_definition_url():
    older_cred = _make_cred("sk-old-v1-key")
    older_version = SimpleNamespace(
        id=uuid4(),
        version_number=1,
        credentials=older_cred,
        configuration_snapshot={"provider": "others", "agent_type": "text"},
    )
    newer_cred = _make_cred("sk-new-v2-key")
    newer_version = SimpleNamespace(
        id=uuid4(),
        version_number=2,
        credentials=newer_cred,
        configuration_snapshot={
            "provider": "others",
            "agent_type": "text",
            "websocket_url": "https://v2.example.com/chat",
        },
    )
    agent_definition = SimpleNamespace(
        provider="others",
        agent_type="text",
        websocket_url="https://v2.example.com/chat",
        active_version=older_version,
        latest_version=newer_version,
        credentials_legacy=None,
    )

    creds = _chat_target_credentials(agent_definition, agent_version=older_version)
    assert creds is not None
    assert creds.server_url == "https://v2.example.com/chat"
    assert creds.id == newer_cred.id
    assert creds.api_key == "sk-new-v2-key"
    assert creds.id != older_cred.id
    assert creds.api_key != "sk-old-v1-key"


def test_chat_target_and_build_job_use_pinned_version_neither_active_nor_latest():
    pinned_cred = _make_cred("sk-pinned-v1-key")
    pinned_version = SimpleNamespace(
        id=uuid4(),
        version_number=1,
        credentials=pinned_cred,
        configuration_snapshot={
            "provider": "others",
            "agent_type": "text",
            "websocket_url": "https://pinned-v1.example.com/chat",
        },
    )
    active_version = SimpleNamespace(
        id=uuid4(),
        version_number=2,
        credentials=_make_cred("sk-active-v2-key"),
        configuration_snapshot={
            "provider": "others",
            "agent_type": "text",
            "websocket_url": "https://active-v2.example.com/chat",
        },
    )
    latest_version = SimpleNamespace(
        id=uuid4(),
        version_number=3,
        credentials=_make_cred("sk-latest-v3-key"),
        configuration_snapshot={
            "provider": "others",
            "agent_type": "text",
            "websocket_url": "https://latest-v3.example.com/chat",
        },
    )
    agent_definition = SimpleNamespace(
        provider="others",
        agent_type="text",
        websocket_url="https://latest-v3.example.com/chat",
        active_version=active_version,
        latest_version=latest_version,
        credentials_legacy=None,
    )

    creds = _chat_target_credentials(agent_definition, agent_version=pinned_version)
    assert creds is not None
    assert creds.id == pinned_cred.id
    assert creds.api_key == "sk-pinned-v1-key"
    assert creds.server_url == "https://pinned-v1.example.com/chat"

    target = _build_target(
        agent_definition, run_id="run-pinned", agent_version=pinned_version
    )
    assert target["config"]["url"] == "https://pinned-v1.example.com/chat"
    assert target["secret_refs"]["api_key"]["credential_id"] == str(pinned_cred.id)

    run_test_id = uuid4()
    exec_id = uuid4()
    scenario_id = uuid4()
    run_test = SimpleNamespace(
        id=run_test_id,
        name="pinned-chat-run",
        organization_id=uuid4(),
        agent_definition=agent_definition,
        agent_version=pinned_version,
        simulator_agent=None,
    )
    test_execution = SimpleNamespace(
        id=exec_id,
        run_test=run_test,
        agent_version=None,
        simulator_agent=None,
        scenario_ids=[str(scenario_id)],
        execution_metadata={},
    )
    qs = MagicMock()
    qs.get.return_value = test_execution
    with (
        patch.object(TestExecution.objects, "select_related", return_value=qs),
        patch(
            "simulate.services.hosted_runner._load_scenarios",
            return_value=[SimpleNamespace(id=scenario_id)],
        ),
        patch(
            "simulate.services.hosted_runner._personas_for_scenarios",
            return_value=[{"id": "case-1", "prompt": "hi"}],
        ),
        patch("simulate.services.hosted_runner._saved_run_persona", return_value=None),
        patch(
            "simulate.services.hosted_runner._sink_api_url",
            return_value="https://platform.example.com",
        ),
    ):
        job = build_start_runner_job(
            test_execution_id=str(exec_id),
            run_test_id=str(run_test_id),
            scenario_ids=[str(scenario_id)],
            mode="chat",
        )

    assert (
        job["spec"]["target"]["config"]["url"] == "https://pinned-v1.example.com/chat"
    )
    assert job["spec"]["target"]["secret_refs"]["api_key"]["credential_id"] == str(
        pinned_cred.id
    )


@pytest.mark.django_db
def test_orm_created_versions_snapshot_websocket_url_and_keep_voice_api_key_isolated(
    organization, workspace
):
    agent = AgentDefinition.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="orm-chat-agent",
        provider="others",
        agent_type="text",
        assistant_id="",
        inbound=True,
        websocket_url="https://orm-v1.example.com/chat",
    )
    v1 = AgentVersion.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        version_number=1,
        version_name="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
        commit_message="v1",
        configuration_snapshot={},
    )
    v1_cred = ProviderCredentials.objects.create(
        agent_version=v1,
        provider_type="vapi",
        api_key="sk-orm-v1-chat-key",
    )
    v1.create_snapshot(commit_message="v1")

    agent.websocket_url = "https://orm-v2.example.com/chat"
    agent.save(update_fields=["websocket_url"])
    v2 = AgentVersion.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        version_number=2,
        version_name="v2",
        commit_message="v2",
        configuration_snapshot={},
    )
    ProviderCredentials.objects.create(
        agent_version=v2,
        provider_type="vapi",
        assistant_id="asst_voice_only",
        api_key="sk-orm-v2-voice-key",
    )
    v2.create_snapshot(commit_message="v2")

    v1.refresh_from_db()
    v2.refresh_from_db()
    assert (
        v1.configuration_snapshot["websocket_url"] == "https://orm-v1.example.com/chat"
    )
    assert (
        v2.configuration_snapshot["websocket_url"] == "https://orm-v2.example.com/chat"
    )

    creds_v1 = _chat_target_credentials(agent, agent_version=v1)
    assert creds_v1 is not None
    assert creds_v1.id == v1_cred.id
    assert creds_v1.api_key == "sk-orm-v1-chat-key"
    assert creds_v1.server_url == "https://orm-v1.example.com/chat"

    creds_v2 = _chat_target_credentials(agent, agent_version=v2)
    assert creds_v2 is not None
    assert creds_v2.server_url == "https://orm-v2.example.com/chat"
    assert creds_v2.id is None
    assert creds_v2.api_key == ""

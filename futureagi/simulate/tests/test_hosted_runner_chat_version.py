"""Unit tests for hosted runner chat target agent-version resolution."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from simulate.services.hosted_runner import _build_target, _chat_target_credentials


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

"""Database-backed tests for RL session close key revocation retry."""

from __future__ import annotations

import itertools
from datetime import timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.utils import timezone

from agentcc.models import AgentccAPIKey
from agentcc.services import gateway_client
from agentcc.services.gateway_client import GatewayClientError
from simulate.models import RlSession
from simulate.services import rl_gateway_metering, rl_sessions, sandbox_ephemeral_key
from simulate.tests.test_rl_front_door import _key

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_harness_versioning(settings) -> None:
    settings.HARNESS_VERSIONING_ENABLED = True


class _FakeGatewayAdmin:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.revoked: list[str] = []
        self.revoke_down = False
        self._ids = itertools.count(1)

    def create_key(
        self,
        name: str,
        owner: str = "",
        models: Any = None,
        providers: Any = None,
        metadata: Any = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        n = next(self._ids)
        self.created.append(
            {
                "name": name,
                "owner": owner,
                "models": models,
                "providers": providers,
                "metadata": metadata,
            }
        )
        return {
            "id": f"gk-rl-close-{n:04d}",
            "key": f"sk-agentcc-rl-close-{n:04d}",
            "key_prefix": "sk-agentcc-rl",
            "models": models or [],
            "providers": providers or [],
        }

    def revoke_key(self, key_id: str) -> dict[str, Any]:
        if self.revoke_down:
            raise GatewayClientError("gateway unreachable", status_code=503)
        self.revoked.append(key_id)
        return {}


@pytest.fixture
def fake_gateway(monkeypatch):
    fake = _FakeGatewayAdmin()
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    rl_sessions._RL_GATEWAY_KEY_IDS.clear()
    cache.clear()
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_resolve_registry_redis_client", lambda: None
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_build_gateway_admin_client", lambda: fake
    )
    monkeypatch.setattr(gateway_client, "get_gateway_client", lambda: fake)
    monkeypatch.setattr("agentcc.services.auth_bridge.get_gateway_client", lambda: fake)
    monkeypatch.setattr(
        gateway_client, "AGENTCC_GATEWAY_INTERNAL_URL", "http://agentcc-gateway:8080"
    )
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    yield fake
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    rl_sessions._RL_GATEWAY_KEY_IDS.clear()
    cache.clear()


def _create_rl_session(lock, **fields: Any) -> RlSession:
    from accounts.models import User

    environment = lock.environment
    user = User.objects.filter(organization=environment.organization).first()
    defaults: dict[str, Any] = {
        "api_key": _key(environment.organization, environment.workspace, user),
        "organization": environment.organization,
        "workspace": environment.workspace,
        "locked_version": lock,
        "sandbox_token": "tok-close",
        "last_seen_at": timezone.now(),
        "expires_at": timezone.now() + timedelta(minutes=15),
        "task": "refund-within-window",
        "state": RlSession.State.READY,
        "provider_ref": "",
    }
    defaults.update(fields)
    return RlSession.no_workspace_objects.create(**defaults)


def test_close_session_keeps_ephemeral_key_on_revoke_failure_and_revokes_on_retry(
    lock, fake_gateway, monkeypatch
):
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_resolve_platform_org_id",
        lambda: "00000000-0000-4000-8000-00000000f100",
    )
    session = _create_rl_session(lock)
    simulator_env: dict[str, str] = {
        "AGENTCC_BASE_URL": "https://gateway.example",
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/harness-model-x",
    }
    key_id = rl_sessions._bind_rl_ephemeral_gateway_key(session, simulator_env)
    assert key_id
    run_id = rl_sessions._rl_gateway_run_id(session.id)

    fake_gateway.revoke_down = True
    rl_sessions.close_session(session)

    session.refresh_from_db()
    assert session.state == RlSession.State.CLOSED
    assert fake_gateway.revoked == []
    assert sandbox_ephemeral_key._peek_key_id(run_id) == key_id
    tracked = sandbox_ephemeral_key.list_tracked_sandbox_keys()
    assert key_id in tracked
    assert tracked[key_id]["revoke_requested"] is True

    fake_gateway.revoke_down = False
    rl_sessions.close_session(session)

    assert fake_gateway.revoked == [key_id]
    assert sandbox_ephemeral_key._peek_key_id(run_id) is None
    assert key_id not in sandbox_ephemeral_key.list_tracked_sandbox_keys()


def test_close_session_keeps_metering_key_on_revoke_failure_and_revokes_on_retry(
    lock, settings, fake_gateway
):
    from accounts.models import Organization

    platform_org = Organization.objects.create(name="RL Close Retry Platform")
    settings.RL_METERING_PLATFORM_ORG_ID = str(platform_org.id)
    settings.RL_METERING_SETTLE_DELAY_SECONDS = 120

    session = _create_rl_session(lock)
    rl_gateway_metering.bind_session_key(
        session,
        {
            "AGENTCC_BASE_URL": "https://gateway.example",
            "AGENTCC_API_KEY": "shared-platform-key",
            "ALK_CLAUDE_GATEWAY_API_KEY": "shared-platform-key",
            "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
            "ALK_HARNESS_MODEL": "vertex_ai/harness-model-x",
        },
    )
    session.refresh_from_db()
    key_id = session.metering_gateway_key_id
    assert key_id

    fake_gateway.revoke_down = True
    rl_sessions.close_session(session)

    session.refresh_from_db()
    assert session.state == RlSession.State.CLOSED
    assert session.metering_gateway_key_id == key_id
    assert fake_gateway.revoked == []
    api_key = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id)
    assert api_key.status == AgentccAPIKey.ACTIVE

    fake_gateway.revoke_down = False
    rl_sessions.close_session(session)

    api_key.refresh_from_db()
    assert fake_gateway.revoked == [key_id]
    assert api_key.status == AgentccAPIKey.REVOKED

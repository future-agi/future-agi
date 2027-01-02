"""Database-backed tests for revoking RL session ephemeral sandbox keys on sweep."""

from __future__ import annotations

import itertools
from datetime import timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.utils import timezone

from agentcc.services.gateway_client import GatewayClientError
from simulate.models import RlSession
from simulate.services import rl_sessions, sandbox_ephemeral_key
from simulate.tests.test_rl_front_door import _key

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_harness_versioning(settings) -> None:
    settings.HARNESS_VERSIONING_ENABLED = True


class _FakeEphemeralGatewayAdmin:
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
            "id": f"gk-rl-ephem-{n:04d}",
            "key": f"sk-agentcc-rl-ephem-{n:04d}",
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
def ephemeral_gateway(monkeypatch):
    fake = _FakeEphemeralGatewayAdmin()
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    cache.clear()
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_resolve_registry_redis_client", lambda: None
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_build_gateway_admin_client", lambda: fake
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_resolve_platform_org_id",
        lambda: "00000000-0000-4000-8000-00000000f100",
    )
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    yield fake
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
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
        "sandbox_token": "tok-ephem",
        "last_seen_at": timezone.now(),
        "expires_at": timezone.now() + timedelta(minutes=15),
        "task": "refund-within-window",
        "state": RlSession.State.STARTING,
        "provider_ref": "",
    }
    defaults.update(fields)
    return RlSession.no_workspace_objects.create(**defaults)


def _mint_ephemeral_key(session: RlSession) -> str:
    simulator_env: dict[str, str] = {
        "AGENTCC_BASE_URL": "https://gateway.example",
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/harness-model-x",
    }
    key_id = rl_sessions._bind_rl_ephemeral_gateway_key(session, simulator_env)
    assert key_id
    return key_id


def test_sweep_revokes_ephemeral_key_when_worker_stops_before_recording_sandbox(
    lock, ephemeral_gateway
):
    session = _create_rl_session(
        lock,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now()
        - timedelta(seconds=rl_sessions.BOOT_SECONDS + 30),
        provider_ref="",
    )
    key_id = _mint_ephemeral_key(session)
    assert session.provider_ref == ""
    assert key_id in sandbox_ephemeral_key.list_tracked_sandbox_keys()

    counts = rl_sessions.sweep_sessions()

    session.refresh_from_db()
    assert counts["boot_timeouts"] == 1
    assert session.state == RlSession.State.FAILED
    assert session.provider_ref == ""
    assert ephemeral_gateway.revoked == [key_id]
    assert key_id not in sandbox_ephemeral_key.list_tracked_sandbox_keys()
    assert session.metering_gateway_key_id == key_id


def test_sweep_leaves_live_session_ephemeral_key_active(lock, ephemeral_gateway):
    session = _create_rl_session(
        lock,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now(),
        provider_ref="",
    )
    key_id = _mint_ephemeral_key(session)

    rl_sessions.sweep_sessions()

    session.refresh_from_db()
    assert session.state == RlSession.State.STARTING
    assert ephemeral_gateway.revoked == []
    assert key_id in sandbox_ephemeral_key.list_tracked_sandbox_keys()


def test_sweep_retries_ephemeral_key_revoke_after_gateway_failure(
    lock, ephemeral_gateway
):
    session = _create_rl_session(
        lock,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now()
        - timedelta(seconds=rl_sessions.BOOT_SECONDS + 30),
        provider_ref="",
    )
    key_id = _mint_ephemeral_key(session)

    ephemeral_gateway.revoke_down = True
    rl_sessions.sweep_sessions()

    assert ephemeral_gateway.revoked == []
    tracked = sandbox_ephemeral_key.list_tracked_sandbox_keys()
    assert key_id in tracked
    assert tracked[key_id]["revoke_requested"] is True
    session.refresh_from_db()
    assert session.metering_gateway_key_id == key_id

    ephemeral_gateway.revoke_down = False
    rl_sessions.sweep_sessions()

    assert ephemeral_gateway.revoked == [key_id]
    assert key_id not in sandbox_ephemeral_key.list_tracked_sandbox_keys()
    session.refresh_from_db()
    assert session.metering_gateway_key_id == key_id


def test_sweep_preserves_key_id_for_interrupted_usage_when_sandbox_delete_pending(
    lock, ephemeral_gateway, monkeypatch
):
    from accounts.models import Organization
    from agentcc.models import AgentccRequestLog

    platform_org = Organization.objects.create(name="RL Sweep Platform Org")
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_resolve_platform_org_id",
        lambda: str(platform_org.id),
    )

    session = _create_rl_session(
        lock,
        state=RlSession.State.READY,
        expires_at=timezone.now() - timedelta(seconds=10),
        provider_ref="sbx-pending-delete",
    )
    key_id = _mint_ephemeral_key(session)
    AgentccRequestLog.no_workspace_objects.create(
        organization=platform_org,
        api_key_id=key_id,
        session_id="tampered-client-session",
        provider="vertex_ai",
        model="vertex_ai/gemini-3.8-flash",
        status_code=200,
        input_tokens=120,
        output_tokens=45,
        total_tokens=165,
    )
    monkeypatch.setattr(rl_sessions, "_delete_sandbox", lambda *_a, **_kw: False)

    counts = rl_sessions.sweep_sessions()

    assert counts["expired"] == 1
    assert counts["delete_failures"] == 1
    assert ephemeral_gateway.revoked == [key_id]
    session.refresh_from_db()
    assert session.metering_gateway_key_id == key_id
    usage = rl_sessions._resolve_platform_gateway_usage(session)
    assert usage.total_tokens == 165
    assert usage.request_count == 1


def test_sweep_respects_ephemeral_revoke_batch_cap_and_run_id_prefix(
    lock, ephemeral_gateway, monkeypatch
):
    first = _create_rl_session(
        lock,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now()
        - timedelta(seconds=rl_sessions.BOOT_SECONDS + 30),
        provider_ref="",
    )
    second = _create_rl_session(
        lock,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now()
        - timedelta(seconds=rl_sessions.BOOT_SECONDS + 30),
        provider_ref="",
    )
    assert rl_sessions._parse_rl_gateway_run_session_id(f"rl-{first.id}") is None
    assert (
        rl_sessions._parse_rl_gateway_run_session_id(f"rl-session-{first.id}")
        == first.id
    )
    first_key = _mint_ephemeral_key(first)
    second_key = _mint_ephemeral_key(second)
    monkeypatch.setattr(rl_sessions, "_EPHEMERAL_REVOKE_BATCH", 1)

    rl_sessions.sweep_sessions()
    assert len(ephemeral_gateway.revoked) == 1

    rl_sessions.sweep_sessions()
    assert set(ephemeral_gateway.revoked) == {first_key, second_key}


def test_sweep_continues_when_ephemeral_key_registry_raises(
    lock, ephemeral_gateway, monkeypatch
):
    session = _create_rl_session(
        lock,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now()
        - timedelta(seconds=rl_sessions.BOOT_SECONDS + 30),
        provider_ref="",
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "list_tracked_sandbox_keys",
        lambda: (_ for _ in ()).throw(RuntimeError("cache unavailable")),
    )

    counts = rl_sessions.sweep_sessions()

    session.refresh_from_db()
    assert counts["boot_timeouts"] == 1
    assert session.state == RlSession.State.FAILED
